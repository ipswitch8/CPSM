# -*- coding: utf-8 -*-
"""
tests/ui/test_group_member_removal_layout.py

Removing a connection from a group must also remove its pane from the
group's default layout, in the document, in the saved config, and on the
Screens canvas. Both removal paths are covered: the group editor (edit) and
the sidebar context-menu ``_remove_connections_from_group``.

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
    ClaudeLocalConnection,
    CpsmDocument,
    GeometryPct,
    Group,
    Monitor,
    Pane,
    ScreenLayout,
    Split,
    Viewport,
    _flatten_split_tree_leaves,
)
from cpsm.services.monitor_service import MonitorInfo
from cpsm.ui.dialogs.group_editor import GroupEditorDialog
from cpsm.ui.main_window import MainWindow

CONN_IDS = ["conn-a", "conn-b", "conn-c", "conn-d"]


def _conn(cid: str) -> ClaudeLocalConnection:
    return ClaudeLocalConnection(
        id=cid,
        name=cid.upper(),
        launch_profile="claude-local",
        project_folder=f"~/{cid}",
        claude_options="--resume",
    )


def _monitor_service() -> MagicMock:
    """One live monitor matching the layout's ``mon-0`` so panes really render."""
    mon = MonitorInfo(
        identifier="mon-0",
        name="Test",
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
    svc = MagicMock()
    svc.snapshot.return_value = [mon]
    return svc


def _layout() -> ScreenLayout:
    """One monitor, two viewports. vp-left holds a nested split of a/b/c,
    vp-right holds the single pane d."""
    nested = Split(
        direction="h",
        children=[
            Pane(connection_id="conn-a"),
            Split(
                direction="v",
                children=[Pane(connection_id="conn-b"), Pane(connection_id="conn-c")],
            ),
        ],
    )
    vp_left = Viewport(
        id="vp-left",
        geometry_pct=GeometryPct(x=0, y=0, w=50, h=100),
        split_tree=nested,
    )
    vp_right = Viewport(
        id="vp-right",
        geometry_pct=GeometryPct(x=50, y=0, w=50, h=100),
        panes=[Pane(connection_id="conn-d")],
    )
    return ScreenLayout(
        id="lay-shared",
        name="Shared",
        monitors=[Monitor(identifier="mon-0", viewports=[vp_left, vp_right])],
    )


def _doc(other_members: list[str] | None = None) -> CpsmDocument:
    groups = [
        Group(
            id="grp-main",
            name="Main",
            members=list(CONN_IDS),
            default_layout_id="lay-shared",
        )
    ]
    if other_members is not None:
        groups.append(
            Group(
                id="grp-other",
                name="Other",
                members=other_members,
                default_layout_id="lay-shared",
            )
        )
    return CpsmDocument(
        connections=[_conn(c) for c in CONN_IDS],
        groups=groups,
        screen_layouts=[_layout()],
    )


def _leaf_ids(layout: ScreenLayout) -> list[str | None]:
    return [p.connection_id for m in layout.monitors for v in m.viewports for p in v.panes]


def _assert_tree_consistent(layout: ScreenLayout) -> None:
    def walk(node: Pane | Split) -> None:
        if isinstance(node, Split):
            assert len(node.children) >= 2, "single-child Split left behind"
            for child in node.children:
                walk(child)

    for mon in layout.monitors:
        for vp in mon.viewports:
            if vp.split_tree is None:
                assert vp.panes == []
                continue
            walk(vp.split_tree)
            tree_leaves = _flatten_split_tree_leaves(vp.split_tree)
            assert [id(p) for p in vp.panes] == [id(p) for p in tree_leaves]


def _canvas_ids(win: MainWindow) -> list[str | None]:
    sm = win._screen_map_widget
    assert sm._layout_data is not None
    return _leaf_ids(sm._layout_data)


@pytest.fixture()
def config_path(tmp_path: Path) -> Path:
    return tmp_path / "test.cpsm.yaml"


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
    # Show the group's layout on the canvas BEFORE the edit so a stale
    # canvas would be observable afterwards.
    combo = win._combo_screens_group
    combo.setCurrentIndex(combo.findData("grp-main"))
    win._refresh_screens_preview()
    assert "conn-b" in _canvas_ids(win)
    assert "conn-b" in [r.connection_id for r in win._screen_map_widget._pane_registry]
    return win


def _reloaded_layout(config_path: Path) -> ScreenLayout:
    doc = CpsmRepository().load(config_path)
    return next(sl for sl in doc.screen_layouts if sl.id == "lay-shared")


def _edit_group_members(monkeypatch, win: MainWindow, members: list[str]) -> None:
    grp = win._find_group_by_id("grp-main")
    data = grp.model_dump(mode="python")
    data["members"] = members
    monkeypatch.setattr(
        GroupEditorDialog, "exec", lambda self: GroupEditorDialog.DialogCode.Accepted
    )
    monkeypatch.setattr(GroupEditorDialog, "get_group_data", lambda self: data)
    win._open_group_editor(grp)


# ---------------------------------------------------------------------------
# Group editor (edit) path
# ---------------------------------------------------------------------------


def test_group_editor_removal_drops_pane_everywhere(qtbot, monkeypatch, config_path) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)

    _edit_group_members(monkeypatch, win, ["conn-a", "conn-c", "conn-d"])

    layout = win._find_layout_by_id("lay-shared")
    assert "conn-b" not in _leaf_ids(layout)
    assert sorted(_leaf_ids(layout)) == ["conn-a", "conn-c", "conn-d"]
    assert "conn-b" not in _leaf_ids(_reloaded_layout(config_path))
    assert "conn-b" not in _canvas_ids(win)
    rendered = [r.connection_id for r in win._screen_map_widget._pane_registry]
    assert "conn-b" not in rendered
    assert "conn-a" in rendered


def test_group_editor_removal_keeps_split_tree_consistent(qtbot, monkeypatch, config_path) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)

    # b and c share the nested vertical Split; removing b must collapse it.
    _edit_group_members(monkeypatch, win, ["conn-a", "conn-c", "conn-d"])

    layout = win._find_layout_by_id("lay-shared")
    _assert_tree_consistent(layout)
    _assert_tree_consistent(_reloaded_layout(config_path))
    left = layout.monitors[0].viewports[0]
    assert isinstance(left.split_tree, Split)
    assert all(isinstance(c, Pane) for c in left.split_tree.children)


# ---------------------------------------------------------------------------
# Context-menu path
# ---------------------------------------------------------------------------


def test_context_menu_removal_drops_pane_everywhere(qtbot, monkeypatch, config_path) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)

    win._remove_connections_from_group(["conn-b"], "grp-main")

    layout = win._find_layout_by_id("lay-shared")
    assert "conn-b" not in _leaf_ids(layout)
    assert "conn-b" not in _leaf_ids(_reloaded_layout(config_path))
    assert "conn-b" not in _canvas_ids(win)
    _assert_tree_consistent(layout)
    _assert_tree_consistent(_reloaded_layout(config_path))


def test_context_menu_removal_of_several_members(qtbot, monkeypatch, config_path) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)

    win._remove_connections_from_group(["conn-b", "conn-c"], "grp-main")

    layout = win._find_layout_by_id("lay-shared")
    assert sorted(_leaf_ids(layout)) == ["conn-a", "conn-d"]
    _assert_tree_consistent(layout)
    # Only a single leaf is left in the left viewport: the Split collapsed.
    assert isinstance(layout.monitors[0].viewports[0].split_tree, Pane)
    assert sorted(_canvas_ids(win)) == ["conn-a", "conn-d"]


# ---------------------------------------------------------------------------
# Shared-layout guard
# ---------------------------------------------------------------------------


def test_shared_layout_pane_kept_when_other_group_still_member(
    qtbot, monkeypatch, config_path
) -> None:
    # grp-other shares lay-shared and still has conn-b; conn-c is only in grp-main.
    win = _make_win(qtbot, monkeypatch, _doc(other_members=["conn-b"]), config_path)

    win._remove_connections_from_group(["conn-b", "conn-c"], "grp-main")

    layout = win._find_layout_by_id("lay-shared")
    ids = _leaf_ids(layout)
    assert "conn-b" in ids, "pane still needed by grp-other must survive"
    assert "conn-c" not in ids
    assert "conn-b" in _leaf_ids(_reloaded_layout(config_path))
    _assert_tree_consistent(layout)


def test_shared_layout_guard_applies_to_group_editor_path(qtbot, monkeypatch, config_path) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(other_members=["conn-b"]), config_path)

    _edit_group_members(monkeypatch, win, ["conn-a", "conn-d"])

    ids = _leaf_ids(win._find_layout_by_id("lay-shared"))
    assert "conn-b" in ids
    assert "conn-c" not in ids


# ---------------------------------------------------------------------------
# Empty viewport is kept and still validates / saves / reloads / renders
# ---------------------------------------------------------------------------


def test_emptied_viewport_is_kept_saved_reloaded_and_rendered(
    qtbot, monkeypatch, config_path
) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)

    win._remove_connections_from_group(["conn-d"], "grp-main")

    layout = win._find_layout_by_id("lay-shared")
    right = next(v for m in layout.monitors for v in m.viewports if v.id == "vp-right")
    assert right.panes == []
    assert right.split_tree is None
    # The model still validates after the mutation.
    ScreenLayout.model_validate(layout.model_dump(mode="python"))
    # Saved and reloaded: the empty viewport is still there.
    reloaded = _reloaded_layout(config_path)
    assert [v.id for m in reloaded.monitors for v in m.viewports] == ["vp-left", "vp-right"]
    # The canvas renders without error and does not show conn-d.
    assert "conn-d" not in _canvas_ids(win)
    win._screen_map_widget.set_layout(reloaded, win._query_live_monitors())
    assert "conn-a" in [r.connection_id for r in win._screen_map_widget._pane_registry]
    assert "conn-d" not in [r.connection_id for r in win._screen_map_widget._pane_registry]
