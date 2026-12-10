# -*- coding: utf-8 -*-
"""
tests/ui/test_connection_delete_cleanup.py

Deleting a connection must also remove its id from every group's members and
its panes from every screen layout (document, saved YAML, Screens canvas).

All configs live in pytest ``tmp_path``; the real ~/.cpsm.yaml is never touched.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import logging
from pathlib import Path

import pytest
from PySide6.QtWidgets import QMessageBox

from cpsm.data.repository import CpsmRepository
from cpsm.data.schema import (
    CpsmDocument,
    GeometryPct,
    Group,
    Monitor,
    Pane,
    ScreenLayout,
    Split,
    Viewport,
)
from cpsm.ui.main_window import MainWindow

from .test_group_member_removal_layout import (
    CONN_IDS,
    _assert_tree_consistent,
    _canvas_ids,
    _conn,
    _layout,
    _leaf_ids,
    _make_win,
)


@pytest.fixture()
def config_path(tmp_path: Path) -> Path:
    return tmp_path / "test.cpsm.yaml"


def _second_layout() -> ScreenLayout:
    vp = Viewport(
        id="vp-two",
        geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
        panes=[Pane(connection_id="conn-b"), Pane(connection_id="conn-d")],
    )
    return ScreenLayout(
        id="lay-two", name="Two", monitors=[Monitor(identifier="mon-0", viewports=[vp])]
    )


def _doc() -> CpsmDocument:
    return CpsmDocument(
        connections=[_conn(c) for c in CONN_IDS],
        groups=[
            Group(
                id="grp-main", name="Main", members=list(CONN_IDS), default_layout_id="lay-shared"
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


def _delete(monkeypatch, win: MainWindow, cid: str) -> None:
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    conn = next(c for c in win._document.connections if c.id == cid)
    win._delete_connection(conn)


def _reloaded(config_path: Path) -> CpsmDocument:
    return CpsmRepository().load(config_path)


def test_delete_member_of_two_groups_cleans_both_layouts(
    qtbot, monkeypatch, config_path, caplog
) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)

    with caplog.at_level(logging.WARNING):
        _delete(monkeypatch, win, "conn-b")

    doc = win._document
    assert all(c.id != "conn-b" for c in doc.connections)
    for g in doc.groups:
        assert "conn-b" not in g.members
    assert next(g for g in doc.groups if g.id == "grp-main").members == [
        "conn-a",
        "conn-c",
        "conn-d",
    ]
    for lay in doc.screen_layouts:
        assert "conn-b" not in _leaf_ids(lay)
        _assert_tree_consistent(lay)
    assert _leaf_ids(win._find_layout_by_id("lay-two")) == ["conn-d"]

    # Canvas no longer shows it.
    assert "conn-b" not in _canvas_ids(win)
    assert "conn-b" not in [r.connection_id for r in win._screen_map_widget._pane_registry]

    # Saved + reloaded YAML is clean.
    reloaded = _reloaded(config_path)
    assert all(c.id != "conn-b" for c in reloaded.connections)
    assert all("conn-b" not in g.members for g in reloaded.groups)
    for lay in reloaded.screen_layouts:
        assert "conn-b" not in _leaf_ids(lay)
        _assert_tree_consistent(lay)
    assert "conn-b" not in config_path.read_text(encoding="utf-8")
    assert not [r for r in caplog.records if "conn-b" in r.getMessage()]


def test_delete_in_nested_split_collapses_tree(qtbot, monkeypatch, config_path) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)

    _delete(monkeypatch, win, "conn-b")

    left = win._find_layout_by_id("lay-shared").monitors[0].viewports[0]
    assert isinstance(left.split_tree, Split)
    assert [type(c) for c in left.split_tree.children] == [Pane, Pane]
    assert sorted(_leaf_ids(win._find_layout_by_id("lay-shared"))) == [
        "conn-a",
        "conn-c",
        "conn-d",
    ]
    assert sorted(i for i in _canvas_ids(win) if i) == ["conn-a", "conn-c", "conn-d"]


def test_delete_keeps_emptied_viewport(qtbot, monkeypatch, config_path) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)

    _delete(monkeypatch, win, "conn-d")

    right = next(
        v
        for m in win._find_layout_by_id("lay-shared").monitors
        for v in m.viewports
        if v.id == "vp-right"
    )
    assert right.panes == [] and right.split_tree is None
    reloaded = _reloaded(config_path)
    lay = next(sl for sl in reloaded.screen_layouts if sl.id == "lay-shared")
    assert [v.id for m in lay.monitors for v in m.viewports] == ["vp-left", "vp-right"]


def test_declined_delete_changes_nothing(qtbot, monkeypatch, config_path) -> None:
    win = _make_win(qtbot, monkeypatch, _doc(), config_path)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.No)

    win._delete_connection(win._document.connections[1])

    assert "conn-b" in _leaf_ids(win._find_layout_by_id("lay-shared"))
    assert "conn-b" in win._find_group_by_id("grp-main").members
