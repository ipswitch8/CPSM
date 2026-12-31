# -*- coding: utf-8 -*-
"""
Empty ``tmux-spawn-*.scope`` units left by ``respawn-pane -k``
(docs/SESSION-SCOPE-ISOLATION.md R7).

A tmux built with systemd puts each new pane process in a transient scope of
its own.  When ``respawn-pane -k`` replaces a pane process that was started a
moment earlier, systemd can miss the old scope emptying: it then stays "active
running" with no tasks until it is stopped.  Every new pane CPSM launches does
exactly that (create the pane, respawn it at once), so the old scope is looked
for and stopped here.  Only a scope with no tasks is stopped, so nothing is
ever killed.
"""

from __future__ import annotations

import logging
import subprocess
import time
from collections.abc import Callable

from cpsm.platform.process_runner import ProcessRunner

logger = logging.getLogger(__name__)

_PATTERN = "tmux-spawn-*.scope"
# How long the replaced process gets to exit.  One that stays longer empties its
# scope well after the respawn, which systemd does notice.
_WAIT_S = 1.0
_POLL_S = 0.02


def _systemctl(runner: ProcessRunner, *args: str) -> str | None:
    result = runner.run(["systemctl", "--user", *args], timeout=5.0, check=False)
    return str(result.stdout) if result.returncode == 0 else None


def _find(runner: ProcessRunner, pane_pid: int, server_pid: int) -> str | None:
    """Return the scope tmux made for *pane_pid* of *server_pid*, if loaded."""
    listing = _systemctl(
        runner, "list-units", "--all", "--plain", "--no-legend", "--full", _PATTERN
    )
    # tmux's description of the unit, the only place the two pids are recorded.
    ending = f" tmux child pane {pane_pid} launched by process {server_pid}"
    for line in (listing or "").splitlines():
        if line.rstrip().endswith(ending):
            return line.split()[0]
    return None


def stop_if_left_empty(
    pane_pid: int,
    server_pid: int,
    *,
    runner: ProcessRunner,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Stop the scope of the replaced process *pane_pid* if it is left empty.

    Returns once the scope is gone, has been stopped, or still has tasks after
    a short wait.  Failures are logged, never raised: the launch has succeeded.
    """
    deadline = clock() + _WAIT_S
    try:
        while (unit := _find(runner, pane_pid, server_pid)) is not None:
            tasks = _systemctl(runner, "show", unit, "-p", "TasksCurrent", "--value")
            if tasks is not None and tasks.strip() == "0":
                _systemctl(runner, "stop", "--no-block", unit)
                return
            if clock() >= deadline:
                return
            sleep(_POLL_S)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Could not check for an empty tmux scope: %s", type(exc).__name__)
