# -*- coding: utf-8 -*-
"""
One multiplexer view over the dedicated tmux socket and the legacy one(s).

New sessions go to the dedicated server.  Sessions that were already running on
the server CPSM used before (the default socket, or ``$TMUX``'s) stay there and
are discovered, attached, polled, reconnected and stopped in place until they
end.  CPSM never starts, kills or restarts a legacy server.

Every target is sent to the server that owns it: a session name is looked up,
and pane and window ids from a legacy server carry a ``~<n>`` suffix, because
both servers number from ``%0``.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import re
import subprocess
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Literal

from cpsm.platform import tmux_backend as _tmux_mod
from cpsm.platform import tmux_server
from cpsm.platform.base import MultiplexerBackend, Pane, Session, Window
from cpsm.platform.legacy_scope import move_server_out_of_gui_scope
from cpsm.platform.tmux_server import is_server_gone

__all__ = ["CrossServerError", "RoutingTmuxBackend", "create_tmux_backend", "socket_file"]

logger = logging.getLogger(__name__)

_TAGGED_ID_RE = re.compile(r"^([%@$]\d+)~(\d+)$")


class CrossServerError(RuntimeError):
    """A pane cannot move between two tmux servers."""


def socket_file(name: str) -> Path:
    """Return the path tmux uses for ``-L <name>``."""
    base = os.environ.get("TMUX_TMPDIR") or "/tmp"
    return Path(os.path.realpath(base)) / f"tmux-{os.getuid()}" / name


def _socket_of(backend: _tmux_mod.TmuxBackend) -> str:
    """Return the socket file *backend* talks to, for messages."""
    return str(backend._socket_path or socket_file(backend._socket_name or "default"))


def create_tmux_backend() -> MultiplexerBackend:
    """Return the backend the GUI and CLI use."""
    if os.name != "posix":
        return _tmux_mod.TmuxBackend()
    dedicated = tmux_server.DEDICATED_SOCKET
    primary = _tmux_mod.TmuxBackend(socket_name=dedicated, dedicated=True)
    legacy = [_tmux_mod.TmuxBackend(socket_name="default", start_server=False)]
    # A plain ``tmux`` inside a tmux pane talks to that server, so an older
    # CPSM started from one put its sessions there.
    current = os.environ.get("TMUX", "").rsplit(",", 2)[0]
    if current and Path(os.path.realpath(current)) not in (
        socket_file("default"),
        socket_file(dedicated),
    ):
        legacy.append(_tmux_mod.TmuxBackend(socket_path=Path(current), start_server=False))
    return RoutingTmuxBackend(primary, legacy)


class RoutingTmuxBackend(MultiplexerBackend):
    """Send each operation to the server that owns its target.

    A legacy server found to be gone is not asked again: nothing new is ever
    created on it.
    """

    def __init__(
        self, primary: _tmux_mod.TmuxBackend, legacy: Sequence[_tmux_mod.TmuxBackend]
    ) -> None:
        self.primary = primary
        self._legacy = list(legacy)
        self._retired: set[int] = set()
        self._errors: dict[int, subprocess.CalledProcessError] = {}
        self.capabilities = primary.capabilities

    # ------------------------------------------------------------------
    # Routing
    # ------------------------------------------------------------------

    def live_legacy(self) -> Iterator[tuple[int, _tmux_mod.TmuxBackend]]:
        """Yield ``(index, backend)`` for each legacy server not yet gone."""
        for index, backend in enumerate(self._legacy):
            if index not in self._retired:
                yield index, backend

    def _retire(self, index: int) -> None:
        logger.info("Legacy tmux server %d is gone; no longer polling it", index)
        self._retired.add(index)

    def _note_error(self, index: int, exc: subprocess.CalledProcessError) -> None:
        """Record that legacy server *index* answers with an error."""
        if index not in self._errors:
            logger.warning(
                "The existing tmux server on %s is not responding (%s); its sessions "
                "are hidden and nothing is sent to it",
                _socket_of(self._legacy[index]),
                _tmux_mod.brief_error(exc.stderr),
            )
        self._errors[index] = exc

    def _legacy_sessions(
        self, *, skip_slow: bool = False
    ) -> Iterator[tuple[int, _tmux_mod.TmuxBackend, list[Session], list[Pane] | None]]:
        """Yield ``(index, backend, sessions, panes)`` of each server that answers.

        A server that answers with an error (both listings are tried) is left
        out altogether: its sessions cannot be checked, and nothing may be sent
        to it.  A timeout may pass, so it is raised unless *skip_slow*; *panes*
        is None when only the pane listing timed out.
        """
        for index, backend in list(self.live_legacy()):
            panes: list[Pane] | None = None
            try:
                sessions = backend.query_sessions()
                if sessions is not None:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        panes = backend.list_panes(None)
            except subprocess.CalledProcessError as exc:
                if is_server_gone(exc.stderr):
                    self._retire(index)
                else:
                    self._note_error(index, exc)
                continue
            except (OSError, subprocess.SubprocessError) as exc:
                if not skip_slow:
                    raise
                logger.debug("Legacy tmux server %d did not answer: %s", index, exc)
                continue
            self._errors.pop(index, None)
            if sessions is None:
                self._retire(index)
            else:
                yield index, backend, sessions, panes

    def own_server_problem(self) -> str | None:
        return self.primary.own_server_problem()

    def set_launch_listener(self, listener: Callable[[str, float], None]) -> None:
        for backend in (self.primary, *self._legacy):
            backend.set_launch_listener(listener)

    def server_problems(self) -> list[str]:
        return self.primary.server_problems() + [
            f"socket {_socket_of(self._legacy[index])}: {_tmux_mod.brief_error(exc.stderr)}"
            for index, exc in list(self._errors.items())
        ]

    def _owner(self, session: str) -> _tmux_mod.TmuxBackend:
        """Return the server holding *session*; the dedicated one if none does.

        While the dedicated server answers with an error, only a session found
        on a legacy one has an owner.
        """
        failure: _tmux_mod.ServerQueryError | None = None
        try:
            if any(s.name == session for s in self.primary.list_sessions()):
                return self.primary
        except _tmux_mod.ServerQueryError as exc:
            failure = exc
        for _index, backend, sessions, _panes in self._legacy_sessions():
            if any(s.name == session for s in sessions):
                return backend
        if failure is not None:
            raise failure
        return self.primary

    def _route(
        self, target: str, *, bare_is_session: bool = False
    ) -> tuple[_tmux_mod.TmuxBackend, str]:
        """Return the owning server and *target* as that server knows it."""
        tagged = _TAGGED_ID_RE.match(target)
        if tagged:
            index = int(tagged.group(2))
            if index in self._errors:
                # An id listed before the server stopped answering.
                raise self._errors[index]
            return self._legacy[index], tagged.group(1)
        if target.startswith(("%", "@", "$")):
            return self._own(target)
        if target.startswith("="):
            return self._owner(target[1:].partition(":")[0]), target
        if ":" in target or bare_is_session:
            return self._owner(target.partition(":")[0]), target
        return self._own(target)

    def _own(self, target: str) -> tuple[_tmux_mod.TmuxBackend, str]:
        """Route *target* to the dedicated server, unless it is still erroring."""
        if self.primary.problem:
            self.primary.list_sessions()
        return self.primary, target

    def _tag(self, backend: _tmux_mod.TmuxBackend, identifier: str) -> str:
        if backend is self.primary or not identifier:
            return identifier
        return f"{identifier}~{self._legacy.index(backend)}"

    def _tag_pane(self, backend: _tmux_mod.TmuxBackend, pane: Pane) -> Pane:
        if backend is self.primary:
            return pane
        return dataclasses.replace(pane, id=self._tag(backend, pane.id))

    def _tag_window(self, backend: _tmux_mod.TmuxBackend, window: Window) -> Window:
        if backend is self.primary:
            return window
        return dataclasses.replace(window, id=self._tag(backend, window.id))

    def _pair(self, first: str, second: str) -> tuple[_tmux_mod.TmuxBackend, str, str]:
        backend, one = self._route(first)
        other, two = self._route(second)
        if backend is not other:
            raise CrossServerError(
                f"Cannot move a pane between tmux servers ({first} and {second})"
            )
        return backend, one, two

    def _server_of(self, target: str) -> _tmux_mod.TmuxBackend:
        """Like :meth:`_route` for questions that send nothing to the server."""
        tagged = _TAGGED_ID_RE.match(target)
        if tagged:
            return self._legacy[int(tagged.group(2))]
        if target.startswith(("%", "@", "$")):
            return self.primary
        return self._route(target)[0]

    def same_server(self, first: str, second: str) -> bool:
        return self._server_of(first) is self._server_of(second)

    def is_legacy(self, target: str) -> bool:
        return self._server_of(target) is not self.primary

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    def list_sessions(self) -> list[Session]:
        sessions = list(self.primary.list_sessions())
        names = {s.name for s in sessions}
        for _index, _backend, legacy, _panes in self._legacy_sessions():
            for session in legacy:
                if session.name not in names:
                    names.add(session.name)
                    sessions.append(session)
        return sessions

    def list_sessions_available(self) -> list[Session]:
        try:
            sessions = list(self.primary.list_sessions())
        except _tmux_mod.ServerQueryError:
            sessions = []  # server_problems() names it
        names = {s.name for s in sessions}
        for _index, _backend, found, _panes in self._legacy_sessions(skip_slow=True):
            for session in found:
                if session.name not in names:
                    names.add(session.name)
                    sessions.append(session)
        return sessions

    def list_panes_available(self) -> list[Pane]:
        panes: list[Pane] = []
        try:
            panes += self.primary.list_panes(None)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("The dedicated tmux server listed no panes: %s", exc)
        for _index, backend, _sessions, found in self._legacy_sessions(skip_slow=True):
            panes += [self._tag_pane(backend, p) for p in found or ()]
        return panes

    def new_session(self, name: str, width: int, height: int, detached: bool = True) -> Session:
        return self.primary.new_session(name, width=width, height=height, detached=detached)

    def attach_session(self, name: str) -> None:
        self._owner(name).attach_session(name)

    def attach_argv(self, session: str) -> list[str]:
        return self._owner(session).attach_argv(session)

    def sessions_beside(self, pane_id: str) -> list[Session]:
        return self._route(pane_id)[0].list_sessions()

    def attach_argv_for(self, pane_id: str, session: str) -> list[str]:
        return self._route(pane_id)[0].attach_argv(session)

    def kill_session(self, name: str) -> None:
        self._owner(name).kill_session(name)

    # ------------------------------------------------------------------
    # Windows
    # ------------------------------------------------------------------

    def list_windows(self, session: str) -> list[Window]:
        backend = self._owner(session)
        return [self._tag_window(backend, w) for w in backend.list_windows(session)]

    def new_window(
        self, session: str, name: str | None = None, *, index: int | None = None
    ) -> Window:
        backend = self._owner(session)
        return self._tag_window(backend, backend.new_window(session, name=name, index=index))

    def kill_window(self, target: str) -> None:
        backend, local = self._route(target)
        backend.kill_window(local)

    def select_layout(self, window: str, layout: str) -> None:
        backend, local = self._route(window)
        backend.select_layout(local, layout)

    def capture_layout(self, window: str) -> str:
        backend, local = self._route(window)
        return backend.capture_layout(local)

    def set_window_option(self, target: str, name: str, value: str) -> None:
        backend, local = self._route(target)
        backend.set_window_option(local, name, value)

    # ------------------------------------------------------------------
    # Panes
    # ------------------------------------------------------------------

    def list_panes(self, target: str | None = None) -> list[Pane]:
        if target is not None:
            backend, local = self._route(target, bare_is_session=True)
            found = backend.list_panes(local)
            if backend is self.primary:
                return found
            return [self._tag_pane(backend, p) for p in found]
        panes: list[Pane] = []
        answered = False
        no_server: subprocess.CalledProcessError | None = None
        try:
            panes += self.primary.list_panes(None)
            answered = True
        except subprocess.CalledProcessError as exc:
            if not is_server_gone(exc.stderr):
                raise
            no_server = exc
        for index, backend, _sessions, listed in self._legacy_sessions():
            try:
                # None: the listing timed out above; asking again may raise.
                found = backend.list_panes(None) if listed is None else listed
            except subprocess.CalledProcessError as exc:
                if is_server_gone(exc.stderr):
                    self._retire(index)
                else:
                    self._note_error(index, exc)
                continue
            panes += [self._tag_pane(backend, p) for p in found]
            answered = True
        if not answered and no_server is not None:
            raise no_server
        return panes

    def list_panes_complete(self) -> list[Pane]:
        """Every pane of CPSM's server and of each legacy one not yet gone.

        Unlike :meth:`list_panes`, a legacy server that answers with an error
        or not at all fails the whole listing.
        """
        panes = self.primary.list_panes_complete()
        for _index, backend in self.live_legacy():
            panes += [self._tag_pane(backend, p) for p in backend.list_panes_complete()]
        return panes

    def split_pane(self, target: str, direction: Literal["h", "v"], before: bool = False) -> Pane:
        backend, local = self._route(target)
        return self._tag_pane(backend, backend.split_pane(local, direction, before=before))

    def select_pane(self, target: str) -> None:
        backend, local = self._route(target)
        backend.select_pane(local)

    def set_pane_title(self, target: str, title: str) -> None:
        backend, local = self._route(target)
        backend.set_pane_title(local, title)

    def join_pane(
        self, src: str, target: str, direction: Literal["h", "v"], before: bool = False
    ) -> Pane:
        backend, source, destination = self._pair(src, target)
        return self._tag_pane(
            backend, backend.join_pane(source, destination, direction, before=before)
        )

    def swap_panes(self, src: str, dst: str) -> None:
        backend, source, destination = self._pair(src, dst)
        backend.swap_panes(source, destination)

    def break_pane(self, src: str, detached: bool = True) -> Window:
        backend, local = self._route(src)
        return self._tag_window(backend, backend.break_pane(local, detached=detached))

    def move_pane(self, src: str, dst_window: str) -> None:
        backend, source, destination = self._pair(src, dst_window)
        backend.move_pane(source, destination)

    def resize_pane(self, target: str, width: int, height: int) -> None:
        backend, local = self._route(target)
        backend.resize_pane(local, width, height)

    def send_keys(self, target: str, keys: str, enter: bool = True) -> None:
        backend, local = self._route(target)
        backend.send_keys(local, keys, enter)

    def kill_pane(self, target: str) -> None:
        backend, local = self._route(target)
        backend.kill_pane(local)

    def respawn_pane(self, target: str, command: str, kill_existing: bool = True) -> None:
        backend, local = self._route(target)
        backend.respawn_pane(local, command, kill_existing=kill_existing)

    def capture_pane(self, target: str, lines: int = 200) -> str:
        backend, local = self._route(target)
        return backend.capture_pane(local, lines=lines)

    def check_server_memory(self) -> None:
        self.primary.check_server_memory()

    def displaced_panes(self, *, wait: bool = False) -> list[str]:
        problems = list(self.primary.displaced_panes(wait=wait))
        for _index, backend in self.live_legacy():
            problems += backend.displaced_panes(wait=wait)
        return problems

    def relocate_legacy_servers(self) -> list[str]:
        """Move legacy servers and their panes out of a CPSM GUI cgroup."""
        created: list[str] = []
        for index, backend, _sessions, _panes in self._legacy_sessions(skip_slow=True):
            try:
                server = backend.server_pid()
                if server is None:
                    continue
                panes = [
                    p.pid
                    for p in backend.list_panes(None)
                    if p.pid and not p.dead and p.session.startswith("cpsm-")
                ]
                created += move_server_out_of_gui_scope(server, panes)
            except Exception:
                logger.warning("Could not move legacy tmux server %d", index, exc_info=True)
        return created
