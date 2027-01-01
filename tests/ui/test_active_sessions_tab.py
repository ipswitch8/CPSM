# -*- coding: utf-8 -*-
"""The Active Sessions tab in a shown MainWindow: rows and their buttons."""

from __future__ import annotations

import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QDockWidget,
    QMessageBox,
    QPushButton,
    QTableView,
    QTabWidget,
)

from cpsm.data.schema import CpsmDocument, LocalShellConnection
from cpsm.platform import terminal_launcher
from cpsm.platform.base import Pane, Session
from cpsm.platform.process_runner import ProcessRunner
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.session_service import SessionService
from cpsm.ui.main_window import MainWindow
from cpsm.workers.status_poller import PaneState, PaneStatus
from tests.ui.active_sessions_view import usable_button

_WEB = LocalShellConnection(
    id="web", name="Web Server", launch_profile="local-shell", project_folder="work"
)
_COMMAND = "bash launchers/cpsm-launcher-web-abcdef12.sh"


class _Poller(QObject):
    poll_complete = Signal(list)
    state_changed = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.last_snapshot: list[PaneStatus] = []

    def poll(self, *statuses: PaneStatus) -> None:
        self.last_snapshot = list(statuses)
        self.poll_complete.emit(list(statuses))
        # Run what the poll scheduled for deletion, as the event loop would.
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _status(pane_id: str = "%7", command: str = _COMMAND, session: str = "cpsm-web") -> PaneStatus:
    return PaneStatus(
        pane_id=pane_id,
        session=session,
        state=PaneState.CONNECTED,
        last_seen=datetime.now(tz=UTC),
        exit_code=None,
        last_output_tail=None,
        start_command=command,
    )


@pytest.fixture()
def font_pt() -> float | None:
    """The application font size for the test; None leaves the default."""
    return None


@pytest.fixture()
def app_font(qapp: Any, font_pt: float | None) -> Any:
    before = qapp.font()
    if font_pt is not None:
        font = qapp.font()
        font.setPointSizeF(font_pt)
        qapp.setFont(font)
    yield
    qapp.setFont(before)


@pytest.fixture()
def web_name() -> str:
    return _WEB.name


@pytest.fixture()
def shown(qtbot: Any, app_font: None, web_name: str) -> tuple[MainWindow, _Poller, MagicMock]:
    """A shown window on the Active Sessions tab, with mocked services."""
    poller = _Poller()
    session = MagicMock()
    window = MainWindow(
        services=SimpleNamespace(status_poller=poller, session=session),
        document=CpsmDocument(connections=[_WEB.model_copy(update={"name": web_name})]),
    )
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    tabs = window.findChild(QTabWidget, "tabwidget_main")
    assert tabs is not None
    tabs.setCurrentIndex(
        next(i for i in range(tabs.count()) if tabs.tabText(i) == "Active Sessions")
    )
    return window, poller, session


def _button(window: MainWindow, name: str) -> QPushButton:
    button = window.findChild(QPushButton, name)
    assert button is not None, name
    return button


def _cell(window: MainWindow, column: str, row: int = 0) -> str:
    model = window._active_sessions_widget.model
    headers = [model.headerData(i, Qt.Orientation.Horizontal) for i in range(model.columnCount())]
    return str(model.data(model.index(row, headers.index(column))))


def test_selecting_the_tab_shows_the_table_and_buttons(shown: Any) -> None:
    window, poller, _ = shown
    poller.poll(_status())

    table = window.findChild(QTableView, "table_active_sessions")
    assert table is not None and table.isVisible()
    for name in ("btn_attach_%7", "btn_reconnect_%7", "btn_kill_%7"):
        assert usable_button(window, name).accessibleName()


def test_connections_and_groups_widgets_stay_hidden(shown: Any) -> None:
    window = shown[0]
    assert not window._connections_tab.isVisible()
    assert not window._groups_tab.isVisible()


def test_row_names_its_connection(shown: Any) -> None:
    window, poller, _ = shown
    poller.poll(_status())

    assert _cell(window, "Connection") == "Web Server"
    assert _cell(window, "Profile") == "$"


def test_buttons_still_work_after_a_second_poll(qtbot: Any, shown: Any) -> None:
    window, poller, _ = shown
    reconnect = MagicMock()
    window._reconnect_connection = reconnect  # type: ignore[method-assign]
    poller.poll(_status())
    poller.poll(_status())

    button = usable_button(window, "btn_reconnect_%7")
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)

    reconnect.assert_called_once_with(_WEB, pane_id="%7")


def test_row_follows_a_pane_to_another_session(shown: Any) -> None:
    window, poller, _ = shown
    poller.poll(_status())
    poller.poll(_status(session="cpsm-group-g-mon-0"))

    assert _cell(window, "tmux Target") == "cpsm-group-g-mon-0:%7"


@pytest.mark.parametrize(
    ("pane_id", "command", "offered"),
    [
        # A pane CPSM did not start.
        ("%7", "vim notes", {"attach"}),
        # A CPSM pane whose connection has been deleted.
        ("%7", "bash launchers/cpsm-launcher-gone-abcdef12.sh", {"attach", "kill"}),
        # A pane on a legacy server.
        ("%7~0", _COMMAND, {"attach", "reconnect"}),
    ],
)
def test_only_buttons_that_would_act_are_shown(
    shown: Any, pane_id: str, command: str, offered: set[str]
) -> None:
    window, poller, _ = shown
    poller.poll(_status(pane_id, command))

    visible = {
        action
        for action in ("attach", "reconnect", "kill")
        if _button(window, f"btn_{action}_{pane_id}").isVisible()
    }
    assert visible == offered


def test_placeholder_pane_gets_no_row(shown: Any) -> None:
    window, poller, _ = shown
    poller.poll(_status(command="bash launchers/cpsm-launcher-placeholder-vp1-abcdef12.sh"))

    assert window._active_sessions_widget.model.rowCount() == 0


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (("cpsm-web", True), "Opened a terminal on cpsm-web"),
        (("cpsm-web", False), "cpsm-web is already open in a terminal"),
        (None, "The pane of Web Server is no longer running"),
    ],
)
def test_attach_opens_the_rows_session(qtbot: Any, shown: Any, result: Any, message: str) -> None:
    window, poller, session = shown
    session.attach_pane.return_value = result
    poller.poll(_status(), _status("%8", "vim notes", "other"))
    button = usable_button(window, "btn_attach_%7")

    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)

    session.attach_pane.assert_called_once_with("%7", _COMMAND, "Web Server")
    assert window.statusBar().currentMessage() == message


def test_attach_failure_is_reported(
    qtbot: Any, shown: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, poller, session = shown
    session.attach_pane.side_effect = RuntimeError("no terminal")
    warning = MagicMock()
    monkeypatch.setattr(QMessageBox, "warning", warning)
    poller.poll(_status())

    qtbot.mouseClick(usable_button(window, "btn_attach_%7"), Qt.MouseButton.LeftButton)

    assert warning.call_args.args[1:] == ("Attach failed", "no terminal")


@pytest.mark.parametrize("confirm", [True, False])
def test_kill_asks_then_kills_only_that_pane(
    qtbot: Any, shown: Any, monkeypatch: pytest.MonkeyPatch, confirm: bool
) -> None:
    window, poller, session = shown
    buttons = QMessageBox.StandardButton
    question = MagicMock(return_value=buttons.Yes if confirm else buttons.No)
    monkeypatch.setattr(QMessageBox, "question", question)
    poller.poll(_status(), _status("%8"))
    button = usable_button(window, "btn_kill_%7")

    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)

    question.assert_called_once()
    assert question.call_args.args[4] == buttons.No  # the default
    assert "Web Server" in question.call_args.args[2]
    if confirm:
        session.kill_pane.assert_called_once_with("%7", _COMMAND)
    else:
        session.kill_pane.assert_not_called()
    session.kill_session.assert_not_called()


def test_kill_of_a_pane_already_gone_says_so(
    qtbot: Any, shown: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    window, poller, session = shown
    yes = QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", MagicMock(return_value=yes))
    session.kill_pane.return_value = False
    poller.poll(_status())

    qtbot.mouseClick(usable_button(window, "btn_kill_%7"), Qt.MouseButton.LeftButton)

    assert window.statusBar().currentMessage() == "The pane of Web Server is already gone"


def test_kill_failure_is_reported(qtbot: Any, shown: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    window, poller, session = shown
    yes = QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", MagicMock(return_value=yes))
    warning = MagicMock()
    monkeypatch.setattr(QMessageBox, "warning", warning)
    session.kill_pane.side_effect = RuntimeError("server gone")
    poller.poll(_status())

    qtbot.mouseClick(usable_button(window, "btn_kill_%7"), Qt.MouseButton.LeftButton)

    assert warning.call_args.args[1:] == ("Kill failed", "server gone")
    assert "Killed" not in window.statusBar().currentMessage()


def test_attach_with_no_usable_terminal_is_reported(
    qtbot: Any, shown: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    window, poller, _ = shown
    backend = MagicMock()
    backend.is_legacy.return_value = False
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
            start_command=_COMMAND,
        )
    ]
    backend.list_sessions.return_value = [
        Session(id="$0", name="cpsm-web", attached=False, created_at=datetime.now(tz=UTC))
    ]
    backend.attach_argv.return_value = ["tmux", "attach-session"]
    window._services.session = SessionService(
        config=MagicMock(),
        backend=backend,
        templates=MagicMock(),
        layout=MagicMock(),
        launcher_tmp_dir=tmp_path,
    )
    monkeypatch.setattr(terminal_launcher, "discover_launchers", list)
    warning = MagicMock()
    monkeypatch.setattr(QMessageBox, "warning", warning)
    poller.poll(_status())

    qtbot.mouseClick(usable_button(window, "btn_attach_%7"), Qt.MouseButton.LeftButton)

    assert warning.call_args.args[1:] == (
        "Attach failed",
        "No terminal could be opened for session 'cpsm-web'.",
    )
    assert "Opened" not in window.statusBar().currentMessage()


def test_started_is_when_the_pane_was_first_seen(shown: Any) -> None:
    window, poller, _ = shown
    first = datetime(2026, 1, 1, 10, 11, 12, tzinfo=UTC)
    poller.poll(replace(_status(), last_seen=first))
    started = _cell(window, "Started")
    assert started.endswith(":11:12"), started

    poller.poll(replace(_status(), last_seen=first.replace(minute=47, second=48)))

    assert _cell(window, "Started") == started


def test_launched_from_and_latency_are_empty(shown: Any) -> None:
    window, poller, _ = shown
    poller.poll(_status())

    assert _cell(window, "Launched From") == ""
    assert _cell(window, "Latency") == ""


def test_row_of_a_deleted_connection_shows_its_id(shown: Any) -> None:
    window, poller, _ = shown
    poller.poll(_status(command="bash launchers/cpsm-launcher-gone-abcdef12.sh"))

    assert _cell(window, "Connection") == "gone"
    assert _cell(window, "Profile") == "?"


def test_a_reused_pane_id_loses_the_earlier_name(shown: Any) -> None:
    window, poller, _ = shown
    poller.poll(_status())
    assert _cell(window, "Connection") == "Web Server"

    poller.poll(_status(command="vim notes"))

    assert _cell(window, "Connection") == "%7"
    assert _cell(window, "Profile") == "?"


def test_tabs_and_table_have_accessible_names(shown: Any) -> None:
    window = shown[0]
    tabs = window.findChild(QTabWidget, "tabwidget_main")
    table = window.findChild(QTableView, "table_active_sessions")
    assert tabs is not None and table is not None

    assert tabs.accessibleName() == "Main Tab Widget"
    assert tabs.tabBar().accessibleName() == "Main Tab Bar"
    assert tabs.currentWidget().accessibleName() == "Active Sessions Tab"
    assert table.accessibleName() == "Active Sessions Table"


def test_ctrl_number_keys_switch_tabs(qtbot: Any, shown: Any) -> None:
    window = shown[0]
    window.activateWindow()
    qtbot.waitUntil(window.isActiveWindow)
    tabs = window.findChild(QTabWidget, "tabwidget_main")
    assert tabs is not None

    for key, title in ((Qt.Key.Key_1, "Screens"), (Qt.Key.Key_2, "Active Sessions")):
        qtbot.keyClick(window, key, Qt.KeyboardModifier.ControlModifier)
        assert tabs.tabText(tabs.currentIndex()) == title


_LONG_NAME = "Web Server for the quarterly reporting and reconciliation jobs " * 3


@pytest.mark.parametrize("size", [(1280, 800), (1000, 600)], ids=["default", "narrow"])
@pytest.mark.parametrize(
    ("font_pt", "web_name"),
    [(None, _WEB.name), (None, _LONG_NAME), (16.0, _WEB.name), (16.0, _LONG_NAME)],
    ids=["short-name", "long-name", "16pt", "16pt-long-name"],
)
def test_every_button_can_be_clicked(
    shown: Any, size: tuple[int, int], font_pt: float | None, web_name: str
) -> None:
    window, poller, _ = shown
    window.resize(*size)
    poller.poll(_status(), _status("%8"))

    assert _cell(window, "Connection") == web_name
    for name in ("attach", "reconnect", "kill"):
        for pane_id in ("%7", "%8"):
            button = usable_button(window, f"btn_{name}_{pane_id}")
            if font_pt is not None:
                assert button.font().pointSizeF() == font_pt
    assert window.size().toTuple() == size  # nothing made the window bigger


@pytest.mark.parametrize("selected_first", [True, False], ids=["then-poll", "after-poll"])
@pytest.mark.parametrize("font_pt", [None, 16.0], ids=["default-font", "16pt"])
def test_a_long_inspector_value_leaves_the_buttons_room(
    shown: Any, font_pt: float | None, selected_first: bool
) -> None:
    window, poller, _ = shown
    window.resize(1000, 600)
    long_value = _WEB.model_copy(update={"notes": "a note that goes on and on " * 20})
    steps = [lambda: window._show_inspector_for(long_value), lambda: poller.poll(_status())]
    for step in steps if selected_first else reversed(steps):
        step()

    for name in ("attach", "reconnect", "kill"):
        usable_button(window, f"btn_{name}_%7")
    assert window.size().toTuple() == (1000, 600)


def test_the_inspector_still_widens_for_a_long_value(shown: Any) -> None:
    window = shown[0]
    dock = window.findChild(QDockWidget, "dock_inspector")
    assert dock is not None
    QCoreApplication.processEvents()
    before = dock.width()

    window._show_inspector_for(_WEB.model_copy(update={"notes": "long " * 200}))
    QCoreApplication.processEvents()

    assert dock.width() > before
    assert dock.width() >= 500


class _CutListing(ProcessRunner):
    """tmux cutting short the row of a pane CPSM did not start."""

    def run(self, argv: list[str], **kwargs: Any) -> Any:  # type: ignore[override]
        out = "tmux 3.4"
        if "list-panes" in argv:
            out = "s1|0|1|%1|1901|0|80|24|||--password=hunter2|mysql -phunter2|\n"
        return subprocess.CompletedProcess(list(argv), 0, out, "")


@pytest.mark.parametrize("button", ["attach", "kill"])
def test_a_cut_listing_shows_nothing_of_the_row_in_the_dialog(
    qtbot: Any,
    shown: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    button: str,
) -> None:
    window, poller, _ = shown
    backend = TmuxBackend(runner=_CutListing())
    backend._sleep = lambda _seconds: None
    window._services.session = SessionService(MagicMock(), backend, MagicMock(), MagicMock())
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, text: warnings.append(text))
    monkeypatch.setattr(QMessageBox, "question", lambda *_a: QMessageBox.StandardButton.Yes)
    poller.poll(_status())

    qtbot.mouseClick(usable_button(window, f"btn_{button}_%7"), Qt.MouseButton.LeftButton)

    (text,) = warnings
    assert "12 of 16 fields printed" in text
    assert "hunter2" not in text + caplog.text


def _drag_inspector(window: MainWindow, width: int) -> QDockWidget:
    dock = window.findChild(QDockWidget, "dock_inspector")
    assert dock is not None
    window.resizeDocks([dock], [width], Qt.Orientation.Horizontal)
    QCoreApplication.processEvents()
    assert dock.width() == width
    return dock


def _show(window: MainWindow, notes: str) -> None:
    window._show_inspector_for(_WEB.model_copy(update={"notes": notes}))
    QCoreApplication.processEvents()


def test_the_inspector_keeps_a_wider_width_the_user_dragged(shown: Any) -> None:
    window = shown[0]
    _show(window, "short")
    dock = _drag_inspector(window, 500)

    _show(window, "short")

    assert dock.width() == 500

    # Other values need another width, but less than the user gave.
    for notes in ("a note " * 8, "short"):
        _show(window, notes)
        assert dock.width() == 500


def test_the_inspector_keeps_a_narrower_width_until_more_is_needed(shown: Any) -> None:
    window = shown[0]
    _show(window, "a note " * 8)
    dock = _drag_inspector(window, 250)

    _show(window, "a note " * 8)
    assert dock.width() == 250

    _show(window, "a note " * 40)  # a longer value: the width needed changed
    assert dock.width() > 250


def test_a_button_a_row_gains_can_be_clicked(shown: Any) -> None:
    window, poller, _ = shown
    window.load_document(CpsmDocument(connections=[]))
    poller.poll(_status())
    usable_button(window, "btn_kill_%7")
    assert not _button(window, "btn_reconnect_%7").isVisible()

    window.load_document(CpsmDocument(connections=[_WEB]))
    poller.poll(_status())

    for name in ("attach", "reconnect", "kill"):
        usable_button(window, f"btn_{name}_%7")


def test_a_button_out_of_sight_does_not_pass_for_usable(shown: Any) -> None:
    window, poller, _ = shown
    window.resize(640, 400)
    poller.poll(_status())
    usable_button(window, "btn_kill_%7")
    table = window.findChild(QTableView, "table_active_sessions")
    assert table is not None
    scroll = table.horizontalScrollBar()
    assert scroll.maximum() > 0
    scroll.setValue(scroll.maximum())  # the buttons' column is the first

    assert _button(window, "btn_kill_%7").isVisible()
    with pytest.raises(AssertionError):
        usable_button(window, "btn_kill_%7")
