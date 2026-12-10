# -*- coding: utf-8 -*-
"""
tests/ui/test_layout_editor_accept_canvas.py

Accepting the Layouts-tab editor re-renders the canvas through ``load_document``
only (the stale ``_refresh_screen_map_tab`` follow-up was removed). These tests
cover the edge cases of that path: a NEW layout, no group selected / no groups
at all, and a layout no group owns. In each case nothing may raise, the layout
must be saved and listed on the Layouts tab, and the canvas must show what the
group-driven design dictates (the active group's layout, or the empty
"(no layout)" state).

All configs live in pytest ``tmp_path``; the real ~/.cpsm.yaml is never touched.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cpsm.data.repository import CpsmRepository
from cpsm.data.schema import (
    CpsmDocument,
    GeometryPct,
    Group,
    Monitor,
    Pane,
    ScreenLayout,
    Viewport,
)
from cpsm.ui.dialogs.layout_editor import LayoutEditorDialog
from cpsm.ui.main_window import MainWindow

from .test_group_member_removal_layout import _conn, _doc, _monitor_service


@pytest.fixture()
def config_path(tmp_path: Path) -> Path:
    return tmp_path / "test.cpsm.yaml"


def _new_layout(layout_id: str = "lay-new") -> ScreenLayout:
    vp = Viewport(
        id="vp-new",
        geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
        panes=[Pane(connection_id="conn-a")],
    )
    return ScreenLayout(
        id=layout_id,
        name="Brand New",
        monitors=[Monitor(identifier="mon-0", viewports=[vp])],
    )


def _make_win(qtbot, monkeypatch, doc: CpsmDocument, config_path: Path) -> MainWindow:
    monkeypatch.setattr(
        "cpsm.controllers.layout_controller.LayoutController.__init__",
        lambda self, **kwargs: None,
        raising=False,
    )
    repo = CpsmRepository()
    repo.save(doc, config_path)
    services = SimpleNamespace(
        config=MagicMock(),
        session=MagicMock(),
        layout=MagicMock(),
        templates=MagicMock(),
        repository=repo,
        key_service=MagicMock(),
        config_path=config_path,
        status_poller=MagicMock(),
        monitor_service=_monitor_service(),
    )
    win = MainWindow(services=services, document=doc)
    qtbot.addWidget(win)
    win.show()
    return win


def _accept_editor(monkeypatch, win: MainWindow, result: ScreenLayout, target) -> None:
    monkeypatch.setattr(
        LayoutEditorDialog, "exec", lambda self: LayoutEditorDialog.DialogCode.Accepted
    )
    monkeypatch.setattr(LayoutEditorDialog, "get_layout", lambda self: result)
    win._open_layout_editor(target)


def _layouts_tab_ids(win: MainWindow) -> list[str]:
    from PySide6.QtCore import Qt

    model = win._layouts_model
    return [model.item(i).data(Qt.ItemDataRole.UserRole) for i in range(model.rowCount())]


def _assert_canvas_follows_active_group(win: MainWindow) -> None:
    """The canvas shows the active group's layout, else the empty state."""
    shown = win._screen_map_widget._layout_data
    assert shown is not None
    gid = win._active_group_id()
    grp = win._find_group_by_id(gid) if gid else None
    if grp is not None and grp.default_layout_id:
        assert shown.id == grp.default_layout_id
    else:
        assert shown.id == "empty"
        assert shown.name == "(no layout)"


def _assert_saved_and_listed(win: MainWindow, config_path: Path, layout_id: str) -> None:
    assert layout_id in _layouts_tab_ids(win)
    assert layout_id in [sl.id for sl in win._document.screen_layouts]
    saved = CpsmRepository().load(config_path)
    assert layout_id in [sl.id for sl in saved.screen_layouts]


def test_accept_new_layout_with_active_group(qtbot, monkeypatch, config_path) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)
    combo = win._combo_screens_group
    combo.setCurrentIndex(combo.findData("grp-main"))
    win._refresh_screens_preview()

    _accept_editor(monkeypatch, win, _new_layout(), None)

    _assert_saved_and_listed(win, config_path, "lay-new")
    # The active group still drives the canvas; the new layout is not forced on it.
    assert win._active_group_id() == "grp-main"
    assert win._screen_map_widget._layout_data.id == "lay-shared"
    _assert_canvas_follows_active_group(win)


def test_accept_new_layout_with_no_groups_at_all(qtbot, monkeypatch, config_path) -> None:
    doc = CpsmDocument(connections=[_conn("conn-a")], groups=[], screen_layouts=[])
    win = _make_win(qtbot, monkeypatch, doc, config_path)
    assert win._active_group_id() is None

    _accept_editor(monkeypatch, win, _new_layout(), None)

    _assert_saved_and_listed(win, config_path, "lay-new")
    assert win._active_group_id() is None
    assert win._screen_map_widget._layout_data.id == "empty"
    _assert_canvas_follows_active_group(win)


def test_accept_edit_with_no_group_selected(qtbot, monkeypatch, config_path) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)
    win._combo_screens_group.setCurrentIndex(-1)
    assert win._active_group_id() is None
    edited = win._find_layout_by_id("lay-shared")
    renamed = edited.model_copy(deep=True, update={"name": "Renamed"})

    _accept_editor(monkeypatch, win, renamed, edited)

    _assert_saved_and_listed(win, config_path, "lay-shared")
    saved = CpsmRepository().load(config_path)
    assert next(sl for sl in saved.screen_layouts if sl.id == "lay-shared").name == "Renamed"
    _assert_canvas_follows_active_group(win)


def test_accept_edit_of_layout_no_group_owns(qtbot, monkeypatch, config_path) -> None:
    doc = _doc()
    doc.screen_layouts.append(_new_layout("lay-orphan"))
    win = _make_win(qtbot, monkeypatch, doc, config_path)
    combo = win._combo_screens_group
    combo.setCurrentIndex(combo.findData("grp-main"))
    win._refresh_screens_preview()
    orphan = win._find_layout_by_id("lay-orphan")
    assert all(g.default_layout_id != "lay-orphan" for g in win._document.groups)
    renamed = orphan.model_copy(deep=True, update={"name": "Orphan Renamed"})

    _accept_editor(monkeypatch, win, renamed, orphan)

    _assert_saved_and_listed(win, config_path, "lay-orphan")
    saved = CpsmRepository().load(config_path)
    assert next(s for s in saved.screen_layouts if s.id == "lay-orphan").name == "Orphan Renamed"
    # The canvas stays on the active group's layout, not the orphan.
    assert win._active_group_id() == "grp-main"
    assert win._screen_map_widget._layout_data.id == "lay-shared"
    _assert_canvas_follows_active_group(win)


def test_accept_new_layout_with_ownerless_group(qtbot, monkeypatch, config_path) -> None:
    """A group with no default layout gets one auto-created on load; the new
    unowned layout is still saved and listed and the canvas follows the group."""
    doc = CpsmDocument(
        connections=[_conn("conn-a")],
        groups=[Group(id="grp-x", name="X", members=["conn-a"])],
        screen_layouts=[],
    )
    win = _make_win(qtbot, monkeypatch, doc, config_path)

    _accept_editor(monkeypatch, win, _new_layout(), None)

    _assert_saved_and_listed(win, config_path, "lay-new")
    _assert_canvas_follows_active_group(win)
