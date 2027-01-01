# -*- coding: utf-8 -*-
"""
SessionService — single-connection, group, and scene launch flows.

Spec sections: §5.1, §5.4, §5.5, §5.6, §9.2

Security note (§9.2 Local-profile guard)
-----------------------------------------
``claude-local`` and ``local-shell`` connections MUST NOT invoke ssh/scp/plink.
SessionService enforces this at launch time by inspecting the rendered template
text for any invocation of those binaries.  If detected, ``LocalProfileLeakError``
is raised and the launch is aborted.

The guard uses an explicit allow-list approach: local profiles (``claude-local``
and ``local-shell``) are allowed to invoke a known-safe set of binaries.  If the
rendered command contains a pattern matching ssh/scp/plink at a process-spawn
boundary, it is rejected regardless of how the template was composed.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import functools
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, Literal, TypeVar, cast

from cpsm.data.schema import (
    CpsmDocument,
    Group,
)
from cpsm.platform.base import MultiplexerBackend
from cpsm.services.config_service import ConfigService
from cpsm.services.layout_service import LayoutService
from cpsm.services.pane_command import (
    build_pane_command,
    discard_launchers,
    discarding_launchers,
    write_launcher_tmpfile,
)
from cpsm.services.template_service import TemplateService

__all__ = [
    "GroupLaunchResult",
    "LaunchResult",
    "LayoutConflictError",
    "LocalProfileLeakError",
    "SceneLaunchResult",
    "SessionService",
]

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

# Binaries that must NOT appear in local-profile rendered commands
_LOCAL_PROFILE_FORBIDDEN_RE = re.compile(
    r"(?:^|[\s;|&`(])(?:ssh|scp|plink)\b",
    re.MULTILINE,
)

_LOCAL_PROFILES = frozenset({"claude-local", "local-shell"})


# Match the launcher tmpfile path embedded in a tmux pane's start_command.
# Format: cpsm-launcher-<conn_id>-<mkstemp-suffix>.sh.  The mkstemp suffix is
# 8 characters from [A-Za-z0-9_]; we accept 6–16 to absorb platform variation.
# Connection ids are slug-validated to ``[a-z0-9-]+`` (no underscores), so
# any ``_`` in the path can only come from the mkstemp suffix — using it as
# a disambiguator between id and suffix.
# pane_start_command is set by tmux when the pane is spawned and CANNOT be
# overwritten by the running process — unlike pane_title, which claude/ssh
# routinely stomp via terminal escape sequences.
_CPSM_LAUNCHER_RE = re.compile(r"cpsm-launcher-(?P<id>.+?)-[A-Za-z0-9_]{6,16}\.sh")


_DEDICATED_PANE_ID_RE = re.compile(r"%\d+")

# Reaper passes a dead pane with no exit status survives before it is removed.
_UNKNOWN_EXIT_PASSES = 5


def _is_placeholder(start_command: str) -> bool:
    """True when *start_command* runs CPSM's empty-slot launcher."""
    last = start_command.rfind("cpsm-launcher-")
    return last >= 0 and start_command.startswith("cpsm-launcher-placeholder-", last)


def _extract_cpsm_conn_id(start_command: str) -> str | None:
    """Return the connection_id encoded in *start_command*, or None.

    Skips placeholder launchers (label ``placeholder-<vp_id>``) since those
    aren't tied to a real connection.
    """
    if not start_command:
        return None
    # The launcher path comes last; a scope description earlier in the command
    # is user-controlled text and must not be mistaken for it.
    last = start_command.rfind("cpsm-launcher-")
    m = _CPSM_LAUNCHER_RE.match(start_command, last) if last >= 0 else None
    if m is None:
        return None
    cid = m.group("id")
    if cid.startswith("placeholder-"):
        return None
    return cid


class LocalProfileLeakError(RuntimeError):
    """Raised when a local profile template renders to a command invoking ssh/scp/plink."""


class LayoutConflictError(ValueError):
    """Raised by launch_scene when on_conflict=error and viewports overlap."""


# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------


UNANSWERED_SERVER = "Existing tmux server is not responding"


def _launched_connections(result: Any) -> list[str]:
    """Return the connection ids a single, group or scene result is about."""
    items = [result, *(getattr(result, "group_results", None) or [])]
    for group in list(items):
        items += getattr(group, "member_results", None) or []
    return list(dict.fromkeys(filter(None, (getattr(i, "connection_id", "") for i in items))))


def _refusal(kind: str, identifier: str, error: str) -> Any:
    """Return the result of a *kind* launch that was not attempted."""
    if kind == "launch_scene":
        return SceneLaunchResult(success=False, scene_id=identifier, errors=[error])
    if kind == "launch_group":
        return GroupLaunchResult(
            success=False, group_id=identifier, session_name="", errors=[error]
        )
    return LaunchResult(success=False, session_name="", connection_id=identifier, errors=[error])


_Action = TypeVar("_Action", bound=Callable[..., Any])


def _discards_replaced_launchers(action: _Action) -> _Action:
    """Delete the launcher files of panes *action* ended or gave another command."""

    @functools.wraps(action)
    def _action(self: Any, *args: Any, **kwargs: Any) -> Any:
        with discarding_launchers(self._backend, self._tmp_dir):
            return action(self, *args, **kwargs)

    return cast(_Action, _action)


# How the warning ends when a session is running but nothing shows it.
NO_TERMINAL = "but no terminal could be opened."


def _reports_unanswering_servers(launch: Callable[..., Any]) -> Callable[..., Any]:
    """Refuse *launch* while CPSM's own server is erroring; warn about others."""

    @functools.wraps(launch)
    def _launch(self: Any, *args: Any, **kwargs: Any) -> Any:
        problem = self.own_server_problem()
        if problem:
            return _refusal(launch.__name__, args[1], problem)
        result = launch(self, *args, **kwargs)
        problems = self.server_problems()
        if problems and result is not None:
            who = ", ".join(_launched_connections(result)) or "a connection"
            said = [
                f"{UNANSWERED_SERVER} ({problem}); sessions on it can't be checked, "
                f"so {who} may now be running twice."
                for problem in problems
            ]
            # A launch made from inside another one has already said it.
            result.warnings.extend(w for w in said if w not in result.warnings)
        return result

    return _launch


@dataclass
class LaunchResult:
    """Result of a single-connection launch."""

    success: bool
    session_name: str
    connection_id: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    already_running: bool = False


@dataclass
class GroupLaunchResult:
    """Aggregate result of a group launch."""

    success: bool
    group_id: str
    session_name: str
    member_results: list[LaunchResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class SceneLaunchResult:
    """Aggregate result of a scene launch."""

    success: bool
    scene_id: str
    group_results: list[GroupLaunchResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# SessionService
# ---------------------------------------------------------------------------


class SessionService:
    """Orchestrate tmux session lifecycle for all CPSM launch profiles.

    Parameters
    ----------
    config:
        ``ConfigService`` for document lookups.
    backend:
        ``MultiplexerBackend`` concrete instance (e.g. ``TmuxBackend``).
    templates:
        ``TemplateService`` for rendering launcher scripts.
    layout:
        ``LayoutService`` for post-launch layout capture.
    launcher_tmp_dir:
        Optional override for the directory where launcher tmpfiles are written.
        Defaults to the system temp dir.  Injected for tests.
    """

    def __init__(
        self,
        config: ConfigService,
        backend: MultiplexerBackend,
        templates: TemplateService,
        layout: LayoutService,
        *,
        launcher_tmp_dir: Path | None = None,
    ) -> None:
        self._config = config
        self._backend = backend
        self._templates = templates
        self._layout = layout
        self._tmp_dir = launcher_tmp_dir
        # Dead pane id -> reaper passes it has been seen with no exit status.
        self._unreaped: dict[str, int] = {}

    # ------------------------------------------------------------------
    # Session naming (§5.1)
    # ------------------------------------------------------------------

    def session_name(self, connection_id: str, group_id: str | None = None) -> str:
        """Return the canonical tmux session name.

        Shared (default):     ``cpsm-<connection_id>``
        Per-group isolation:  ``cpsm-<group_id>-<connection_id>``
        """
        if group_id is not None:
            return f"cpsm-{group_id}-{connection_id}"
        return f"cpsm-{connection_id}"

    # ------------------------------------------------------------------
    # Single-connection launch (§5.4)
    # ------------------------------------------------------------------

    @_reports_unanswering_servers
    @_discards_replaced_launchers
    def launch(
        self,
        doc: CpsmDocument,
        connection_id: str,
        *,
        group_id: str | None = None,
        existing_pane: str | None = None,
    ) -> LaunchResult:
        """Launch a single connection in its own tmux session.

        Parameters
        ----------
        doc:
            The CPSM document.
        connection_id:
            ID of the connection to launch.
        group_id:
            When set (and the group uses ``isolation: per-group``), the
            session name includes the group id.
        existing_pane:
            tmux pane target to respawn.  When None a new session is created.
        """
        conn = self._config.find_connection(doc, connection_id)
        if conn is None:
            return LaunchResult(
                success=False,
                session_name="",
                connection_id=connection_id,
                errors=[f"Connection '{connection_id}' not found in document."],
            )

        # Determine isolation
        eff_group_id: str | None = None
        if group_id is not None:
            grp = self._config.find_group(doc, group_id)
            if grp is not None and grp.isolation == "per-group":
                eff_group_id = group_id

        sname = self.session_name(connection_id, eff_group_id)

        if existing_pane is None:
            # Another per-group group's own copy is a separate instance by design.
            others = {
                g.id
                for g in doc.groups
                if eff_group_id and g.id != eff_group_id and g.isolation == "per-group"
            }
            try:
                running = self._running_session(sname, connection_id, others)
            except Exception as exc:
                # Respawning on a guess could kill a running session.
                return LaunchResult(
                    success=False,
                    session_name=sname,
                    connection_id=connection_id,
                    errors=[f"Could not tell whether '{connection_id}' is running: {exc}"],
                )
            if running is not None:
                # Respawning would kill the running session and start another.
                session, pane = running
                notes = [f"'{connection_id}' is already running."]
                try:
                    # The listing's session of this name may be another server's.
                    attached = (
                        self._is_attached(pane) if self._is_legacy(pane.id) else session.attached
                    )
                    if not attached:
                        self._open_terminal(
                            notes, session.name, conn.name or connection_id, pane_id=pane.id
                        )
                except Exception as exc:
                    return LaunchResult(
                        success=False,
                        session_name=session.name,
                        connection_id=connection_id,
                        errors=[str(exc)],
                    )
                return LaunchResult(
                    success=True,
                    session_name=session.name,
                    connection_id=connection_id,
                    warnings=notes,
                    already_running=True,
                )

        warnings: list[str] = []
        try:
            pane_command = self._connection_command(doc, conn, connection_id)

            # Ensure session exists
            if existing_pane is None:
                created = self._ensure_session(sname)
                pane_target = self._launch_target(sname, connection_id, created)
            else:
                pane_target = existing_pane

            # Respawn pane with the launcher script
            self._backend.respawn_pane(pane_target, pane_command)
            # Tag pane for cross-session move identification (Round-late).
            with contextlib.suppress(Exception):
                self._backend.set_pane_title(pane_target, f"cpsm:{conn.id}")

            # Open a terminal window attached to the tmux session so the
            # user can actually see / interact with it. Only spawn when
            # we created a fresh session — for explicit existing_pane
            # respawns, the caller has its own attached terminal.
            if existing_pane is None:
                self._open_terminal(warnings, sname, conn.name or connection_id)

        except LocalProfileLeakError:
            raise
        except Exception as exc:
            return LaunchResult(
                success=False,
                session_name=sname,
                connection_id=connection_id,
                errors=[str(exc)],
            )

        return LaunchResult(
            success=True,
            session_name=sname,
            connection_id=connection_id,
            warnings=warnings,
        )

    def _connection_command(self, doc: CpsmDocument, conn: Any, connection_id: str) -> str:
        """Return the pane command that runs *conn*'s launcher."""
        rendered = self._templates.render(
            conn.launch_profile,
            conn,
            settings=doc.settings,
            templates=doc.launch_templates,
            ssh_keys=doc.ssh_keys,
        )
        # Local-profile guard (§9.2)
        if conn.launch_profile in _LOCAL_PROFILES:
            _check_local_profile_guard(rendered, conn.launch_profile, connection_id)
        return self._pane_command(
            rendered, connection_id, detail=getattr(conn, "project_folder", None) or ""
        )

    def _running_session(self, sname: str, connection_id: str, others: set[str]) -> Any | None:
        """Return the cpsm-* session and pane *connection_id* runs in, else None.

        Any live pane on any server counts, except in a session belonging to
        one of the per-group groups in *others*.  A pane in session *sname* is
        preferred.

        Raises when a server cannot be asked and the connection was not found
        on the ones that answer.
        """
        try:
            return self._find_running(
                sname,
                connection_id,
                others,
                self._backend.list_sessions,
                lambda: self._backend.list_panes(None),
            )
        except Exception:
            # What runs on a server that answers can still be attached to.
            found = self._find_running(
                sname,
                connection_id,
                others,
                self._backend.list_sessions_available,
                self._backend.list_panes_available,
            )
            if found is None:
                raise
            return found

    def _find_running(
        self,
        sname: str,
        connection_id: str,
        others: set[str],
        sessions: Callable[[], list[Any]],
        panes: Callable[[], list[Any]],
    ) -> Any | None:
        found = {s.name: s for s in sessions() if s.name.startswith("cpsm-")}
        if not found:
            return None
        running = [
            pane
            for pane in panes()
            if pane.session in found
            and not pane.dead
            and _extract_cpsm_conn_id(pane.start_command or "") == connection_id
            and self._owning_group(pane.session, connection_id, others) is None
        ]
        if not running:
            return None
        pane = next((p for p in running if p.session == sname), running[0])
        return found[pane.session], pane

    def _owning_group(self, session: str, connection_id: str, group_ids: set[str]) -> str | None:
        """Return which of *group_ids* session *session* is named after, if any."""
        for gid in group_ids:
            if session == self.session_name(connection_id, gid) or re.fullmatch(
                rf"cpsm-group-{re.escape(gid)}(-mon-\d+)?", session
            ):
                return gid
        return None

    def _is_legacy(self, target: str) -> bool:
        """True when *target* is on a server CPSM must not kill anything on."""
        return self._backend.is_legacy(target) is True

    def _is_attached(self, pane: Any) -> bool:
        """True when a client is attached to *pane*'s session, on its server."""
        # Only a legacy pane's session can be hidden by another of the same name.
        sessions = (
            self._backend.sessions_beside(pane.id)
            if self._is_legacy(pane.id)
            else self._backend.list_sessions()
        )
        return any(s.name == pane.session and s.attached for s in sessions)

    def _is_cpsm_pane(self, pane: Any, own_shells: set[str]) -> bool:
        """True when *pane* runs, or ran, a CPSM launcher, or is a shell the
        current layout launch created.  Only such a pane may be killed by it.
        """
        command = getattr(pane, "start_command", "") or ""
        return bool(
            pane.id in own_shells or _extract_cpsm_conn_id(command) or _is_placeholder(command)
        )

    def _may_replace(self, pane: Any, own_shells: set[str]) -> bool:
        """True when a layout launch may respawn *pane*: a dead pane, or one
        of CPSM's own.
        """
        return bool(getattr(pane, "dead", False)) or self._is_cpsm_pane(pane, own_shells)

    def _launch_target(self, sname: str, connection_id: str, created: bool) -> str:
        """Return the id of the pane of session *sname* that a launch may respawn.

        In a session that was already there only a dead pane is reused, the
        connection's own first; anything alive is left running and the
        connection gets a new pane beside it.
        """
        if created:
            return str(self._backend.list_panes(f"{sname}:0")[0].id)
        panes = [
            pane
            for window in self._backend.list_windows(sname)
            for pane in self._backend.list_panes(f"{sname}:{window.index}")
        ]
        dead = sorted(
            (p for p in panes if p.dead),
            key=lambda p: _extract_cpsm_conn_id(p.start_command or "") != connection_id,
        )
        if dead:
            return str(dead[0].id)
        return str(self._backend.split_pane(panes[0].id, "h").id)

    def _list_group_panes(self, sessions: list[Any]) -> tuple[list[Any], set[str]]:
        """Return all panes, and the sessions whose panes could not be listed."""
        try:
            return list(self._backend.list_panes(None)), set()
        except Exception as exc:
            logger.warning("Could not list all panes, asking session by session: %s", exc)
        panes: list[Any] = []
        unlisted: set[str] = set()
        for session in sessions:
            if not session.name.startswith("cpsm-"):
                continue
            try:
                found = [
                    pane
                    for window in self._backend.list_windows(session.name)
                    for pane in self._backend.list_panes(f"{session.name}:{window.index}")
                ]
            except Exception:
                found = []
            # A session always has a pane, so none means the listing failed.
            if found:
                panes += found
            else:
                unlisted.add(session.name)
        return panes, unlisted

    # ------------------------------------------------------------------
    # Reconnect in place (§5.7)
    # ------------------------------------------------------------------

    def _reconnect_plan(
        self, doc: CpsmDocument, connection_id: str, pane_id: str | None = None
    ) -> list[list[Any]] | None:
        """Return the panes a reconnect of *connection_id* replaces in place.

        One list per instance that should exist afterwards: the shared one if
        there is one, else one per per-group copy.  The first pane of a list is
        respawned and the rest are duplicates.  Live panes are taken, or dead
        ones when none is live.  With *pane_id*, one of the connection's panes,
        only the instance that pane belongs to is planned, that pane included
        even if dead.

        Empty when the connection has no pane but something else runs in its
        ``cpsm-<id>`` session, so it is launched beside that.  None when its
        session can be stopped and launched again: nothing runs there, and the
        connection has no pane elsewhere.

        Raises when a server cannot be asked.
        """
        if not any(s.name.startswith("cpsm-") for s in self._backend.list_sessions()):
            return None
        listed = [p for p in self._backend.list_panes(None) if p.session.startswith("cpsm-")]
        panes = [p for p in listed if _extract_cpsm_conn_id(p.start_command or "") == connection_id]
        asked = next((p for p in panes if p.id == pane_id), None)
        panes = [p for p in panes if not p.dead] or panes
        if asked is not None and all(p.id != asked.id for p in panes):
            panes.append(asked)
        own = self.session_name(connection_id)
        # Stopping the session would end whatever still runs in it.
        occupied = any(p.session == own and not p.dead for p in listed)
        if not occupied and all(p.session == own for p in panes):
            return None
        if asked is not None:
            per_group = {g.id for g in doc.groups if g.isolation == "per-group"}
            scope = self._owning_group(asked.session, connection_id, per_group)
            panes = [
                p for p in panes if self._owning_group(p.session, connection_id, per_group) == scope
            ]
        return self._per_instance(doc, connection_id, panes, pane_id)

    def _per_instance(
        self,
        doc: CpsmDocument,
        connection_id: str,
        panes: list[Any],
        pane_id: str | None = None,
    ) -> list[list[Any]]:
        """Group *panes* by the instance they are copies of, the one to keep first."""
        per_group = {g.id for g in doc.groups if g.isolation == "per-group"}
        scopes: dict[str | None, list[Any]] = {}
        for pane in panes:
            scope = self._owning_group(pane.session, connection_id, per_group)
            scopes.setdefault(scope, []).append(pane)
        if None in scopes:
            scopes = {None: scopes[None]}
        own = self.session_name(connection_id)
        # A legacy pane cannot be removed, so it is the one to keep; then the
        # pane asked for; a group session comes before the connection's own.
        return [
            sorted(
                found,
                key=lambda p: (not self._is_legacy(p.id), p.id != pane_id, p.session == own),
            )
            for found in scopes.values()
        ]

    def _running_panes(
        self, doc: CpsmDocument, connection_id: str, group_id: str | None
    ) -> list[Any]:
        """Return the live panes a launch in *group_id* would call already running.

        For a per-group launch the group's own copy, when there is one, is the
        only one returned.  Raises when a server cannot be asked.
        """
        if not any(s.name.startswith("cpsm-") for s in self._backend.list_sessions()):
            return []
        grp = self._config.find_group(doc, group_id) if group_id is not None else None
        mine = {grp.id} if grp is not None and grp.isolation == "per-group" else set()
        others = {g.id for g in doc.groups if mine and g.isolation == "per-group"} - mine
        panes = [
            p
            for p in self._backend.list_panes(None)
            if p.session.startswith("cpsm-")
            and not p.dead
            and _extract_cpsm_conn_id(p.start_command or "") == connection_id
            and self._owning_group(p.session, connection_id, others) is None
        ]
        return [p for p in panes if self._owning_group(p.session, connection_id, mine)] or panes

    def is_running(
        self, doc: CpsmDocument, connection_id: str, *, group_id: str | None = None
    ) -> bool:
        """True when a launch in *group_id* would find the connection running.

        Raises when a server cannot be asked.
        """
        try:
            return bool(self._running_panes(doc, connection_id, group_id))
        except Exception as exc:
            raise RuntimeError(
                f"Could not tell whether '{connection_id}' is running: {exc}"
            ) from exc

    @_reports_unanswering_servers
    def resume(
        self, doc: CpsmDocument, connection_id: str, *, group_id: str | None = None
    ) -> LaunchResult:
        """Leave one instance of *connection_id* running *doc*'s command.

        A running one is restarted in its own pane; otherwise it is launched.
        """
        try:
            panes = self._running_panes(doc, connection_id, group_id)
        except Exception as exc:
            return LaunchResult(
                success=False,
                session_name="",
                connection_id=connection_id,
                errors=[f"Could not tell whether '{connection_id}' is running: {exc}"],
            )
        if not panes:
            launched: LaunchResult = self.launch(doc, connection_id, group_id=group_id)
            return launched
        return self._restart(doc, connection_id, self._per_instance(doc, connection_id, panes)[:1])

    def reconnects_in_place(self, doc: CpsmDocument, connection_id: str) -> bool:
        """True when a reconnect must leave the connection's session running.

        Raises when a server cannot be asked: nothing may be stopped then.
        """
        try:
            return self._reconnect_plan(doc, connection_id) is not None
        except Exception as exc:
            raise RuntimeError(f"Could not tell where '{connection_id}' is running: {exc}") from exc

    @_reports_unanswering_servers
    def reconnect_in_place(
        self,
        doc: CpsmDocument,
        connection_id: str,
        *,
        only_one: bool = False,
        pane_id: str | None = None,
    ) -> LaunchResult:
        """Restart *connection_id* in the pane it occupies, inside any session.

        Only the connection's own panes are touched.  Duplicates are removed,
        except on a legacy server, where they are reported.  With no pane left,
        it is launched beside what still runs in its session.  *only_one*
        restarts a single per-group copy, for resuming one conversation.
        *pane_id* names the pane the reconnect was asked from: it is the one
        restarted, unless a legacy copy of the same instance has to be kept.
        """
        try:
            plan = self._reconnect_plan(doc, connection_id, pane_id)
            if plan is None:
                raise RuntimeError(f"Nothing of '{connection_id}' is left to restart in place.")
        except Exception as exc:
            return LaunchResult(
                success=False,
                session_name=self.session_name(connection_id),
                connection_id=connection_id,
                errors=[str(exc)],
            )
        if not plan:
            beside: LaunchResult = self.launch(doc, connection_id)
            return beside
        return self._restart(doc, connection_id, plan[:1] if only_one else plan)

    @_discards_replaced_launchers
    def _restart(
        self, doc: CpsmDocument, connection_id: str, plan: list[list[Any]]
    ) -> LaunchResult:
        """Respawn the first pane of each list in *plan* and remove the rest."""
        sname = self.session_name(connection_id)
        warnings: list[str] = []
        try:
            conn = self._config.find_connection(doc, connection_id)
            if conn is None:
                raise ValueError(f"Connection '{connection_id}' not found in document.")
            command = self._connection_command(doc, conn, connection_id)
            attached = {target.id: self._is_attached(target) for target, *_ in plan}
            for target, *extras in plan:
                sname = target.session
                self._backend.respawn_pane(target.id, command)
                with contextlib.suppress(Exception):
                    self._backend.set_pane_title(target.id, f"cpsm:{conn.id}")
                for extra in extras:
                    if extra.dead:
                        continue
                    if self._is_legacy(extra.id):
                        warnings.append(
                            f"'{connection_id}' is also running in '{extra.session}'; "
                            "stop it to remove it."
                        )
                    else:
                        self._backend.kill_pane(extra.id)
                        warnings.append(
                            f"Stopped another running copy of '{connection_id}' in session "
                            f"'{extra.session}'. A group launch starts it again if its "
                            "layout lists it more than once."
                        )
                if not attached[target.id]:
                    self._open_terminal(
                        warnings, sname, conn.name or connection_id, pane_id=target.id
                    )
        except LocalProfileLeakError:
            raise
        except Exception as exc:
            return LaunchResult(
                success=False,
                session_name=sname,
                connection_id=connection_id,
                errors=[str(exc)],
                warnings=warnings,
            )
        return LaunchResult(
            success=True, session_name=sname, connection_id=connection_id, warnings=warnings
        )

    def server_problems(self) -> list[str]:
        """Return the tmux servers that answer only with errors."""
        problems = self._backend.server_problems()
        return problems if isinstance(problems, list) else []

    def own_server_problem(self) -> str | None:
        """Return why CPSM's own server cannot be used, if it says."""
        problem = self._backend.own_server_problem()
        return problem if isinstance(problem, str) else None

    def placement_problems(self, *, wait: bool = False) -> list[str]:
        """Return the panes found outside their session scope since launch."""
        return self._backend.displaced_panes(wait=wait)

    def attach_pane(self, pane_id: str, start_command: str, title: str) -> tuple[str, bool] | None:
        """Open a terminal on the session holding pane *pane_id*.

        As for a launch of something already running, a session that has a
        client attached gets no second terminal.  *start_command* is what the
        caller saw the pane running, since pane ids are reused by a new server.

        Returns None when that pane is gone, else the session's name and
        whether a terminal was opened.  Raises when none could be opened.
        """
        pane = self._pane_running(pane_id, start_command)
        if pane is None:
            return None
        if self._is_attached(pane):
            return pane.session, False
        if not self._spawn_terminal_for_session(pane.session, title, pane_id=pane.id):
            raise RuntimeError(f"No terminal could be opened for session '{pane.session}'.")
        return pane.session, True

    @_discards_replaced_launchers
    def kill_pane(self, pane_id: str, start_command: str) -> bool:
        """Kill pane *pane_id* alone, if it still runs *start_command*.

        Returns False when that pane is gone.  Raises for a pane on a legacy
        server, where CPSM kills no pane.
        """
        if self._is_legacy(pane_id):
            raise RuntimeError(f"Pane {pane_id} is on a server CPSM does not kill panes on.")
        if self._pane_running(pane_id, start_command) is None:
            return False
        self._backend.kill_pane(pane_id)
        logger.info("Killed pane %s", pane_id)
        return True

    def _pane_running(self, pane_id: str, start_command: str) -> Any | None:
        """Return pane *pane_id* if it still runs *start_command*, else None."""
        return next(
            (
                p
                for p in self._backend.list_panes(None)
                if p.id == pane_id and (p.start_command or "") == start_command
            ),
            None,
        )

    def _open_terminal(
        self,
        warnings: list[str],
        session_name: str,
        title: str,
        *,
        geometry: tuple[int, int, int, int] | None = None,
        monitor_index: int | None = None,
        pane_id: str | None = None,
    ) -> None:
        """Open a terminal on a running session; add to *warnings* if none opens."""
        if not self._spawn_terminal_for_session(
            session_name,
            title,
            geometry=geometry,
            monitor_index=monitor_index,
            pane_id=pane_id,
        ):
            warning = f"Session '{session_name}' is running, {NO_TERMINAL}"
            if warning not in warnings:
                warnings.append(warning)

    def _spawn_terminal_for_session(
        self,
        session_name: str,
        title: str,
        *,
        geometry: tuple[int, int, int, int] | None = None,
        monitor_index: int | None = None,
        pane_id: str | None = None,
    ) -> bool:
        """Open a visible terminal window attached to *session_name*.

        When *geometry* is provided, launchers that support placement
        (xterm, alacritty, kitty, konsole, wezterm) will size and position
        the window to the given pixel rect. Launchers without geometry
        support (e.g. gnome-terminal pre-Round-5) ignore it.

        ``LocalShellLauncher`` is always skipped — attaching an interactive
        tmux session to the GUI's tty would hijack stdin/stdout.
        """
        from cpsm.platform.terminal_launcher import (
            LocalShellLauncher,
            discover_launchers,
        )

        # A legacy session is named by its pane: CPSM's own server may hold
        # another session of the same name.
        argv = list(
            self._backend.attach_argv_for(pane_id, session_name)
            if pane_id is not None and self._is_legacy(pane_id)
            else self._backend.attach_argv(session_name)
        )
        if not argv:
            logger.warning("No command attaches to session %s; no terminal opened", session_name)
            return False
        last_err: Exception | None = None
        for launcher in discover_launchers():
            if isinstance(launcher, LocalShellLauncher):
                continue  # would hijack the GUI tty
            try:
                launcher.spawn(
                    argv,
                    title=title,
                    geometry=geometry,
                    monitor_index=monitor_index,
                )
                return True
            except NotImplementedError as exc:
                last_err = exc
                continue
            except Exception as exc:
                last_err = exc
                continue
        logger.warning(
            "No terminal launcher succeeded for session %s; install "
            "gnome-terminal or xterm. Last error: %s",
            session_name,
            last_err,
        )
        return False

    # ------------------------------------------------------------------
    # Group launch (§5.5)
    # ------------------------------------------------------------------

    @_reports_unanswering_servers
    @_discards_replaced_launchers
    def launch_group(
        self,
        doc: CpsmDocument,
        group_id: str,
        *,
        monitors: list[Any] | None = None,
        start_once: dict[str, Any] | None = None,
        resumed: set[str] | None = None,
    ) -> GroupLaunchResult:
        """Launch all members of a group.

        Resolves ``default_layout_id`` to apply pane layout after launch.
        Null-id panes (empty slots) are spawned with the placeholder script.
        Sequential / parallel dispatch is driven by ``group.launch_order``.

        When *monitors* is provided (a list of :class:`MonitorInfo`), the
        layout-aware path uses each monitor's pixel geometry to position
        terminal windows on the corresponding physical monitor (Round 4).

        *start_once* is for connections whose conversation *doc* resumes: a
        layout listing one several times starts only its first new copy from
        *doc*, and the others from the connection given here.  Those in
        *resumed* already have their resumed copy, so all use the one given.
        """
        grp = self._config.find_group(doc, group_id)
        if grp is None:
            return GroupLaunchResult(
                success=False,
                group_id=group_id,
                session_name="",
                errors=[f"Group '{group_id}' not found in document."],
            )

        # If a layout exists with at least one monitor + pane, use the
        # layout-aware path which builds one tmux session per monitor with
        # the right window/pane structure and opens one terminal per
        # monitor. Otherwise fall through to the per-connection behaviour
        # below (one terminal per connection).
        layout = None
        if grp.default_layout_id:
            layout = self._config.find_layout(doc, grp.default_layout_id)
        if layout is not None and any(
            len(vp.panes) > 0 for m in layout.monitors for vp in m.viewports
        ):
            used = set(resumed or ())

            def _connection_for(cid: str) -> Any:
                if start_once is not None and cid in start_once:
                    if cid in used:
                        return start_once[cid]
                    used.add(cid)
                return self._config.find_connection(doc, cid)

            return self._launch_group_with_layout(doc, grp, layout, monitors, _connection_for)

        isolation_group_id = group_id if grp.isolation == "per-group" else None
        # Use the first member's connection id as anchor for the session name display
        sname = f"cpsm-group-{group_id}"

        # If a layout is specified, also account for null panes in that layout
        layout_null_panes: list[str] = []  # window targets for placeholder
        if grp.default_layout_id:
            layout = self._config.find_layout(doc, grp.default_layout_id)
            if layout is not None:
                for monitor in layout.monitors:
                    for vp in monitor.viewports:
                        for pane in vp.panes:
                            if pane.connection_id is None:
                                layout_null_panes.append(vp.id)

        member_results: list[LaunchResult] = []
        warnings: list[str] = []

        if grp.launch_order == "sequential":
            for i, conn_id in enumerate(grp.members):
                result = self.launch(doc, conn_id, group_id=isolation_group_id)
                member_results.append(result)
                if i < len(grp.members) - 1 and grp.launch_delay_ms > 0:
                    time.sleep(grp.launch_delay_ms / 1000.0)
        else:
            # Parallel launch via ThreadPoolExecutor (NOT QThreadPool — Phase 8)
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=min(len(grp.members), 16)
            ) as executor:
                futures: dict[concurrent.futures.Future[LaunchResult], str] = {
                    executor.submit(self.launch, doc, conn_id, group_id=isolation_group_id): conn_id
                    for conn_id in grp.members
                }
                for fut in concurrent.futures.as_completed(futures):
                    try:
                        member_results.append(fut.result())
                    except Exception as exc:
                        conn_id = futures[fut]
                        member_results.append(
                            LaunchResult(
                                success=False,
                                session_name="",
                                connection_id=conn_id,
                                errors=[str(exc)],
                            )
                        )

        # Spawn placeholder for null-id panes
        for _vp_id in layout_null_panes:
            try:
                placeholder = self._templates.render_placeholder()
                ph_tmp = write_launcher_tmpfile(placeholder, f"placeholder-{_vp_id}", self._tmp_dir)
                # We don't have an exact pane target here — callers (Phase 16) wire this up
                # per-viewport; record a warning so the caller is aware.
                warnings.append(
                    f"Null-id pane in viewport '{_vp_id}' requires explicit pane target "
                    "for placeholder respawn; deferred to layout controller."
                )
                logger.debug("Null-id placeholder tmpfile at %s for viewport %s", ph_tmp, _vp_id)
            except Exception as exc:
                warnings.append(f"Placeholder setup for viewport '{_vp_id}' failed: {exc}")

        # The group says it too, as a layout launch does.
        for result in member_results:
            warnings.extend(
                w for w in result.warnings if w.endswith(NO_TERMINAL) and w not in warnings
            )

        overall_success = all(r.success for r in member_results)
        return GroupLaunchResult(
            success=overall_success,
            group_id=group_id,
            session_name=sname,
            member_results=member_results,
            warnings=warnings,
        )

    # ------------------------------------------------------------------
    # Layout-aware group launch (Phase A — Round C wiring)
    # ------------------------------------------------------------------

    # Map cpsm tmux_layout values to actual tmux preset names
    _TMUX_LAYOUT_MAP: ClassVar[dict[str, str]] = {
        "tiled": "tiled",
        "even-h": "even-horizontal",
        "even-v": "even-vertical",
        "main-h": "main-horizontal",
        "main-v": "main-vertical",
    }

    # Default cell dimensions used when computing custom layout strings.
    # Tmux scales relative to the actual window size when the terminal
    # attaches, so these are nominal — only the *ratios* between siblings
    # matter for the rendered layout.
    _DEFAULT_LAYOUT_W: ClassVar[int] = 220
    _DEFAULT_LAYOUT_H: ClassVar[int] = 50

    def _apply_tree_or_preset_layout(
        self,
        target_window: str,
        vp: Any,
    ) -> None:
        """Apply a tmux layout to *target_window* using ``vp.split_tree`` if
        present (mixed-orientation custom string), falling back to the
        preset map or ``custom_layout_string`` for legacy viewports.
        """

        from cpsm.data.schema import Pane as _Pane
        from cpsm.data.schema import Split as _Split

        tree = getattr(vp, "split_tree", None)
        if isinstance(tree, _Split):
            try:
                layout_str = _tmux_layout_string_from_tree(
                    tree,
                    self._DEFAULT_LAYOUT_W,
                    self._DEFAULT_LAYOUT_H,
                )
                self._backend.select_layout(target_window, layout_str)
                return
            except Exception as exc:
                logger.warning(
                    "Custom layout-string apply failed for %s: %s; falling back to preset.",
                    target_window,
                    exc,
                )
        # Tree is None or a single Pane (or generation failed). Use
        # preset / legacy custom_layout_string.
        if isinstance(tree, _Pane):
            return  # Single pane — no layout needed
        tmux_preset = self._TMUX_LAYOUT_MAP.get(vp.tmux_layout)
        if tmux_preset is not None:
            with contextlib.suppress(Exception):
                self._backend.select_layout(target_window, tmux_preset)
        elif vp.tmux_layout == "custom" and vp.custom_layout_string:
            with contextlib.suppress(Exception):
                self._backend.select_layout(
                    target_window,
                    vp.custom_layout_string,
                )

    def _launch_group_with_layout(
        self,
        doc: CpsmDocument,
        grp: Any,
        layout: Any,
        monitors: list[Any] | None = None,
        connection_for: Callable[[str], Any] | None = None,
    ) -> GroupLaunchResult:
        """Build one tmux session per monitor in *layout*, populated with the
        pane structure of each viewport, and open one terminal per session.

        When *monitors* is provided, each schema monitor is resolved against
        the live :class:`MonitorInfo` list (by identifier → ``monitor_index_hint``
        → positional index) and the resolved monitor's pixel geometry is
        passed to the terminal launcher for placement (Round 4).

        A session that already exists is reconciled in place.  Each slot of
        the layout holds its own copy of its connection, so one listed on two
        monitors runs twice.  A live copy already in a slot's window or
        session stays; only surplus ones move to slots that have none, and a
        slot still without one gets a new one, except that nothing is copied
        from a legacy server or across servers (see SPEC 5.5).  Dead panes are
        respawned, and CPSM's panes that the layout no longer holds are
        killed, except on a legacy server.  A pane CPSM did
        not start is never killed.  A whole session is killed only when it
        has no panes, or its monitor was emptied or removed and it holds
        nothing but CPSM's panes and no connection running elsewhere.

        Returns a GroupLaunchResult with one LaunchResult per non-empty pane.
        """
        group_id = grp.id
        isolation_group_id = group_id if grp.isolation == "per-group" else None

        # Build resolution maps for monitor placement (Round 4)
        live_monitors = monitors or []
        ident_map = {
            getattr(m, "identifier", ""): m for m in live_monitors if getattr(m, "identifier", "")
        }
        index_map = {
            getattr(m, "qt_index", -1): m for m in live_monitors if getattr(m, "qt_index", -1) >= 0
        }

        # Snapshot existing prefix-sessions and their panes (one tmux call
        # for the whole listing — we group by session locally).  A session
        # with any pane, live or dead, is kept and reconciled in place (see
        # _reconcile_session_with_monitor).  One with no pane at all is
        # killed and created afresh, unless it is on a legacy server or its
        # panes could not be listed.
        prefix = f"cpsm-group-{group_id}-mon-"
        try:
            all_sessions_list = list(self._backend.list_sessions())
        except Exception as exc:
            # Blind, a launch could respawn over running panes.
            return GroupLaunchResult(
                success=False,
                group_id=group_id,
                session_name="",
                errors=[f"Could not list tmux sessions: {exc}"],
            )
        existing_sessions_meta: dict[str, Any] = {
            s.name: s for s in all_sessions_list if s.name.startswith(prefix)
        }
        existing_sessions: set[str] = set(existing_sessions_meta.keys())
        # Pull all panes once and bucket per-session
        all_panes, unlisted = self._list_group_panes(all_sessions_list)
        panes_by_session: dict[str, list[Any]] = {}
        for p in all_panes:
            # Both servers may have a session of this name; take the one addressed.
            if (
                p.session in existing_sessions
                and self._backend.same_server(p.id, f"{p.session}:") is not False
            ):
                panes_by_session.setdefault(p.session, []).append(p)
        # Drop empty sessions (0 panes total) — kill and treat as absent.
        for sess_name in list(existing_sessions):
            if sess_name in unlisted:
                continue
            if not panes_by_session.get(sess_name):
                if self._is_legacy(f"{sess_name}:"):
                    unlisted.add(sess_name)
                    continue
                with contextlib.suppress(Exception):
                    self._backend.kill_session(sess_name)
                existing_sessions.discard(sess_name)
                panes_by_session.pop(sess_name, None)

        member_results: list[LaunchResult] = []
        warnings: list[str] = []
        primary_session = ""

        # Round-late: pre-pass MOVE for cross-session pane relocation.
        # Build a map of "where is each connection's pane right now" from
        # pane_start_command (which embeds the cpsm-launcher-<conn_id>-…
        # path).  A layout may list a connection on several slots, each
        # holding its own copy.  Copies already in a session that wants them
        # stay; only surplus ones are ``join-pane``'d, into sessions short of
        # one.  Preserves the live process (no kill+respawn).  Moves between
        # windows of one session are made by the reconcile below.
        #
        # We identify CPSM-owned panes by start_command, not pane_title,
        # because long-running processes (claude, ssh) overwrite titles
        # via terminal escape sequences.  start_command is set by tmux
        # at spawn and is immutable.
        from cpsm.data.schema import _flatten_split_tree_leaves as _flatten

        # Scan ALL CPSM-owned panes across every cpsm-* session — not just
        # this group's prefix. That makes single-launch sessions
        # (``cpsm-<conn_id>``) and other groups' sessions valid relocation
        # sources, so dragging an already-running connection into a group's
        # layout and clicking Launch moves the live pane via ``join-pane``
        # instead of duplicating it.
        # A per-group group's copy is its own: no other group may move it.
        others = {g.id for g in doc.groups if g.isolation == "per-group"} - {group_id}
        found: dict[str, list[Any]] = {}
        taken: dict[str, str] = {}  # cid -> session of another group's live copy
        live_cids: set[str] = set()
        for p in all_panes:
            if not getattr(p, "session", "").startswith("cpsm-"):
                continue
            cid = _extract_cpsm_conn_id(getattr(p, "start_command", "") or "")
            if not cid:
                continue
            if self._owning_group(p.session, cid, others) is not None:
                # A shared launch counts it as running, as launch() does.
                if isolation_group_id is None and not getattr(p, "dead", False):
                    taken[cid] = p.session
                continue
            found.setdefault(cid, []).append(p)
            if not getattr(p, "dead", False):
                live_cids.add(cid)
        # The slots wanting each connection, as (monitor, viewport).
        wanted_at: dict[str, list[tuple[int, int]]] = {}
        # Running on a server the destination session is not on.
        elsewhere: set[str] = set()
        for mon_idx, monitor in enumerate(layout.monitors):
            for vp_idx, vp in enumerate(monitor.viewports):
                leaves = _flatten(vp.split_tree) if vp.split_tree is not None else list(vp.panes)
                for pane in leaves:
                    cid = pane.connection_id
                    if not cid:
                        continue
                    if cid in taken and cid not in live_cids:
                        elsewhere.add(cid)
                        member_results.append(
                            LaunchResult(
                                success=True,
                                session_name=taken[cid],
                                connection_id=cid,
                                already_running=True,
                            )
                        )
                        continue
                    wanted_at.setdefault(cid, []).append((mon_idx, vp_idx))

        def _reaches(pane: Any, session: str) -> bool:
            # Equal names on two servers are two sessions.
            return self._backend.same_server(pane.id, f"{session}:") is not False

        # Plan moves: surplus copy -> the session short of one.
        moves: list[tuple[str, str, str]] = []  # (src_pane_id, src_sess, dst_sess)
        # Connections a monitor may not start: one runs where it can't be taken.
        blocked: dict[int, set[str]] = {}
        for cid, slots in wanted_at.items():
            copies = found.get(cid, [])
            if cid in live_cids:
                copies = [p for p in copies if not getattr(p, "dead", False)]
            surplus = list(reversed(copies))
            short = list(slots)
            kept: set[int] = set()  # monitors that keep a copy
            # A copy already in its slot's window first, then in its session.
            for same_window in (True, False):
                for slot in list(short):
                    mon_idx, vp_idx = slot
                    session = f"{prefix}{mon_idx}"
                    stays = next(
                        (
                            p
                            for p in surplus
                            if p.session == session
                            and (not same_window or p.window_index == vp_idx)
                            and _reaches(p, session)
                        ),
                        None,
                    )
                    if stays is not None:
                        surplus.remove(stays)
                        short.remove(slot)
                        kept.add(mon_idx)
            # Take from this group's sessions before anyone else's.
            surplus.sort(key=lambda p: not p.session.startswith(prefix))
            moved = False
            for mon_idx, _vp_idx in short:
                dst_sess = f"{prefix}{mon_idx}"
                source = next((p for p in surplus if _reaches(p, dst_sess)), None)
                if source is not None:
                    surplus.remove(source)
                    moves.append((source.id, source.session, dst_sess))
                    moved = True
                    continue
                if mon_idx in kept or cid in blocked.get(mon_idx, ()):
                    continue
                # Never copy what runs on a legacy server or one we can't reach.
                stuck = next(
                    (
                        p
                        for p in copies
                        if not getattr(p, "dead", False)
                        and (self._is_legacy(p.id) or not _reaches(p, dst_sess))
                    ),
                    None,
                )
                if stuck is None:
                    continue
                blocked.setdefault(mon_idx, set()).add(cid)
                warnings.append(
                    f"'{cid}' is already running in session '{stuck.session}' on "
                    "another tmux server; it was left there."
                )
                member_results.append(
                    LaunchResult(
                        success=True,
                        session_name=stuck.session,
                        connection_id=cid,
                        already_running=True,
                    )
                )
            # No slot takes it: leave it wherever it runs.
            if not kept and not moved and any(cid in b for b in blocked.values()):
                elsewhere.add(cid)

        # Sessions holding a pane that stays where it is: nothing may remove it.
        stuck_cids = elsewhere.union(*blocked.values())
        held_sessions = {
            p.session
            for p in all_panes
            if _extract_cpsm_conn_id(getattr(p, "start_command", "") or "") in stuck_cids
        }

        # Shells this launch created: the only live panes without a launcher
        # that it may reuse or remove.
        own_shells: set[str] = set()
        if moves:
            # One move at a time, making sure of the destination first: an
            # earlier move may have taken its last pane, and the session with it.
            for src_pane_id, _src_sess, dst_sess in moves:
                try:
                    if self._ensure_session(dst_sess):
                        # Its default shell is cleaned up after the joins.
                        own_shells.update(p.id for p in self._backend.list_panes(f"{dst_sess}:0"))
                    existing_sessions.add(dst_sess)
                except Exception as exc:
                    warnings.append(f"Could not ensure {dst_sess}: {exc}")
                try:
                    # Window 0 may be gone (an emptied viewport): join any pane.
                    there = [
                        p.id
                        for p in self._backend.list_panes(None)
                        if p.session == dst_sess
                        and self._backend.same_server(p.id, f"{dst_sess}:") is not False
                    ]
                    self._backend.join_pane(
                        src_pane_id,
                        there[0] if there else f"{dst_sess}:0.0",
                        direction="h",
                    )
                except Exception as exc:
                    warnings.append(f"join-pane {src_pane_id} -> {dst_sess} failed: {exc}")
            # Kill the default shell pane in sessions where we joined a
            # tagged pane in.  Identify CPSM panes by start_command rather
            # than title (titles get overwritten by running processes).
            for dst in {dst for _, _, dst in moves}:
                try:
                    fresh_panes = self._backend.list_panes(dst)
                except Exception:
                    continue
                if any(
                    _extract_cpsm_conn_id(getattr(p, "start_command", "") or "")
                    for p in fresh_panes
                ):
                    for p in fresh_panes:
                        if p.id in own_shells and not self._is_legacy(p.id):
                            with contextlib.suppress(Exception):
                                self._backend.kill_pane(p.id)
            # Kill source sessions that are now empty (single-launch sessions
            # have only one pane; after we moved it, the session is dead
            # weight). tmux may auto-destroy on last-pane-exit, but not
            # under all configurations — so do it explicitly.
            moved_src_sessions = {src for _, src, _ in moves}
            for src in moved_src_sessions:
                try:
                    remaining = self._backend.list_panes(src)
                except Exception:
                    # Already gone — fine.
                    continue
                if not remaining and not self._is_legacy(f"{src}:"):
                    with contextlib.suppress(Exception):
                        self._backend.kill_session(src)
            # Refresh per-session pane snapshots after the moves.
            try:
                now = list(self._backend.list_sessions())
            except Exception as exc:
                return GroupLaunchResult(
                    success=False,
                    group_id=group_id,
                    session_name="",
                    member_results=member_results,
                    warnings=warnings,
                    errors=[f"Could not list tmux sessions: {exc}"],
                )
            refreshed, unlisted = self._list_group_panes(now)
            panes_by_session = {}
            existing_sessions = {name for name in unlisted if name.startswith(prefix)}
            for p in refreshed:
                if (
                    p.session.startswith(prefix)
                    and self._backend.same_server(p.id, f"{p.session}:") is not False
                ):
                    existing_sessions.add(p.session)
                    panes_by_session.setdefault(p.session, []).append(p)
            existing_sessions_meta = {s.name: s for s in now if s.name.startswith(prefix)}

        # A session for a monitor the layout no longer has is an emptied one.
        removed = {
            int(name[len(prefix) :])
            for name in existing_sessions | unlisted
            if re.fullmatch(rf"{re.escape(prefix)}\d+", name)
        }
        monitor_slots = list(enumerate(layout.monitors)) + [
            (i, SimpleNamespace(viewports=[])) for i in sorted(removed) if i >= len(layout.monitors)
        ]
        for mon_idx, monitor in monitor_slots:
            mon_session = f"cpsm-group-{group_id}-mon-{mon_idx}"
            if mon_session in unlisted:
                warnings.append(
                    f"Could not list the panes of session '{mon_session}'; it was left alone."
                )
                member_results.extend(
                    LaunchResult(
                        success=False,
                        session_name=mon_session,
                        connection_id=pane.connection_id,
                        errors=[f"Panes of '{mon_session}' could not be listed"],
                    )
                    for vp in monitor.viewports
                    for pane in vp.panes
                    if pane.connection_id and pane.connection_id not in elsewhere
                )
                continue
            # Monitors with no populated panes, or gone from the layout:
            #  - Don't create an empty session / spawn an empty terminal.
            #  - DO kill any pre-existing prefix-matching session that
            #    belonged to this monitor (e.g. the user dragged the last
            #    pane away, leaving an orphan session alive). Without this
            #    cleanup the canvas update + tmux state diverge and the
            #    user sees a "duplicate" of the moved pane.
            total_panes_on_mon = sum(len(vp.panes) for vp in monitor.viewports)
            if total_panes_on_mon == 0:
                if mon_session in existing_sessions:
                    panes = panes_by_session.get(mon_session, [])
                    keep = [p for p in panes if not self._is_cpsm_pane(p, own_shells)]
                    if mon_session in held_sessions or self._is_legacy(f"{mon_session}:"):
                        warnings.append(
                            f"Session '{mon_session}' was left running; stop it to remove it."
                        )
                    elif keep:
                        # Something else runs here, so only CPSM's panes go.
                        for p in panes:
                            if p not in keep and not self._is_legacy(p.id):
                                with contextlib.suppress(Exception):
                                    self._backend.kill_pane(p.id)
                        warnings.append(
                            f"Session '{mon_session}' was left running; stop it to remove it."
                        )
                    else:
                        with contextlib.suppress(Exception):
                            self._backend.kill_session(mon_session)
                continue
            if not primary_session:
                primary_session = mon_session
            # What this monitor must not start.
            not_here = elsewhere | blocked.get(mon_idx, set())
            # Resolve schema monitor → live MonitorInfo for geometry
            # placement (Round 4). Order matches Round-2's renderer:
            # identifier → monitor_index_hint → positional.
            mon_geom = self._resolve_monitor_geometry(
                monitor,
                mon_idx,
                ident_map,
                index_map,
            )
            if mon_session in existing_sessions:
                # Reconcile the existing session in place (see
                # _reconcile_session_with_monitor).
                self._reconcile_session_with_monitor(
                    doc=doc,
                    mon_session=mon_session,
                    monitor=monitor,
                    existing_panes=panes_by_session.get(mon_session, []),
                    member_results=member_results,
                    warnings=warnings,
                    elsewhere=not_here,
                    own_shells=own_shells,
                    connection_for=connection_for,
                )
                # If no client is currently attached to the session (e.g.
                # the user closed the terminal but the tmux session
                # survived), spawn a fresh terminal so the relaunch is
                # actually visible.
                sess_meta = existing_sessions_meta.get(mon_session)
                if sess_meta is None or not getattr(sess_meta, "attached", False):
                    self._open_terminal(
                        warnings,
                        mon_session,
                        f"{grp.name or group_id} — monitor {mon_idx}",
                        geometry=mon_geom,
                        monitor_index=mon_idx if mon_geom else None,
                    )
                continue
            try:
                self._ensure_session(mon_session)
            except Exception as exc:
                warnings.append(f"Could not create tmux session {mon_session}: {exc}")
                continue

            for vp_idx, vp in enumerate(monitor.viewports):
                if not vp.panes:
                    continue
                # Window 0 already exists from new-session; reuse it for the
                # first viewport. Subsequent viewports get a new named window.
                # Window-rename of the first window is cosmetic and skipped
                # here (no rename in MultiplexerBackend ABC).
                window_name = vp.tmux_window_name or vp.id
                if vp_idx == 0:
                    target_window = f"{mon_session}:0"
                else:
                    try:
                        new_w = self._add_window(mon_session, window_name, index=vp_idx)
                        target_window = f"{mon_session}:{new_w.index}"
                    except Exception as exc:
                        warnings.append(
                            f"Could not create window '{window_name}' on {mon_session}: {exc}"
                        )
                        continue

                # Build pane structure for this viewport
                pane_targets = self._build_panes_for_viewport(
                    target_window,
                    vp,
                    warnings,
                )

                # Populate each pane with its connection's launcher
                for pane_target, pane_obj in zip(pane_targets, vp.panes, strict=False):
                    if pane_obj.connection_id is None or pane_obj.connection_id in not_here:
                        # Empty slot → placeholder
                        try:
                            placeholder = self._templates.render_placeholder()
                            self._backend.respawn_pane(
                                pane_target,
                                self._pane_command(
                                    placeholder, f"placeholder-{vp.id}", isolate=False
                                ),
                            )
                        except Exception as exc:
                            warnings.append(f"Placeholder failed for pane {pane_target}: {exc}")
                        continue

                    conn = (
                        connection_for(pane_obj.connection_id)
                        if connection_for is not None
                        else self._config.find_connection(doc, pane_obj.connection_id)
                    )
                    if conn is None:
                        member_results.append(
                            LaunchResult(
                                success=False,
                                session_name=mon_session,
                                connection_id=pane_obj.connection_id,
                                errors=[f"Connection '{pane_obj.connection_id}' not found"],
                            )
                        )
                        continue
                    try:
                        rendered = self._templates.render(
                            conn.launch_profile,
                            conn,
                            settings=doc.settings,
                            templates=doc.launch_templates,
                            ssh_keys=doc.ssh_keys,
                        )
                        if conn.launch_profile in _LOCAL_PROFILES:
                            _check_local_profile_guard(rendered, conn.launch_profile, conn.id)
                        self._backend.respawn_pane(
                            pane_target,
                            self._pane_command(
                                rendered,
                                conn.id,
                                detail=getattr(conn, "project_folder", None) or "",
                            ),
                        )
                        with contextlib.suppress(Exception):
                            self._backend.set_pane_title(
                                pane_target,
                                f"cpsm:{conn.id}",
                            )
                        member_results.append(
                            LaunchResult(
                                success=True,
                                session_name=mon_session,
                                connection_id=conn.id,
                            )
                        )
                    except LocalProfileLeakError:
                        raise
                    except Exception as exc:
                        member_results.append(
                            LaunchResult(
                                success=False,
                                session_name=mon_session,
                                connection_id=conn.id,
                                errors=[str(exc)],
                            )
                        )

                # Apply tmux layout. Round 3: prefer the structured
                # split tree (mixed-orientation layouts via custom layout
                # string); fall back to the preset map for legacy
                # viewports.
                self._apply_tree_or_preset_layout(target_window, vp)

            # Spawn one terminal attached to this monitor's session,
            # passing geometry so geometry-aware launchers (xterm,
            # alacritty, kitty, konsole, wezterm) place the window on
            # the right monitor at the right size.
            self._open_terminal(
                warnings,
                mon_session,
                f"{grp.name or group_id} — monitor {mon_idx}",
                geometry=mon_geom,
                monitor_index=mon_idx if mon_geom else None,
            )

        overall_success = all(r.success for r in member_results) if member_results else True
        return GroupLaunchResult(
            success=overall_success,
            group_id=group_id,
            session_name=primary_session,
            member_results=member_results,
            warnings=warnings,
        )

    def _reconcile_session_with_monitor(
        self,
        *,
        doc: CpsmDocument,
        mon_session: str,
        monitor: Any,
        existing_panes: list[Any],
        member_results: list[LaunchResult],
        warnings: list[str],
        elsewhere: set[str] | None = None,
        own_shells: set[str] | None = None,
        connection_for: Callable[[str], Any] | None = None,
    ) -> None:
        """Reconcile *mon_session* to *monitor*'s layout, matching panes by
        ``connection_id`` (extracted from ``pane_start_command``) rather than
        position.  Window index is the viewport's position, as the status
        lookup expects.

          1. Across all windows of the session, give each layout slot its
             connection's live pane (one already in the slot's window first),
             else its dead pane in that window.  A connection listed on
             several slots gets one pane for each; with a live legacy pane it
             fills the last slots and no copy is started for the others.
          2. Per viewport: make sure its window exists, then for each slot in
             tree order move the claimed pane in with ``join-pane``, or reuse
             a pane for an empty slot, or split a new one.  A claimed live
             pane is never respawned; a dead one is.
          3. In every window, including those of viewports now removed or
             emptied, kill the panes no slot claimed that are CPSM's (see
             :meth:`_is_cpsm_pane`).  Other panes, connections running
             elsewhere and panes on a legacy server (bar a shell this launch
             made there) are left.
          4. Per viewport: ``swap-pane`` into layout order and apply the
             tree-aware layout.
        """

        own_shells = set(own_shells or ())
        elsewhere = elsewhere or set()
        panes = sorted(existing_panes, key=lambda p: (p.window_index, p.pane_index))
        by_id = {p.id: p for p in panes}
        window_of: dict[str, int] = {p.id: p.window_index for p in panes}
        wanted = [(i, vp) for i, vp in enumerate(monitor.viewports) if vp.panes]

        def _cid(pane: Any) -> str | None:
            return _extract_cpsm_conn_id(getattr(pane, "start_command", "") or "")

        # ── Step 1: claim connection panes, session-wide ────────────────
        claims: dict[tuple[int, int], Any] = {}  # (viewport, slot) -> pane
        claimed: set[str] = set()
        # (the pane must be dead, it must already be in the slot's window)
        for dead, here in ((False, True), (False, False), (True, True)):
            for vp_idx, vp in wanted:
                for slot, layout_pane in enumerate(vp.panes):
                    cid = layout_pane.connection_id
                    if (vp_idx, slot) in claims or cid is None or cid in elsewhere:
                        continue
                    found = [
                        p
                        for p in panes
                        if p.id not in claimed
                        and _cid(p) == cid
                        and bool(getattr(p, "dead", False)) is dead
                        and (not here or p.window_index == vp_idx)
                    ]
                    if found:
                        # A legacy pane cannot be removed, so it is the one kept.
                        best = min(found, key=lambda p: not self._is_legacy(p.id))
                        claims[(vp_idx, slot)] = best
                        claimed.add(best.id)

        # A legacy pane is never removed, so it is never copied either: a
        # connection listed on several slots fills the last ones, and no copy
        # is started for the others.
        vacated: set[tuple[int, int]] = set()
        legacy_cids = {
            _cid(p)
            for p in claims.values()
            if not getattr(p, "dead", False) and self._is_legacy(p.id)
        }
        for cid in filter(None, legacy_cids):
            keys = [
                (vp_idx, slot)
                for vp_idx, vp in wanted
                for slot, layout_pane in enumerate(vp.panes)
                if layout_pane.connection_id == cid
            ]
            held = [claims.pop(key) for key in keys if key in claims]
            claims.update(zip(keys[-len(held) :], held, strict=True))
            vacated.update(keys[: -len(held)])

        # ── Step 2: build each viewport's window ────────────────────────
        built: list[tuple[str, Any, list[str]]] = []  # (window, viewport, pane ids)
        window_at: dict[int, int] = {}  # viewport -> window index
        for vp_idx, vp in wanted:
            index = vp_idx
            if index not in window_of.values():
                # Never there, or emptied by a move just made.
                try:
                    new_w = self._add_window(
                        mon_session, vp.tmux_window_name or vp.id, index=vp_idx
                    )
                    if isinstance(new_w.index, int):
                        index = new_w.index
                    shells = list(self._backend.list_panes(f"{mon_session}:{index}"))
                except Exception as exc:
                    warnings.append(f"Reconcile: could not add window for vp {vp.id}: {exc}")
                    continue
                for p in shells:
                    own_shells.add(p.id)
                    by_id[p.id] = p
                    window_of[p.id] = index
            window_at[vp_idx] = index
            target_window = f"{mon_session}:{index}"
            here_now = [by_id[pid] for pid, win in window_of.items() if win == index]
            # Placeholders, dead panes and new shells are fungible reuse
            # targets for empty layout slots.
            pool = [
                p
                for p in here_now
                if p.id not in claimed and not _cid(p) and self._may_replace(p, own_shells)
            ]
            split_dir: Literal["h", "v"] = "h" if vp.tmux_layout in ("even-h", "main-h") else "v"
            anchor: str | None = here_now[0].id if here_now else None

            ids: list[str] = []
            for slot, layout_pane in enumerate(vp.panes):
                if (vp_idx, slot) in vacated:
                    continue
                pane = claims.get((vp_idx, slot))
                cid = layout_pane.connection_id
                if pane is not None:
                    if window_of[pane.id] != index:
                        if anchor is None:
                            warnings.append(f"Reconcile: no pane to join on {target_window}")
                            continue
                        # Even out first, so there is room for one more pane.
                        with contextlib.suppress(Exception):
                            self._backend.select_layout(target_window, "tiled")
                        try:
                            self._backend.join_pane(pane.id, anchor, split_dir)
                        except Exception as exc:
                            # It stays claimed: still running, so not killed.
                            warnings.append(f"Reconcile: could not move pane {pane.id}: {exc}")
                            continue
                        window_of[pane.id] = index
                        anchor = pane.id
                    elif getattr(pane, "dead", False):
                        self._respawn_layout_pane(
                            doc,
                            mon_session,
                            vp,
                            layout_pane,
                            pane.id,
                            member_results,
                            warnings,
                            elsewhere,
                            connection_for,
                        )
                    ids.append(pane.id)
                    continue

                spare = None
                if cid is None or cid in elsewhere:
                    spare = next((p for p in pool if p.id not in claimed), None)
                if spare is not None:
                    claimed.add(spare.id)
                    ids.append(spare.id)
                    # Always respawn a placeholder, but on a legacy server
                    # never over something still running.
                    if getattr(spare, "dead", False) or not self._is_legacy(spare.id):
                        self._respawn_layout_pane(
                            doc,
                            mon_session,
                            vp,
                            layout_pane,
                            spare.id,
                            member_results,
                            warnings,
                            elsewhere,
                            connection_for,
                        )
                    continue

                if anchor is None:
                    warnings.append(f"Reconcile: no anchor pane to split on {target_window}")
                    break
                try:
                    new_pane = self._backend.split_pane(anchor, split_dir)
                except Exception as exc:
                    warnings.append(f"Reconcile: split-pane failed on {target_window}: {exc}")
                    break
                anchor = new_pane.id
                claimed.add(new_pane.id)
                by_id[new_pane.id] = new_pane
                window_of[new_pane.id] = index
                ids.append(new_pane.id)
                self._respawn_layout_pane(
                    doc,
                    mon_session,
                    vp,
                    layout_pane,
                    new_pane.id,
                    member_results,
                    warnings,
                    elsewhere,
                    connection_for,
                )
            built.append((target_window, vp, ids))

        # ── Step 3: remove CPSM's panes that no slot claimed ────────────
        in_layout = {p.connection_id for _i, vp in wanted for p in vp.panes}
        for pane_id in list(window_of):
            if pane_id in claimed:
                continue
            p = by_id[pane_id]
            cid = _cid(p)
            if cid and cid in elsewhere:
                continue
            # A shell this launch just made runs nothing, on any server.
            if pane_id not in own_shells and self._is_legacy(pane_id):
                if cid and not getattr(p, "dead", False) and cid not in in_layout:
                    warnings.append(
                        f"'{cid}' was left running in '{mon_session}'; stop it to remove it."
                    )
                continue
            if not self._is_cpsm_pane(p, own_shells):
                continue
            with contextlib.suppress(Exception):
                self._backend.kill_pane(pane_id)

        # ── Step 4: layout order, then the layout itself ────────────────
        for target_window, vp, desired_ids in built:
            if not desired_ids:  # its panes were all moved on
                continue
            # swap-pane so layout order matches tmux pane_index order.
            try:
                current = list(self._backend.list_panes(target_window))
            except Exception:
                current = []
            current.sort(key=lambda x: x.pane_index)

            for i, want_id in enumerate(desired_ids):
                if i >= len(current):
                    break
                if current[i].id == want_id:
                    continue
                j = next(
                    (k for k in range(i + 1, len(current)) if current[k].id == want_id),
                    None,
                )
                if j is None:
                    # Pane vanished mid-reconcile (rare); skip — the layout
                    # apply will do its best with what's left.
                    continue
                try:
                    self._backend.swap_panes(current[i].id, current[j].id)
                except Exception as exc:
                    warnings.append(f"Reconcile: swap-panes failed on {target_window}: {exc}")
                    break
                # pane_index has shifted for both swapped panes — refresh.
                with contextlib.suppress(Exception):
                    current = list(self._backend.list_panes(target_window))
                current.sort(key=lambda x: x.pane_index)

            # Apply the tree-aware layout.
            self._apply_tree_or_preset_layout(target_window, vp)

    def _respawn_layout_pane(
        self,
        doc: CpsmDocument,
        mon_session: str,
        vp: Any,
        layout_pane: Any,
        pane_target: str,
        member_results: list[LaunchResult],
        warnings: list[str],
        elsewhere: set[str] | None = None,
        connection_for: Callable[[str], Any] | None = None,
    ) -> None:
        """Respawn one pane with the launcher for *layout_pane*. Used by both
        the reconcile path and (indirectly via duplication) the fresh path.
        Empty (None connection_id) panes get the placeholder."""
        if layout_pane.connection_id is None or layout_pane.connection_id in (elsewhere or ()):
            try:
                placeholder = self._templates.render_placeholder()
                self._backend.respawn_pane(
                    pane_target,
                    self._pane_command(placeholder, f"placeholder-{vp.id}", isolate=False),
                )
            except Exception as exc:
                warnings.append(f"Placeholder failed for pane {pane_target}: {exc}")
            return
        conn = (
            connection_for(layout_pane.connection_id)
            if connection_for is not None
            else self._config.find_connection(doc, layout_pane.connection_id)
        )
        if conn is None:
            member_results.append(
                LaunchResult(
                    success=False,
                    session_name=mon_session,
                    connection_id=layout_pane.connection_id,
                    errors=[f"Connection '{layout_pane.connection_id}' not found"],
                )
            )
            return
        try:
            rendered = self._templates.render(
                conn.launch_profile,
                conn,
                settings=doc.settings,
                templates=doc.launch_templates,
                ssh_keys=doc.ssh_keys,
            )
            if conn.launch_profile in _LOCAL_PROFILES:
                _check_local_profile_guard(rendered, conn.launch_profile, conn.id)
            self._backend.respawn_pane(
                pane_target,
                self._pane_command(
                    rendered, conn.id, detail=getattr(conn, "project_folder", None) or ""
                ),
            )
            # Tag the pane with its connection id so cross-session moves
            # (Round-late: live tmux resync) can locate it via title.
            import contextlib as _ctx

            with _ctx.suppress(Exception):
                self._backend.set_pane_title(pane_target, f"cpsm:{conn.id}")
            member_results.append(
                LaunchResult(
                    success=True,
                    session_name=mon_session,
                    connection_id=conn.id,
                )
            )
        except LocalProfileLeakError:
            raise
        except Exception as exc:
            member_results.append(
                LaunchResult(
                    success=False,
                    session_name=mon_session,
                    connection_id=conn.id,
                    errors=[str(exc)],
                )
            )

    def _resolve_monitor_geometry(
        self,
        schema_monitor: Any,
        schema_index: int,
        ident_map: dict[str, Any],
        index_map: dict[int, Any],
    ) -> tuple[int, int, int, int] | None:
        """Resolve a layout's schema monitor to a live ``MonitorInfo`` and
        return its ``(x, y, w, h)`` pixel geometry, or ``None`` if no live
        monitor matches. Resolution order:
            1. identifier match
            2. monitor_index_hint
            3. positional schema_index
        """
        live = None
        identifier = getattr(schema_monitor, "identifier", None)
        if identifier and identifier in ident_map:
            live = ident_map[identifier]
        elif getattr(schema_monitor, "monitor_index_hint", None) is not None:
            live = index_map.get(schema_monitor.monitor_index_hint)
        if live is None and schema_index in index_map:
            live = index_map[schema_index]
        if live is None:
            return None
        geom = getattr(live, "geometry", None)
        if geom is None or not isinstance(geom, tuple) or len(geom) != 4:
            return None
        x, y, w, h = geom
        return (int(x), int(y), int(w), int(h))

    def _build_panes_for_viewport(
        self,
        target_window: str,
        viewport: Any,
        warnings: list[str],
    ) -> list[str]:
        """Create N tmux panes in *target_window* (one per ``viewport.panes``)
        and return the list of pane targets (e.g., ``session:window.idx``).

        Returns an empty list on first-pane failure; otherwise returns at
        least one target. Split direction is consistent with viewport's
        ``tmux_layout`` (even-h / main-h split horizontally, others vertical)
        — final positions get re-laid out via select-layout afterwards.
        """
        n = len(viewport.panes)
        if n == 0:
            return []

        # First pane already exists (window 0 of new session, or new window)
        try:
            existing = self._backend.list_panes(target_window)
        except Exception as exc:
            warnings.append(f"list-panes failed on {target_window}: {exc}")
            return []
        if not existing:
            warnings.append(f"No initial pane found on {target_window}")
            return []
        targets: list[str] = [f"{target_window}.{existing[0].pane_index}"]

        # Pick split direction from layout preset
        split_dir: Literal["h", "v"] = "h" if viewport.tmux_layout in ("even-h", "main-h") else "v"

        for _ in range(n - 1):
            try:
                new_pane = self._backend.split_pane(targets[-1], split_dir)
                # Pane index → assemble target
                targets.append(f"{target_window}.{new_pane.pane_index}")
            except Exception as exc:
                warnings.append(f"split-pane failed on {target_window}: {exc}")
                break
        return targets

    # ------------------------------------------------------------------
    # Scene launch (§5.6)
    # ------------------------------------------------------------------

    @_reports_unanswering_servers
    def launch_scene(self, doc: CpsmDocument, scene_id: str) -> SceneLaunchResult:
        """Launch all groups in a scene, applying ``on_conflict`` policy.

        on_conflict=``error``:
            Pre-validate that no two groups claim the same (monitor, viewport)
            footprint.  Raises ``LayoutConflictError`` before any launch.

        on_conflict=``first-wins``:
            Skip conflicting viewports in later groups with a warning.

        on_conflict=``last-wins``:
            Move conflicting viewports (record warnings for each move).
        """
        scene = self._config.find_scene(doc, scene_id)
        if scene is None:
            return SceneLaunchResult(
                success=False,
                scene_id=scene_id,
                errors=[f"Scene '{scene_id}' not found in document."],
            )

        # Resolve groups
        groups: list[Group] = []
        missing: list[str] = []
        for gid in scene.groups:
            grp = self._config.find_group(doc, gid)
            if grp is None:
                missing.append(gid)
            else:
                groups.append(grp)

        if missing:
            return SceneLaunchResult(
                success=False,
                scene_id=scene_id,
                errors=[f"Groups not found: {missing}"],
            )

        on_conflict = scene.on_conflict
        group_results: list[GroupLaunchResult] = []
        warnings: list[str] = []

        # Collect (monitor_identifier, viewport_id) → group_id for conflict detection
        claimed: dict[tuple[str, str], str] = {}
        conflict_pairs: list[tuple[str, str, str, str]] = []  # (g1, vp1, g2, vp2)

        for grp in groups:
            if grp.default_layout_id:
                layout = self._config.find_layout(doc, grp.default_layout_id)
                if layout is not None:
                    for mon_idx, monitor in enumerate(layout.monitors):
                        mon_key = monitor.identifier or str(mon_idx)
                        for vp in monitor.viewports:
                            key = (mon_key, vp.id)
                            if key in claimed:
                                conflict_pairs.append((claimed[key], key[1], grp.id, vp.id))
                            else:
                                claimed[key] = grp.id

        if conflict_pairs and on_conflict == "error":
            msgs = [
                f"Viewport '{p[1]}' claimed by group '{p[0]}' and '{p[2]}'" for p in conflict_pairs
            ]
            raise LayoutConflictError(
                f"Scene '{scene_id}' has viewport conflicts: " + "; ".join(msgs)
            )

        # Launch groups in order
        skip_groups: set[str] = set()
        for conflict in conflict_pairs:
            if on_conflict == "first-wins":
                # Skip the later group entirely
                skip_groups.add(conflict[2])
                warnings.append(
                    f"first-wins: skipping group '{conflict[2]}' due to viewport conflict "
                    f"with group '{conflict[0]}' on viewport '{conflict[1]}'."
                )
            elif on_conflict == "last-wins":
                warnings.append(
                    f"last-wins: group '{conflict[2]}' overrides group '{conflict[0]}' "
                    f"on viewport '{conflict[1]}'."
                )

        for grp in groups:
            if grp.id in skip_groups:
                continue
            result = self.launch_group(doc, grp.id)
            group_results.append(result)

        overall_success = all(r.success for r in group_results)
        return SceneLaunchResult(
            success=overall_success,
            scene_id=scene_id,
            group_results=group_results,
            warnings=warnings,
        )

    # ------------------------------------------------------------------
    # Session lifecycle helpers
    # ------------------------------------------------------------------

    def close(self, doc: CpsmDocument, connection_id: str) -> None:
        """Kill the session for *connection_id* (shared isolation)."""
        sname = self.session_name(connection_id)
        self.kill_session(sname)

    def kill_session(self, name: str) -> bool:
        """Kill the tmux session named *name*.

        Errors are logged, not raised; returns False when the kill failed
        (including when no such session exists), True otherwise.
        """
        commands: list[str] = []
        with contextlib.suppress(Exception):
            commands = [
                p.start_command for p in self._backend.list_panes(None) if p.session == name
            ]
        try:
            self._backend.kill_session(name)
            logger.info("Killed session '%s'", name)
        except Exception as exc:
            logger.warning("Failed to kill session '%s': %s", name, exc)
            return False
        discard_launchers(self._backend, commands, self._tmp_dir)
        return True

    def session_exists(self, name: str) -> bool:
        """True if a server that answers holds session *name*.

        Raises when the servers cannot be asked.
        """
        return any(s.name == name for s in self._backend.list_sessions())

    def cleanup_dead_panes(self, snapshot: Any) -> int:
        """Reap dead panes in cpsm-* sessions discovered in *snapshot*.

        ``remain-on-exit on`` (set in :meth:`_ensure_session`) keeps a tmux pane
        around after its command exits so the user can read error output.  But
        for clean exits the pane otherwise lingers indefinitely, leaving the
        connection's status stuck on red/blue from the dead pane.  This method
        kills any dead pane in a cpsm-* session so the next poll cycle observes
        no pane → connection naturally resolves to ``disconnected`` (blue).

        A pane with neither exit status nor signal has not been reaped by tmux
        yet, and killing it would lose the status (137 may be the only sign of
        an OOM kill).  It is left until one shows, or until the
        ``_UNKNOWN_EXIT_PASSES``-th pass in a row, which with the 3 s poll is
        about 12 s after the first.

        When the killed pane was the last in its session, tmux tears the
        session down naturally — no separate kill_session call needed.

        Args:
            snapshot: Iterable of PaneStatus from the StatusPoller.

        Returns:
            Number of panes killed.
        """
        from cpsm.workers.status_poller import PaneState

        dead_states = (PaneState.DISCONNECTED_CLEAN, PaneState.ERROR)
        killed = 0
        gone: list[str] = []
        waiting, self._unreaped = self._unreaped, {}
        for st in snapshot or ():
            sess = getattr(st, "session", "") or ""
            if not sess.startswith("cpsm-"):
                continue
            state = getattr(st, "state", None)
            if state not in dead_states:
                continue
            pane_id = getattr(st, "pane_id", "") or ""
            if not pane_id or self._is_legacy(pane_id):
                continue
            # Only an exact pane id may be handed to kill-pane.
            if not _DEDICATED_PANE_ID_RE.fullmatch(pane_id):
                continue
            if (
                state is PaneState.ERROR
                and getattr(st, "exit_code", None) is None
                and getattr(st, "exit_signal", None) is None
            ):
                passes = waiting.get(pane_id, 0) + 1
                if passes < _UNKNOWN_EXIT_PASSES:
                    self._unreaped[pane_id] = passes
                    continue
            try:
                self._backend.kill_pane(pane_id)
                killed += 1
                gone.append(getattr(st, "start_command", "") or "")
                logger.info(
                    "Reaped dead pane %s in session '%s' (state=%s)",
                    pane_id,
                    sess,
                    getattr(state, "value", state),
                )
            except Exception as exc:
                logger.debug("Failed to reap dead pane %s in '%s': %s", pane_id, sess, exc)
        discard_launchers(self._backend, gone, self._tmp_dir)
        return killed

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _ensure_session(self, name: str, width: int = 220, height: int = 50) -> bool:
        """Create tmux session *name* if it does not already exist.

        Returns True when it was created here.
        """
        existing = {s.name for s in self._backend.list_sessions()}
        if name not in existing:
            self._backend.new_session(name, width=width, height=height, detached=True)
            # Set remain-on-exit per §7.2
            self._backend.set_window_option(f"{name}:0", "remain-on-exit", "on")
            logger.debug("Created session '%s'", name)
            return True
        logger.debug("Session '%s' already exists; reusing", name)
        return False

    def _add_window(self, session: str, name: str, *, index: int | None = None) -> Any:
        """Add a window that keeps a launcher pane which exits non-zero.

        An OOM kill the launcher reports as status 137 is then still readable,
        as it is in window 0.  A clean exit still closes the pane.
        """
        window = self._backend.new_window(session, name=name, index=index)
        # Window 0 re-created keeps what new-session gave it.
        keep = "on" if index == 0 else "failed"
        try:
            self._backend.set_window_option(f"{session}:{window.index}", "remain-on-exit", keep)
        except Exception as exc:  # tmux older than 3.2 has no "failed"
            logger.debug("Window %s of '%s' keeps no failed pane: %s", window.index, session, exc)
        return window

    def _pane_command(
        self, script_content: str, label: str, *, detail: str = "", isolate: bool = True
    ) -> str:
        """Return the pane command running *script_content* (see pane_command)."""
        return build_pane_command(
            script_content, label, self._tmp_dir, detail=detail, isolate=isolate
        )


# ---------------------------------------------------------------------------
# Tmux custom-layout-string generation (Round C — Round 3)
# ---------------------------------------------------------------------------


def _tmux_layout_checksum(body: str) -> str:
    """Compute the 4-char hex checksum tmux prepends to layout strings.

    Mirrors tmux's ``layout_checksum``: rotate-right + add-each-byte
    in 16-bit space.
    """
    csum = 0
    for ch in body:
        csum = ((csum >> 1) | ((csum & 1) << 15)) & 0xFFFF
        csum = (csum + ord(ch)) & 0xFFFF
    return f"{csum:04x}"


def _tmux_layout_body_from_tree(
    node: Any,
    width: int,
    height: int,
    x: int,
    y: int,
    leaf_index: list[int],
) -> str:
    """Build the body of a tmux layout string for *node*.

    Leaf indices are assigned by in-order traversal; ``leaf_index`` is a
    1-element list passed by reference so the counter is shared across
    the recursion.
    """
    from cpsm.data.schema import Pane as _Pane
    from cpsm.data.schema import Split as _Split

    if isinstance(node, _Pane):
        idx = leaf_index[0]
        leaf_index[0] += 1
        return f"{width}x{height},{x},{y},{idx}"
    if isinstance(node, _Split):
        n = len(node.children)
        if n == 0:
            return f"{width}x{height},{x},{y}"
        sizes_pct = [*node.ratios, 1.0 - sum(node.ratios)] if node.ratios else [1.0 / n] * n
        dim_total = width if node.direction == "h" else height
        dims = [max(1, int(dim_total * pct)) for pct in sizes_pct[:-1]]
        dims.append(dim_total - sum(dims))
        children_strs: list[str] = []
        if node.direction == "h":
            cx = x
            for child, cw in zip(node.children, dims, strict=True):
                children_strs.append(
                    _tmux_layout_body_from_tree(child, cw, height, cx, y, leaf_index),
                )
                cx += cw
            return f"{width}x{height},{x},{y}{{{','.join(children_strs)}}}"
        cy = y
        for child, ch in zip(node.children, dims, strict=True):
            children_strs.append(
                _tmux_layout_body_from_tree(child, width, ch, x, cy, leaf_index),
            )
            cy += ch
        return f"{width}x{height},{x},{y}[{','.join(children_strs)}]"
    raise TypeError(f"unsupported node type {type(node)}")


def _tmux_layout_string_from_tree(node: Any, width: int, height: int) -> str:
    """Build a full tmux layout string (with checksum prefix) for *node*."""
    body = _tmux_layout_body_from_tree(node, width, height, 0, 0, [0])
    return f"{_tmux_layout_checksum(body)},{body}"


# ---------------------------------------------------------------------------
# Local-profile guard
# ---------------------------------------------------------------------------


def _check_local_profile_guard(rendered: str, profile: str, connection_id: str) -> None:
    """Raise ``LocalProfileLeakError`` if *rendered* contains ssh/scp/plink invocations.

    The guard checks the rendered template text for patterns that would
    cause the local profile to spawn a network-access binary.  This is an
    explicit security boundary: local profiles MUST NOT open network connections
    (§9.2).

    The check scans for the forbidden binaries at process-spawn boundaries,
    i.e. after whitespace, semicolons, pipes, ampersands, backticks, or at
    line start.  Simple mentions inside comments or quoted strings could
    be false-positives; the guard intentionally errs on the side of caution.
    """
    if _LOCAL_PROFILE_FORBIDDEN_RE.search(rendered):
        raise LocalProfileLeakError(
            f"Local profile '{profile}' (connection '{connection_id}') rendered template "
            "contains an invocation of ssh, scp, or plink. This is forbidden for local "
            "profiles (§9.2). Check the launcher template for unexpected content."
        )
