# -*- coding: utf-8 -*-
"""Double-click opens a connection (as Launch does); groups and layouts still edit.

The double-clicks are real mouse events on the views, so the signal wiring and
Qt's own expand-on-double-click are both exercised.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QModelIndex, Qt
from PySide6.QtWidgets import QAbstractItemView, QMenu, QMessageBox, QTreeWidgetItem

from cpsm.data.schema import (
    CpsmDocument,
    Group,
    LocalShellConnection,
    Monitor,
    ScreenLayout,
)
from cpsm.services.discovery_service import DiscoveredSession
from cpsm.ui.main_window import MainWindow
from tests.services.test_session_service import _make_service, _mock_backend

# Every test stubs the editors: a real one is modal and would hang the run.
pytestmark = pytest.mark.usefixtures("editors")


@pytest.fixture()
def doc() -> CpsmDocument:
    conn = LocalShellConnection(
        id="dbl-conn", name="Dbl Conn", launch_profile="local-shell", project_folder="/opt/dbl"
    )
    return CpsmDocument(
        connections=[conn],
        groups=[Group(id="dbl-grp", name="Dbl Group", members=["dbl-conn"])],
        screen_layouts=[ScreenLayout(id="dbl-lay", name="Dbl Layout", monitors=[Monitor()])],
    )


@pytest.fixture()
def session() -> MagicMock:
    svc = MagicMock()
    svc.launch.return_value = SimpleNamespace(success=True, errors=[], already_running=False)
    return svc


@pytest.fixture()
def win(qtbot, doc: CpsmDocument, session: MagicMock) -> MainWindow:
    services = MagicMock()
    services.session = session
    services.discovery.find_for_connection.return_value = None
    services.discovery.find_outside_sessions.return_value = []
    services.monitor_service = None
    w = MainWindow(services=services, document=doc)
    qtbot.addWidget(w)
    w.resize(1200, 800)
    w.show()
    return w


@pytest.fixture()
def editors(win: MainWindow, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    opened: list[str] = []
    for kind in ("connection", "group", "layout"):
        monkeypatch.setattr(
            win, f"_open_{kind}_editor", lambda obj, *a, k=kind: opened.append(f"{k}:{obj.id}")
        )
    return opened


@pytest.fixture()
def menus(monkeypatch: pytest.MonkeyPatch) -> list[QMenu]:
    """Context menus are kept here instead of being shown (a shown one blocks).

    ``QMenu.exec`` cannot be patched on the Qt class, so main_window is given
    a subclass to build its menus from.
    """
    shown: list[QMenu] = []

    class _Menu(QMenu):
        def exec(self, *args: object) -> None:
            shown.append(self)

    monkeypatch.setattr("cpsm.ui.main_window.QMenu", _Menu)
    return shown


def _double_click(
    qtbot,
    view: QAbstractItemView,
    index: QModelIndex,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    pos = view.visualRect(index).center()
    assert view.indexAt(pos) == index, "row is not on screen"
    qtbot.mouseClick(view.viewport(), button, modifiers, pos=pos)
    qtbot.mouseDClick(view.viewport(), button, modifiers, pos=pos)


def _row(win: MainWindow, item_id: str) -> QTreeWidgetItem:
    tree = win._session_list.tree
    stack = [tree.invisibleRootItem()]
    while stack:
        item = stack.pop()
        if item.data(0, Qt.ItemDataRole.UserRole) == item_id:
            return item
        stack.extend(item.child(i) for i in range(item.childCount()))
    raise AssertionError(f"no sidebar row {item_id}")


def _double_click_sidebar(qtbot, win: MainWindow, item_id: str, *gesture) -> None:
    tree = win._session_list.tree
    _double_click(qtbot, tree, tree.indexFromItem(_row(win, item_id)), *gesture)


def _double_click_tab(qtbot, win: MainWindow, attr: str, *gesture) -> None:
    view = getattr(win, attr)
    page = view.parentWidget()
    win._tabs.setCurrentWidget(page) if win._tabs.indexOf(page) >= 0 else page.show()
    view.resize(600, 300)
    view.show()
    _double_click(qtbot, view, view.model().index(0, 0), *gesture)


def _double_click_connection(qtbot, win: MainWindow, view: str, *gesture) -> None:
    if view == "sidebar":
        _double_click_sidebar(qtbot, win, "dbl-conn", *gesture)
    else:
        _double_click_tab(qtbot, win, "_connections_tree", *gesture)


VIEWS = ["sidebar", "connections_tab"]


@pytest.mark.parametrize("view", VIEWS)
def test_connection_is_launched_and_not_edited(
    qtbot, win: MainWindow, session: MagicMock, editors: list[str], view: str
) -> None:
    _double_click_connection(qtbot, win, view)

    session.launch.assert_called_once_with(win._document, "dbl-conn")
    assert editors == []
    assert win.statusBar().currentMessage() == "Launched Dbl Conn"


@pytest.mark.parametrize("view", VIEWS)
@pytest.mark.parametrize("attached", [False, True])
def test_running_connection_is_not_started_again(
    qtbot, win: MainWindow, editors: list[str], view: str, attached: bool
) -> None:
    backend = _mock_backend()
    backend.list_sessions.return_value = [SimpleNamespace(name="cpsm-dbl-conn", attached=attached)]
    backend.list_panes.return_value = [
        SimpleNamespace(
            id="%0",
            session="cpsm-dbl-conn",
            dead=False,
            start_command="bash /tmp/cpsm-launcher-dbl-conn-abc123.sh",
        )
    ]
    service = _make_service(win._document, backend)
    service._spawn_terminal_for_session = MagicMock()  # type: ignore[method-assign]
    win._services.session = service

    _double_click_connection(qtbot, win, view)

    backend.new_session.assert_not_called()
    backend.respawn_pane.assert_not_called()
    assert service._spawn_terminal_for_session.call_count == (0 if attached else 1)
    assert win.statusBar().currentMessage() == "Dbl Conn is already running"
    assert editors == []


@pytest.mark.parametrize("view", VIEWS)
def test_launch_exception_is_reported(
    qtbot,
    win: MainWindow,
    monkeypatch: pytest.MonkeyPatch,
    view: str,
) -> None:
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, text, *a: shown.append(text))
    monkeypatch.setattr(
        win, "_ensure_auth_for_connection", MagicMock(side_effect=RuntimeError("boom"))
    )

    _double_click_connection(qtbot, win, view)

    assert shown == ["boom"]


@pytest.mark.parametrize(
    ("item_id", "expected"), [("dbl-grp", "group:dbl-grp"), ("dbl-lay", "layout:dbl-lay")]
)
def test_sidebar_group_and_layout_still_edit(
    qtbot, win: MainWindow, session: MagicMock, editors: list[str], item_id: str, expected: str
) -> None:
    if item_id == "dbl-lay":
        # The Layouts category is built but not shown, so there is no row to click.
        cat = win._session_list._cat_layouts
        win._on_sidebar_double_clicked(cat.child(0), 0)
    else:
        _double_click_sidebar(qtbot, win, item_id)

    assert editors == [expected]
    session.launch.assert_not_called()


@pytest.mark.parametrize(
    ("attr", "expected"),
    [("_groups_list", "group:dbl-grp"), ("_layouts_list", "layout:dbl-lay")],
)
def test_tab_group_and_layout_still_edit(
    qtbot, win: MainWindow, session: MagicMock, editors: list[str], attr: str, expected: str
) -> None:
    view = getattr(win, attr)
    view.doubleClicked.emit(view.model().index(0, 0))

    assert editors == [expected]
    session.launch.assert_not_called()


def test_connection_with_subrows_stays_expanded(qtbot, win: MainWindow, session: MagicMock) -> None:
    win._session_list.set_discovered_sessions(
        [
            DiscoveredSession(
                pid=4242,
                kind="claude-local",
                cmdline=("claude",),
                cwd="/opt/dbl",
                host=None,
                user=None,
                tty=None,
                suggested_connection_id="dbl-conn",
            )
        ]
    )
    row = _row(win, "dbl-conn")
    assert row.childCount() == 1
    assert row.isExpanded()
    win._services.discovery.find_for_connection.return_value = None

    _double_click_sidebar(qtbot, win, "dbl-conn")

    session.launch.assert_called_once()
    assert _row(win, "dbl-conn").isExpanded()
    # Other rows keep Qt's expand-on-double-click.
    assert win._session_list.tree.expandsOnDoubleClick()


_LEFT = Qt.MouseButton.LeftButton
_PLAIN = Qt.KeyboardModifier.NoModifier
_OTHER_GESTURES = {
    "ctrl": (_LEFT, Qt.KeyboardModifier.ControlModifier),
    "shift": (_LEFT, Qt.KeyboardModifier.ShiftModifier),
    "middle": (Qt.MouseButton.MiddleButton, _PLAIN),
    "right": (Qt.MouseButton.RightButton, _PLAIN),
}


@pytest.mark.parametrize("view", VIEWS)
@pytest.mark.parametrize("gesture", _OTHER_GESTURES)
def test_only_a_plain_left_double_click_launches(
    qtbot,
    win: MainWindow,
    session: MagicMock,
    editors: list[str],
    menus: list[QMenu],
    view: str,
    gesture: str,
) -> None:
    members = list(win._document.groups[0].members)

    _double_click_connection(qtbot, win, view, *_OTHER_GESTURES[gesture])

    session.launch.assert_not_called()
    assert editors == []
    assert win._document.groups[0].members == members

    # The refusal does not stick: the next plain double-click launches.
    _double_click_connection(qtbot, win, view, _LEFT, _PLAIN)
    session.launch.assert_called_once_with(win._document, "dbl-conn")


@pytest.mark.parametrize("view", VIEWS)
@pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Enter])
def test_keyboard_activation_does_nothing(
    qtbot, win: MainWindow, session: MagicMock, editors: list[str], view: str, key: Qt.Key
) -> None:
    if view == "sidebar":
        widget = win._session_list.tree
        widget.setCurrentItem(_row(win, "dbl-conn"))
    else:
        widget = win._connections_tree
        widget.parentWidget().show()
        widget.show()
        widget.setCurrentIndex(widget.model().index(0, 0))
    # The context menu's Edit action carries a Return shortcut: build one first.
    win._build_connection_menu(win._document.connections[0], "menu_probe")
    widget.setFocus()

    qtbot.keyClick(widget, key)

    session.launch.assert_not_called()
    assert editors == []


@pytest.mark.parametrize("view", VIEWS)
def test_context_menu_edit_opens_the_editor(
    win: MainWindow,
    session: MagicMock,
    editors: list[str],
    menus: list[QMenu],
    view: str,
) -> None:
    if view == "sidebar":
        widget = win._session_list.tree
        index = widget.indexFromItem(_row(win, "dbl-conn"))
    else:
        widget = win._connections_tree
        widget.parentWidget().show()
        widget.show()
        index = widget.model().index(0, 0)
    pos = widget.visualRect(index).center()
    assert widget.indexAt(pos) == index, "row is not on screen"

    widget.customContextMenuRequested.emit(pos)

    assert len(menus) == 1
    actions = [a for a in menus[0].actions() if a.objectName() == "action_ctx_edit_connection"]
    assert len(actions) == 1
    actions[0].trigger()
    assert editors == ["connection:dbl-conn"]
    session.launch.assert_not_called()
