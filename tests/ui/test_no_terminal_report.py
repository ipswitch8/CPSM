# -*- coding: utf-8 -*-
"""How the command line and the window say that no terminal could be opened.

The services are faked, so this runs on every platform; the real spawn and
tmux are in tests/services/test_no_terminal.py.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QMessageBox

from cpsm import cli
from cpsm.data.schema import CpsmDocument, Group, LocalShellConnection, Scene
from cpsm.platform import terminal_launcher
from cpsm.platform.base import Pane, Session
from cpsm.services.session_service import (
    UNANSWERED_SERVER,
    GroupLaunchResult,
    LaunchResult,
    SceneLaunchResult,
    SessionService,
)
from cpsm.ui.main_window import MainWindow

_DOC = CpsmDocument(
    connections=[
        LocalShellConnection(id="web", launch_profile="local-shell", project_folder="work")
    ],
    groups=[Group(id="grp", name="G", members=["web"])],
    scenes=[Scene(id="day", groups=["grp"])],
)


def _warning(session: str) -> str:
    return f"Session '{session}' is running, but no terminal could be opened."


def _launched(*sessions: str) -> LaunchResult:
    return LaunchResult(True, sessions[0], "web", warnings=[_warning(s) for s in sessions])


def _group() -> GroupLaunchResult:
    return GroupLaunchResult(True, "grp", "cpsm-web", warnings=[_warning("cpsm-web")])


def _cli(monkeypatch: pytest.MonkeyPatch, session: Any, *args: str) -> int:
    config = MagicMock()
    config.load.return_value = _DOC
    services = SimpleNamespace(session=session, config=config)
    monkeypatch.setattr(cli, "_make_services", lambda: services)
    monkeypatch.setattr(cli, "_activate_isolation", lambda: None)
    return cli.dispatch(list(args))


@pytest.mark.parametrize(
    ("command", "target", "method", "result"),
    [
        ("launch", "web", "launch", _launched("cpsm-web")),
        ("launch-group", "grp", "launch_group", _group()),
        ("launch-scene", "day", "launch_scene", SceneLaunchResult(True, "day", [_group()])),
    ],
)
def test_the_command_line_prints_the_warning(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    target: str,
    method: str,
    result: Any,
) -> None:
    session = MagicMock()
    getattr(session, method).return_value = result

    assert _cli(monkeypatch, session, command, target) == cli.EXIT_OK

    assert f"  [WARN] {_warning('cpsm-web')}" in capsys.readouterr().out.splitlines()


def test_a_scene_leaves_the_unanswered_server_to_its_own_warning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    of_group = f"{UNANSWERED_SERVER} (silent); web may now be running twice."
    of_scene = f"{UNANSWERED_SERVER} (silent); web, db may now be running twice."
    group = _group()
    group.warnings.append(of_group)
    session = MagicMock()
    session.launch_scene.return_value = SceneLaunchResult(True, "day", [group], warnings=[of_scene])

    assert _cli(monkeypatch, session, "launch-scene", "day") == cli.EXIT_OK

    warned = [line for line in capsys.readouterr().out.splitlines() if "[WARN]" in line]
    assert warned == [f"  [WARN] {_warning('cpsm-web')}", f"  [WARN] {of_scene}"]


def test_launching_what_runs_exits_0_with_the_warning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """The real SessionService, over a faked backend with no terminal."""
    backend = MagicMock()
    backend.is_legacy.return_value = False
    backend.own_server_problem.return_value = None
    backend.server_problems.return_value = []
    backend.attach_argv.return_value = ["tmux", "attach-session"]
    backend.list_sessions.return_value = [
        Session(id="$0", name="cpsm-web", attached=False, created_at=datetime.now(tz=UTC))
    ]
    backend.list_panes.return_value = [
        Pane(
            id="%7",
            session="cpsm-web",
            window_index=0,
            pane_index=0,
            pid=None,
            dead=False,
            current_command="bash",
            width=80,
            height=24,
            start_command="bash launchers/cpsm-launcher-web-abcdef12.sh",
        )
    ]
    config = MagicMock()
    config.find_connection.return_value = _DOC.connections[0]
    service = SessionService(config, backend, MagicMock(), MagicMock(), launcher_tmp_dir=tmp_path)
    monkeypatch.setattr(terminal_launcher, "discover_launchers", list)

    assert _cli(monkeypatch, service, "launch", "web") == cli.EXIT_OK

    assert f"  [WARN] {_warning('cpsm-web')}" in capsys.readouterr().out.splitlines()
    backend.respawn_pane.assert_not_called()


@pytest.fixture
def said(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The dialogs shown, as (object name, text)."""
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox, "exec", lambda box: shown.append((box.objectName(), box.text()))
    )
    return shown


def _window(qtbot: Any, session: Any) -> MainWindow:
    window = MainWindow(services=SimpleNamespace(session=session), document=_DOC)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    return window


def test_the_window_shows_a_dialog(qtbot: Any, said: list[tuple[str, str]]) -> None:
    session = MagicMock()
    session.launch.return_value = _launched("cpsm-web")
    window = _window(qtbot, session)

    window._launch_connection(_DOC.connections[0])

    assert said == [("message_no_terminal", _warning("cpsm-web"))]


def test_two_layout_edits_give_one_dialog(qtbot: Any, said: list[tuple[str, str]]) -> None:
    session = MagicMock()
    session._backend.list_sessions.return_value = [SimpleNamespace(name="cpsm-group-grp-mon-0")]
    session.launch_group.return_value = GroupLaunchResult(
        True, "grp", "cpsm-group-grp-mon-0", warnings=[_warning("cpsm-group-grp-mon-0")]
    )
    window = _window(qtbot, session)

    window._resync_tmux_to_layout("grp")
    window._resync_tmux_to_layout("grp")

    assert session.launch_group.call_count == 2
    assert said == [("message_no_terminal", _warning("cpsm-group-grp-mon-0"))]
    qtbot.waitUntil(lambda: window.statusBar().currentMessage() == _warning("cpsm-group-grp-mon-0"))


def test_a_repeat_is_not_hidden_by_the_launched_message(
    qtbot: Any, said: list[tuple[str, str]]
) -> None:
    session = MagicMock()
    session.launch.return_value = _launched("cpsm-web")
    window = _window(qtbot, session)

    window._launch_connection(_DOC.connections[0])
    window._launch_connection(_DOC.connections[0])

    assert len(said) == 1
    qtbot.waitUntil(lambda: window.statusBar().currentMessage() == _warning("cpsm-web"))


def test_another_session_gets_its_own_dialog(qtbot: Any, said: list[tuple[str, str]]) -> None:
    session = MagicMock()
    session.launch.side_effect = [_launched("cpsm-web"), _launched("cpsm-web", "cpsm-db")]
    window = _window(qtbot, session)

    window._launch_connection(_DOC.connections[0])
    window._launch_connection(_DOC.connections[0])

    assert [text for _, text in said] == [_warning("cpsm-web"), _warning("cpsm-db")]
