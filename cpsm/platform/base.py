# -*- coding: utf-8 -*-
"""
MultiplexerBackend ABC, Session/Window/Pane dataclasses, and BackendCapabilities.

Spec: §7.1, §7.5
"""

from __future__ import annotations

import contextlib
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data transfer objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Session:
    """Represents a multiplexer session (e.g. tmux session)."""

    id: str  # tmux session_id (e.g. "$0")
    name: str
    attached: bool
    created_at: datetime
    # The pane of a window or session just made; "" in a listing.
    pane_id: str = ""


@dataclass(frozen=True)
class Window:
    """Represents a multiplexer window inside a session."""

    id: str
    session: str
    index: int
    name: str
    layout: str
    # The pane of a window or session just made; "" in a listing.
    pane_id: str = ""


@dataclass(frozen=True)
class Pane:
    """Represents a multiplexer pane inside a window."""

    id: str  # tmux pane_id (e.g. "%0")
    session: str
    window_index: int
    pane_index: int
    pid: int | None
    dead: bool
    current_command: str
    width: int
    height: int
    dead_status: int | None = (
        None  # exit status of dead pane (#{pane_dead_status}); None if unknown
    )
    # Signal that ended a dead pane (#{pane_dead_signal}, tmux 3.3+); None if
    # it exited by itself or tmux does not say.
    dead_signal: int | None = None
    title: str = ""  # pane_title — set via ``select-pane -T``. CPSM tags
    # panes with ``cpsm:<connection_id>`` for user-visible labeling, but
    # running processes (claude, ssh) overwrite this via terminal escape
    # sequences, so it is NOT reliable for ownership identification.
    start_command: str = ""  # pane_start_command — argv used to launch
    # the pane (e.g. ``bash /tmp/cpsm-launcher-<conn_id>-<rand>.sh``).
    # Stable across the pane's lifetime; cannot be overwritten by the
    # running process. CPSM uses this to identify owned panes.
    run_as: str = ""  # ``@cpsm_run_as``, set by the claude-local launcher;
    # any process in the pane can change it.


@dataclass(frozen=True)
class BackendCapabilities:
    """Probed capabilities of a multiplexer backend (§7.5)."""

    name: str  # "tmux", "itmux", "psmux"
    version: str
    supports_split_before: bool  # tmux split-window -b flag
    supports_remain_on_exit: bool
    supports_capture_pane: bool
    supports_format_pane_dead: bool  # `#{pane_dead}` format token
    supports_initial_size_in_new_session: bool = True  # new-session -x/-y flags


# ---------------------------------------------------------------------------
# Abstract base class
# ---------------------------------------------------------------------------


class PaneListingError(RuntimeError):
    """The panes of every server could not be listed."""


class MultiplexerBackend(ABC):
    """Abstract multiplexer backend.

    Concrete implementations (TmuxBackend, ItmuxBackend, PsmuxBackend) must
    implement every abstract method.  The *capabilities* attribute is set by
    the concrete class after probing the binary at construction time.
    """

    capabilities: BackendCapabilities

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    @abstractmethod
    def list_sessions(self) -> list[Session]:
        """Return all active sessions."""
        ...

    @abstractmethod
    def new_session(
        self,
        name: str,
        width: int,
        height: int,
        detached: bool = True,
    ) -> Session:
        """Create and return a new session."""
        ...

    @abstractmethod
    def attach_session(self, name: str) -> None:
        """Attach the current terminal to *name*."""
        ...

    @abstractmethod
    def kill_session(self, name: str) -> None:
        """Destroy the named session and all its windows/panes."""
        ...

    # ------------------------------------------------------------------
    # Window management
    # ------------------------------------------------------------------

    @abstractmethod
    def list_windows(self, session: str) -> list[Window]:
        """Return all windows in *session*."""
        ...

    @abstractmethod
    def new_window(
        self, session: str, name: str | None = None, *, index: int | None = None
    ) -> Window:
        """Create a new window in *session* and return it.

        *index* asks for that window index, which must be free.  A backend
        that cannot choose takes the next free one, so read it from the
        returned window.
        """
        ...

    @abstractmethod
    def kill_window(self, target: str) -> None:
        """Kill the window identified by *target* (e.g. ``session:index``)."""
        ...

    @abstractmethod
    def select_layout(self, window: str, layout: str) -> None:
        """Apply a named layout (tiled, even-h, …, custom) to *window*."""
        ...

    @abstractmethod
    def capture_layout(self, window: str) -> str:
        """Return the current layout string for *window* (``#{window_layout}``)."""
        ...

    @abstractmethod
    def set_window_option(self, target: str, name: str, value: str) -> None:
        """Set a window option on *target* (e.g. ``remain-on-exit on``)."""
        ...

    # ------------------------------------------------------------------
    # Pane management
    # ------------------------------------------------------------------

    @abstractmethod
    def list_panes(self, target: str | None = None) -> list[Pane]:
        """Return panes.  If *target* is None, return panes across all sessions."""
        ...

    @abstractmethod
    def split_pane(
        self,
        target: str,
        direction: Literal["h", "v"],
        before: bool = False,
    ) -> Pane:
        """Split *target* pane.

        *direction* ``"h"`` → horizontal (side-by-side), ``"v"`` → vertical
        (stacked).  *before* maps to the ``-b`` flag in tmux.
        """
        ...

    @abstractmethod
    def select_pane(self, target: str) -> None:
        """Make *target* the active pane."""
        ...

    def set_pane_title(self, target: str, title: str) -> None:  # noqa: B027
        """Set the displayed title of *target* pane.

        Default no-op so non-tmux backends don't have to implement it.
        Tmux uses pane titles to tag CPSM-owned panes for cross-session
        move identification.
        """

    def join_pane(
        self,
        src: str,
        target: str,
        direction: Literal["h", "v"],
        before: bool = False,
    ) -> Pane:
        """Move *src* pane into *target*'s window as a split. Default
        implementation raises NotImplementedError; tmux backend
        overrides for live process-preserving cross-session moves.
        """
        raise NotImplementedError("join_pane not supported by this backend")

    @abstractmethod
    def swap_panes(self, src: str, dst: str) -> None:
        """Swap the positions of *src* and *dst* panes."""
        ...

    @abstractmethod
    def break_pane(self, src: str, detached: bool = True) -> Window:
        """Break *src* pane into its own window.  Returns the new window."""
        ...

    @abstractmethod
    def move_pane(self, src: str, dst_window: str) -> None:
        """Move *src* pane into *dst_window*."""
        ...

    @abstractmethod
    def resize_pane(self, target: str, width: int, height: int) -> None:
        """Resize *target* pane to *width* x *height* cells."""
        ...

    @abstractmethod
    def send_keys(self, target: str, keys: str, enter: bool = True) -> None:
        """Send *keys* to *target* pane.  Append ``Enter`` when *enter* is True."""
        ...

    @abstractmethod
    def kill_pane(self, target: str) -> None:
        """Kill *target* pane."""
        ...

    def remove_new_pane(self, pane_id: str) -> bool:
        """Clean up a pane that a failing operation made.

        Only the caller that made the pane, with ``new_session``,
        ``new_window`` or ``split_pane``, may ask.  It is killed only if this
        backend made it and can show that it still holds nothing but its
        initial shell.  False when it was left, which is logged with why unless
        the pane is already gone; a backend that cannot show that always does.
        """
        logger.warning("Left pane %s: this multiplexer backend removes none", pane_id)
        return False

    def attach_argv(self, session: str) -> list[str]:
        """Return the argv that attaches a terminal to *session*."""
        return ["tmux", "attach", "-t", f"={session}:"]

    def sessions_beside(self, pane_id: str) -> list[Session]:
        """Return the sessions of the server that holds *pane_id*."""
        return self.list_sessions()

    def attach_argv_for(self, pane_id: str, session: str) -> list[str]:
        """Return the argv that attaches to *session* on *pane_id*'s server.

        Two servers can hold sessions of one name, which :meth:`attach_argv`
        cannot tell apart.
        """
        return self.attach_argv(session)

    def same_server(self, first: str, second: str) -> bool:
        """True if the two targets live on one server, so panes can move between them."""
        return True

    def is_legacy(self, target: str) -> bool:
        """True if *target* is on a server that new sessions no longer go to."""
        return False

    def list_sessions_available(self) -> list[Session]:
        """The sessions of every server that answers, for display and polling.

        For display and polling only; use :meth:`list_sessions` before
        starting or removing anything.

        * A legacy server that answers with an error is left out of both.
        * A legacy server that does not answer in time is left out of this one;
          :meth:`list_sessions` raises.
        * CPSM's own server answering with an error is left out of this one;
          :meth:`list_sessions` raises.
        * CPSM's own server not answering in time raises from both.

        :meth:`server_problems` names each server that answered with an error.
        """
        return self.list_sessions()

    def list_panes_available(self) -> list[Pane]:
        """The panes of every server that answers, for display and polling.

        Like :meth:`list_sessions_available`, and more lenient: CPSM's own
        server is also left out, without raising, when its listing times out
        or cannot be run.
        """
        return self.list_panes(None)

    def list_panes_complete(self) -> list[Pane]:
        """Every pane of every server, each with its ``start_command``.

        For deciding that nothing uses something: :meth:`list_panes` may leave
        out a server or a pane it could not ask about, this never does.  Raises
        :class:`PaneListingError` when it cannot vouch for the whole answer.
        A backend that cannot report start commands cannot, ever.
        """
        raise PaneListingError(f"{type(self).__name__} cannot say what every pane runs")

    def set_launch_listener(self, listener: Callable[[str, float], None]) -> None:
        """Call *listener* with the command and start time of each successful respawn.

        Backends that cannot report launches ignore it.
        """
        return None

    @contextlib.contextmanager
    def launching(self) -> Iterator[None]:
        """Bracket one launch, so a server that stops answering is not forgotten."""
        yield

    def unknown_sessions(self) -> set[str]:
        """Names of the sessions, during a launch, on a server that never said
        which panes they hold."""
        return set()

    def unconfirmed_panes(self) -> list[Pane]:
        """The panes last seen, in this launch, on a server that has since gone quiet."""
        return []

    def server_problems(self) -> list[str]:
        """Describe each server that is there but answers only with errors."""
        return []

    def own_server_problem(self) -> str | None:
        """Ask CPSM's own server and describe its error reply, if it gives one."""
        return None

    def relocate_legacy_servers(self) -> list[str]:
        """Move old servers out of a CPSM GUI cgroup; return the units made."""
        return []

    def check_server_memory(self) -> None:
        """Look for a server holding too much memory (may run a subprocess)."""
        return None

    def displaced_panes(self, *, wait: bool = False) -> list[str]:
        """Report panes found outside their session scope after launch.

        Backends without session scopes have none.
        """
        return []

    @abstractmethod
    def respawn_pane(
        self,
        target: str,
        command: str,
        kill_existing: bool = True,
    ) -> None:
        """Respawn *target* pane running *command*.

        When *kill_existing* is True pass ``-k`` to respawn-pane.
        """
        ...

    @abstractmethod
    def capture_pane(self, target: str, lines: int = 200) -> str:
        """Return the last *lines* lines of output from *target* pane."""
        ...
