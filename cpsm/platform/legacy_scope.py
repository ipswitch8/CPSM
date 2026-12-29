# -*- coding: utf-8 -*-
"""
Move an already running legacy tmux server out of a CPSM GUI cgroup.

A server started by an earlier CPSM lives in that GUI's scope, so one
systemd-oomd kill takes every session with it.  It cannot be restarted without
ending the sessions, but the user manager can move running processes into new
scopes (``StartTransientUnit`` with ``PIDs``).  The experiment behind this is in
``docs/SESSION-SCOPE-PROBE.md``.

Only the server, its CPSM panes and the processes under those panes are moved,
and only those that are in a CPSM application unit, belong to this user and are
not this CPSM.  Panes of other sessions, and anything sharing a cgroup with CPSM
without being in such a unit (a terminal tab, a login scope), stay put:
``cpsm.slice`` is where limits on CPSM sessions belong, and unrelated processes
must not come under them.  No limits are set on the new scopes.  Whatever cannot
be moved stays where it is.

Memory already allocated stays charged to the old cgroup (cgroup v2 does not
move charges); what the processes allocate from now on is charged to the new one.
"""

from __future__ import annotations

import itertools
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from cpsm.platform.process_runner import ProcessRunner
from cpsm.platform.scope_isolation import read_pid_cgroup

logger = logging.getLogger(__name__)

# The unit a desktop makes for the CPSM application, of any instance.  The two
# desktop ids CPSM installs are ``cpsm`` and ``net.itwerx.cpsm``; systemd's XDG
# naming is ``app[-<launcher>]-<id>-<random>.scope`` or
# ``app[-<launcher>]-<id>[@<random>].service``.
_GUI_UNIT_RE = re.compile(
    r"^app-(?:[^-]+-)?(?:net\.itwerx\.)?cpsm"
    r"(?:-[0-9a-f]+\.scope|(?:@[^@]*)?\.service)$"
)
_PASSES = 3
_JOB_WAIT_S = 2.0
_counter = itertools.count(1)

# ``(parent pid, start time)``: together they tell a process from a later one
# given the same pid.
Identity = tuple[int, int]


def _read_identity(pid: int) -> Identity | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        # Fields 4 and 22, counted after the command name, which may hold spaces.
        fields = stat.rpartition(")")[2].split()
        return int(fields[1]), int(fields[19])
    except (OSError, ValueError, IndexError):
        return None


def _read_processes() -> dict[int, Identity]:
    """Return the identity of every process."""
    found: dict[int, Identity] = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            identity = _read_identity(int(entry.name))
            if identity is not None:
                found[int(entry.name)] = identity
    return found


def _read_uid(pid: int) -> int | None:
    try:
        return os.stat(f"/proc/{pid}").st_uid
    except OSError:
        return None


@dataclass(frozen=True)
class ProcessView:
    """How the mover sees processes (injected by tests)."""

    processes: Callable[[], dict[int, Identity]] = _read_processes
    identity: Callable[[int], Identity | None] = _read_identity
    uid: Callable[[int], int | None] = _read_uid
    cgroup: Callable[[int], str] = read_pid_cgroup
    own_pid: Callable[[], int] = os.getpid


_SYSTEM_VIEW = ProcessView()


def _cgroup_path(contents: str) -> str:
    """Return the unified-hierarchy path from ``/proc/<pid>/cgroup`` text."""
    for line in contents.splitlines():
        if line.startswith("0::"):
            return line[3:]
    return ""


def _descendants(root: int, parents: dict[int, int]) -> list[int]:
    children: dict[int, list[int]] = {}
    for pid, parent in parents.items():
        children.setdefault(parent, []).append(pid)
    found: list[int] = []
    # A table read while pids are reused can contain a loop.
    seen = {root}
    queue = [root]
    while queue:
        for child in children.get(queue.pop(), []):
            if child not in seen:
                seen.add(child)
                found.append(child)
                queue.append(child)
    return found


def _movable(pid: int, view: ProcessView) -> bool:
    """True for another process of this user sitting in a CPSM application unit."""
    if pid <= 1 or view.uid(pid) != os.getuid():
        return False
    unit = _cgroup_path(view.cgroup(pid)).rsplit("/", 1)[-1]
    return _GUI_UNIT_RE.match(unit) is not None


def _plan(
    server_pid: int, pane_pids: Iterable[int], view: ProcessView
) -> tuple[list[tuple[str, list[int]]], dict[int, Identity]]:
    """Return the moves and the process table they were decided on."""
    table = view.processes()
    parents = {pid: identity[0] for pid, identity in table.items()}
    own = view.own_pid()
    ours = {own, *_descendants(own, parents)}

    def _wanted(pid: int) -> bool:
        return pid in table and pid not in ours and _movable(pid, view)

    moves: list[tuple[str, list[int]]] = []
    if _wanted(server_pid):
        moves.append((f"cpsm-tmux-legacy-{server_pid}", [server_pid]))
    for pane_pid in pane_pids:
        # Guards against a pid reused since tmux reported it.
        if parents.get(pane_pid) != server_pid:
            continue
        pids = [p for p in (pane_pid, *_descendants(pane_pid, parents)) if _wanted(p)]
        if pids:
            moves.append((f"cpsm-session-legacy-{pane_pid}", pids))
    return moves, table


def plan_moves(
    server_pid: int, pane_pids: Iterable[int], view: ProcessView = _SYSTEM_VIEW
) -> list[tuple[str, list[int]]]:
    """Return ``(unit prefix, pids)`` for each new scope the server needs.

    A GUI cgroup is a CPSM application unit, of any instance.  Anything else is
    left alone.
    """
    return _plan(server_pid, pane_pids, view)[0]


def _start_scope_argv(unit: str, pids: list[int]) -> list[str]:
    """Return the ``busctl`` argv making scope *unit* around running *pids*."""
    properties = [
        ["PIDs", "au", str(len(pids)), *map(str, pids)],
        ["Slice", "s", "cpsm.slice"],
        ["CollectMode", "s", "inactive-or-failed"],
        ["OOMPolicy", "s", "continue"],
        ["Description", "s", "CPSM: moved out of the GUI scope"],
    ]
    return [
        "busctl",
        "--user",
        "call",
        "org.freedesktop.systemd1",
        "/org/freedesktop/systemd1",
        "org.freedesktop.systemd1.Manager",
        "StartTransientUnit",
        "ssa(sv)a(sa(sv))",
        unit,
        "fail",
        str(len(properties)),
        *[word for prop in properties for word in prop],
        "0",
    ]


def start_scope(
    prefix: str,
    pids: list[int],
    runner: ProcessRunner,
    *,
    cgroup: Callable[[int], str] = read_pid_cgroup,
) -> str | None:
    """Move *pids* into a new scope; return its name, or None if nothing moved.

    Every pid is read back; those that did not arrive are logged.
    """
    unit = f"{prefix}-{int(time.time())}-{os.getpid()}-{next(_counter)}.scope"
    try:
        result = runner.run(_start_scope_argv(unit, pids), timeout=10.0, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not create %s: %s", unit, exc)
        return None
    if result.returncode != 0:
        logger.warning("Could not create %s: %s", unit, str(result.stderr).strip())
        return None
    # The call only queues a job.
    deadline = time.monotonic() + _JOB_WAIT_S
    while True:
        missing = [p for p in pids if not _cgroup_path(cgroup(p)).endswith(f"/{unit}")]
        if not missing:
            return unit
        if time.monotonic() >= deadline:
            logger.warning("%s was created but these processes are not in it: %s", unit, missing)
            return unit if len(missing) < len(pids) else None
        time.sleep(0.02)


def move_server_out_of_gui_scope(
    server_pid: int,
    pane_pids: Iterable[int],
    runner: ProcessRunner | None = None,
    view: ProcessView = _SYSTEM_VIEW,
) -> list[str]:
    """Move the server and its panes out of the GUI cgroup; return the new units.

    Repeats a few times for processes forked while the others were moving.
    """
    runner = runner or ProcessRunner()
    panes = list(pane_pids)
    created: list[str] = []
    for _attempt in range(_PASSES):
        moves, table = _plan(server_pid, panes, view)
        if not moves:
            return created
        for prefix, pids in moves:
            # Checked again at the last moment: a pid may have been reused, or
            # its process moved, since the table was read.
            still = [p for p in pids if view.identity(p) == table[p] and _movable(p, view)]
            if len(still) != len(pids):
                logger.info("Changed since planning, not moved: %s", sorted(set(pids) - set(still)))
            if not still:
                continue
            unit = start_scope(prefix, still, runner, cgroup=view.cgroup)
            if unit is not None:
                created.append(unit)
    left = sorted(pid for _prefix, pids in plan_moves(server_pid, panes, view) for pid in pids)
    if left:
        logger.warning("Processes left in the GUI cgroup: %s", left)
    return created
