# -*- coding: utf-8 -*-
"""Scope placement against real tmux and real systemd, on a private socket.

Every unit created here carries a connection id unique to this run, and only
those units are inspected.  The only tmux server touched is the private one.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cpsm.data.schema import CpsmDocument, LocalShellConnection
from cpsm.platform import scope_isolation
from cpsm.platform.scope_isolation import (
    ScopeIsolation,
    ScopeLaunchError,
    SessionCaps,
    read_pid_cgroup,
    scope_unit_of,
)
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.pane_command import build_pane_command
from cpsm.services.session_service import SessionService, _extract_cpsm_conn_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("user_systemd"),
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="systemd user scopes"),
]

_CAPS = SessionCaps(memory_max=48 * 1024**2, memory_swap_max=0)
_SCRIPT = "#!/bin/bash\nexec sleep 120\n"
_ROUNDS = 21


def _require_user_scopes() -> None:
    """Skip only where the real startup probe itself would fail."""
    if shutil.which("tmux") is None or shutil.which("systemd-run") is None:
        pytest.skip("tmux or systemd-run not installed")
    probe = subprocess.run(
        [*ScopeIsolation(_CAPS).argv(f"cpsm-probe-it-{uuid.uuid4().hex}", "probe"), "true"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip(f"no usable systemd user manager: {probe.stderr.strip()}")


def _systemctl(*args: str) -> str:
    return subprocess.run(
        ["systemctl", "--user", *args], capture_output=True, text=True, timeout=30, check=True
    ).stdout


def _units(prefix: str) -> list[str]:
    out = _systemctl("list-units", "--all", "--no-legend", "--plain", f"cpsm-session-{prefix}*")
    return [line.split()[0] for line in out.splitlines() if line.strip()]


@pytest.fixture
def run_id() -> str:
    return f"itest-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def backend(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch, run_id: str
) -> Iterator[TmuxBackend]:
    _require_user_scopes()
    home = tmp_path_factory.mktemp("t")
    socket = home / "s"
    monkeypatch.setenv("HOME", str(home))  # no user tmux.conf
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.delenv("TMUX", raising=False)
    scope_isolation.set_active(ScopeIsolation(_CAPS))
    try:
        yield TmuxBackend(socket_path=socket)
    finally:
        scope_isolation.deactivate()
        subprocess.run(["tmux", "-S", str(socket), "kill-server"], check=False, capture_output=True)
        deadline = time.monotonic() + 20
        while _units(run_id) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert _units(run_id) == [], "test scopes left behind"


def _pane(backend: TmuxBackend, pane_id: str) -> object:
    return next(p for p in backend.list_panes(None) if p.id == pane_id)


def _assert_in_scope(backend: TmuxBackend, pane_id: str, unit: str) -> None:
    pane = _pane(backend, pane_id)
    assert not pane.dead  # type: ignore[attr-defined]
    cgroup = read_pid_cgroup(pane.pid).strip()  # type: ignore[attr-defined]
    assert cgroup.endswith(f"/cpsm.slice/{unit}.scope"), cgroup


def test_new_session_split_and_respawn_panes_land_in_their_scope(
    backend: TmuxBackend, run_id: str, tmp_path: Path
) -> None:
    """Over many launches: tmux's own tmux-spawn move never wins."""
    placed: dict[str, str] = {}

    def _respawn(pane_id: str, label: str) -> None:
        command = build_pane_command(_SCRIPT, label, tmp_path)
        unit = scope_unit_of(command)
        assert unit is not None
        backend.respawn_pane(pane_id, command)
        _assert_in_scope(backend, pane_id, unit)
        placed[pane_id] = unit

    for round_number in range(_ROUNDS):
        session = f"it-{round_number}"
        backend.new_session(session, width=200, height=50)
        first = backend.list_panes(session)[0].id
        _respawn(first, f"{run_id}-new")
        split = backend.split_pane(first, "h").id
        _respawn(split, f"{run_id}-split")
        _respawn(split, f"{run_id}-respawn")

    # tmux moves panes asynchronously; look again once that has settled.
    time.sleep(2)
    for pane_id, unit in placed.items():
        _assert_in_scope(backend, pane_id, unit)
    assert len(placed) == 2 * _ROUNDS
    assert len(_units(run_id)) == 2 * _ROUNDS

    unit = next(iter(placed.values()))
    shown = _systemctl(
        "show", f"{unit}.scope", "-p", "MemoryMax", "-p", "MemorySwapMax", "-p", "OOMPolicy"
    ).split()
    assert sorted(shown) == sorted(
        [f"MemoryMax={_CAPS.memory_max}", "MemorySwapMax=0", "OOMPolicy=continue"]
    )


def test_session_service_launch_with_awkward_folder_and_tmp_dir(
    backend: TmuxBackend, run_id: str, tmp_path: Path
) -> None:
    folder = "/x y/'q' \"d\" 100% %h $HOME ${PATH} #{pane_id} a|b ; é\nnext"
    conn = LocalShellConnection(id=run_id, launch_profile="local-shell", project_folder=folder)
    templates = MagicMock()
    templates.render.return_value = _SCRIPT
    config = MagicMock()
    config.find_connection.return_value = conn
    launcher_dir = tmp_path / "tmp dir $HOME %h 'q' ;&"
    service = SessionService(config, backend, templates, MagicMock(), launcher_tmp_dir=launcher_dir)
    service._spawn_terminal_for_session = MagicMock()  # type: ignore[method-assign]

    result = service.launch(CpsmDocument(), run_id)

    assert result.success, result.errors
    (unit,) = _units(run_id)
    (pane,) = backend.list_panes(result.session_name)
    _assert_in_scope(backend, pane.id, unit.removesuffix(".scope"))
    assert _extract_cpsm_conn_id(pane.start_command) == run_id
    shown = _systemctl("show", unit, "-p", "Description").rstrip("\n")
    expected = folder.replace("|", "/").replace("\n", " ").replace("%", "%%")
    assert shown == f"Description=CPSM session {run_id}: {expected}"


class _BadProperty(ScopeIsolation):
    """Passes the probe, then asks systemd-run for something it refuses."""

    def argv(self, unit: str, description: str) -> list[str]:
        argv = super().argv(unit, description)
        return [*argv[:-1], "-p", "NoSuchProperty=1", "--"]


@pytest.mark.parametrize("window", [0, 1])
def test_systemd_run_failure_after_a_good_probe_is_raised(
    backend: TmuxBackend, run_id: str, tmp_path: Path, window: int
) -> None:
    backend.new_session("it", width=200, height=50)
    backend.set_window_option("it:0", "remain-on-exit", "on")
    if window:
        backend.new_window("it")  # this window has no remain-on-exit of its own
    target = backend.list_panes(f"it:{window}")[0].id
    scope_isolation.set_active(_BadProperty(_CAPS))
    command = build_pane_command(_SCRIPT, run_id, tmp_path)

    with pytest.raises(ScopeLaunchError, match="NoSuchProperty"):
        backend.respawn_pane(target, command)

    assert _units(run_id) == []
    if window:
        # No remain-on-exit here, so the failed pane must be gone, not dead.
        assert [p for p in backend.list_panes(None) if p.id == target] == []


def test_successful_launch_leaves_pane_options_as_they_were(
    backend: TmuxBackend, run_id: str, tmp_path: Path
) -> None:
    backend.new_session("it", width=200, height=50)
    target = backend.list_panes("it")[0].id

    backend.respawn_pane(target, build_pane_command(_SCRIPT, run_id, tmp_path))

    options = backend._run(["show-options", "-p", "-t", target]).stdout
    assert "remain-on-exit" not in options


def _options(backend: TmuxBackend, pane_id: str) -> str:
    return backend._run(["show-options", "-p", "-t", pane_id]).stdout


@pytest.mark.parametrize("window", [0, 1])
def test_quick_exit_is_not_a_failure_and_leaves_no_extra_dead_pane(
    backend: TmuxBackend, run_id: str, tmp_path: Path, window: int
) -> None:
    backend.new_session("it", width=200, height=50)
    backend.set_window_option("it:0", "remain-on-exit", "on")
    if window:
        backend.new_window("it")  # no remain-on-exit of its own
    else:
        backend.split_pane("it:0", "h")
    target = backend.list_panes(f"it:{window}")[0].id
    # Looks like a systemd-run error, exits non-zero at once, but did run.
    script = "echo 'Failed to parse the config'\nexit 1\n"

    backend.respawn_pane(target, build_pane_command(script, run_id, tmp_path))

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        left = [p for p in backend.list_panes(None) if p.id == target]
        if not left or left[0].dead:
            break
        time.sleep(0.05)
    if window:
        # Without the temporary option tmux closes such a pane; so must we.
        assert left == []
    else:
        # This window keeps dead panes itself (the reaper removes them).
        assert left and left[0].dead
        assert "remain-on-exit" not in _options(backend, target)


def _always_reaped(backend: TmuxBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    """Have *backend* see a dead pane's exit status."""
    read_state = backend._pane_state

    def _reaped_state(pane_id: str) -> tuple[int | None, bool, int | None] | None:
        # tmux 3.4 sometimes leaves the exited child unreaped, so the pane is
        # dead with no exit status until another child of the server exits.
        state = read_state(pane_id)
        deadline = time.monotonic() + 10
        while state and state[1] and state[2] is None and time.monotonic() < deadline:
            backend._run(["run-shell", "true"])
            state = read_state(pane_id)
        return state

    monkeypatch.setattr(backend, "_pane_state", _reaped_state)


def test_clean_exit_in_a_keep_failed_window_leaves_no_dead_pane(
    backend: TmuxBackend, run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.new_session("it", width=200, height=50)
    backend.set_window_option("it:0", "remain-on-exit", "failed")
    backend.split_pane("it:0", "h")  # the session outlives the pane under test
    target = backend.list_panes("it:0")[0].id
    # Never let verification catch the pane alive in its scope: it then returns
    # only once the pane is dead, while the temporary option still keeps it.
    monkeypatch.setattr(backend, "_read_cgroup", lambda pid: "")
    _always_reaped(backend, monkeypatch)

    backend.respawn_pane(target, build_pane_command("exit 0\n", run_id, tmp_path))

    assert [p for p in backend.list_panes(None) if p.id == target] == []


def test_failed_exit_in_a_keep_failed_window_keeps_the_dead_pane(
    backend: TmuxBackend, run_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.new_session("it", width=200, height=50)
    backend.set_window_option("it:0", "remain-on-exit", "failed")
    target = backend.list_panes("it:0")[0].id
    # As above: verification returns only once the pane is dead.
    monkeypatch.setattr(backend, "_read_cgroup", lambda pid: "")
    _always_reaped(backend, monkeypatch)

    backend.respawn_pane(target, build_pane_command("exit 3\n", run_id, tmp_path))

    (pane,) = [p for p in backend.list_panes(None) if p.id == target]
    assert pane.dead and pane.dead_status == 3


@pytest.mark.parametrize("previous", ["", "off"])
def test_pane_option_is_restored_when_respawn_fails(
    backend: TmuxBackend, run_id: str, tmp_path: Path, previous: str
) -> None:
    backend.new_session("it", width=200, height=50)
    target = backend.list_panes("it")[0].id
    if previous:
        backend._run(["set-option", "-p", "-t", target, "remain-on-exit", previous])
    before = _options(backend, target)
    command = build_pane_command(_SCRIPT, run_id, tmp_path)

    # tmux refuses to respawn a live pane without -k ("... still active").
    with pytest.raises(subprocess.CalledProcessError):
        backend.respawn_pane(target, command, kill_existing=False)

    assert _options(backend, target) == before


def test_second_launch_does_not_restart_a_running_session(
    backend: TmuxBackend, run_id: str, tmp_path: Path
) -> None:
    conn = LocalShellConnection(id=run_id, launch_profile="local-shell", project_folder="work")
    templates = MagicMock()
    templates.render.return_value = _SCRIPT
    config = MagicMock()
    config.find_connection.return_value = conn
    service = SessionService(config, backend, templates, MagicMock(), launcher_tmp_dir=tmp_path)
    service._spawn_terminal_for_session = MagicMock()  # type: ignore[method-assign]
    assert service.launch(CpsmDocument(), run_id).success
    (first,) = backend.list_panes(None)

    result = service.launch(CpsmDocument(), run_id)

    assert result.success and result.already_running
    assert [p.pid for p in backend.list_panes(None)] == [first.pid]
    assert service.placement_problems(wait=True) == []


@pytest.mark.parametrize("missing", ["it:7", "it:0.7"], ids=["window", "pane"])
def test_wrapped_launch_at_a_missing_target_fails_and_spares_the_live_pane(
    backend: TmuxBackend, run_id: str, tmp_path: Path, missing: str
) -> None:
    """tmux resolves a missing window or pane to the active pane for
    display-message; the launch must fail instead of replacing that pane."""
    backend.new_session("it", width=200, height=50)
    live = backend.list_panes("it")[0]
    command = build_pane_command(_SCRIPT, run_id, tmp_path)

    with pytest.raises(subprocess.CalledProcessError):
        backend.respawn_pane(missing, command)

    after = _pane(backend, live.id)
    assert after.pid == live.pid  # type: ignore[attr-defined]
    assert _units(run_id) == []
