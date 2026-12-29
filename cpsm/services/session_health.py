# -*- coding: utf-8 -*-
"""
What the status poll cannot see in tmux: OOM kills, and panes outside their
session scope (docs/SESSION-SCOPE-ISOLATION.md R6).

:meth:`SessionHealth.annotate` runs on the poller thread after each listing.
It reads two small files per live pane, and asks the journal (one process for
all sessions) shortly after a pane dies or goes, and otherwise every 30 s.

A memory kill is remembered per connection, apart from any pane, so it outlives
the dead-pane reaper.  The next successful launch of the connection clears it.

Evidence, best first:

* the scope's ``memory.events`` ``oom_kill`` count, while the scope is alive;
* the journal line, which survives the collected scope;
* a launcher pane dead with status 137, which is how the claude launchers pass
  on a kill they took for an OOM kill (for a remote session, the only trace).
"""

from __future__ import annotations

import dataclasses
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cpsm.platform.oom_journal import OomEvent, read_oom_events
from cpsm.platform.scope_isolation import (
    PLACEMENT_RECHECK_S,
    active_isolation,
    read_pid_cgroup,
)
from cpsm.services.session_service import _extract_cpsm_conn_id
from cpsm.workers.status_poller import PaneState, PaneStatus

__all__ = ["CHARGED_NOTE", "PRE_UPGRADE_NOTE", "OomCause", "OomEvent", "SessionHealth"]

logger = logging.getLogger(__name__)

PRE_UPGRADE_NOTE = "not isolated (started before upgrade)"
CHARGED_NOTE = "charged to the launching user"

_OOM_EXIT_STATUS = 137
_JOURNAL_INTERVAL_S = 30.0
# The journal is written asynchronously: keep asking for a while.
_JOURNAL_EAGER_S = 15.0
# How long a scope that is no longer listed is remembered.
_UNIT_MEMORY_S = 120.0

# cpsm-session-<id>-<epoch>-<pid>-<n>
_UNIT_PARTS_RE = re.compile(r"^cpsm-session-(?P<id>.+)-(?P<epoch>\d+)-\d+-\d+$")
_UNIT_OPTION_RE = re.compile(r"--unit=(cpsm-session-[A-Za-z0-9_.-]+)")
# The ``@cpsm_run_as`` pane option: "<launcher pid>:launching", or
# "<launcher pid>:<uid>:<unit>".  Anything in the pane can write it, so the unit
# is matched strictly: it becomes part of a path.  The numbers are bounded, as
# int() refuses a very long one.
_RUN_AS_RE = re.compile(
    r"(?P<pid>\d{1,10}):(?:launching|(?P<uid>\d{1,10}):(?P<unit>cpsm-session-[A-Za-z0-9_.-]+))"
)


def _unquoted(start_command: str) -> str:
    """Undo the quoting tmux puts around ``#{pane_start_command}``."""
    if len(start_command) > 1 and start_command[0] == start_command[-1] == '"':
        return re.sub(r"\\(.)", r"\1", start_command[1:-1])
    return start_command


@dataclass(frozen=True)
class OomCause:
    """Why a connection shows as killed for memory."""

    connection_id: str
    time: float
    unit: str | None
    # True when the only evidence is a launcher pane's exit status.
    from_exit_status: bool = False


@dataclass
class _Unit:
    connection_id: str
    seen_at: float
    kills: int = 0
    acknowledged: int = 0


class SessionHealth:
    """Track OOM kills and misplaced panes across status polls (thread safe)."""

    def __init__(
        self,
        *,
        isolated: Callable[[], bool] = lambda: active_isolation() is not None,
        proc_root: Path = Path("/proc"),
        cgroup_root: Path = Path("/sys/fs/cgroup"),
        journal: Callable[[float], list[OomEvent]] = read_oom_events,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._isolated = isolated
        self._proc_root = proc_root
        self._cgroup_root = cgroup_root
        self._journal = journal
        self._clock = clock
        self._lock = threading.Lock()
        self._causes: dict[str, OomCause] = {}
        # Connection id -> when it was last launched successfully.
        self._launched: dict[str, float] = {}
        self._units: dict[str, _Unit] = {}
        # Start commands of dead or vanished panes already looked at.
        self._ended: set[tuple[str, str]] = set()
        # Pane id -> (pid, first seen outside its scope).
        self._outside: dict[str, tuple[int, float]] = {}
        # Sessions whose lack of isolation has been logged.
        self._reported: set[str] = set()
        self._started = clock() - 1.0
        self._last_event = 0.0
        self._events: set[OomEvent] = set()
        self._queried: float | None = None
        self._eager_until = 0.0

    # ------------------------------------------------------------------
    # Public
    # ------------------------------------------------------------------

    def now(self) -> float:
        """The time to pass to :meth:`annotate`, taken before listing panes."""
        return self._clock()

    def cause(self, connection_id: str) -> OomCause | None:
        """Return why *connection_id* counts as killed for memory, or None."""
        with self._lock:
            return self._causes.get(connection_id)

    def dismiss(self, connection_id: str) -> None:
        """Forget the recorded kill; only a later one is reported again."""
        with self._lock:
            self._forget(connection_id, self._clock(), None)

    def tracked(self) -> int:
        """Return how many transient records are held (for leak tests)."""
        with self._lock:
            return len(self._units) + len(self._ended) + len(self._outside) + len(self._events)

    def note_launch(self, command: str, started_at: float) -> None:
        """Clear the cause of the connection that *command* just launched."""
        connection_id = _extract_cpsm_conn_id(command)
        if connection_id is None:
            return
        unit = _UNIT_OPTION_RE.search(command)
        with self._lock:
            self._forget(connection_id, started_at, unit.group(1) if unit else None)
            # The same command run again may end the same way again.
            self._ended = {key for key in self._ended if key[1] != command}
            self._eager_until = self._clock() + _JOURNAL_EAGER_S

    def annotate(
        self, statuses: list[PaneStatus], listed_at: float | None = None
    ) -> list[PaneStatus]:
        """Record new OOM kills and return *statuses* with misplaced panes flagged.

        *listed_at* is when the panes were listed: a connection launched since
        then is not judged by what its earlier pane showed.
        """
        isolated = self._isolated()
        now = self._clock()
        listed = now if listed_at is None else listed_at
        with self._lock:
            result = [
                self._mark_pre_upgrade(self._look_at(s, isolated, now, listed)) for s in statuses
            ]
            self._prune(statuses, now)
            ask = isolated and (
                self._queried is None
                or now < self._eager_until
                or now - self._queried >= _JOURNAL_INTERVAL_S
            )
            since = max(self._started, self._last_event - 5.0)
        if ask:
            events = self._journal(since)
            with self._lock:
                self._queried = now
                self._record_events(events, since, now)
        return result

    # ------------------------------------------------------------------
    # Internals (the lock is held)
    # ------------------------------------------------------------------

    def _forget(self, connection_id: str, launched_at: float, unit: str | None) -> None:
        self._launched[connection_id] = launched_at
        self._causes.pop(connection_id, None)
        for name, record in self._units.items():
            if record.connection_id == connection_id and name != unit:
                record.acknowledged = record.kills

    def _record(self, cause: OomCause) -> None:
        known = self._causes.get(cause.connection_id)
        if known is not None and cause.from_exit_status and not known.from_exit_status:
            return
        if known is None:
            logger.warning(
                "Connection %s: a process was killed for memory (%s)",
                cause.connection_id,
                cause.unit or "exit status 137",
            )
        self._causes[cause.connection_id] = cause

    def _look_at(self, status: PaneStatus, isolated: bool, now: float, listed: float) -> PaneStatus:
        connection_id = _extract_cpsm_conn_id(status.start_command)
        if connection_id is None:
            return status
        match = _UNIT_OPTION_RE.search(status.start_command)
        unit = match.group(1) if match else None
        if status.state in (PaneState.ERROR, PaneState.DISCONNECTED_CLEAN, PaneState.UNKNOWN):
            self._ended_pane(status, connection_id, unit, now, listed)
            return status
        if not isolated or status.pid is None:
            return status
        pid = status.pid
        status = self._run_as(status, connection_id, now)
        cgroup = self._cgroup_of(pid)
        if not cgroup:
            return status
        leaf = cgroup.rsplit("/", 1)[-1]
        if not (leaf.startswith("cpsm-session-") and leaf.endswith(".scope")):
            # A pane from before the upgrade is marked, not flagged.
            if "~" in status.pane_id:
                return status
            return self._outside_scope(status, now)
        self._outside.pop(status.pane_id, None)
        self._inside_scope(connection_id, leaf.removesuffix(".scope"), cgroup, now)
        return status

    def _run_as(self, status: PaneStatus, connection_id: str, now: float) -> PaneStatus:
        """Read where a session run as another user went."""
        note = _RUN_AS_RE.fullmatch(status.run_as)
        if note is None or int(note.group("pid")) != status.pid:
            return status
        unit = note.group("unit")
        if unit is None:
            return dataclasses.replace(status, charged_to_launcher=True)
        # The target user's manager holds the scope.  Its journal is not ours to
        # read, but the cgroup's counters are, while the scope lives.
        uid = note.group("uid")
        cgroup = f"/user.slice/user-{uid}.slice/user@{uid}.service/cpsm.slice/{unit}.scope"
        if self._oom_kills(cgroup) is not None:
            if unit not in self._units:
                logger.info("Connection %s runs in %s.scope of uid %s", connection_id, unit, uid)
            self._inside_scope(connection_id, unit, cgroup, now)
        return status

    def _mark_pre_upgrade(self, status: PaneStatus) -> PaneStatus:
        if "~" not in status.pane_id:
            return status
        self._report(status.session, "it was started before upgrade")
        return dataclasses.replace(status, pre_upgrade=True)

    def _report(self, session: str, reason: str) -> None:
        if session not in self._reported:
            self._reported.add(session)
            logger.warning("Session %s is not isolated: %s", session, reason)

    def _ended_pane(
        self,
        status: PaneStatus,
        connection_id: str,
        unit: str | None,
        now: float,
        listed: float,
    ) -> None:
        self._outside.pop(status.pane_id, None)
        if unit in self._units:
            self._units[unit].seen_at = now
        if listed <= self._launched.get(connection_id, float("-inf")):
            return
        command = _unquoted(status.start_command)
        # A pane tmux has not reaped yet has no status: what it shows once it
        # has one is still news.
        unknown = (
            status.state is PaneState.ERROR
            and status.exit_code is None
            and status.exit_signal is None
        )
        seen = f"{status.pane_id} {status.state.value}{' unreaped' if unknown else ''}"
        key = (seen, command)
        if key in self._ended:
            return
        self._ended.add(key)
        self._eager_until = now + _JOURNAL_EAGER_S
        if status.state is PaneState.ERROR and status.exit_code == _OOM_EXIT_STATUS:
            self._record(OomCause(connection_id, now, unit, from_exit_status=True))

    def _outside_scope(self, status: PaneStatus, now: float) -> PaneStatus:
        assert status.pid is not None
        pid, since = self._outside.get(status.pane_id, (status.pid, now))
        if pid != status.pid:
            since = now
        self._outside[status.pane_id] = (status.pid, since)
        # tmux moves new panes, and the wrapper waits for that, so give it time.
        if now - since < PLACEMENT_RECHECK_S:
            return status
        self._report(status.session, "a pane is not in its session scope")
        return dataclasses.replace(status, unisolated=True)

    def _inside_scope(self, connection_id: str, unit: str, cgroup: str, now: float) -> None:
        record = self._units.get(unit)
        if record is None:
            record = self._units[unit] = _Unit(connection_id, now)
            self._launched_elsewhere(connection_id, unit)
        record.connection_id = connection_id
        record.seen_at = now
        kills = self._oom_kills(cgroup)
        if kills is None:
            return
        record.kills = kills
        if kills > record.acknowledged:
            record.acknowledged = kills
            self._record(OomCause(connection_id, now, unit))

    def _launched_elsewhere(self, connection_id: str, unit: str) -> None:
        """A scope newer than the cause means another process relaunched."""
        cause = self._causes.get(connection_id)
        parts = _UNIT_PARTS_RE.match(unit)
        if cause is None or parts is None or cause.unit == unit:
            return
        epoch = int(parts.group("epoch"))
        if epoch > cause.time:
            self._forget(connection_id, float(epoch), unit)

    def _record_events(self, events: list[OomEvent], since: float, now: float) -> None:
        for event in sorted(events, key=lambda e: e.time):
            if event in self._events:
                continue
            self._events.add(event)
            self._last_event = max(self._last_event, event.time)
            record = self._units.get(event.unit)
            if record is not None:
                connection_id = record.connection_id
            else:
                parts = _UNIT_PARTS_RE.match(event.unit)
                if parts is None:
                    continue
                connection_id = parts.group("id")
            if event.time <= self._launched.get(connection_id, float("-inf")):
                continue
            self._record(OomCause(connection_id, event.time, event.unit))
        self._events = {e for e in self._events if e.time >= since}

    def _prune(self, statuses: list[PaneStatus], now: float) -> None:
        self._units = {
            name: record
            for name, record in self._units.items()
            if now - record.seen_at <= _UNIT_MEMORY_S
        }
        panes = {s.pane_id for s in statuses}
        commands = {_unquoted(s.start_command) for s in statuses}
        self._outside = {k: v for k, v in self._outside.items() if k in panes}
        self._ended = {
            key for key in self._ended if key[1] in commands and key[0].split(" ", 1)[0] in panes
        }
        self._reported &= {s.session for s in statuses}

    def _cgroup_of(self, pid: int) -> str:
        """Return the unified-hierarchy cgroup path of *pid*, or ""."""
        for line in read_pid_cgroup(pid, self._proc_root).splitlines():
            if line.startswith("0::"):
                return line[3:]
        return ""

    def _oom_kills(self, cgroup: str) -> int | None:
        # A plain string path, as in read_pid_cgroup: once per pane per poll.
        path = f"{self._cgroup_root}/{cgroup.lstrip('/')}/memory.events"
        try:
            with open(path, encoding="ascii", errors="replace") as handle:
                text = handle.read()
        except OSError:
            return None
        match = re.search(r"^oom_kill (\d+)$", text, re.MULTILINE)
        return int(match.group(1)) if match else None
