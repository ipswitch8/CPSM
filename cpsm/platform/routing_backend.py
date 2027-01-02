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
import contextvars
import dataclasses
import logging
import os
import re
import subprocess
import threading
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Literal, TypeVar

from cpsm.platform import tmux_backend as _tmux_mod
from cpsm.platform import tmux_server
from cpsm.platform.base import MultiplexerBackend, Pane, PaneListingError, Session, Window
from cpsm.platform.legacy_scope import move_server_out_of_gui_scope
from cpsm.platform.tmux_server import is_server_gone

__all__ = ["CrossServerError", "RoutingTmuxBackend", "create_tmux_backend", "socket_file"]

logger = logging.getLogger(__name__)

_TAGGED_ID_RE = re.compile(r"^([%@$]\d+)~(\d+)$")

# During a launch, how often a legacy server that fails quickly is asked.
_LEGACY_TRIES = 3

_Answer = TypeVar("_Answer")


@dataclasses.dataclass
class _Known:
    """What one launch has learnt about one legacy server."""

    sessions: list[Session] | None = None  # as last listed
    seen: tuple[list[Session], list[Pane]] | None = None  # as last listed with panes
    slow: set[str] = dataclasses.field(default_factory=set)  # listings that timed out
    down: bool = False  # failed since it listed its panes
    blind: str = ""  # why a question failed before it had listed its panes
    # Held while asking, so that parallel launches wait out one timeout.
    lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)


def _question(
    known: _Known,
    backend: _tmux_mod.TmuxBackend,
    listing: str,
    ask: Callable[[], _Answer],
) -> _Answer:
    """Ask a legacy server for one listing on behalf of a launch.

    A failure that comes back quickly is asked again, until the server has
    failed once.  A listing that timed out is not asked for again.
    """
    if listing in known.slow:
        raise subprocess.TimeoutExpired(listing, 0)
    tries = 1 if known.down or known.blind else _LEGACY_TRIES
    while True:
        tries -= 1
        try:
            return ask()
        except subprocess.TimeoutExpired:
            known.slow.add(listing)
            raise
        except (OSError, subprocess.SubprocessError) as exc:
            gone = isinstance(exc, subprocess.CalledProcessError) and is_server_gone(exc.stderr)
            if gone or not tries:
                raise
            backend._sleep(_tmux_mod._LOST_RETRY_S)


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
        # Per thread and per launch: nothing carries over to the next one.
        self._view: contextvars.ContextVar[dict[int, _Known] | None] = contextvars.ContextVar(
            "cpsm_launch_view", default=None
        )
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

    @contextlib.contextmanager
    def launching(self) -> Iterator[None]:
        if self._view.get() is not None:  # a launch made from inside another
            yield
            return
        token = self._view.set({})
        try:
            yield
        finally:
            self._view.reset(token)

    def _known(self, backend: _tmux_mod.TmuxBackend) -> _Known | None:
        """What the current launch knows of *backend*, if it is a legacy server."""
        view = self._view.get()
        if view is None or backend is self.primary:
            return None
        return view.setdefault(self._legacy.index(backend), _Known())

    def _live_known(self) -> Iterator[tuple[int, _Known]]:
        """Yield what the current launch knows of each legacy server not gone."""
        view = self._view.get() or {}
        for index, known in sorted(view.items()):
            if index not in self._retired:
                yield index, known

    def _note_move(self, backend: _tmux_mod.TmuxBackend, moved: Pane) -> None:
        """Keep what a launch remembers of *backend* true to a move it made."""
        known = self._known(backend)
        if known is not None and known.seen is not None:
            sessions, panes = known.seen
            panes = [
                dataclasses.replace(p, session=moved.session, window_index=moved.window_index)
                if p.id == moved.id
                else p
                for p in panes
            ]
            known.seen = (sessions, panes)

    def unconfirmed_panes(self) -> list[Pane]:
        return [
            self._tag_pane(self._legacy[index], pane)
            for index, known in self._live_known()
            if known.down and known.seen is not None
            for pane in known.seen[1]
        ]

    def unknown_sessions(self) -> set[str]:
        return {
            session.name
            for _index, known in self._live_known()
            if known.seen is None
            for session in known.sessions or ()
        }

    def _ask_once(
        self, index: int, backend: _tmux_mod.TmuxBackend, skip_slow: bool
    ) -> tuple[list[Session], list[Pane] | None] | None:
        """List a legacy server outside a launch; None when it cannot be used."""
        try:
            sessions = backend.query_sessions()
            panes = None
            if sessions is not None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    panes = backend.list_panes(None)
        except (OSError, subprocess.SubprocessError) as exc:
            if isinstance(exc, subprocess.CalledProcessError):
                if is_server_gone(exc.stderr):
                    self._retire(index)
                else:
                    self._note_error(index, exc)
            elif not skip_slow:
                raise
            else:
                logger.debug("Legacy tmux server %d did not answer: %s", index, exc)
            return None
        self._errors.pop(index, None)
        if sessions is None:
            self._retire(index)
            return None
        return sessions, panes

    def _ask_in_launch(
        self, known: _Known, index: int, backend: _tmux_mod.TmuxBackend
    ) -> tuple[list[Session], list[Pane] | None] | None:
        """List a legacy server for a launch, which no failure of it stops.

        A server that listed its panes earlier in the launch is given as last
        seen then: what ran there still counts.  One that never did has no
        panes (None), and is left out if it has not listed its sessions either.
        """
        try:
            sessions = _question(known, backend, "list-sessions", backend.query_sessions)
            if sessions is None:
                self._retire(index)
                return None
            known.sessions = sessions
            panes = _question(known, backend, "list-panes", lambda: backend.list_panes(None))
        except (OSError, subprocess.SubprocessError) as exc:
            why = "no answer in time"
            if isinstance(exc, subprocess.CalledProcessError):
                if is_server_gone(exc.stderr):
                    self._retire(index)
                    return None
                self._note_error(index, exc)
                why = _tmux_mod.brief_error(exc.stderr) or f"exit {exc.returncode}"
            if known.seen is not None:
                known.down = True
                return known.seen
            known.blind = why
            return None if known.sessions is None else (known.sessions, None)
        self._errors.pop(index, None)
        known.down = False
        known.seen = (sessions, panes)
        return known.seen

    def _legacy_sessions(
        self, *, skip_slow: bool = False
    ) -> Iterator[tuple[int, _tmux_mod.TmuxBackend, list[Session], list[Pane] | None]]:
        """Yield ``(index, backend, sessions, panes)`` of each server that can be used.

        Outside a launch, a server that answers with an error is left out
        altogether: its sessions cannot be checked, and nothing that would change
        it may be sent to it.  A timeout may pass, so it is raised unless *skip_slow*; *panes* is
        None when only the pane listing timed out.  During a launch nothing is
        raised (see :meth:`_ask_in_launch`).
        """
        for index, backend in list(self.live_legacy()):
            known = self._known(backend)
            if known is None:
                found = self._ask_once(index, backend, skip_slow)
            else:
                with known.lock:
                    found = self._ask_in_launch(known, index, backend)
            if found is not None:
                yield (index, backend, *found)

    def own_server_problem(self) -> str | None:
        return self.primary.own_server_problem()

    def set_launch_listener(self, listener: Callable[[str, float], None]) -> None:
        for backend in (self.primary, *self._legacy):
            backend.set_launch_listener(listener)

    def server_problems(self) -> list[str]:
        """As :meth:`MultiplexerBackend.server_problems`; during a launch, only
        the servers that failed before listing their panes, whether or not they
        answer now."""
        view = self._view.get() or {}
        found = {
            index: _tmux_mod.brief_error(exc.stderr)
            for index, exc in list(self._errors.items())
            if index not in view
        }
        # What was decided while it was unknown is not undone by an answer.
        found.update((index, known.blind) for index, known in self._live_known() if known.blind)
        return self.primary.server_problems() + [
            f"socket {_socket_of(self._legacy[index])}: {why}" for index, why in found.items()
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
        return dataclasses.replace(
            window,
            id=self._tag(backend, window.id),
            pane_id=self._tag(backend, window.pane_id),
        )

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
        backend = self._route(pane_id)[0]
        known = self._known(backend)
        if known is None:
            return backend.list_sessions()
        with known.lock:
            return _question(known, backend, "list-sessions", backend.list_sessions)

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
            known = self._known(backend)
            if known is None:
                found = backend.list_panes(local)
            else:
                with known.lock:
                    found = _question(
                        known, backend, "list-panes", lambda: backend.list_panes(local)
                    )
            if backend is self.primary:
                return found
            return [self._tag_pane(backend, p) for p in found]
        panes: list[Pane] = []
        answered = False
        no_server: subprocess.CalledProcessError | None = None
        try:
            # CPSM's own server answers a listing it could not give with no
            # panes; asking in full then raises rather than pass that for none.
            panes += self.primary.list_panes(None) or self.primary.list_panes_complete()
            answered = True
        except subprocess.CalledProcessError as exc:
            if not is_server_gone(exc.stderr):
                raise
            no_server = exc
        for index, backend, _sessions, listed in self._legacy_sessions():
            if listed is None and self._view.get() is not None:
                answered = True  # its panes are unknown, which is not "no server"
                continue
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
            known = self._known(backend)
            with known.lock if known else contextlib.nullcontext():
                listed = self._list_complete(known, backend)
            panes += [self._tag_pane(backend, p) for p in listed]
        return panes

    def _list_complete(self, known: _Known | None, backend: _tmux_mod.TmuxBackend) -> list[Pane]:
        if known is not None and known.slow:
            # Not asked again, and unknown panes may not pass for none.
            raise PaneListingError("did not answer earlier in this launch")
        try:
            return backend.list_panes_complete()
        except PaneListingError as exc:
            if known is not None and isinstance(exc.__context__, subprocess.TimeoutExpired):
                known.slow.add("list-panes")
            raise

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
        moved = backend.join_pane(source, destination, direction, before=before)
        self._note_move(backend, moved)
        return self._tag_pane(backend, moved)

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

    def remove_new_pane(self, pane_id: str) -> bool:
        # The id names its server; only the backend that made it will act.
        try:
            backend, local = self._route(pane_id)
        except (OSError, subprocess.SubprocessError):
            logger.warning("Left pane %s: its server does not answer", pane_id)
            return False
        return backend.remove_new_pane(local)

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
