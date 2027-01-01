# -*- coding: utf-8 -*-
"""A session that starts with no terminal to show it says so, and keeps running.

Real tmux on a private socket, and the real terminal spawn with no usable
launcher.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QMessageBox

from cpsm import cli
from cpsm.data.schema import (
    CpsmDocument,
    GeometryPct,
    Group,
    LocalShellConnection,
    Monitor,
    Pane,
    Scene,
    ScreenLayout,
    Viewport,
)
from cpsm.platform import terminal_launcher
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.session_service import SessionService
from cpsm.ui.main_window import MainWindow

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        sys.platform == "win32" or shutil.which("tmux") is None,
        reason="needs a private tmux socket",
    ),
]

_SCRIPT = "sleep 600\n"


def _document() -> CpsmDocument:
    viewport = Viewport(
        id="vp",
        geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
        panes=[Pane(connection_id="web")],
    )
    return CpsmDocument(
        connections=[
            LocalShellConnection(id="web", launch_profile="local-shell", project_folder="work")
        ],
        screen_layouts=[
            ScreenLayout(id="layout", name="L", monitors=[Monitor(viewports=[viewport])])
        ],
        groups=[
            Group(id="grp", name="G", members=["web"], default_layout_id="layout"),
            Group(id="plain", name="P", members=["web"]),  # no layout
        ],
        scenes=[Scene(id="day", groups=["grp"]), Scene(id="plain-day", groups=["plain"])],
    )


_DOC = _document()
_ALONE = "cpsm-web"
_GROUPED = "cpsm-group-grp-mon-0"


def _warning(session: str) -> str:
    return f"Session '{session}' is running, but no terminal could be opened."


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Iterator[SessionService]:
    for name in ("TMUX", "TMUX_PANE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        terminal_launcher,
        "discover_launchers",
        lambda: [terminal_launcher.LocalShellLauncher()],
    )
    with tempfile.TemporaryDirectory(prefix="cpsm-t-") as directory:
        socket = Path(directory) / "own"
        config = MagicMock()
        for kind, items in (
            ("connection", _DOC.connections),
            ("group", _DOC.groups),
            ("layout", _DOC.screen_layouts),
            ("scene", _DOC.scenes),
        ):
            lookup = {item.id: item for item in items}
            getattr(config, f"find_{kind}").side_effect = lambda d, key, found=lookup: found.get(
                key
            )
        config.load.return_value = _DOC
        templates = MagicMock()
        templates.render.return_value = _SCRIPT
        templates.render_placeholder.return_value = "exec sleep 600\n"
        made = SessionService(
            config,
            TmuxBackend(socket_path=socket),
            templates,
            MagicMock(),
            launcher_tmp_dir=Path(directory),
        )
        made.test_config = config  # type: ignore[attr-defined]
        try:
            yield made
        finally:
            subprocess.run(
                ["tmux", "-S", str(socket), "kill-server"],
                check=False,
                capture_output=True,
                env=dict(os.environ),
                timeout=30,
            )


def _running(service: SessionService) -> list[str]:
    return sorted(s.name for s in service._backend.list_sessions())


# Each way a session is started, with the session it leaves running.
def _launch(service: SessionService) -> Any:
    return service.launch(_DOC, "web")


def _restart(service: SessionService) -> Any:
    assert service.launch(_DOC, "web").success
    return service.reconnect_in_place(_DOC, "web")


def _group(service: SessionService) -> Any:
    return service.launch_group(_DOC, "grp")


def _group_again(service: SessionService) -> Any:
    assert service.launch_group(_DOC, "grp").success
    return service.launch_group(_DOC, "grp")  # the session exists, with no client


def _scene(service: SessionService) -> Any:
    return service.launch_scene(_DOC, "day")


_SITES: list[tuple[Callable[[SessionService], Any], str]] = [
    (_launch, _ALONE),
    (_restart, _ALONE),
    (_group, _GROUPED),
    (_group_again, _GROUPED),
    (_scene, _GROUPED),
]


@pytest.mark.parametrize(("start", "session"), _SITES)
def test_the_result_warns_and_the_session_runs(
    service: SessionService, start: Callable[[SessionService], Any], session: str
) -> None:
    result = start(service)

    assert result.success, result
    holder = result.group_results[0] if start is _scene else result
    assert holder.warnings == [_warning(session)]
    assert _running(service) == [session]


def _already(session: str = _ALONE) -> list[str]:
    return ["'web' is already running.", _warning(session)]


def test_a_second_launch_succeeds_with_the_warning(service: SessionService) -> None:
    assert service.launch(_DOC, "web").success

    again = service.launch(_DOC, "web")

    assert again.success and again.already_running, again
    assert again.warnings == _already()
    assert _running(service) == [_ALONE]


def test_a_group_without_a_layout_launched_twice(service: SessionService) -> None:
    first = service.launch_group(_DOC, "plain")
    assert first.success and first.warnings == [_warning(_ALONE)], first

    again = service.launch_group(_DOC, "plain")

    assert again.success, again
    assert [m.warnings for m in again.member_results] == [_already()]
    assert again.warnings == [_warning(_ALONE)]
    assert _running(service) == [_ALONE]


def test_a_scene_whose_group_is_already_running(service: SessionService) -> None:
    assert service.launch_group(_DOC, "plain").success

    result = service.launch_scene(_DOC, "plain-day")

    assert result.success, result
    assert [g.warnings for g in result.group_results] == [[_warning(_ALONE)]]
    assert _running(service) == [_ALONE]


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
@pytest.mark.parametrize(
    ("command", "target"),
    [("launch", "web"), ("launch-group", "plain"), ("launch-scene", "plain-day")],
)
def test_the_command_line_run_again(
    service: SessionService,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    target: str,
    as_json: bool,
) -> None:
    flags = ["--json"] if as_json else []
    assert _cli(service, monkeypatch, command, target, *flags) == cli.EXIT_OK
    capsys.readouterr()

    code = _cli(service, monkeypatch, command, target, *flags)

    out = capsys.readouterr().out
    assert code == cli.EXIT_OK, out
    if as_json:
        payload = json.loads(out)
        assert payload["success"]
        groups = payload.get("group_statuses")
        assert _warning(_ALONE) in (groups[0] if groups else payload)["warnings"]
    else:
        # Each warning once; only a single launch also says "already running".
        expected = _already() if command == "launch" else [_warning(_ALONE)]
        warned = [line for line in out.splitlines() if "[WARN]" in line]
        assert warned == [f"  [WARN] {w}" for w in expected]
    assert _running(service) == [_ALONE]


def _window(qtbot: Any, service: SessionService) -> MainWindow:
    window = MainWindow(services=SimpleNamespace(session=service), document=_DOC)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    return window


# Each way the window starts a session.
def _gui_launch(window: MainWindow) -> None:
    window._launch_connection(_DOC.connections[0])


def _gui_reconnect(window: MainWindow) -> None:
    assert window._services.session.launch(_DOC, "web").success
    window._reconnect_connection(_DOC.connections[0])


def _gui_group(window: MainWindow) -> None:
    window._launch_group(_DOC.groups[0])


def _gui_group_again(window: MainWindow) -> None:
    assert window._services.session.launch_group(_DOC, "grp").success
    window._launch_group(_DOC.groups[0])


def _gui_scene(window: MainWindow) -> None:
    window._launch_scene_by_id("day")


@pytest.mark.parametrize(
    ("act", "session", "status"),
    [
        (_gui_launch, _ALONE, "Launched web"),
        (_gui_reconnect, _ALONE, "Reconnected web"),
        (_gui_group, _GROUPED, "Launched group G"),
        (_gui_group_again, _GROUPED, "Launched group G (1 already running)"),
        (_gui_scene, _GROUPED, "Launched scene day"),
    ],
)
def test_the_window_says_so(
    qtbot: Any,
    service: SessionService,
    monkeypatch: pytest.MonkeyPatch,
    act: Callable[[MainWindow], None],
    session: str,
    status: str,
) -> None:
    said: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox, "exec", lambda box: said.append((box.objectName(), box.text()))
    )
    warning = MagicMock()
    monkeypatch.setattr(QMessageBox, "warning", warning)
    window = _window(qtbot, service)

    act(window)

    assert said == [("message_no_terminal", _warning(session))]
    warning.assert_not_called()  # no failure, and no "Other copies"
    assert window.statusBar().currentMessage().startswith(status.split(" (")[0])
    assert _running(service) == [session]


def _cli(service: SessionService, monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    services = SimpleNamespace(session=service, config=service.test_config)  # type: ignore[attr-defined]
    monkeypatch.setattr(cli, "_make_services", lambda: services)
    monkeypatch.setattr(cli, "_activate_isolation", lambda: None)
    return cli.dispatch(list(args))


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
@pytest.mark.parametrize(
    ("command", "target", "session"),
    [
        ("launch", "web", _ALONE),
        ("launch-group", "grp", _GROUPED),
        ("launch-scene", "day", _GROUPED),
    ],
)
def test_the_command_line_says_so(
    service: SessionService,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    target: str,
    session: str,
    as_json: bool,
) -> None:
    code = _cli(service, monkeypatch, command, target, *(["--json"] if as_json else []))

    out = capsys.readouterr().out
    assert code == cli.EXIT_OK
    if as_json:
        payload = json.loads(out)
        groups = payload.get("group_statuses")
        assert (groups[0] if groups else payload)["warnings"] == [_warning(session)]
    else:
        assert f"  [WARN] {_warning(session)}" in out.splitlines()
    assert _running(service) == [session]
