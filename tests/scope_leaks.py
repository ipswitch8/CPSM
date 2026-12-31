# -*- coding: utf-8 -*-
"""Fail a test run that leaves systemd units behind.

Two kinds are looked for among the units that appeared during the run:

* ``tmux-spawn-*.scope`` with no tasks whose tmux server has exited.  A server
  that is still running (the user's own, say) is not this run's business.
* ``cpsm-*`` units with a name only the tests use, and any ``cpsm-*`` scope
  left running with no tasks.

What is found is stopped, so that one bad run does not add to the next, and
the run is failed, naming the first 20.  This is done on Linux, where there is
a user manager to ask.

The systemd integration tests also tidy after themselves, one test at a time.
A scope CPSM itself leaves behind is checked for while its server is running,
in ``tests/platform/test_spawn_scopes_integration.py``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass

import pytest

_PATTERNS = ("tmux-spawn-*.scope", "cpsm-*.scope", "cpsm-*.service")
_TEST_NAME_RE = re.compile(r"^cpsm-(?:tmux-cpsm-(?:it|test)-|session-(?:itest-|cpsm-probe)|probe-)")
_SERVER_RE = re.compile(r"^tmux child pane \d+ launched by process (\d+)$")
_SETTLE_S = 10.0
_BATCH = 200


@dataclass(frozen=True)
class Unit:
    name: str
    active: str
    tasks: str
    description: str


def _server_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def is_leak(unit: Unit, alive: Callable[[int], bool] = _server_alive) -> bool:
    """True if *unit*, which appeared during the run, was left behind by it."""
    empty = unit.active == "active" and unit.tasks == "0"
    if unit.name.startswith("tmux-spawn-"):
        server = _SERVER_RE.match(unit.description)
        return empty and server is not None and not alive(int(server.group(1)))
    if _TEST_NAME_RE.match(unit.name):
        return True
    return empty and unit.name.endswith(".scope")


def _systemctl(env: Mapping[str, str], *args: str) -> str:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
        env=dict(env),
    ).stdout


def _loaded(env: Mapping[str, str]) -> set[str]:
    out = _systemctl(env, "list-units", "--all", "--plain", "--no-legend", "--full", *_PATTERNS)
    return {line.split()[0] for line in out.splitlines() if line.strip()}


def _show(env: Mapping[str, str], names: list[str]) -> list[Unit]:
    units: list[Unit] = []
    for start in range(0, len(names), _BATCH):
        out = _systemctl(
            env, "show", "-p", "Id", "-p", "ActiveState", "-p", "TasksCurrent",
            "-p", "Description", *names[start : start + _BATCH],
        )  # fmt: skip
        for block in out.split("\n\n"):
            found = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            if "Id" in found:
                units.append(
                    Unit(
                        found["Id"],
                        found.get("ActiveState", ""),
                        found.get("TasksCurrent", ""),
                        found.get("Description", ""),
                    )
                )
    return units


def _leaked(env: Mapping[str, str], before: set[str]) -> list[Unit]:
    return [unit for unit in _show(env, sorted(_loaded(env) - before)) if is_leak(unit)]


def stop_scopes_left_by_a_test(env: Mapping[str, str]) -> Iterator[None]:
    """Body of the per-test fixture: stop what tearing a server down leaves.

    ``kill-server`` straight after a pane was created leaves tmux's scope for it
    empty but active, and a test is torn down that fast.  Only ``tmux-spawn``
    scopes that appeared during the test, have no tasks and whose server has
    exited are stopped.
    """
    try:
        before = _loaded(env)
    except (OSError, subprocess.SubprocessError):
        yield
        return
    yield
    deadline = time.monotonic() + _SETTLE_S
    while True:
        time.sleep(0.3)  # the server and its panes are still exiting
        empty = [
            unit
            for unit in _show(env, sorted(_loaded(env) - before))
            if unit.name.startswith("tmux-spawn-") and unit.active == "active" and unit.tasks == "0"
        ]
        left = [unit for unit in empty if is_leak(unit)]
        if len(left) == len(empty) or time.monotonic() >= deadline:
            break
    if left:
        _systemctl(env, "stop", *(unit.name for unit in left))


def watch_for_leaks() -> Iterator[None]:
    """Body of the session fixture that brackets the run."""
    env = dict(os.environ)  # as it was before the suite changes the bus address
    if not sys.platform.startswith("linux") or shutil.which("systemctl") is None:
        yield
        return
    try:
        before = _loaded(env)
    except (OSError, subprocess.SubprocessError):
        yield  # no user manager: nothing can be left in one
        return
    yield
    deadline = time.monotonic() + _SETTLE_S
    while (leaked := _leaked(env, before)) and time.monotonic() < deadline:
        time.sleep(0.5)
    if not leaked:
        return
    for start in range(0, len(leaked), _BATCH):
        _systemctl(env, "stop", "--no-block", *(u.name for u in leaked[start : start + _BATCH]))
    listed = "\n".join(
        f"  {u.name} ({u.active}, tasks={u.tasks}): {u.description}" for u in leaked[:20]
    )
    pytest.fail(
        f"The test run left {len(leaked)} systemd unit(s) behind (now stopped):\n{listed}",
        pytrace=False,
    )
