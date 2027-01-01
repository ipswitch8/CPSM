# -*- coding: utf-8 -*-
"""Real OOM kills in real capped scopes, on a private tmux socket.

Every scope is in a slice and carries a connection id unique to this run.  The
memory hog reads its own cgroup limits first and allocates nothing unless they
are the small ones set here, and it has a ceiling of its own.

systemd makes the slice as soon as it is asked to start a unit in it, even if
that unit then fails to start, and keeps it until it is stopped.  So the slice
is stopped on every path from the first ``systemd-run`` on.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cpsm.platform import scope_isolation
from cpsm.platform.scope_isolation import (
    ScopeIsolation,
    SessionCaps,
    read_pid_cgroup,
    scope_unit_of,
)
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.pane_command import build_pane_command
from cpsm.services.session_health import SessionHealth
from cpsm.services.session_service import SessionService
from cpsm.services.template_service import TemplateService
from cpsm.workers.status_poller import PaneStatus, _classify, _process_poll
from tests.scope_leaks import slice_name_for

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("user_systemd"),
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="systemd user scopes"),
]

_CAP = 64 * 1024**2

_HOG = f"""\
import os, sys, time
path = open("/proc/self/cgroup").read().split("0::", 1)[1].splitlines()[0]
limits = [open("/sys/fs/cgroup" + path + "/memory." + n).read().strip() for n in ("max", "swap.max")]
if limits != ["{_CAP}", "0"]:
    sys.exit(3)
while len(sys.argv) > 1 and not os.path.exists(sys.argv[1]):
    time.sleep(0.05)
time.sleep(1)
blocks = [bytearray(os.urandom(1 << 20)) for _ in range(256)]  # at most 256 MiB
sys.exit(4)
"""


def _wait(what: Callable[[], object], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not what():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.2)


def _systemctl(*args: str) -> str:
    return subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True, timeout=30, check=False
    ).stdout


@pytest.fixture
def run_id() -> str:
    return f"itest-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def backend(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TmuxBackend]:
    """A private tmux server with no scope isolation."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")
    home = tmp_path_factory.mktemp("o")
    socket = home / "s"
    monkeypatch.setenv("HOME", str(home))  # no user tmux.conf
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.delenv("TMUX", raising=False)
    try:
        yield TmuxBackend(socket_path=socket)
    finally:
        subprocess.run(["tmux", "-S", str(socket), "kill-server"], check=False, capture_output=True)


@contextmanager
def _stopped_afterwards(slice_name: str) -> Iterator[None]:
    """Stop *slice_name* however the block ends."""
    try:
        yield
    finally:
        _systemctl("stop", slice_name)


@pytest.fixture
def capped(backend: TmuxBackend, run_id: str) -> Iterator[str]:
    """Isolate launches in a test slice with a small cap; yield the slice name."""
    if shutil.which("systemd-run") is None:
        pytest.skip("systemd-run not installed")
    slice_name = slice_name_for(run_id)
    isolation = ScopeIsolation(SessionCaps(_CAP, 0), slice_name=slice_name)

    def _units() -> str:
        return _systemctl(
            "list-units", "--all", "--no-legend", "--plain", f"cpsm-session-{run_id}*"
        )

    with _stopped_afterwards(slice_name):
        probe = subprocess.run(
            [*isolation.argv(f"cpsm-probe-{run_id}", "probe"), "true"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if probe.returncode != 0:
            pytest.skip(f"no usable systemd user manager: {probe.stderr.strip()}")
        scope_isolation.set_active(isolation)
        try:
            yield slice_name
        finally:
            scope_isolation.deactivate()
            subprocess.run(
                ["tmux", "-S", str(backend._socket_path), "kill-server"],
                check=False,
                capture_output=True,
            )
            _wait(lambda: not _units().strip())


def _poll(backend: TmuxBackend, health: SessionHealth) -> list[PaneStatus]:
    listed = health.now()
    panes = backend.list_panes(None) if backend.list_sessions() else []
    _changed, statuses, _ids = _process_poll(
        panes, {}, interval_s=3.0, capture_pane_fn=lambda _pane: None
    )
    return health.annotate(statuses, listed)


def _pane(backend: TmuxBackend, pane_id: str):  # type: ignore[no-untyped-def]
    if not backend.list_sessions():  # the server ends with its last session
        return None
    return next((p for p in backend.list_panes(None) if p.id == pane_id), None)


def _exit_status(backend: TmuxBackend, pane_id: str) -> int | None:
    """The status of a dead pane, None until tmux has reaped it."""
    pane = _pane(backend, pane_id)
    return pane.dead_status if pane is not None and pane.dead else None


def _window_pane(backend: TmuxBackend, session: str, window: int) -> str:
    """Create *session* as CPSM does and return the pane of window 0 or 1."""
    backend.new_session(session, width=200, height=50)
    backend.set_window_option(f"{session}:0", "remain-on-exit", "on")
    if window:
        service = SessionService(MagicMock(), backend, MagicMock(), MagicMock())
        service._add_window(session, "second")
    return backend.list_panes(f"{session}:{window}")[0].id


def _render_claude_local(connection_id: str, folder: Path, fake_claude: str) -> str:
    """The real claude-local launcher, finding *fake_claude* as ``claude``."""
    fake_bin = folder / "bin"
    fake_bin.mkdir()
    claude = fake_bin / "claude"
    claude.write_text(fake_claude, encoding="utf-8")
    claude.chmod(0o755)
    connection = SimpleNamespace(
        id=connection_id,
        launcher_profile="claude-local",
        project_folder=str(folder),
        claude_options="",
        sudo_user="",
        custom_template_id=None,
    )
    rendered = TemplateService().render(
        "claude-local", connection, settings=SimpleNamespace(default_claude_options="")
    )
    return rendered.replace(
        "set -o pipefail\n", f'set -o pipefail\nPATH={shlex.quote(str(fake_bin))}:"$PATH"\n', 1
    )


@pytest.mark.parametrize("window", [0, 1])
def test_the_status_of_an_oom_exit_is_seen_from_any_window(
    backend: TmuxBackend, tmp_path: Path, run_id: str, window: int
) -> None:
    """With no counter and no journal line, the dead pane is the only evidence."""
    rendered = _render_claude_local(run_id, tmp_path, "#!/bin/sh\nsleep 1\nkill -9 $$\n")
    rendered = rendered.replace("_PROC_CGROUP=/proc/self/cgroup", "_PROC_CGROUP=/nonexistent")
    health = SessionHealth(isolated=lambda: False)
    pane_id = _window_pane(backend, "cpsm-it", window)

    backend.respawn_pane(pane_id, build_pane_command(rendered, run_id, tmp_path))
    _wait(lambda: _exit_status(backend, pane_id) is not None)

    pane = _pane(backend, pane_id)
    assert pane is not None and pane.dead and pane.dead_status == 137
    _poll(backend, health)
    assert health.cause(run_id) is not None


@pytest.mark.parametrize(
    ("end", "status", "signal"), [("kill -TERM $$", None, 15), ("exit 3", 3, None)]
)
def test_how_a_pane_died_reaches_its_status(
    backend: TmuxBackend, end: str, status: int | None, signal: int | None
) -> None:
    pane_id = _window_pane(backend, "cpsm-it", 0)
    backend.respawn_pane(pane_id, f"exec sh -c 'sleep 0.2; {end}'")

    deadline = time.monotonic() + 10
    seen = None
    while time.monotonic() < deadline:
        backend._run(["run-shell", "true"])  # tmux 3.4 may leave it unreaped
        pane = _pane(backend, pane_id)
        if pane is not None and pane.dead and (pane.dead_status, pane.dead_signal) != (None, None):
            seen = _classify(pane, None, interval_s=3.0)
            break
        time.sleep(0.1)

    assert seen is not None
    assert (seen.exit_code, seen.exit_signal) == (status, signal)


def test_only_the_hog_is_killed_and_the_kill_is_reported(
    backend: TmuxBackend, capped: str, tmp_path: Path, run_id: str
) -> None:
    health = SessionHealth(isolated=lambda: True)
    backend.launch_listener = health.note_launch
    hog = tmp_path / "hog.py"
    hog.write_text(_HOG, encoding="utf-8")
    go, status = tmp_path / "go", tmp_path / "status"
    script = (
        "#!/bin/bash\n"
        f"{shlex.join([sys.executable, str(hog), str(go)])}\n"
        f"echo $? > {shlex.quote(str(status))}\n"
        "sleep 120\n"
    )
    panes, units = {}, {}
    for name, text in (("a", script), ("b", "#!/bin/bash\nsleep 120\n")):
        command = build_pane_command(text, f"{run_id}-{name}", tmp_path)
        units[name] = scope_unit_of(command)
        panes[name] = _window_pane(backend, f"cpsm-{name}", 0)
        backend.respawn_pane(panes[name], command)
    pids = {name: _pane(backend, pane).pid for name, pane in panes.items()}
    shown = _systemctl("show", f"{units['a']}.scope", "-p", "MemoryMax", "-p", "MemorySwapMax")
    assert sorted(shown.split()) == [f"MemoryMax={_CAP}", "MemorySwapMax=0"]
    _poll(backend, health)
    assert health.cause(f"{run_id}-a") is None

    go.touch()
    _wait(lambda: status.exists() and status.read_text().strip())
    _poll(backend, health)

    assert status.read_text().strip() == "137"  # the hog, not its parent
    for name, pane_id in panes.items():
        pane = _pane(backend, pane_id)
        assert pane is not None and not pane.dead and pane.pid == pids[name]
        assert read_pid_cgroup(pids[name]).strip().endswith(f"/{units[name]}.scope")
    cause = health.cause(f"{run_id}-a")
    assert cause is not None and cause.unit == units["a"]
    assert health.cause(f"{run_id}-b") is None


@pytest.mark.parametrize("window", [0, 1])
def test_a_claude_oom_ends_the_launcher_and_outlives_the_pane(
    backend: TmuxBackend, capped: str, tmp_path: Path, run_id: str, window: int
) -> None:
    """The real claude-local launcher around a claude that runs out of memory."""
    connection_id = f"{run_id}-c"
    hog = tmp_path / "hog.py"
    hog.write_text(_HOG, encoding="utf-8")
    rendered = _render_claude_local(
        connection_id,
        tmp_path,
        f"#!/bin/sh\nexec {shlex.join([sys.executable, str(hog)])}\n",
    )
    health = SessionHealth(isolated=lambda: True)
    backend.launch_listener = health.note_launch
    pane_id = _window_pane(backend, "cpsm-c", window)
    command = build_pane_command(rendered, connection_id, tmp_path)
    unit = scope_unit_of(command)

    backend.respawn_pane(pane_id, command)
    _wait(lambda: _exit_status(backend, pane_id) is not None)

    # No [r/s/q] prompt: the launcher ended with claude's status.
    assert _pane(backend, pane_id).dead_status == 137
    assert "[r]econnect" not in backend.capture_pane(pane_id)
    # Reap first, so the evidence can only be the journal's.
    service = SessionService(None, backend, None, None)  # type: ignore[arg-type]
    listed = backend.list_panes(None)
    _changed, statuses, _ids = _process_poll(
        listed, {}, interval_s=3.0, capture_pane_fn=lambda _pane: None
    )
    backend.is_legacy = lambda _target: False  # type: ignore[method-assign]
    assert service.cleanup_dead_panes(statuses) == 1
    assert _pane(backend, pane_id) is None

    _wait(lambda: _poll(backend, health) is not None and health.cause(connection_id))

    cause = health.cause(connection_id)
    assert cause is not None and cause.unit == unit and not cause.from_exit_status
    _wait(lambda: unit not in _systemctl("list-units", "--all", "--plain", f"{unit}.scope"))
