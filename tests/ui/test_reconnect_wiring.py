# -*- coding: utf-8 -*-
"""The "Reconnect" actions reach the window's reconnect path."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QObject, QPoint, Qt, Signal
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtWidgets import (
    QApplication,
    QMenu,
    QPushButton,
    QTabWidget,
    QTreeWidgetItemIterator,
)

from cpsm.data.schema import (
    CpsmDocument,
    GeometryPct,
    LocalShellConnection,
    Monitor,
    Pane,
    ScreenLayout,
    Viewport,
)
from cpsm.services.monitor_service import MonitorInfo
from cpsm.ui.dialogs.layout_editor import LayoutEditorDialog
from cpsm.ui.main_window import MainWindow
from cpsm.workers.status_poller import PaneState, PaneStatus

_WEB = LocalShellConnection(id="web", launch_profile="local-shell", project_folder="work")

_MONITOR = MonitorInfo(
    identifier="m1",
    name="HDMI-1",
    geometry=(0, 0, 1920, 1080),
    available_geometry=(0, 0, 1920, 1080),
    physical_size_mm=(527.0, 296.0),
    device_pixel_ratio=1.0,
    orientation="landscape",
    manufacturer="",
    model="",
    serial="",
    qt_index=0,
)


class _Poller(QObject):
    poll_complete = Signal(list)
    state_changed = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.last_snapshot: list[PaneStatus] = []


def _window(qtbot: Any, poller: _Poller | None = None) -> tuple[MainWindow, MagicMock]:
    window = MainWindow(services=SimpleNamespace(status_poller=poller, session=MagicMock()))
    qtbot.addWidget(window)
    window._document = CpsmDocument(connections=[_WEB])
    reconnect = MagicMock()
    window._reconnect_connection = reconnect  # type: ignore[method-assign]
    return window, reconnect


def test_screen_map_menu_reconnect_reaches_the_window(qtbot: Any) -> None:
    window, reconnect = _window(qtbot)
    widget = window._screen_map_widget
    viewport = Viewport(
        id="vp",
        geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
        panes=[Pane(connection_id="web")],
    )
    widget.set_layout(
        ScreenLayout(id="layout", name="L", monitors=[Monitor(viewports=[viewport])]), [_MONITOR]
    )
    (record,) = widget.pane_registry
    menu = widget.build_canvas_context_menu(
        record.scene_x + record.scene_w / 2, record.scene_y + record.scene_h / 2
    )
    (action,) = [a for a in menu.actions() if a.objectName() == "screenmap_ctx_reconnect"]

    action.trigger()

    reconnect.assert_called_once_with(_WEB)


def test_active_sessions_reconnect_button_reaches_the_window(qtbot: Any) -> None:
    poller = _Poller()
    window, reconnect = _window(qtbot, poller)
    status = PaneStatus(
        pane_id="%7",
        session="cpsm-web",
        state=PaneState.ERROR,
        last_seen=datetime.now(tz=UTC),
        exit_code=1,
        last_output_tail=None,
        start_command="bash launchers/cpsm-launcher-web-abcdef12.sh",
    )
    poller.last_snapshot = [status]
    poller.poll_complete.emit([status])
    window.show()
    qtbot.waitExposed(window)
    tabs = window.findChild(QTabWidget, "tabwidget_main")
    assert tabs is not None
    tabs.setCurrentWidget(window._active_sessions_tab)
    button = window._active_sessions_widget.findChild(QPushButton, "btn_reconnect_%7")
    assert button is not None
    assert button.isVisible()

    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)

    reconnect.assert_called_once_with(_WEB, pane_id="%7")


def _window_with_sidebar(qtbot: Any) -> tuple[MainWindow, MagicMock, Any]:
    """A window whose sidebar lists ``web``, and that row."""
    window = MainWindow(
        services=SimpleNamespace(session=MagicMock()), document=CpsmDocument(connections=[_WEB])
    )
    qtbot.addWidget(window)
    reconnect = MagicMock()
    window._reconnect_connection = reconnect  # type: ignore[method-assign]
    rows = QTreeWidgetItemIterator(window._session_list.tree)
    items = []
    while (item := rows.value()) is not None:
        if item.data(0, Qt.ItemDataRole.UserRole) == "web":
            items.append(item)
        rows += 1
    (row,) = items
    return window, reconnect, row


def test_sidebar_menu_reconnect_reaches_the_window(qtbot: Any) -> None:
    window, reconnect, row = _window_with_sidebar(qtbot)
    menus: list[Any] = []
    window._exec_menu = lambda menu, pos: menus.append(menu)  # type: ignore[method-assign]
    window._show_sidebar_item_menu(row, QPoint(0, 0))
    (menu,) = menus
    (action,) = [a for a in menu.actions() if a.objectName() == "action_ctx_reconnect_connection"]

    action.trigger()

    reconnect.assert_called_once_with(_WEB)


def test_sessions_menu_reconnect_reaches_the_window(qtbot: Any) -> None:
    window, reconnect, row = _window_with_sidebar(qtbot)
    window._session_list.tree.setCurrentItem(row)

    window.action_reconnect.trigger()

    reconnect.assert_called_once_with(_WEB)


def test_sessions_menu_offers_reconnect(qtbot: Any) -> None:
    window, _ = _window(qtbot)
    menu = window.menuBar().findChild(QMenu, "menu_sessions")
    assert menu is not None
    assert window.action_reconnect in menu.actions()


@pytest.mark.parametrize("where", ["screens-tab", "layout-editor"])
def test_no_screen_map_menu_in_the_app_offers_reconnect(
    qtbot: Any, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    shown: list[list[str]] = []

    def _record(menu: QMenu, *args: Any) -> None:
        shown.append([action.objectName() for action in menu.actions()])

    layout = ScreenLayout(
        id="layout",
        name="L",
        monitors=[
            Monitor(
                viewports=[
                    Viewport(
                        id="vp",
                        geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
                        panes=[Pane(connection_id="web")],
                    )
                ]
            )
        ],
    )
    owner: Any
    if where == "screens-tab":
        owner, _ = _window(qtbot)
        widget = owner._screen_map_widget
    else:
        owner = LayoutEditorDialog(
            document=CpsmDocument(connections=[_WEB]), layout=layout, is_new=False
        )
        qtbot.addWidget(owner)
        widget = owner._screen_map
    widget.set_layout(layout, [_MONITOR])
    (record,) = widget.pane_registry

    # The two places a menu can be shown from; QMenu.exec itself would block.
    # The view's handler is the widget's own menu, the one offering Reconnect.
    def _widgets_own(event: QContextMenuEvent) -> None:
        at = widget.view.mapToScene(event.pos())
        _record(widget.build_canvas_context_menu(at.x(), at.y()))

    monkeypatch.setattr(owner, "_exec_menu", _record)
    monkeypatch.setattr(widget.view, "context_menu_handler", _widgets_own)
    pos = widget.view.mapFromScene(
        record.scene_x + record.scene_w / 2, record.scene_y + record.scene_h / 2
    )
    viewport = widget.view.viewport()

    QApplication.sendEvent(
        viewport,
        QContextMenuEvent(QContextMenuEvent.Reason.Mouse, pos, viewport.mapToGlobal(pos)),
    )

    (actions,) = shown
    assert "screenmap_ctx_reconnect" not in actions, actions
