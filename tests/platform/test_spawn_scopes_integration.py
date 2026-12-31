# -*- coding: utf-8 -*-
"""Launching panes through real tmux and systemd leaves no empty scope behind.

Every launch creates a pane and respawns it at once, which is what leaves
tmux's scope for the first process "active running" with no tasks
(docs/SESSION-SCOPE-ISOLATION.md R7).

The ``plain`` and ``isolated`` cases fail without the cleanup.  The ``service``
case can pass without it on a quiet manager, where copying the environment
delays the respawn past the window; it covers CPSM's own server, where a busy
manager widens that window.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from cpsm.platform import scope_isolation
from cpsm.platform.scope_isolation import ScopeIsolation, SessionCaps
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.pane_command import build_pane_command

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="systemd user scopes"),
    pytest.mark.usefixtures("user_systemd"),
]

_CAPS = SessionCaps(memory_max=96 * 1024**2, memory_swap_max=0)
_SCRIPT = "#!/bin/bash\nexec sleep 120\n"
_ROUNDS = 5


def _run(*argv: str) -> str:
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=30, check=True).stdout


def _require_tmux_scopes() -> None:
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


def _spawn_scopes(server_pid: int) -> dict[str, str]:
    """Return ``{unit: tasks}`` for the loaded scopes of one tmux server."""
    listing = _run(
        "systemctl", "--user", "list-units", "--all", "--plain", "--no-legend", "--full",
        "tmux-spawn-*.scope",
    )  # fmt: skip
    units = [
        line.split()[0]
        for line in listing.splitlines()
        if line.rstrip().endswith(f"launched by process {server_pid}")
    ]
    return {
        unit: _run("systemctl", "--user", "show", unit, "-p", "TasksCurrent", "--value").strip()
        for unit in units
    }


@pytest.fixture
def backend(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TmuxBackend]:
    """A private server: a plain one, or CPSM's own as a systemd service."""
    _require_tmux_scopes()
    home = tmp_path_factory.mktemp("s")
    monkeypatch.setenv("HOME", str(home))  # no user tmux.conf
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    if request.param == "service":
        name = f"cpsm-it-{uuid.uuid4().hex[:8]}"  # so the unit name is ours alone
        socket_args = ["-L", name]
        made = TmuxBackend(socket_name=name, dedicated=True)
    else:
        socket_args = ["-S", str(home / "s")]
        made = TmuxBackend(socket_path=home / "s")
    if request.param != "plain":
        scope_isolation.set_active(ScopeIsolation(_CAPS))
    try:
        yield made
    finally:
        scope_isolation.deactivate()
        # The service ends with its server, and is collected.
        subprocess.run(["tmux", *socket_args, "kill-server"], check=False, capture_output=True)


@pytest.mark.parametrize("backend", ["plain", "isolated", "service"], indirect=True)
def test_new_and_split_panes_leave_no_empty_tmux_scope(
    backend: TmuxBackend, tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    run_id = f"itest-{uuid.uuid4().hex[:8]}"

    def _launch(pane_id: str, label: str) -> None:
        backend.respawn_pane(pane_id, build_pane_command(_SCRIPT, label, tmp_path))

    for number in range(_ROUNDS):
        backend.new_session(f"it-{number}", width=200, height=50)
        first = backend.list_panes(f"it-{number}")[0].id
        _launch(first, f"{run_id}-{number}-new")
        _launch(backend.split_pane(first, "h").id, f"{run_id}-{number}-split")
    time.sleep(2)  # systemd acts on an emptied cgroup asynchronously

    server = backend.server_pid()
    assert server is not None
    scopes = _spawn_scopes(server)
    assert [unit for unit, tasks in scopes.items() if tasks == "0"] == []
    if request.node.callspec.params["backend"] == "plain":
        # The panes do get tmux scopes here, so the check above has a subject.
        assert len(scopes) == 2 * _ROUNDS
