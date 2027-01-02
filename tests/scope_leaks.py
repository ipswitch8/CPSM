# -*- coding: utf-8 -*-
"""Fail a test run that leaves test units or launcher files behind.

Units
-----
Only units that appeared during the run are looked at, and only these:

* ``tmux-spawn-*.scope``: active with no tasks, made by a tmux server that has
  exited.  A server that is still running (the user's own, say) is not this
  run's business.
* ``cpsm-*.scope`` and ``cpsm-*.service`` with a name only the tests use
  (``cpsm-tmux-cpsm-it-``, ``cpsm-tmux-cpsm-test-``, ``cpsm-session-itest-``,
  ``cpsm-session-cpsm-probe``, ``cpsm-probe-``), in any state.
* any other ``cpsm-*.scope`` that is active with no tasks.
* ``cpsmitest<token><hex>.slice``, the slices this run's tests create
  (:func:`slice_name_for`), in any state.  The token is this pytest process's,
  so the slices of another run going on at the same time are left alone, and so
  are the units in them.

No other slice is listed or stopped: not ``cpsm.slice``, ``app.slice`` or a
user slice.  Nothing else is caught either, so passing is not proof that a run
left no unit of any kind.

What is found is stopped (and, if failed, reset), so that one bad run does not
add to the next, and the run is failed, naming the first 20.  This is done on
Linux, where there is a user manager to ask.

The systemd integration tests also tidy after themselves, one test at a time.
A scope CPSM itself leaves behind is checked for while its server is running,
in ``tests/platform/test_spawn_scopes_integration.py``.

Launcher files
--------------
The run fails if a ``cpsm-launcher-*`` file that this pytest process made is
still in the system temp directory (or ``/tmp``) at the end.  The suite gives
each run a private temp directory, so such a file was written by something that
got round that.  Nothing is deleted.

"Made by this process" means made with ``tempfile.mkstemp``, as the product
does, which Python reports to an audit hook.  So a CPSM in use beside the run,
or another run, is never blamed; and a file written some other way, or by a
process the tests start, is not seen (those inherit the private directory
through ``TMPDIR``).
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from os import fsdecode
from os.path import basename
from pathlib import Path

import pytest

_PATTERNS = ("tmux-spawn-*.scope", "cpsm-*.scope", "cpsm-*.service", "cpsmitest*.slice")
# Puts this pytest process's name on its slices.
_RUN_TOKEN = uuid.uuid4().hex[:8]
_ANY_TEST_SLICE_RE = re.compile(r"^cpsmitest[0-9a-f]+\.slice$")
_OWN_SLICE_RE = re.compile(rf"^cpsmitest{_RUN_TOKEN}[0-9a-f]+\.slice$")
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
    slice: str = ""


def slice_name_for(run_id: str) -> str:
    """Return the slice name for the test id *run_id* (``itest-<hex>``).

    It carries this run's token.  It has no "-", which would nest it under a
    slice of the first part's name.
    """
    return f"cpsmitest{_RUN_TOKEN}{run_id.removeprefix('itest-')}.slice"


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
    if unit.name.endswith(".slice"):
        return _OWN_SLICE_RE.match(unit.name) is not None
    if _ANY_TEST_SLICE_RE.match(unit.slice) and not _OWN_SLICE_RE.match(unit.slice):
        return False  # in another run's slice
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
            "-p", "Description", "-p", "Slice", *names[start : start + _BATCH],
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
                        found.get("Slice", ""),
                    )
                )
    return units


def _leaked(env: Mapping[str, str], before: set[str]) -> list[Unit]:
    return [unit for unit in _show(env, sorted(_loaded(env) - before)) if is_leak(unit)]


def stop_scopes_left_by_a_test(env: Mapping[str, str]) -> Iterator[None]:
    """Body of the per-test fixture: stop what tearing a server down leaves.

    It stops ``tmux-spawn-*.scope`` units and nothing else; other scopes,
    services, slices and launcher files are left to the run's checks.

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
        # A scope can go by itself meanwhile, which fails the command after it
        # has stopped the others.  The run's own check still looks for leftovers.
        with contextlib.suppress(subprocess.CalledProcessError):
            _systemctl(env, "stop", *(unit.name for unit in left))


def watch_for_leaks() -> Iterator[None]:
    """Body of the session fixture that brackets the run.

    Checks the units the module docstring lists, under "Units": those
    ``tmux-spawn`` and ``cpsm-*`` scopes, ``cpsm-*`` services and
    this run's ``cpsmitest`` slices that :func:`is_leak` accepts.
    """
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
    # A failed unit stays loaded until it is reset.  One already gone is fine.
    for unit in leaked:
        if unit.active == "failed":
            with contextlib.suppress(subprocess.SubprocessError):
                _systemctl(env, "reset-failed", unit.name)
    listed = "\n".join(
        f"  {u.name} ({u.active}, tasks={u.tasks}): {u.description}" for u in leaked[:20]
    )
    pytest.fail(
        f"The test run left {len(leaked)} systemd unit(s) behind (now stopped):\n{listed}\n"
        "This checks the whole run and is reported against the last test, which may have "
        "nothing to do with it.  An empty tmux-spawn scope also comes from a tmux server "
        "that something else on this machine started and ended during the run.",
        pytrace=False,
    )


def temp_directories() -> list[Path]:
    """Where a launcher file lands if nothing redirects it."""
    found = [Path(tempfile.gettempdir())]
    if sys.platform != "win32" and Path("/tmp") not in found:
        found.append(Path("/tmp"))
    return found


# The launcher files this process has made.  An audit hook cannot be removed, so
# there is one, and it uses nothing a test replaces.
_MADE: set[str] = set()


def _note_launcher(event: str, args: tuple[object, ...]) -> None:
    if event == "tempfile.mkstemp":
        path = fsdecode(args[0])  # type: ignore[arg-type]
        if basename(path).startswith("cpsm-launcher-"):
            _MADE.add(path)


sys.addaudithook(_note_launcher)


def watch_for_launcher_files(directories: list[Path]) -> Iterator[None]:
    """Body of the session fixture that fails a run leaving launcher files.

    Only ``cpsm-launcher-*`` files that this process made with
    ``tempfile.mkstemp`` after the run started, and that are still directly in
    one of *directories*, count.  No other temp file is looked at.
    """
    before = set(_MADE)
    yield
    made = (Path(path) for path in _MADE - before)
    left = sorted(path for path in made if path.parent in directories and path.exists())
    if not left:
        return
    listed = "\n".join(f"  {path}" for path in left[:20])
    pytest.fail(
        f"The test run left {len(left)} launcher file(s) in the temp directory "
        f"(not deleted):\n{listed}",
        pytrace=False,
    )
