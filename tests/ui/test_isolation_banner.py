# -*- coding: utf-8 -*-
"""The non-isolated warning banner and launch-error surfacing in the GUI."""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QInputDialog, QLabel, QMessageBox, QToolBar

from cpsm.data.schema import CpsmDocument, Group, LocalShellConnection, Scene
from cpsm.platform import scope_isolation
from cpsm.platform.scope_isolation import IsolationStatus
from cpsm.services.session_service import GroupLaunchResult, LaunchResult, SceneLaunchResult
from cpsm.ui.main_window import MainWindow

_TEXT = "Sessions are not isolated: one runaway session can take down all of them."
_CONN = LocalShellConnection(id="c1", launch_profile="local-shell", project_folder="/srv")


def _services(isolation: IsolationStatus | None) -> SimpleNamespace:
    services = SimpleNamespace(
        config=MagicMock(),
        session=MagicMock(),
        layout=MagicMock(),
        templates=MagicMock(),
        repository=MagicMock(),
        status_poller=MagicMock(),
        monitor_service=None,
        config_path=None,
    )
    if isolation is not None:
        services.isolation = isolation
    return services


def _window(qtbot: Any, services: SimpleNamespace) -> MainWindow:
    window = MainWindow(services=services, document=CpsmDocument(connections=[_CONN]))
    qtbot.addWidget(window)
    window.show()
    return window


def test_banner_shown_and_cannot_be_dismissed(qtbot: Any) -> None:
    window = _window(qtbot, _services(IsolationStatus(True, False, "no bus")))

    banner = window.findChild(QLabel, "banner_sessions_not_isolated")
    assert banner is not None
    assert banner.text() == _TEXT
    assert banner.accessibleName() == _TEXT
    assert banner.isVisible()
    bar = window.findChild(QToolBar, "toolbar_isolation_banner")
    assert bar is not None
    assert not bar.isMovable() and not bar.isFloatable()
    assert not bar.toggleViewAction().isEnabled()


@pytest.mark.parametrize(
    "status", [None, IsolationStatus(True, True), IsolationStatus(False, False)]
)
def test_no_banner_when_isolated_or_unsupported(qtbot: Any, status: IsolationStatus | None) -> None:
    window = _window(qtbot, _services(status))

    assert window.findChild(QLabel, "banner_sessions_not_isolated") is None


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda parent, title, text, *a: seen.append(text))
    )
    return seen


def test_failed_launch_is_shown(
    qtbot: Any, warnings: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    services = _services(None)
    services.session.launch.return_value = LaunchResult(False, "s", "c1", errors=["no scope"])
    window = _window(qtbot, services)
    monkeypatch.setattr(window, "_resolve_launch_conflicts", lambda ids: {})

    assert window._launch_connection(_CONN) is False
    window._reconnect_connection(_CONN)

    assert warnings == ["c1: no scope", "c1: no scope"]
    assert window.statusBar().currentMessage() == "Launch failed"


@pytest.mark.parametrize(
    "result",
    [
        GroupLaunchResult(False, "g", "s", [LaunchResult(False, "s", "c1", errors=["x"])]),
        SceneLaunchResult(
            False,
            "sc",
            [GroupLaunchResult(False, "g", "s", [LaunchResult(False, "s", "c1", errors=["x"])])],
        ),
    ],
)
def test_group_and_scene_member_failures_are_shown(
    qtbot: Any, warnings: list[str], result: object
) -> None:
    window = _window(qtbot, _services(None))

    assert window._report_launch_errors(result) is False
    assert warnings == ["c1: x"]


def test_group_launch_reports_member_failure(
    qtbot: Any, warnings: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    services = _services(None)
    services.session.launch_group.return_value = GroupLaunchResult(
        False, "g", "s", [LaunchResult(False, "s", "c1", errors=["x"])]
    )
    window = _window(qtbot, services)
    monkeypatch.setattr(window, "_resolve_launch_conflicts", lambda ids: {})
    monkeypatch.setattr(window, "_ensure_auth_for_connection", lambda conn: True)

    window._launch_group(Group(id="grp", name="G", members=["c1"]))

    assert warnings == ["c1: x"]


def test_running_connection_is_reported_without_a_dialog(
    qtbot: Any, warnings: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    services = _services(None)
    services.session.launch.return_value = LaunchResult(True, "s", "c1", already_running=True)
    window = _window(qtbot, services)
    monkeypatch.setattr(window, "_resolve_launch_conflicts", lambda ids: {})

    assert window._launch_connection(_CONN) is True

    assert warnings == []
    assert window.statusBar().currentMessage() == "c1 is already running"


def test_group_launch_counts_running_members(
    qtbot: Any, warnings: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    services = _services(None)
    services.session.launch_group.return_value = GroupLaunchResult(
        True, "grp", "s", [LaunchResult(True, "s", "c1", already_running=True)]
    )
    window = _window(qtbot, services)
    monkeypatch.setattr(window, "_resolve_launch_conflicts", lambda ids: {})
    monkeypatch.setattr(window, "_ensure_auth_for_connection", lambda conn: True)

    window._launch_group(Group(id="grp", name="G", members=["c1"]))

    assert warnings == []
    assert window.statusBar().currentMessage() == "Launched group G (1 already running)"


def test_displaced_session_is_reported_on_the_next_poll(qtbot: Any) -> None:
    services = _services(None)
    services.session.placement_problems.return_value = ["Session is not in u.scope"]
    window = _window(qtbot, services)

    window._on_status_poll_complete([])

    assert window.statusBar().currentMessage() == "Session is not in u.scope"


def test_controller_launch_failure_reaches_the_user(qtbot: Any, warnings: list[str]) -> None:
    window = _window(qtbot, _services(None))

    window._layout_controller.launch_failed.emit("c1: no scope")

    assert warnings == ["c1: no scope"]


def test_run_gui_probes_before_building_the_window(
    qapp: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from cpsm import app as app_module

    status = IsolationStatus(True, False, "why")
    config = tmp_path / "c.yaml"
    config.write_text("x", encoding="utf-8")
    services = SimpleNamespace(config=MagicMock(), status_poller=None)
    seen: list[object] = []
    monkeypatch.setattr(app_module, "_make_services", lambda: services)
    monkeypatch.setattr(app_module, "_attach_monitor_service", lambda s: None)
    monkeypatch.setattr(app_module, "_resolve_initial_config", lambda s, p: config)
    monkeypatch.setattr(scope_isolation, "activate", lambda: status)
    monkeypatch.setattr(
        "cpsm.ui.main_window.MainWindow",
        lambda services, document: seen.append(services.isolation) or MagicMock(),
    )
    monkeypatch.setattr(type(qapp), "exec", lambda self: 0)

    assert app_module.run_gui([]) == 0
    assert seen == [status]


_FAILED_MEMBER = LaunchResult(False, "s", "c1", errors=["no scope"])
_FAILED_GROUP = GroupLaunchResult(False, "g", "s", [_FAILED_MEMBER])


def test_adopt_launch_failure_is_shown(
    qtbot: Any, warnings: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    services = _services(None)
    services.session.launch.return_value = _FAILED_MEMBER
    window = _window(qtbot, services)
    monkeypatch.setattr(window, "_refresh_discovered_sessions", lambda: None)

    # No session to close: the outside process has already gone.
    window._adopt_discovered_session(None, "c1")

    assert warnings == ["c1: no scope"]


def test_layout_resync_launch_failure_is_shown(
    qtbot: Any, warnings: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    services = _services(None)
    services.session._backend.list_sessions.return_value = [
        SimpleNamespace(name="cpsm-group-g-mon-0")
    ]
    services.session.launch_group.return_value = _FAILED_GROUP
    window = _window(qtbot, services)
    monkeypatch.setattr(window, "_query_live_monitors", lambda: [])

    window._resync_tmux_to_layout("g")

    assert warnings == ["c1: no scope"]


@pytest.mark.parametrize("entry", ["action", "by-id"])
def test_scene_launch_failure_is_shown(
    qtbot: Any, warnings: list[str], monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    services = _services(None)
    services.session.launch_scene.return_value = SceneLaunchResult(False, "sc", [_FAILED_GROUP])
    window = _window(qtbot, services)
    window._document = window._document.model_copy(update={"scenes": [Scene(id="sc")]})
    monkeypatch.setattr(QInputDialog, "getItem", staticmethod(lambda *a: ("sc", True)))

    if entry == "action":
        window._on_launch_scene_action()
    else:
        window._launch_scene_by_id("sc")

    assert warnings == ["c1: no scope"]
    assert window.statusBar().currentMessage() == "Launch failed"
