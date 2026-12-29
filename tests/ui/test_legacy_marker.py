# -*- coding: utf-8 -*-
"""Pre-upgrade sessions are marked, not flagged; a memory warning can be cleared."""

from __future__ import annotations

from typing import Any

import pytest
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QGraphicsTextItem

from cpsm.data.schema import Group
from cpsm.ui.widgets.screen_map import ScreenMapWidget
from cpsm.workers.status_poller import PaneState
from tests.ui.test_oom_tile import _cause, _Health, _monitor, _status, _window
from tests.ui.test_screen_map_gestures import _make_layout, _make_pane, _make_viewport

_MARKER = "not isolated (started before upgrade)"
_CLEAR = "action_ctx_clear_memory_warning"


def _sidebar(window: Any) -> tuple[str, str]:
    window._refresh_sidebar_status_dots()
    item = next(iter(window._session_list.iter_leaf_items("category_cat_connections")))
    return item.text(0), item.toolTip(0)


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({}, "connected"),
        ({"attached": False}, "disconnected"),
        ({"state": PaneState.ERROR, "exit_code": 1}, "error"),
    ],
    ids=["connected", "detached", "error"],
)
def test_a_pre_upgrade_session_keeps_its_status_and_gets_the_marker(
    qapp, kwargs: dict[str, Any], status: str
) -> None:
    window = _window(_Health(), [_status(pane_id="%1~0", pre_upgrade=True, **kwargs)])

    text, tip = _sidebar(window)

    assert window._lookup_connection_status("web") == status
    assert tip == _MARKER and "ⓘ" in text and "🟡" not in text
    window.close()


def test_an_isolated_session_has_no_marker(qapp) -> None:
    window = _window(_Health(), [_status()])

    text, tip = _sidebar(window)

    assert tip == "" and "ⓘ" not in text
    window.close()


def test_the_tile_shows_the_marker_without_the_dropped_colour(qapp) -> None:
    layout = _make_layout(viewports=[_make_viewport(panes=[_make_pane("web")])])
    widget = ScreenMapWidget(
        status_lookup=lambda _cid: "connected", note_lookup=lambda _cid: _MARKER
    )
    widget.set_layout(layout, [_monitor()])
    items = widget.scene.items()

    assert _MARKER in [i.toPlainText() for i in items if isinstance(i, QGraphicsTextItem)]
    assert any(i.toolTip() == _MARKER for i in items)
    widget.deleteLater()


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({"unisolated": True}, "dropped"),
        ({"state": PaneState.ERROR, "exit_code": 1}, "error"),
        ({"state": PaneState.ERROR, "exit_code": 137}, "oom"),
        ({"state": PaneState.ERROR, "exit_code": None}, "oom"),
        ({}, "oom"),
    ],
    ids=["dropped", "error", "the-kill", "signalled", "survivor"],
)
def test_a_newer_problem_wins_over_the_memory_warning(
    qapp, kwargs: dict[str, Any], status: str
) -> None:
    window = _window(_Health(_cause()), [_status(**kwargs)])

    assert window._lookup_connection_status("web") == status
    assert _sidebar(window)[1] == "Killed for memory"
    window.close()


def _clear_action(window: Any) -> QAction | None:
    menu = window._build_connection_menu(window._find_connection_by_id("web"), "menu_t")
    return next((a for a in menu.actions() if a.objectName() == _CLEAR), None)


class _Dismissable(_Health):
    def __init__(self, cause: Any = None) -> None:
        super().__init__(cause)
        self.dismissed: list[str] = []

    def dismiss(self, connection_id: str) -> None:
        self.dismissed.append(connection_id)
        self.current = None


def test_the_menu_clears_the_warning_without_touching_the_session(qapp) -> None:
    health = _Dismissable(_cause())
    window = _window(health, [_status()])
    action = _clear_action(window)

    assert action is not None and action.text() == "Clear memory warning"
    action.trigger()

    assert health.dismissed == ["web"]
    assert window._lookup_connection_status("web") == "connected"
    assert _clear_action(window) is None
    window.close()


@pytest.mark.parametrize("warned", [True, False])
def test_the_tile_menu_offers_it_only_with_a_warning(
    qapp, monkeypatch: pytest.MonkeyPatch, warned: bool
) -> None:
    from types import SimpleNamespace

    from cpsm.ui.widgets import screen_map_context_menu

    health = _Dismissable(_cause() if warned else None)
    window = _window(health, [_status()])
    viewport = SimpleNamespace(panes=[_make_pane("web")])
    monkeypatch.setattr(screen_map_context_menu, "hit_test", lambda *a: (object(), viewport, 0))
    shown: list[str] = []
    monkeypatch.setattr(
        window, "_exec_menu", lambda menu, pos: shown.extend(a.objectName() for a in menu.actions())
    )
    from PySide6.QtCore import QPoint

    window._on_screens_canvas_context_menu(QPoint(5, 5))

    assert (_CLEAR in shown) is warned
    window.close()


@pytest.mark.parametrize(
    ("signal", "status"), [(15, "error"), (11, "error"), (9, "oom")], ids=["term", "segv", "kill"]
)
def test_only_a_sigkill_death_is_taken_for_the_memory_kill(qapp, signal: int, status: str) -> None:
    dead = _status(state=PaneState.ERROR, exit_code=None, exit_signal=signal)
    window = _window(_Health(_cause()), [dead])

    assert window._lookup_connection_status("web") == status
    window.close()


@pytest.mark.parametrize("first", [15, 9], ids=["other-first", "kill-first"])
@pytest.mark.parametrize("slots", [False, True], ids=["own-session", "layout-slots"])
def test_another_death_among_the_panes_wins_over_the_kill(qapp, first: int, slots: bool) -> None:
    second = 24 - first  # one SIGKILL and one SIGTERM
    panes = [
        _status(
            pane_id=f"%{i}",
            session=f"cpsm-group-grp-mon-{i}" if slots else f"cpsm-web{i}",
            state=PaneState.ERROR,
            exit_code=None,
            exit_signal=signal,
        )
        for i, signal in enumerate((first, second))
    ]
    window = _window(_Health(_cause()), panes)
    if slots:
        layout = _make_layout(viewports=[_make_viewport(panes=[_make_pane("web")])])
        monitor = layout.monitors[0]
        layout = layout.model_copy(update={"monitors": [monitor, monitor]})
        window._document = window._document.model_copy(
            update={
                "screen_layouts": [layout],
                "groups": [Group(id="grp", name="G", members=["web"], default_layout_id=layout.id)],
            }
        )

    assert window._lookup_connection_status("web") == "error"
    window.close()


def test_the_main_windows_tile_shows_the_marker_and_the_memory_note(qapp) -> None:
    pane = _status(pane_id="%1~0", pre_upgrade=True)
    window = _window(_Health(_cause()), [pane])
    widget = window._screen_map_widget
    layout = _make_layout(viewports=[_make_viewport(panes=[_make_pane("web")])])

    widget.set_layout(layout, [_monitor()])

    items = widget.scene.items()
    texts = [i.toPlainText() for i in items if isinstance(i, QGraphicsTextItem)]
    assert _MARKER in texts
    assert f"Killed for memory\n{_MARKER}" in [i.toolTip() for i in items]
    window.close()
