# -*- coding: utf-8 -*-
"""
tests/ui/test_screen_map_canvas_group_sync.py

Screens-canvas actions must keep the active group's membership and its default
screen layout in sync: no duplicate placements, the canvas keeps showing the
active group's layout, and every change is saved.

All configs live in pytest ``tmp_path``; the real ~/.cpsm.yaml is never touched.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
from types import SimpleNamespace

import pytest

from cpsm.data.repository import CpsmRepository
from cpsm.data.schema import CpsmDocument, Group
from cpsm.ui.dialogs.layout_editor import LayoutEditorDialog
from cpsm.ui.main_window import MainWindow

from .test_connection_delete_cleanup import _second_layout
from .test_group_member_removal_layout import (
    CONN_IDS,
    _assert_tree_consistent,
    _canvas_ids,
    _conn,
    _layout,
    _leaf_ids,
    _make_win,
    _reloaded_layout,
)


@pytest.fixture()
def config_path(tmp_path: Path) -> Path:
    return tmp_path / "test.cpsm.yaml"


def _doc(main_members: list[str] | None = None) -> CpsmDocument:
    return CpsmDocument(
        connections=[_conn(c) for c in CONN_IDS],
        groups=[
            Group(
                id="grp-main",
                name="Main",
                members=list(main_members if main_members is not None else CONN_IDS),
                default_layout_id="lay-shared",
            ),
            Group(
                id="grp-two",
                name="Two",
                members=["conn-b", "conn-d"],
                default_layout_id="lay-two",
            ),
        ],
        screen_layouts=[_layout(), _second_layout()],
    )


def _assert_no_duplicates(ids: list[str | None]) -> None:
    placed = [i for i in ids if i is not None]
    assert len(placed) == len(set(placed)), f"duplicate placements: {placed}"


def test_edge_drop_on_pane_already_holding_connection_does_not_duplicate(
    qtbot, monkeypatch, config_path
) -> None:
    """Dropping conn-a on the edge of the pane that already holds conn-a used
    to split it into two conn-a panes in one viewport (an invalid layout)."""
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)

    win._on_screen_map_drop_connection("conn-a", "__pane_0", "right", 0)

    layout = win._find_layout_by_id("lay-shared")
    _assert_no_duplicates(_leaf_ids(layout))
    assert sorted(i for i in _leaf_ids(layout) if i) == ["conn-a", "conn-b", "conn-c", "conn-d"]
    _assert_tree_consistent(layout)
    # The saved file must still load (Viewport rejects duplicate connection_ids).
    reloaded = _reloaded_layout(config_path)
    _assert_no_duplicates(_leaf_ids(reloaded))
    _assert_no_duplicates(_canvas_ids(win))


def test_canvas_keeps_active_group_layout_after_layout_editor_accept(
    qtbot, monkeypatch, config_path
) -> None:
    """Accepting the Layouts-tab editor re-rendered the canvas from the hidden
    legacy layout combo (screen_layouts[0]) instead of the active group's
    layout, so later drops mutated a layout the active group does not own."""
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)
    combo = win._combo_screens_group
    combo.setCurrentIndex(combo.findData("grp-two"))
    win._refresh_screens_preview()
    assert win._screen_map_widget._layout_data.id == "lay-two"

    edited = win._find_layout_by_id("lay-shared")
    monkeypatch.setattr(
        LayoutEditorDialog, "exec", lambda self: LayoutEditorDialog.DialogCode.Accepted
    )
    monkeypatch.setattr(LayoutEditorDialog, "get_layout", lambda self: edited.model_copy(deep=True))
    win._open_layout_editor(edited)

    assert win._active_group_id() == "grp-two"
    assert win._screen_map_widget._layout_data.id == "lay-two"

    # A drop now lands in grp-two's own layout, not lay-shared.
    shared_before = _leaf_ids(win._find_layout_by_id("lay-shared"))
    win._on_screen_map_drop_connection("conn-a", "__pane_0", "center", 0)
    assert _leaf_ids(win._find_layout_by_id("lay-shared")) == shared_before
    assert "conn-a" in _leaf_ids(win._find_layout_by_id("lay-two"))
    assert "conn-a" in win._find_group_by_id("grp-two").members


def _go_live(win: MainWindow, snapshot_conn_ids: list[str | None]) -> None:
    """Switch to Live and render the canvas through the real live path.

    The status poller reports *snapshot_conn_ids* in that order, so the canvas
    serials (``__pane_N``) come from ``_synthesize_live_layout`` and not from
    the group's document layout.
    """
    win._layout_controller = None  # document-side mutation only
    win._services.status_poller.last_snapshot = [
        SimpleNamespace(connection_id=c) for c in snapshot_conn_ids
    ]
    win._radio_screens_live.setChecked(True)  # fires _refresh_screens_live
    assert win._screen_map_widget._layout_data.id == "live-layout"
    assert [r.connection_id for r in win._screen_map_widget._pane_registry] == snapshot_conn_ids


def _pane_id_for(win: MainWindow, connection_id: str | None) -> str:
    return next(
        r.pane_id for r in win._screen_map_widget._pane_registry if r.connection_id == connection_id
    )


def test_live_mode_drop_adds_member_and_does_not_duplicate(qtbot, monkeypatch, config_path) -> None:
    """Live-mode drops must resolve the target through the layout the canvas
    actually shows (synthesized, in poller order), not the group layout's
    serials. Document order is a, b, c, d; the live canvas order is d, c, b, so
    ``__pane_0`` is conn-d on the canvas but conn-a in the document."""
    win = _make_win(
        qtbot, monkeypatch, _doc(main_members=["conn-b", "conn-c", "conn-d"]), config_path
    )
    _go_live(win, ["conn-d", "conn-c", "conn-b"])
    assert _pane_id_for(win, "conn-d") == "__pane_0"

    # conn-a is not a member of grp-main. Drop it on the live pane showing conn-d.
    win._on_screen_map_drop_connection("conn-a", "__pane_0", "center", 0)

    layout = win._find_layout_by_id("lay-shared")
    ids = _leaf_ids(layout)
    _assert_no_duplicates(ids)
    # conn-d's document pane was the one replaced; conn-a moved there.
    assert "conn-d" not in ids
    assert ids.count("conn-a") == 1
    assert sorted(i for i in ids if i) == ["conn-a", "conn-b", "conn-c"]
    vp_right = next(v for m in layout.monitors for v in m.viewports if v.id == "vp-right")
    assert [p.connection_id for p in vp_right.panes] == ["conn-a"]
    assert "conn-a" in win._find_group_by_id("grp-main").members
    reloaded_doc = CpsmRepository().load(config_path)
    assert "conn-a" in next(g for g in reloaded_doc.groups if g.id == "grp-main").members
    reloaded = _reloaded_layout(config_path)
    _assert_no_duplicates(_leaf_ids(reloaded))
    assert _leaf_ids(reloaded) == ids
    _assert_tree_consistent(layout)
    # The Live canvas is session-driven and keeps rendering the synthesized layout.
    assert win._screen_map_widget._layout_data.id == "live-layout"


@pytest.mark.parametrize("target", ["conn-x", None], ids=["session-not-in-layout", "empty-slot"])
def test_live_mode_drop_without_document_match_leaves_layout_unchanged(
    qtbot, monkeypatch, config_path, target
) -> None:
    """A live pane that maps to no document pane (an unknown session, or an empty
    slot) must not edit the document layout, dedupe, or join the group."""
    win = _make_win(
        qtbot, monkeypatch, _doc(main_members=["conn-b", "conn-c", "conn-d"]), config_path
    )
    layout_before = win._find_layout_by_id("lay-shared").model_dump(mode="python")
    members_before = _members(win)
    saved_before = config_path.read_text(encoding="utf-8")
    _go_live(win, [target, "conn-b"])

    win._on_screen_map_drop_connection("conn-a", "__pane_0", "center", 0)

    assert win._find_layout_by_id("lay-shared").model_dump(mode="python") == layout_before
    assert _members(win) == members_before
    assert "conn-a" not in _members(win)
    assert config_path.read_text(encoding="utf-8") == saved_before


# ---------------------------------------------------------------------------
# Invariant coverage for the handlers that were audited and found correct.
# ---------------------------------------------------------------------------


def _members(win: MainWindow, gid: str = "grp-main") -> list[str]:
    return list(win._find_group_by_id(gid).members)


def _saved_members(config_path: Path, gid: str = "grp-main") -> list[str]:
    doc = CpsmRepository().load(config_path)
    return list(next(g for g in doc.groups if g.id == gid).members)


def _check_saved_and_drawn(win: MainWindow, config_path: Path) -> None:
    layout = win._find_layout_by_id("lay-shared")
    _assert_no_duplicates(_leaf_ids(layout))
    _assert_tree_consistent(layout)
    reloaded = _reloaded_layout(config_path)
    assert _leaf_ids(reloaded) == _leaf_ids(layout)
    _assert_tree_consistent(reloaded)
    assert _canvas_ids(win) == _leaf_ids(layout)
    rendered = sorted(r.connection_id for r in win._screen_map_widget._pane_registry if r)
    assert rendered == sorted(i for i in _leaf_ids(layout) if i)


@pytest.mark.parametrize("zone", ["center", "left", "bottom"])
def test_drop_connection_non_member_joins_group_and_moves_not_copies(
    qtbot, monkeypatch, config_path, zone
) -> None:
    members = ["conn-a", "conn-b", "conn-c"]  # conn-d placed in vp-right but not a member
    win = _make_win(qtbot, monkeypatch, _doc(main_members=members), config_path)

    # Drop conn-d (already placed in vp-right) onto conn-a's pane: a MOVE.
    win._on_screen_map_drop_connection("conn-d", "__pane_0", zone, 0)

    assert "conn-d" in _members(win)
    assert "conn-d" in _saved_members(config_path)
    assert _leaf_ids(win._find_layout_by_id("lay-shared")).count("conn-d") == 1
    _check_saved_and_drawn(win, config_path)


def test_drop_connection_on_viewport_joins_group_moves_and_saves(
    qtbot, monkeypatch, config_path
) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(main_members=["conn-a", "conn-b"]), config_path)

    # conn-c is placed in vp-left's nested split; drop it on vp-right.
    win._on_screen_map_drop_connection_on_viewport("conn-c", "vp-right", 0)

    assert "conn-c" in _members(win)
    assert "conn-c" in _saved_members(config_path)
    layout = win._find_layout_by_id("lay-shared")
    vp_right = next(v for m in layout.monitors for v in m.viewports if v.id == "vp-right")
    assert [p.connection_id for p in vp_right.panes] == ["conn-d", "conn-c"]
    assert _leaf_ids(layout).count("conn-c") == 1
    _check_saved_and_drawn(win, config_path)


@pytest.mark.parametrize("zone", ["center", "right", "top"])
def test_drop_pane_keeps_members_and_tree_consistent(qtbot, monkeypatch, config_path, zone) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)
    members_before = _members(win)

    # conn-d (vp-right, __pane_3) onto conn-b (nested split, __pane_1).
    win._on_screen_map_drop_pane("__pane_3", "__pane_1", zone, 0)

    assert _members(win) == members_before
    assert _saved_members(config_path) == members_before
    ids = _leaf_ids(win._find_layout_by_id("lay-shared"))
    if zone == "center":
        assert "conn-b" not in ids  # dst's connection is displaced, still a member
        assert "conn-b" in _members(win)
    else:
        assert sorted(i for i in ids if i) == sorted(CONN_IDS)
    assert "conn-d" in ids
    _check_saved_and_drawn(win, config_path)


def test_drop_pane_on_viewport_moves_pane_and_keeps_tree_consistent(
    qtbot, monkeypatch, config_path
) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)

    # conn-a (__pane_0) onto vp-right.
    win._on_screen_map_drop_pane_on_viewport("__pane_0", "vp-right", 0)

    layout = win._find_layout_by_id("lay-shared")
    vp_right = next(v for m in layout.monitors for v in m.viewports if v.id == "vp-right")
    assert [p.connection_id for p in vp_right.panes] == ["conn-d", "conn-a"]
    assert sorted(i for i in _leaf_ids(layout) if i) == sorted(CONN_IDS)
    assert _members(win) == CONN_IDS
    _check_saved_and_drawn(win, config_path)


def test_remove_ghost_monitor_drops_its_panes_but_keeps_members(
    qtbot, monkeypatch, config_path
) -> None:
    from cpsm.data.schema import GeometryPct, Monitor, Pane, Viewport

    doc = _doc()
    ghost_vp = Viewport(
        id="vp-ghost",
        geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
        panes=[Pane(connection_id="conn-x")],
    )
    layout = doc.screen_layouts[0]
    layout.monitors.append(Monitor(identifier="mon-gone", viewports=[ghost_vp]))
    doc.connections.append(_conn("conn-x"))
    doc.groups[0] = doc.groups[0].model_copy(update={"members": [*CONN_IDS, "conn-x"]})
    win = _make_win(qtbot, monkeypatch, doc, config_path)
    assert "conn-x" in _canvas_ids(win)

    win._on_screen_map_remove_disconnected_monitor("mon-gone")

    assert "conn-x" not in _leaf_ids(win._find_layout_by_id("lay-shared"))
    assert "conn-x" in _members(win)  # unplaced member is a normal state
    assert "conn-x" in _saved_members(config_path)
    assert [m.identifier for m in _reloaded_layout(config_path).monitors] == ["mon-0"]
    assert "conn-x" not in _canvas_ids(win)
    _check_saved_and_drawn(win, config_path)


def test_layout_reconciled_persists_without_touching_panes_or_members(
    qtbot, monkeypatch, config_path
) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)
    grown = win._find_layout_by_id("lay-shared").model_copy(deep=True)
    from cpsm.data.schema import GeometryPct, Monitor, Viewport

    grown.monitors.append(
        Monitor(
            identifier="mon-new",
            viewports=[Viewport(id="vp-new", geometry_pct=GeometryPct(x=0, y=0, w=100, h=100))],
        )
    )

    win._on_screen_map_layout_reconciled(grown)

    saved = _reloaded_layout(config_path)
    assert [m.identifier for m in saved.monitors] == ["mon-0", "mon-new"]
    assert _leaf_ids(saved) == _leaf_ids(win._find_layout_by_id("lay-shared"))
    assert sorted(i for i in _leaf_ids(saved) if i) == sorted(CONN_IDS)
    assert _members(win) == CONN_IDS
    _assert_tree_consistent(saved)
