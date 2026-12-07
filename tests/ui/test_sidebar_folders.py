# -*- coding: utf-8 -*-
"""Sidebar folder trees (phase-2): rendering, expansion state, search, and the
tree consumers in MainWindow that used to assume ``item.parent()`` is the
category.

Widget-level tests drive ``SessionListWidget`` directly; behavioural tests
build a ``MainWindow`` the same way ``test_main_window_context_menus.py`` does
(no services, so nothing is ever persisted).
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from typing import Any, ClassVar

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QMenu, QTreeWidgetItem

from cpsm.data.schema import (
    ClaudeLocalConnection,
    CpsmDocument,
    Group,
    _validate_id_slug,
)
from cpsm.services.discovery_service import DiscoveredSession
from cpsm.ui.main_window import MainWindow
from cpsm.ui.widgets import session_list as session_list_mod
from cpsm.ui.widgets.session_list import (
    SessionListWidget,
    folder_item_id,
    parse_folder_item_id,
)

CONN = "category_cat_connections"
GRPS = "category_cat_groups"
UR = Qt.ItemDataRole.UserRole


# ---------------------------------------------------------------------------
# Builders / helpers
# ---------------------------------------------------------------------------


def _conn(cid: str, name: str, folder: str | None = None) -> ClaudeLocalConnection:
    return ClaudeLocalConnection(
        id=cid,
        name=name,
        launch_profile="claude-local",
        project_folder="/tmp",
        claude_options="",
        folder=folder,
    )


def _make_doc() -> CpsmDocument:
    return CpsmDocument(
        connections=[
            _conn("web-1", "Web", "Prod/Web"),
            _conn("edge-1", "Edge", "Prod/Web"),
            _conn("zed-1", "Zed", "Prod/Web"),
            _conn("db-1", "DB", "Prod"),
            _conn("lab-1", "Lab", "lab"),
            _conn("top-1", "Top"),
            _conn("orph-1", "Orphan", "Prod"),
        ],
        groups=[
            Group(id="g-core", name="Core", members=["web-1", "edge-1"], folder="Teams/Core"),
            Group(id="g-temp", name="Scratch", members=["db-1"], folder="Teams"),
            Group(id="g-root", name="Rootgrp", members=["lab-1"]),
        ],
        connection_folders=["Empty/Deep"],
        group_folders=["EmptyG"],
    )


def _dump(item: QTreeWidgetItem) -> list[Any]:
    """Nested (id, [children]) structure of a tree item."""
    return [
        (str(c.data(0, UR) or ""), _dump(c))
        for c in (item.child(i) for i in range(item.childCount()))
    ]


def _ids(item: QTreeWidgetItem) -> list[str]:
    return [str(item.child(i).data(0, UR) or "") for i in range(item.childCount())]


def _find(widget: SessionListWidget, item_id: str) -> QTreeWidgetItem:
    """Find any item by UserRole id anywhere under the visible categories."""
    stack = [widget.tree.topLevelItem(i) for i in range(widget.tree.topLevelItemCount())]
    while stack:
        it = stack.pop()
        if it.data(0, UR) == item_id:
            return it
        stack.extend(it.child(i) for i in range(it.childCount()))
    raise AssertionError(f"item {item_id!r} not in tree")


def _has(widget: SessionListWidget, item_id: str) -> bool:
    try:
        _find(widget, item_id)
    except AssertionError:
        return False
    return True


def _folder(widget: SessionListWidget, kind: str, path: str) -> QTreeWidgetItem:
    return _find(widget, folder_item_id(kind, path))


def _collapsed(widget: SessionListWidget) -> set[tuple[str, str]]:
    """Folders whose saved state is collapsed (default-expanded ones omitted)."""
    return {k for k, v in widget._folder_expanded.items() if not v}


def _session(pid: int, cid: str | None) -> DiscoveredSession:
    return DiscoveredSession(
        pid=pid,
        kind="claude-local",
        cmdline="claude",
        cwd="/tmp",
        host="",
        user="",
        tty="/dev/pts/0",
        suggested_connection_id=cid,
    )


@pytest.fixture()
def widget(qtbot) -> SessionListWidget:  # type: ignore[no-untyped-def]
    w = SessionListWidget()
    qtbot.addWidget(w)
    w.show()
    return w


@pytest.fixture()
def loaded(widget: SessionListWidget) -> SessionListWidget:
    widget.load_document(_make_doc(), temp_group_ids={"g-temp"})
    return widget


# ---------------------------------------------------------------------------
# Folder ids
# ---------------------------------------------------------------------------


class TestFolderIds:
    def test_userrole_format(self, loaded: SessionListWidget) -> None:
        assert (
            _folder(loaded, "connections", "Prod/Web").data(0, UR) == "folder:connections:Prod/Web"
        )
        assert _folder(loaded, "groups", "Teams").data(0, UR) == "folder:groups:Teams"

    def test_roundtrip_and_rejects_non_folder_ids(self) -> None:
        assert parse_folder_item_id("folder:groups:A/B") == ("groups", "A/B")
        for bad in ("web-1", "_separator", "discovered:12", "category_cat_groups", "folder:x:A"):
            assert parse_folder_item_id(bad) is None
        assert parse_folder_item_id("folder:groups:") is None

    def test_no_existing_id_parser_accepts_folder_ids(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        fid = folder_item_id("connections", "Prod")
        # Schema slug validator (used for every connection/group id).
        with pytest.raises(ValueError):
            _validate_id_slug(fid)
        with pytest.raises(ValueError):
            _conn(fid, "x")
        with pytest.raises(ValueError):
            Group(id=fid, name="x", members=[])
        # MainWindow id lookups and the discovered-pid parser reject it too.
        win = MainWindow(document=_make_doc())
        qtbot.addWidget(win)
        assert win._find_connection_by_id(fid) is None
        assert win._find_group_by_id(fid) is None
        assert win._find_layout_by_id(fid) is None
        assert not fid.startswith("discovered:")
        assert not fid.startswith("category_")

    def test_folder_items_not_selectable_not_draggable_with_tooltip(
        self, loaded: SessionListWidget
    ) -> None:
        f = _folder(loaded, "connections", "Prod/Web")
        assert not (f.flags() & Qt.ItemFlag.ItemIsSelectable)
        assert not (f.flags() & Qt.ItemFlag.ItemIsDragEnabled)
        assert f.flags() & Qt.ItemFlag.ItemIsEnabled
        assert f.toolTip(0) == "Prod/Web"
        assert f.text(0) == "📁 Web"
        assert loaded.is_folder_item(f)
        assert not loaded.is_folder_item(_find(loaded, "web-1"))
        assert not loaded.is_folder_item(None)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


class TestRendering:
    def test_nested_folders_default_sort(self, loaded: SessionListWidget) -> None:
        cat = loaded._cat_connections
        # Root: folders (casefold alpha) before items; root item then.
        assert _ids(cat) == [
            folder_item_id("connections", "Empty"),
            folder_item_id("connections", "lab"),
            folder_item_id("connections", "Prod"),
            "top-1",
        ]
        prod = _folder(loaded, "connections", "Prod")
        # Sub-folder first, then Prod's own items: in-group (db-1 -> Scratch)
        # then separator then orphan.
        assert _ids(prod) == [
            folder_item_id("connections", "Prod/Web"),
            "db-1",
            "_separator",
            "orph-1",
        ]
        web = _folder(loaded, "connections", "Prod/Web")
        # web-1/edge-1 are in group "Core"; zed-1 is an orphan => separator.
        assert _ids(web) == ["edge-1", "web-1", "_separator", "zed-1"]

    def test_nested_folders_alpha_sort(self, loaded: SessionListWidget) -> None:
        loaded._alpha_only.setChecked(True)
        prod = _folder(loaded, "connections", "Prod")
        assert _ids(prod) == [folder_item_id("connections", "Prod/Web"), "db-1", "orph-1"]
        web = _folder(loaded, "connections", "Prod/Web")
        assert _ids(web) == ["edge-1", "web-1", "zed-1"]
        assert "_separator" not in _ids(loaded._cat_connections)

    def test_empty_folders_shown_in_both_categories(self, loaded: SessionListWidget) -> None:
        empty = _folder(loaded, "connections", "Empty")
        assert _ids(empty) == [folder_item_id("connections", "Empty/Deep")]
        assert _folder(loaded, "connections", "Empty/Deep").childCount() == 0
        assert _has(loaded, folder_item_id("groups", "EmptyG"))

    def test_groups_tree(self, loaded: SessionListWidget) -> None:
        assert _ids(loaded._cat_groups) == [
            folder_item_id("groups", "EmptyG"),
            folder_item_id("groups", "Teams"),
            "g-root",
        ]
        teams = _folder(loaded, "groups", "Teams")
        assert _ids(teams) == [folder_item_id("groups", "Teams/Core"), "g-temp"]
        assert _ids(_folder(loaded, "groups", "Teams/Core")) == ["g-core"]

    def test_temp_group_keeps_pin_and_italic_inside_folder(self, loaded: SessionListWidget) -> None:
        item = _find(loaded, "g-temp")
        assert item.parent() is _folder(loaded, "groups", "Teams")
        assert item.text(0) == "📌 Scratch"
        assert item.font(0).italic()
        assert not _find(loaded, "g-core").font(0).italic()

    def test_discovered_subrow_stays_under_foldered_connection(
        self, loaded: SessionListWidget
    ) -> None:
        loaded.set_discovered_sessions([_session(77, "web-1"), _session(78, None)])
        web_item = _find(loaded, "web-1")
        assert web_item.parent() is _folder(loaded, "connections", "Prod/Web")
        assert _ids(web_item) == ["discovered:77"]
        assert web_item.child(0).font(0).italic()
        # Unmatched stays in its own category.
        assert _ids(loaded._cat_discovered) == ["discovered:78"]

    def test_no_folder_document_structurally_identical_to_legacy(
        self, widget: SessionListWidget
    ) -> None:
        doc = CpsmDocument(
            connections=[
                _conn("c-b", "bravo"),
                _conn("c-a", "Alpha"),
                _conn("c-z", "zulu"),
                _conn("c-o", "Orphan"),
            ],
            groups=[
                Group(id="g-2", name="Two", members=["c-z"]),
                Group(id="g-1", name="one", members=["c-a", "c-b"]),
            ],
        )
        widget.load_document(doc)

        def legacy_conns(alpha: bool) -> list[str]:
            # Pre-change algorithm, reimplemented as the oracle.
            names: dict[str, list[str]] = {}
            for g in doc.groups:
                for cid in g.members:
                    names.setdefault(cid, []).append(g.name)

            def primary(cid: str) -> str | None:
                n = names.get(cid)
                return sorted(n, key=str.casefold)[0] if n else None

            if alpha:
                return [c.id for c in sorted(doc.connections, key=lambda c: c.name.casefold())]
            ing = sorted(
                [c for c in doc.connections if primary(c.id)],
                key=lambda c: (str(primary(c.id)).casefold(), c.name.casefold()),
            )
            orph = sorted(
                [c for c in doc.connections if not primary(c.id)],
                key=lambda c: c.name.casefold(),
            )
            return (
                [c.id for c in ing]
                + (["_separator"] if ing and orph else [])
                + [c.id for c in orph]
            )

        legacy_groups = [g.id for g in sorted(doc.groups, key=lambda g: g.name.casefold())]
        for alpha in (False, True):
            widget._alpha_only.setChecked(alpha)
            assert _ids(widget._cat_connections) == legacy_conns(alpha)
            assert _ids(widget._cat_groups) == legacy_groups
            # Flat: no child has children (no folders, no sub-rows).
            assert all(
                widget._cat_connections.child(i).childCount() == 0
                for i in range(widget._cat_connections.childCount())
            )
        assert widget.tree.topLevelItemCount() == 3  # connections, groups, discovered


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestTreeHelpers:
    def test_category_of_item_walks_to_top(self, loaded: SessionListWidget) -> None:
        assert loaded.category_of_item(_find(loaded, "web-1")) == CONN
        assert loaded.category_of_item(_folder(loaded, "connections", "Prod/Web")) == CONN
        assert loaded.category_of_item(_find(loaded, "g-core")) == GRPS
        assert loaded.category_of_item(loaded._cat_groups) == GRPS
        assert loaded.category_of_item(None) == ""

    def test_iter_leaf_items_excludes_folders_separator_and_discovered(
        self, loaded: SessionListWidget
    ) -> None:
        loaded.set_discovered_sessions([_session(5, "web-1"), _session(6, "top-1")])
        ids = [i.data(0, UR) for i in loaded.iter_leaf_items(CONN)]
        assert sorted(ids) == sorted(
            ["web-1", "edge-1", "zed-1", "db-1", "lab-1", "top-1", "orph-1"]
        )
        assert [i.data(0, UR) for i in loaded.iter_leaf_items(GRPS)].count("g-core") == 1
        assert sorted(i.data(0, UR) for i in loaded.iter_leaf_items(GRPS)) == [
            "g-core",
            "g-root",
            "g-temp",
        ]
        # The discovered sub-row's owning category is Connections (the trap).
        sub = _find(loaded, "web-1").child(0)
        assert loaded.category_of_item(sub) == CONN
        assert sub not in loaded.iter_leaf_items(CONN)

    def test_find_leaf_and_reveal(self, loaded: SessionListWidget) -> None:
        item = loaded.find_leaf_item(CONN, "edge-1")
        assert item is not None
        _folder(loaded, "connections", "Prod").setExpanded(False)
        _folder(loaded, "connections", "Prod/Web").setExpanded(False)
        assert not item.parent().isExpanded()
        loaded.reveal_item(item)
        assert _folder(loaded, "connections", "Prod").isExpanded()
        assert _folder(loaded, "connections", "Prod/Web").isExpanded()
        assert loaded.find_leaf_item(CONN, "nope") is None
        assert loaded.find_leaf_item(GRPS, "web-1") is None


# ---------------------------------------------------------------------------
# Expansion state
# ---------------------------------------------------------------------------


class TestExpansion:
    def test_default_expanded(self, loaded: SessionListWidget) -> None:
        for kind, path in (
            ("connections", "Prod"),
            ("connections", "Prod/Web"),
            ("groups", "Teams"),
        ):
            assert _folder(loaded, kind, path).isExpanded()

    def test_state_survives_repeated_rerenders(self, loaded: SessionListWidget) -> None:
        doc = _make_doc()
        _folder(loaded, "connections", "Prod/Web").setExpanded(False)
        _folder(loaded, "groups", "Teams").setExpanded(False)
        # 1) sort toggle
        loaded._alpha_only.setChecked(True)
        # 2) discovery update
        loaded.set_discovered_sessions([_session(9, "web-1")])
        # 3) reload (new document object)
        loaded.load_document(doc)
        # 4) another toggle back
        loaded._alpha_only.setChecked(False)
        assert not _folder(loaded, "connections", "Prod/Web").isExpanded()
        assert not _folder(loaded, "groups", "Teams").isExpanded()
        # Untouched siblings stay expanded.
        assert _folder(loaded, "connections", "Prod").isExpanded()
        assert _folder(loaded, "groups", "Teams/Core").isExpanded()
        # Collapse -> expand again is also remembered.
        _folder(loaded, "connections", "Prod/Web").setExpanded(True)
        loaded._render()
        loaded._render()
        assert _folder(loaded, "connections", "Prod/Web").isExpanded()

    def test_same_path_in_both_categories_is_independent(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        w = SessionListWidget()
        qtbot.addWidget(w)
        w.load_document(
            CpsmDocument(
                connections=[_conn("c-x", "X", "Same")],
                groups=[Group(id="g-x", name="X", members=[], folder="Same")],
            )
        )
        _folder(w, "connections", "Same").setExpanded(False)
        w._render()
        assert not _folder(w, "connections", "Same").isExpanded()
        assert _folder(w, "groups", "Same").isExpanded()

    def test_own_rebuild_does_not_record_state(self, loaded: SessionListWidget) -> None:
        _folder(loaded, "connections", "Prod").setExpanded(False)
        before = _collapsed(loaded)
        loaded._render()
        assert _collapsed(loaded) == before


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


class TestSearch:
    def test_match_shows_only_folders_with_matches_and_ancestors(
        self, loaded: SessionListWidget
    ) -> None:
        loaded._search.setText("edge")
        assert _ids(loaded._cat_connections) == [folder_item_id("connections", "Prod")]
        assert _ids(_folder(loaded, "connections", "Prod")) == [
            folder_item_id("connections", "Prod/Web")
        ]
        assert _ids(_folder(loaded, "connections", "Prod/Web")) == ["edge-1"]
        assert not _has(loaded, folder_item_id("connections", "Empty"))
        assert not _has(loaded, folder_item_id("connections", "lab"))
        # Groups hosting the hit survive, with their folder ancestry only.
        assert _has(loaded, "g-core")
        assert _has(loaded, folder_item_id("groups", "Teams/Core"))
        assert not _has(loaded, folder_item_id("groups", "EmptyG"))
        assert not _has(loaded, "g-temp")

    def test_no_match_hides_every_folder(self, loaded: SessionListWidget) -> None:
        loaded._search.setText("zzz-no-such")
        assert loaded._cat_connections.childCount() == 0
        assert loaded._cat_groups.childCount() == 0

    def test_search_expands_without_overwriting_saved_state_and_clear_restores(
        self, loaded: SessionListWidget
    ) -> None:
        _folder(loaded, "connections", "Prod/Web").setExpanded(False)
        _folder(loaded, "connections", "Prod").setExpanded(False)
        saved = _collapsed(loaded)
        assert saved == {("connections", "Prod"), ("connections", "Prod/Web")}
        loaded._search.setText("edge")
        assert _folder(loaded, "connections", "Prod").isExpanded()
        assert _folder(loaded, "connections", "Prod/Web").isExpanded()
        # Refine the search: still forced open, saved state untouched.
        loaded._search.setText("edg")
        assert _folder(loaded, "connections", "Prod/Web").isExpanded()
        assert _collapsed(loaded) == saved
        # A user toggle during search is ephemeral too.
        _folder(loaded, "connections", "Prod/Web").setExpanded(False)
        assert _collapsed(loaded) == saved
        loaded._search.clear()
        assert not _folder(loaded, "connections", "Prod").isExpanded()
        assert not _folder(loaded, "connections", "Prod/Web").isExpanded()
        assert _folder(loaded, "connections", "Empty").isExpanded()

    def test_discovered_subrow_survives_search_in_folder(self, loaded: SessionListWidget) -> None:
        loaded.set_discovered_sessions([_session(11, "edge-1")])
        loaded._search.setText("edge")
        assert _ids(_find(loaded, "edge-1")) == ["discovered:11"]


# ---------------------------------------------------------------------------
# Drag source
# ---------------------------------------------------------------------------


class _FakeDrag:
    instances: ClassVar[list[_FakeDrag]] = []

    def __init__(self, _src: Any) -> None:
        self.mime: Any = None
        self.executed = False
        _FakeDrag.instances.append(self)

    def setMimeData(self, mime: Any) -> None:
        self.mime = mime

    def exec(self, *_a: Any) -> None:
        self.executed = True


class TestDragOut:
    @pytest.fixture(autouse=True)
    def _fake_drag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _FakeDrag.instances = []
        monkeypatch.setattr(session_list_mod, "QDrag", _FakeDrag)

    def test_foldered_connection_produces_same_mime_payload(
        self, loaded: SessionListWidget
    ) -> None:
        item = _find(loaded, "edge-1")
        loaded.tree.setCurrentItem(item)
        loaded.tree.startDrag(Qt.DropAction.CopyAction)
        assert len(_FakeDrag.instances) == 1
        drag = _FakeDrag.instances[0]
        assert drag.executed
        assert bytes(drag.mime.data(session_list_mod._MIME_CONNECTION_ID).data()) == b"edge-1"

    def test_root_connection_still_drags(self, loaded: SessionListWidget) -> None:
        loaded.tree.setCurrentItem(_find(loaded, "top-1"))
        loaded.tree.startDrag(Qt.DropAction.CopyAction)
        assert (
            bytes(_FakeDrag.instances[0].mime.data(session_list_mod._MIME_CONNECTION_ID).data())
            == b"top-1"
        )

    @pytest.mark.parametrize(
        "item_id",
        [
            folder_item_id("connections", "Prod/Web"),
            folder_item_id("groups", "Teams"),
            "g-core",
            "_separator",
            "category_cat_connections",
        ],
    )
    def test_non_connection_rows_never_start_a_drag(
        self, loaded: SessionListWidget, item_id: str
    ) -> None:
        loaded.tree.setCurrentItem(_find(loaded, item_id))
        loaded.tree.startDrag(Qt.DropAction.CopyAction)
        assert _FakeDrag.instances == []

    def test_discovered_subrow_never_starts_a_drag(self, loaded: SessionListWidget) -> None:
        loaded.set_discovered_sessions([_session(3, "edge-1")])
        loaded.tree.setCurrentItem(_find(loaded, "discovered:3"))
        loaded.tree.startDrag(Qt.DropAction.CopyAction)
        assert _FakeDrag.instances == []


# ---------------------------------------------------------------------------
# MainWindow consumers
# ---------------------------------------------------------------------------


@pytest.fixture()
def win(qtbot, monkeypatch: pytest.MonkeyPatch) -> MainWindow:  # type: ignore[no-untyped-def]
    captured: list[QMenu] = []

    def fake_exec_menu(self: Any, menu: QMenu, _pos: Any) -> None:
        captured.append(menu)

    monkeypatch.setattr(MainWindow, "_exec_menu", fake_exec_menu)
    w = MainWindow(document=_make_doc())
    w._captured_menus = captured  # type: ignore[attr-defined]
    qtbot.addWidget(w)
    w.show()
    return w


def _menu_texts(win: MainWindow) -> list[str]:
    menu = win._captured_menus[-1]  # type: ignore[attr-defined]
    return [a.text() for a in menu.actions() if not a.isSeparator()]


class TestMainWindowConsumers:
    def test_context_menu_resolves_foldered_connection(self, win: MainWindow) -> None:
        item = _find(win._session_list, "edge-1")
        win._show_sidebar_item_menu(item, QPoint(0, 0))
        menu = win._captured_menus[-1]  # type: ignore[attr-defined]
        assert menu.objectName() == "menu_sidebar_connection"
        texts = _menu_texts(win)
        assert "Edit…" in texts and "Launch" in texts and "Delete" in texts

    def test_context_menu_resolves_foldered_group(self, win: MainWindow) -> None:
        item = _find(win._session_list, "g-core")
        win._show_sidebar_item_menu(item, QPoint(0, 0))
        assert win._captured_menus[-1].objectName() == "menu_sidebar_group"  # type: ignore[attr-defined]
        assert "Delete" in _menu_texts(win)

    def test_folder_row_menu_keeps_its_category_new_item_entry(self, win: MainWindow) -> None:
        # Phase 3 replaced the bare category-root menu on folder rows with a
        # folder menu; the category's "New <type>" entry is still offered.
        sl = win._session_list
        win._show_sidebar_item_menu(_folder(sl, "connections", "Prod/Web"), QPoint(0, 0))
        assert win._captured_menus[-1].objectName() == "menu_sidebar_folder"  # type: ignore[attr-defined]
        assert "New Connection…" in _menu_texts(win)
        win._show_sidebar_item_menu(_folder(sl, "groups", "Teams/Core"), QPoint(0, 0))
        assert "New Group…" in _menu_texts(win)
        assert "New Connection…" not in _menu_texts(win)

    def test_discovered_subrow_menu_in_folder_is_discovered_menu(self, win: MainWindow) -> None:
        win._session_list.set_discovered_sessions([_session(42, "edge-1")])
        sub = _find(win._session_list, "discovered:42")
        win._show_sidebar_item_menu(sub, QPoint(0, 0))
        assert win._captured_menus[-1].objectName() == "menu_sidebar_discovered"  # type: ignore[attr-defined]

    def test_highlights_and_status_dots_reapplied_after_rebuild(
        self, win: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(win, "_lookup_connection_status", lambda cid: "connected")
        win._set_active_group("g-core")
        sl = win._session_list
        for forced in (
            lambda: sl._alpha_only.setChecked(True),
            lambda: sl.set_discovered_sessions([_session(1, "web-1")]),
            lambda: sl._search.setText("e"),
            lambda: sl._search.clear(),
        ):
            forced()
            edge = _find(sl, "edge-1")
            assert edge.parent() is _folder(sl, "connections", "Prod/Web")
            assert edge.text(0).startswith("🟢 ")
            assert edge.font(0).bold()  # member of active group g-core
            assert edge.foreground(0).color().name() == "#60a5fa"
            if _has(sl, "top-1"):  # root item (hidden by the "e" search)
                top = _find(sl, "top-1")
                assert top.text(0).startswith("🟢 ")
                assert not top.font(0).bold()
            # Foldered group is highlighted as the active one.
            assert _find(sl, "g-core").font(0).bold()
            if _has(sl, "g-root"):  # hidden while the "e" search is active
                assert not _find(sl, "g-root").font(0).bold()
            # Folder rows are never decorated as connections.
            assert _folder(sl, "connections", "Prod").text(0) == "📁 Prod"
            # Discovered sub-row text untouched by the dot pass.
            if sl._discovered:
                assert not _find(sl, "discovered:1").text(0).startswith("🟢")

    def test_multi_select_collects_across_folders_and_excludes_other_rows(
        self, win: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sl = win._session_list
        sl.set_discovered_sessions([_session(8, "web-1")])
        picked = [
            _find(sl, "web-1"),
            _find(sl, "top-1"),
            _find(sl, "lab-1"),
            _find(sl, "g-core"),  # a group
            _find(sl, "discovered:8"),  # sub-row under a foldered connection
            _find(sl, "_separator"),
            _folder(sl, "connections", "Prod"),  # folder row (not selectable for real)
            sl._cat_connections,  # category root
        ]
        monkeypatch.setattr(sl.tree, "selectedItems", lambda: picked)
        assert win._selected_connection_ids() == ["web-1", "top-1", "lab-1"]

    def test_real_multi_select_across_folders(self, win: MainWindow) -> None:
        sl = win._session_list
        for cid in ("web-1", "lab-1", "top-1"):
            _find(sl, cid).setSelected(True)
        assert sorted(win._selected_connection_ids()) == ["lab-1", "top-1", "web-1"]

    def test_group_selection_inside_folder_drives_active_group(self, win: MainWindow) -> None:
        sl = win._session_list
        sl.tree.setCurrentItem(_find(sl, "g-core"))
        assert win._active_group_id() == "g-core"
        assert win._get_selected_item().id == "g-core"
        sl.tree.setCurrentItem(_find(sl, "g-temp"))
        assert win._active_group_id() == "g-temp"

    def test_connection_selection_inside_folder_resolves_object(self, win: MainWindow) -> None:
        sl = win._session_list
        sl.tree.setCurrentItem(_find(sl, "edge-1"))
        assert win._get_selected_item().id == "edge-1"

    def test_folder_and_discovered_current_item_is_not_an_object(self, win: MainWindow) -> None:
        sl = win._session_list
        sl.tree.setCurrentItem(_folder(sl, "connections", "Prod"))
        assert win._get_selected_item() is None or win._get_selected_item().id not in (
            "Prod",
            "folder:connections:Prod",
        )
        win._on_sidebar_item_selected(_folder(sl, "connections", "Prod"), None)
        win._on_sidebar_item_selected(_folder(sl, "groups", "Teams"), None)

    def test_discovered_subrow_in_folder_shows_parent_inspector(
        self, win: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[str] = []
        monkeypatch.setattr(win, "_show_inspector_for", lambda conn: seen.append(conn.id))
        win._session_list.set_discovered_sessions([_session(21, "edge-1")])
        win._on_sidebar_item_selected(_find(win._session_list, "discovered:21"), None)
        assert seen == ["edge-1"]

    def test_double_click_opens_right_editor_from_folder(
        self, win: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        opened: list[str] = []
        monkeypatch.setattr(win, "_open_connection_editor", lambda c: opened.append(f"c:{c.id}"))
        monkeypatch.setattr(win, "_open_group_editor", lambda g: opened.append(f"g:{g.id}"))
        sl = win._session_list
        win._on_sidebar_double_clicked(_find(sl, "edge-1"), 0)
        win._on_sidebar_double_clicked(_find(sl, "g-core"), 0)
        win._on_sidebar_double_clicked(_folder(sl, "connections", "Prod"), 0)
        win._on_sidebar_double_clicked(_folder(sl, "groups", "Teams"), 0)
        assert opened == ["c:edge-1", "g:g-core"]

    def test_select_by_id_reveals_nested_item(self, win: MainWindow) -> None:
        sl = win._session_list
        _folder(sl, "connections", "Prod").setExpanded(False)
        _folder(sl, "connections", "Prod/Web").setExpanded(False)
        win._on_screen_map_pane_clicked("edge-1")
        item = _find(sl, "edge-1")
        assert sl.tree.currentItem() is item
        assert _folder(sl, "connections", "Prod").isExpanded()
        assert _folder(sl, "connections", "Prod/Web").isExpanded()
        assert item.parent().isExpanded()
        # The reveal is a user-visible change and is remembered across rebuilds.
        sl._render()
        assert _folder(sl, "connections", "Prod/Web").isExpanded()

    def test_select_by_unknown_id_is_noop(self, win: MainWindow) -> None:
        win._on_screen_map_pane_clicked("does-not-exist")
        win._on_screen_map_pane_clicked("")
