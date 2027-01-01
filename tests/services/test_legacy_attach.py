# -*- coding: utf-8 -*-
"""A legacy server and CPSM's own, each with a session of the same name.

Both are real tmux servers on private sockets; the terminal launcher is a
recorder, so no window opens.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cpsm.data.schema import CpsmDocument, LocalShellConnection
from cpsm.platform import terminal_launcher
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.session_service import SessionService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        sys.platform == "win32" or shutil.which("tmux") is None,
        reason="legacy servers are POSIX only, and this needs tmux",
    ),
]

_DOC = CpsmDocument(
    connections=[
        LocalShellConnection(id="web", launch_profile="local-shell", project_folder="work")
    ]
)
_SESSION = "cpsm-web"


class _Servers:
    def __init__(self, root: Path) -> None:
        from cpsm.platform.routing_backend import RoutingTmuxBackend

        self.root = root
        self.own = root / "own"
        self.legacy = root / "old"
        self.env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        launcher = root / "cpsm-launcher-web-abcdef12.sh"
        launcher.write_text("sleep 600\n", encoding="utf-8")
        self.runs_web = f"bash {shlex.quote(str(launcher))}"
        self.spawned: list[list[str]] = []
        self.backend = RoutingTmuxBackend(
            TmuxBackend(socket_path=self.own),
            [TmuxBackend(socket_path=self.legacy, start_server=False)],
        )
        templates = MagicMock()
        templates.render.return_value = "sleep 600\n"
        config = MagicMock()
        config.find_connection.return_value = _DOC.connections[0]
        self.service = SessionService(
            config=config,
            backend=self.backend,
            templates=templates,
            layout=MagicMock(),
            launcher_tmp_dir=root,
        )

    def tmux(self, socket: Path, *args: str) -> str:
        return subprocess.run(
            ["tmux", "-S", str(socket), *args],
            check=True,
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
        ).stdout.strip()

    def start(self, socket: Path, command: str) -> None:
        self.tmux(socket, "-f", os.devnull, "new-session", "-d", "-s", _SESSION, command)

    def pane(self, *, legacy: bool) -> tuple[str, str]:
        """The id and start command of the pane on one of the servers."""
        (pane,) = [
            p for p in self.backend.list_panes(None) if self.backend.is_legacy(p.id) is legacy
        ]
        return pane.id, pane.start_command

    def sockets_spawned(self) -> list[str]:
        return [argv[argv.index("-S") + 1] for argv in self.spawned]


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Servers]:
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    with tempfile.TemporaryDirectory(prefix="cpsm-t-") as directory:
        both = _Servers(Path(directory))
        launcher = MagicMock()
        launcher.spawn.side_effect = lambda argv, **_kw: both.spawned.append(list(argv))
        monkeypatch.setattr(terminal_launcher, "discover_launchers", lambda: [launcher])
        try:
            yield both
        finally:
            for socket in (both.own, both.legacy):
                subprocess.run(
                    ["tmux", "-S", str(socket), "kill-server"],
                    check=False,
                    capture_output=True,
                    env=both.env,
                    timeout=30,
                )


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy-row", "own-row"])
def test_attach_opens_the_server_of_the_row(servers: _Servers, legacy: bool) -> None:
    servers.start(servers.own, servers.runs_web)
    servers.start(servers.legacy, servers.runs_web)
    pane_id, command = servers.pane(legacy=legacy)

    assert servers.service.attach_pane(pane_id, command, "Web") == (_SESSION, True)

    assert servers.sockets_spawned() == [str(servers.legacy if legacy else servers.own)]


@pytest.mark.parametrize("action", ["attach_pane", "launch", "reconnect_in_place"])
def test_a_client_on_the_other_server_does_not_count(servers: _Servers, action: str) -> None:
    servers.start(servers.own, "sleep 600")
    servers.start(servers.legacy, servers.runs_web)
    pane_id, command = servers.pane(legacy=True)
    args = (pane_id, command, "Web") if action == "attach_pane" else (_DOC, "web")
    # A control-mode client: attached, without a terminal.
    client = subprocess.Popen(
        ["tmux", "-S", str(servers.own), "-C", "attach", "-t", f"={_SESSION}:"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        env=servers.env,
    )
    try:
        for _ in range(100):
            if servers.tmux(servers.own, "list-clients"):
                break
            time.sleep(0.05)
        assert servers.tmux(servers.own, "list-clients"), "no client attached"

        result = getattr(servers.service, action)(*args)
    finally:
        client.kill()
        client.wait(timeout=10)

    if action == "attach_pane":
        assert result == (_SESSION, True)
    else:
        assert result.success, result.errors
    assert servers.sockets_spawned() == [str(servers.legacy)]


def test_launch_fails_when_the_legacy_server_stops_answering(
    servers: _Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    servers.start(servers.own, "sleep 600")
    servers.start(servers.legacy, servers.runs_web)

    def _silent(pane_id: str) -> list[object]:
        raise subprocess.TimeoutExpired(["tmux", "list-sessions"], 5)

    # Only the question asked after the listing goes unanswered.
    monkeypatch.setattr(servers.backend, "sessions_beside", _silent)

    result = servers.service.launch(_DOC, "web")

    assert not result.success
    assert "timed out" in result.errors[0]
    assert servers.spawned == []


@pytest.mark.parametrize("action", ["launch", "reconnect_in_place"])
def test_a_connection_running_on_the_legacy_server_is_opened_there(
    servers: _Servers, action: str
) -> None:
    servers.start(servers.own, "sleep 600")
    servers.start(servers.legacy, servers.runs_web)

    result = getattr(servers.service, action)(_DOC, "web")

    assert result.success, result.errors
    assert servers.sockets_spawned() == [str(servers.legacy)]
