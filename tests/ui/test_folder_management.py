# -*- coding: utf-8 -*-
"""Folder management UX (phase-3): context-menu actions, Move to Folder, the
Folder field in the editors, in-sidebar drag-and-drop and persistence.

Pure folder logic is tested in tests/data/test_folder_ops.py; this module
drives the Qt layer.  No test blocks on a modal dialog: name prompts and the
picker are patched (or driven by objectName from a timer), message boxes are
captured, and every config lives in ``tmp_path`` (never ``~/.cpsm.yaml``).
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QAction, QDropEvent
from PySide6.QtWidgets import (
    QDialog,
    QInputDialog,
    QLineEdit,
    QMenu,
    QMessageBox,
    QTreeWidgetItem,
)
from ruamel.yaml import YAML

from cpsm.data.repository import CpsmRepository
from cpsm.data.schema import ClaudeLocalConnection, CpsmDocument, Group
from cpsm.ui.dialogs.connection_editor import ConnectionEditorDialog
from cpsm.ui.dialogs.folder_picker import FolderPickerDialog
from cpsm.ui.dialogs.group_editor import GroupEditorDialog
from cpsm.ui.main_window import MainWindow
from cpsm.ui.widgets import session_list as sl_mod
from cpsm.ui.widgets.session_list import SessionListWidget, folder_item_id


def _safe_load(text: str) -> Any:
    """Plain-data YAML load with ruamel.yaml, the project's YAML library."""
    return YAML(typ="safe", pure=True).load(text)


CONN = "category_cat_connections"
GRPS = "category_cat_groups"
UR = Qt.ItemDataRole.UserRole


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _conn(cid: str, folder: str | None = None) -> ClaudeLocalConnection:
    return ClaudeLocalConnection(
        id=cid,
        name=cid.upper(),
        launch_profile="claude-local",
        project_folder="/tmp",
        claude_options="--resume",
        folder=folder,
    )


def _doc() -> CpsmDocument:
    return CpsmDocument(
        connections=[
            _conn("web-1", "Prod/Web"),
            _conn("edge-1", "Prod/Web/Edge"),
            _conn("db-1", "Prod"),
            _conn("lab-1", "Lab"),
            _conn("top-1"),
        ],
        groups=[
            Group(id="g-core", name="Core", members=["web-1"], folder="Teams/Core"),
            Group(id="g-prod", name="Prod", members=["db-1"], folder="Prod"),
            Group(id="g-root", name="Rootgrp", members=["lab-1"]),
        ],
        connection_folders=["Empty"],
        group_folders=["Spare"],
    )


def _find(sl: SessionListWidget, item_id: str) -> QTreeWidgetItem:
    stack = [sl.tree.topLevelItem(i) for i in range(sl.tree.topLevelItemCount())]
    while stack:
        it = stack.pop()
        if it is None:
            continue
        if it.data(0, UR) == item_id:
            return it
        stack.extend(it.child(i) for i in range(it.childCount()))
    raise AssertionError(f"{item_id} not in tree")


def _folder(sl: SessionListWidget, kind: str, path: str) -> QTreeWidgetItem:
    return _find(sl, folder_item_id(kind, path))


def _has(sl: SessionListWidget, item_id: str) -> bool:
    try:
        _find(sl, item_id)
    except AssertionError:
        return False
    return True


def _parent_id(item: QTreeWidgetItem) -> str:
    return str(item.parent().data(0, UR))


def _folders_in_tree(sl: SessionListWidget, kind: str) -> set[str]:
    out: set[str] = set()
    stack = [sl.tree.topLevelItem(i) for i in range(sl.tree.topLevelItemCount())]
    while stack:
        it = stack.pop()
        if it is None:
            continue
        parsed = sl.folder_of_item(it)
        if parsed is not None and parsed[0] == kind:
            out.add(parsed[1])
        stack.extend(it.child(i) for i in range(it.childCount()))
    return out


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class _Env:
    """A MainWindow bound to a temp config plus captured menus / messages."""

    def __init__(self, win: MainWindow, cfg: Path) -> None:
        self.win = win
        self.cfg = cfg
        self.menus: list[QMenu] = []
        self.warnings: list[str] = []

    @property
    def doc(self) -> CpsmDocument:
        return self.win._document

    @property
    def sl(self) -> SessionListWidget:
        return self.win._session_list

    def saved(self) -> CpsmDocument:
        return CpsmRepository().load(self.cfg)

    def show_menu(self, item: QTreeWidgetItem) -> QMenu:
        self.win._show_sidebar_item_menu(item, QPoint(0, 0))
        return self.menus[-1]

    def action(self, menu: QMenu, name: str) -> QAction:
        act = next((a for a in menu.actions() if a.objectName() == name), None)
        assert act is not None, f"{name} missing; have {[a.objectName() for a in menu.actions()]}"
        return act

    def trigger(self, item: QTreeWidgetItem, name: str) -> None:
        self.action(self.show_menu(item), name).trigger()

    def name_prompt(
        self, monkeypatch: pytest.MonkeyPatch, answer: str | None
    ) -> list[tuple[Any, ...]]:
        calls: list[tuple[Any, ...]] = []

        def fake(title: str, label: str, initial: str = "") -> str | None:
            calls.append((title, label, initial))
            return answer

        monkeypatch.setattr(self.win, "_ask_folder_name", fake)
        return calls


@pytest.fixture()
def env(qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Env:  # type: ignore[no-untyped-def]
    cfg = tmp_path / "cpsm.yaml"
    repo = CpsmRepository()
    repo.save(_doc(), cfg)
    services = SimpleNamespace(
        config=MagicMock(),
        session=MagicMock(),
        layout=MagicMock(),
        templates=MagicMock(),
        repository=repo,
        key_service=MagicMock(),
        config_path=cfg,
        status_poller=MagicMock(),
        monitor_service=None,
    )
    holder: list[_Env] = []

    def fake_exec_menu(self: Any, menu: QMenu, _pos: Any) -> None:
        holder[0].menus.append(menu)

    monkeypatch.setattr(MainWindow, "_exec_menu", fake_exec_menu)
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *a, **kw: holder[0].warnings.append(str(a[2]))
    )
    win = MainWindow(services=services, document=repo.load(cfg))
    qtbot.addWidget(win)
    win.show()
    e = _Env(win, cfg)
    holder.append(e)
    return e


# ---------------------------------------------------------------------------
# Context menus
# ---------------------------------------------------------------------------


class TestMenus:
    def test_category_roots_offer_new_folder_and_keep_new_item(self, env: _Env) -> None:
        m = env.show_menu(env.sl._cat_connections)
        assert m.objectName() == "menu_sidebar_category"
        assert [a.text() for a in m.actions()] == ["New Folder…", "New Connection…"]
        m = env.show_menu(env.sl._cat_groups)
        assert [a.text() for a in m.actions()] == ["New Folder…", "New Group…"]

    def test_folder_menu_actions(self, env: _Env) -> None:
        m = env.show_menu(_folder(env.sl, "connections", "Prod"))
        assert m.objectName() == "menu_sidebar_folder"
        assert [a.text() for a in m.actions() if not a.isSeparator()] == [
            "New Folder…",
            "Rename Folder…",
            "Delete Folder",
            "New Connection…",
        ]
        m = env.show_menu(_folder(env.sl, "groups", "Teams"))
        assert [a.text() for a in m.actions() if not a.isSeparator()][-1] == "New Group…"

    def test_item_menus_offer_move_to_folder(self, env: _Env) -> None:
        m = env.show_menu(_find(env.sl, "edge-1"))
        assert "Move to Folder…" in [a.text() for a in m.actions()]
        m = env.show_menu(_find(env.sl, "g-core"))
        assert "Move to Folder…" in [a.text() for a in m.actions()]

    def test_every_new_action_has_object_name_and_menus_are_named(self, env: _Env) -> None:
        for item in (
            env.sl._cat_connections,
            env.sl._cat_groups,
            _folder(env.sl, "connections", "Prod"),
            _folder(env.sl, "groups", "Teams"),
            _find(env.sl, "edge-1"),
            _find(env.sl, "g-core"),
        ):
            m = env.show_menu(item)
            assert m.objectName() and m.accessibleName()
            for a in m.actions():
                if not a.isSeparator():
                    assert a.objectName(), a.text()


# ---------------------------------------------------------------------------
# New Folder
# ---------------------------------------------------------------------------


class TestNewFolder:
    def test_new_top_level_folder_from_category(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env.name_prompt(monkeypatch, "Fresh")
        env.trigger(env.sl._cat_connections, "action_ctx_sidebar_cat_new_folder")
        assert "Fresh" in env.doc.connection_folders
        assert _has(env.sl, folder_item_id("connections", "Fresh"))
        assert "Fresh" in env.saved().connection_folders

    def test_new_nested_folder_under_clicked_folder_and_revealed(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env.sl.set_folder_expanded("connections", "Prod", False)
        assert not _folder(env.sl, "connections", "Prod").isExpanded()
        calls = env.name_prompt(monkeypatch, "Api")
        env.trigger(_folder(env.sl, "connections", "Prod"), "action_ctx_sidebar_folder_new_folder")
        assert "inside Prod" in calls[0][1]
        new = _folder(env.sl, "connections", "Prod/Api")
        assert new.isExpanded()
        assert _folder(env.sl, "connections", "Prod").isExpanded()
        assert "Prod/Api" in env.saved().connection_folders

    def test_group_tree_new_folder(self, env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
        env.name_prompt(monkeypatch, "Ops")
        env.trigger(env.sl._cat_groups, "action_ctx_sidebar_cat_new_folder")
        assert "Ops" in env.doc.group_folders and "Ops" not in env.doc.connection_folders
        assert _has(env.sl, folder_item_id("groups", "Ops"))
        assert not _has(env.sl, folder_item_id("connections", "Ops"))

    @pytest.mark.parametrize(
        ("parent", "name", "needle"),
        [
            ("Prod", "Web", "already exists"),  # duplicate (implied by items)
            (None, "Empty", "already exists"),  # duplicate (explicit)
            (None, "a/b", "'/'"),
            (None, "   ", "empty"),
            (None, "bad\nname", "control"),
            (None, "bad\tname", "control"),
            (None, "x" * 65, "longer than"),
        ],
    )
    def test_invalid_or_duplicate_shows_message_and_changes_nothing(
        self,
        env: _Env,
        monkeypatch: pytest.MonkeyPatch,
        parent: str | None,
        name: str,
        needle: str,
    ) -> None:
        before_doc = env.doc.model_dump()
        before_disk = env.cfg.read_bytes()
        env.name_prompt(monkeypatch, name)
        if parent is None:
            env.trigger(env.sl._cat_connections, "action_ctx_sidebar_cat_new_folder")
        else:
            env.trigger(
                _folder(env.sl, "connections", parent), "action_ctx_sidebar_folder_new_folder"
            )
        assert len(env.warnings) == 1 and needle in env.warnings[0]
        assert env.doc.model_dump() == before_doc
        assert env.cfg.read_bytes() == before_disk

    def test_cancelled_prompt_changes_nothing(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = env.doc.model_dump()
        env.name_prompt(monkeypatch, None)
        env.trigger(env.sl._cat_connections, "action_ctx_sidebar_cat_new_folder")
        assert env.doc.model_dump() == before and env.warnings == []

    def test_real_name_dialog_is_driven_by_object_name(self, env: _Env) -> None:
        seen: dict[str, Any] = {}

        def drive() -> None:
            dlg = env.win.findChild(QInputDialog, "dlg_folder_name")
            assert dlg is not None
            seen["access"] = dlg.accessibleName()
            edit = dlg.findChild(QLineEdit, "edit_folder_name")
            seen["edit"] = edit is not None and bool(edit.accessibleName())
            dlg.setTextValue("Typed")
            dlg.accept()

        QTimer.singleShot(0, drive)
        env.trigger(env.sl._cat_connections, "action_ctx_sidebar_cat_new_folder")
        assert seen["access"] == "Folder Name Dialog" and seen["edit"]
        assert "Typed" in env.doc.connection_folders

    def test_real_name_dialog_cancel(self, env: _Env) -> None:
        def drive() -> None:
            dlg = env.win.findChild(QInputDialog, "dlg_folder_name")
            assert dlg is not None
            dlg.reject()

        QTimer.singleShot(0, drive)
        before = env.doc.model_dump()
        env.trigger(env.sl._cat_connections, "action_ctx_sidebar_cat_new_folder")
        assert env.doc.model_dump() == before

    def test_new_connection_from_folder_menu_presets_folder(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        got: list[Any] = []
        monkeypatch.setattr(
            env.win,
            "_open_connection_editor",
            lambda c, default_folder=None: got.append(default_folder),
        )
        env.trigger(
            _folder(env.sl, "connections", "Prod/Web"), "action_ctx_sidebar_folder_new_connection"
        )
        assert got == ["Prod/Web"]

    def test_new_group_from_folder_menu_presets_folder(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        got: list[Any] = []
        monkeypatch.setattr(
            env.win, "_open_group_editor", lambda g, default_folder=None: got.append(default_folder)
        )
        env.trigger(_folder(env.sl, "groups", "Teams"), "action_ctx_sidebar_folder_new_group")
        assert got == ["Teams"]


# ---------------------------------------------------------------------------
# Rename Folder
# ---------------------------------------------------------------------------


class TestRenameFolder:
    def test_rewrites_folder_descendants_and_items(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls = env.name_prompt(monkeypatch, "Production")
        env.trigger(_folder(env.sl, "connections", "Prod"), "action_ctx_sidebar_folder_rename")
        assert calls[0][2] == "Prod"  # prompt is pre-filled with the current name
        folders = {c.id: c.folder for c in env.doc.connections}
        assert folders["db-1"] == "Production"
        assert folders["web-1"] == "Production/Web"
        assert folders["edge-1"] == "Production/Web/Edge"
        assert folders["lab-1"] == "Lab" and folders["top-1"] is None
        assert not any(f.startswith("Prod/") or f == "Prod" for f in env.doc.connection_folders)
        # rendered tree
        tree_folders = _folders_in_tree(env.sl, "connections")
        assert {"Production", "Production/Web", "Production/Web/Edge"} <= tree_folders
        assert "Prod" not in tree_folders
        assert _parent_id(_find(env.sl, "edge-1")) == folder_item_id(
            "connections", "Production/Web/Edge"
        )
        # persisted
        disk = {c.id: c.folder for c in env.saved().connections}
        assert disk == folders

    def test_group_tree_untouched_by_connection_rename(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env.name_prompt(monkeypatch, "Production")
        env.trigger(_folder(env.sl, "connections", "Prod"), "action_ctx_sidebar_folder_rename")
        assert {g.id: g.folder for g in env.doc.groups}["g-prod"] == "Prod"
        assert _has(env.sl, folder_item_id("groups", "Prod"))

    def test_expansion_state_follows_the_rename(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env.sl.set_folder_expanded("connections", "Prod/Web", False)
        env.name_prompt(monkeypatch, "Production")
        env.trigger(_folder(env.sl, "connections", "Prod"), "action_ctx_sidebar_folder_rename")
        assert not _folder(env.sl, "connections", "Production/Web").isExpanded()
        assert _folder(env.sl, "connections", "Production").isExpanded()

    @pytest.mark.parametrize("name", ["Lab", "a/b", "", "bad\nname", "x" * 65])
    def test_duplicate_or_invalid_message_and_no_change(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        before_doc = env.doc.model_dump()
        before_disk = env.cfg.read_bytes()
        env.name_prompt(monkeypatch, name)
        env.trigger(_folder(env.sl, "connections", "Prod"), "action_ctx_sidebar_folder_rename")
        assert len(env.warnings) == 1
        assert env.doc.model_dump() == before_doc
        assert env.cfg.read_bytes() == before_disk
        assert _has(env.sl, folder_item_id("connections", "Prod"))


# ---------------------------------------------------------------------------
# Delete Folder
# ---------------------------------------------------------------------------


class TestDeleteFolder:
    def test_contents_move_up_and_nothing_is_deleted(self, env: _Env) -> None:
        conn_ids = [c.id for c in env.doc.connections]
        group_ids = [g.id for g in env.doc.groups]
        env.trigger(_folder(env.sl, "connections", "Prod/Web"), "action_ctx_sidebar_folder_delete")
        assert [c.id for c in env.doc.connections] == conn_ids
        assert [g.id for g in env.doc.groups] == group_ids
        folders = {c.id: c.folder for c in env.doc.connections}
        assert folders["web-1"] == "Prod"
        assert folders["edge-1"] == "Prod/Edge"  # subfolder re-parented
        assert folders["db-1"] == "Prod"
        tree_folders = _folders_in_tree(env.sl, "connections")
        assert "Prod/Web" not in tree_folders and "Prod/Edge" in tree_folders
        assert _parent_id(_find(env.sl, "web-1")) == folder_item_id("connections", "Prod")
        disk = env.saved()
        assert [c.id for c in disk.connections] == conn_ids
        assert {c.id: c.folder for c in disk.connections} == folders

    def test_top_level_delete_moves_to_root(self, env: _Env) -> None:
        env.trigger(_folder(env.sl, "groups", "Teams"), "action_ctx_sidebar_folder_delete")
        assert {g.id: g.folder for g in env.doc.groups} == {
            "g-core": "Core",
            "g-prod": "Prod",
            "g-root": None,
        }
        assert len(env.doc.groups) == 3

    def test_delete_keeps_expansion_of_surviving_subfolders(self, env: _Env) -> None:
        env.sl.set_folder_expanded("connections", "Prod/Web/Edge", False)
        env.trigger(_folder(env.sl, "connections", "Prod/Web"), "action_ctx_sidebar_folder_delete")
        assert not _folder(env.sl, "connections", "Prod/Edge").isExpanded()


# ---------------------------------------------------------------------------
# Move to Folder
# ---------------------------------------------------------------------------


@pytest.fixture()
def picker(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch FolderPickerDialog.exec: record the choices, pick ``state['pick']``."""
    state: dict[str, Any] = {"pick": None, "choices": None, "accept": True, "title": None}

    def fake_exec(self: FolderPickerDialog) -> int:
        state["choices"] = self.choices()
        state["title"] = self.windowTitle()
        for row in range(self.list_widget.count()):
            if (self.list_widget.item(row).data(UR) or None) == state["pick"]:
                self.list_widget.setCurrentRow(row)
        return QDialog.DialogCode.Accepted if state["accept"] else QDialog.DialogCode.Rejected

    monkeypatch.setattr(FolderPickerDialog, "exec", fake_exec)
    return state


class TestMoveToFolder:
    def test_single_connection_picker_lists_root_and_connection_folders_only(
        self, env: _Env, picker: dict[str, Any]
    ) -> None:
        picker["pick"] = "Lab"
        env.trigger(_find(env.sl, "top-1"), "action_ctx_move_connection_to_folder")
        assert picker["choices"][0] is None
        assert set(picker["choices"][1:]) == {
            "Prod",
            "Prod/Web",
            "Prod/Web/Edge",
            "Lab",
            "Empty",
        }
        assert "Teams" not in picker["choices"]  # group folder
        assert {c.id: c.folder for c in env.doc.connections}["top-1"] == "Lab"
        assert _parent_id(_find(env.sl, "top-1")) == folder_item_id("connections", "Lab")
        assert {c.id: c.folder for c in env.saved().connections}["top-1"] == "Lab"

    def test_group_picker_lists_group_folders_only(self, env: _Env, picker: dict[str, Any]) -> None:
        picker["pick"] = "Spare"
        env.trigger(_find(env.sl, "g-root"), "action_ctx_move_group_to_folder")
        assert set(picker["choices"][1:]) == {"Teams", "Teams/Core", "Prod", "Spare"}
        assert {g.id: g.folder for g in env.doc.groups}["g-root"] == "Spare"
        assert {g.id: g.folder for g in env.saved().groups}["g-root"] == "Spare"

    def test_to_top_level(self, env: _Env, picker: dict[str, Any]) -> None:
        picker["pick"] = None
        env.trigger(_find(env.sl, "edge-1"), "action_ctx_move_connection_to_folder")
        assert {c.id: c.folder for c in env.doc.connections}["edge-1"] is None
        assert _parent_id(_find(env.sl, "edge-1")) == CONN

    def test_multi_selection_moves_only_matching_type(
        self, env: _Env, picker: dict[str, Any]
    ) -> None:
        for cid in ("web-1", "top-1", "lab-1", "g-core"):  # 3 connections + 1 group
            _find(env.sl, cid).setSelected(True)
        picker["pick"] = "Empty"
        env.trigger(_find(env.sl, "top-1"), "action_ctx_move_connection_to_folder")
        folders = {c.id: c.folder for c in env.doc.connections}
        assert folders["web-1"] == folders["top-1"] == folders["lab-1"] == "Empty"
        assert folders["edge-1"] == "Prod/Web/Edge"  # unselected untouched
        assert {g.id: g.folder for g in env.doc.groups}["g-core"] == "Teams/Core"

    def test_multi_selection_of_groups(self, env: _Env, picker: dict[str, Any]) -> None:
        for gid in ("g-core", "g-root", "lab-1"):
            _find(env.sl, gid).setSelected(True)
        picker["pick"] = "Spare"
        env.trigger(_find(env.sl, "g-root"), "action_ctx_move_group_to_folder")
        groups = {g.id: g.folder for g in env.doc.groups}
        assert groups["g-core"] == groups["g-root"] == "Spare"
        assert groups["g-prod"] == "Prod"
        assert {c.id: c.folder for c in env.doc.connections}["lab-1"] == "Lab"

    def test_right_click_outside_selection_moves_only_clicked(
        self, env: _Env, picker: dict[str, Any]
    ) -> None:
        for cid in ("web-1", "lab-1"):
            _find(env.sl, cid).setSelected(True)
        picker["pick"] = "Empty"
        env.trigger(_find(env.sl, "top-1"), "action_ctx_move_connection_to_folder")
        folders = {c.id: c.folder for c in env.doc.connections}
        assert folders["top-1"] == "Empty" and folders["web-1"] == "Prod/Web"

    def test_cancel_changes_nothing(self, env: _Env, picker: dict[str, Any]) -> None:
        picker["accept"] = False
        picker["pick"] = "Lab"
        before = env.doc.model_dump()
        env.trigger(_find(env.sl, "top-1"), "action_ctx_move_connection_to_folder")
        assert env.doc.model_dump() == before

    def test_trees_stay_independent_with_same_named_folders(
        self, env: _Env, picker: dict[str, Any]
    ) -> None:
        # "Prod" exists in both trees (connections and groups).
        picker["pick"] = "Prod"
        env.trigger(_find(env.sl, "top-1"), "action_ctx_move_connection_to_folder")
        assert {c.id: c.folder for c in env.doc.connections}["top-1"] == "Prod"
        assert {g.id: g.folder for g in env.doc.groups}["g-root"] is None
        assert _parent_id(_find(env.sl, "g-root")) == GRPS
        assert _parent_id(_find(env.sl, "g-prod")) == folder_item_id("groups", "Prod")
        picker["pick"] = "Prod"
        env.trigger(_find(env.sl, "g-root"), "action_ctx_move_group_to_folder")
        assert {g.id: g.folder for g in env.doc.groups}["g-root"] == "Prod"
        assert {c.id: c.folder for c in env.doc.connections}["lab-1"] == "Lab"

    def test_real_picker_dialog_object_names_and_selection(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        dlg = FolderPickerDialog(["B", "A", "A/Sub"], current="A")
        qtbot.addWidget(dlg)
        assert dlg.objectName() == "dlg_folder_picker" and dlg.accessibleName()
        assert dlg.list_widget.objectName() == "list_folder_picker"
        assert dlg.choices() == [None, "A", "A/Sub", "B"]
        assert dlg.selected_folder() == "A"
        dlg.list_widget.setCurrentRow(0)
        assert dlg.selected_folder() is None


# ---------------------------------------------------------------------------
# Editors: Folder field
# ---------------------------------------------------------------------------

_LOCAL = {
    "id": "loc-one",
    "name": "Loc One",
    "launch_profile": "claude-local",
    "project_folder": "/tmp",
    "claude_options": "--resume",
}


def _conn_dlg(qtbot, data: dict[str, Any] | None, **kw: Any) -> ConnectionEditorDialog:  # type: ignore[no-untyped-def]
    dlg = ConnectionEditorDialog(
        connection_data=data,
        is_new=data is None,
        key_service=MagicMock(),
        key_discovery_service=MagicMock(),
        **kw,
    )
    qtbot.addWidget(dlg)
    return dlg


def _group_dlg(qtbot, data: dict[str, Any] | None, **kw: Any) -> GroupEditorDialog:  # type: ignore[no-untyped-def]
    dlg = GroupEditorDialog(
        group_data=data, all_connections=[], available_layout_ids=[], is_new=data is None, **kw
    )
    qtbot.addWidget(dlg)
    return dlg


_GROUP = {"id": "grp-one", "name": "Grp One", "members": []}


class TestConnectionEditorFolder:
    def test_field_has_names_and_offers_existing_folders(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        dlg = _conn_dlg(qtbot, None, available_folders=["Prod/Web", "Lab"])
        f = dlg._folder_field
        assert f.combo.objectName() == "combo_folder" and f.combo.accessibleName()
        assert f.err.objectName() == "error_folder" and f.err.accessibleName()
        assert [f.combo.itemText(i) for i in range(f.combo.count())] == ["Lab", "Prod/Web"]
        assert f.combo.isEditable()

    def test_create_with_folder(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        dlg = _conn_dlg(qtbot, None, available_folders=["Lab"])
        dlg._edit_name.setText("Brand New")
        dlg._form.load_data(_LOCAL)
        dlg._folder_field.combo.setEditText("Lab/Sub")
        data = dlg.get_connection_data()
        assert data["folder"] == "Lab/Sub"
        assert ClaudeLocalConnection.model_validate(data).folder == "Lab/Sub"

    def test_create_defaults_to_root_and_honours_default_folder(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        assert _conn_dlg(qtbot, None).get_connection_data()["folder"] is None
        dlg = _conn_dlg(qtbot, None, default_folder="Prod/Web", available_folders=["Prod/Web"])
        assert dlg.get_connection_data()["folder"] == "Prod/Web"

    def test_edit_loads_and_keeps_folder(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        dlg = _conn_dlg(qtbot, {**_LOCAL, "folder": "Prod/Web"}, available_folders=["Prod/Web"])
        assert dlg._folder_field.combo.currentText() == "Prod/Web"
        assert dlg.get_connection_data()["folder"] == "Prod/Web"

    def test_edit_change_folder(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        dlg = _conn_dlg(qtbot, {**_LOCAL, "folder": "Prod"}, available_folders=["Prod", "Lab"])
        dlg._folder_field.combo.setCurrentIndex(0)  # "Lab"
        assert dlg.get_connection_data()["folder"] == "Lab"

    def test_clear_to_root(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        dlg = _conn_dlg(qtbot, {**_LOCAL, "folder": "Prod"}, available_folders=["Prod"])
        dlg._folder_field.combo.setEditText("")
        assert dlg._btn_save.isEnabled()
        assert dlg.get_connection_data()["folder"] is None
        dlg._folder_field.combo.setEditText("   ")
        assert dlg.get_connection_data()["folder"] is None

    def test_whitespace_is_normalized(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        dlg = _conn_dlg(qtbot, {**_LOCAL}, available_folders=[])
        dlg._folder_field.combo.setEditText(" Prod / Web ")
        assert dlg.get_connection_data()["folder"] == "Prod/Web"

    @pytest.mark.parametrize(
        "bad",
        [
            "/Prod",
            "Prod/",
            "Prod//Web",
            "a\nb",
            "a\tb",
            "x" * 65,
            "/".join("d" * 1 for _ in range(9)),
        ],
    )
    def test_invalid_input_blocks_save_with_message(self, qtbot, bad: str) -> None:  # type: ignore[no-untyped-def]
        dlg = _conn_dlg(qtbot, {**_LOCAL})
        assert dlg._btn_save.isEnabled()
        dlg._folder_field.combo.setEditText(bad)
        assert dlg._folder_field.error()
        assert not dlg._folder_field.err.isHidden()
        assert not dlg._btn_save.isEnabled()
        assert "Folder:" in dlg._btn_save.toolTip()
        dlg._on_save()
        assert dlg.result() != QDialog.DialogCode.Accepted
        dlg._folder_field.combo.setEditText("Fine")
        assert not dlg._folder_field.error() and dlg._btn_save.isEnabled()

    def test_main_window_round_trip_saves_folder(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conn = env.doc.connections[
            env.doc.connections.index(env.win._find_connection_by_id("top-1"))
        ]
        seen: dict[str, Any] = {}

        def fake_exec(self: ConnectionEditorDialog) -> int:
            seen["folders"] = [
                self._folder_field.combo.itemText(i)
                for i in range(self._folder_field.combo.count())
            ]
            seen["initial"] = self._folder_field.combo.currentText()
            self._folder_field.combo.setEditText("Brand/New")
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(ConnectionEditorDialog, "exec", fake_exec)
        env.win._open_connection_editor(conn)
        assert seen["initial"] == "" and "Prod/Web" in seen["folders"]
        assert "Teams" not in seen["folders"]
        assert env.win._find_connection_by_id("top-1").folder == "Brand/New"
        assert {c.id: c.folder for c in env.saved().connections}["top-1"] == "Brand/New"
        assert _has(env.sl, folder_item_id("connections", "Brand/New"))

    def test_editing_a_foldered_connection_keeps_its_folder(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            ConnectionEditorDialog, "exec", lambda self: QDialog.DialogCode.Accepted
        )
        env.win._open_connection_editor(env.win._find_connection_by_id("edge-1"))
        assert env.win._find_connection_by_id("edge-1").folder == "Prod/Web/Edge"

    def test_new_connection_from_folder_context_lands_in_folder(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_exec(self: ConnectionEditorDialog) -> int:
            assert self._folder_field.combo.currentText() == "Prod/Web"
            self._edit_name.setText("Fresh One")
            self._form.load_data(_LOCAL)
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(ConnectionEditorDialog, "exec", fake_exec)
        env.trigger(
            _folder(env.sl, "connections", "Prod/Web"), "action_ctx_sidebar_folder_new_connection"
        )
        assert env.win._find_connection_by_id("fresh-one").folder == "Prod/Web"
        assert {c.id: c.folder for c in env.saved().connections}["fresh-one"] == "Prod/Web"


class TestGroupEditorFolder:
    def test_field_has_names_and_offers_folders(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        dlg = _group_dlg(qtbot, None, available_folders=["Teams", "Teams/Core"])
        f = dlg._folder_field
        assert f.combo.objectName() == "combo_folder" and f.err.objectName() == "error_folder"
        assert [f.combo.itemText(i) for i in range(f.combo.count())] == ["Teams", "Teams/Core"]

    def test_create(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        dlg = _group_dlg(qtbot, None, available_folders=["Teams"])
        dlg._edit_name.setText("New Team")
        dlg._folder_field.combo.setEditText("Teams/New")
        data = dlg.get_group_data()
        assert data["folder"] == "Teams/New"
        assert Group.model_validate(data).folder == "Teams/New"

    def test_create_defaults(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        assert _group_dlg(qtbot, None).get_group_data()["folder"] is None
        dlg = _group_dlg(qtbot, None, default_folder="Teams", available_folders=["Teams"])
        assert dlg.get_group_data()["folder"] == "Teams"

    def test_edit_loads_changes_and_clears(self, qtbot) -> None:  # type: ignore[no-untyped-def]
        dlg = _group_dlg(qtbot, {**_GROUP, "folder": "Teams"}, available_folders=["Teams", "Z"])
        assert dlg._folder_field.combo.currentText() == "Teams"
        assert dlg.get_group_data()["folder"] == "Teams"
        dlg._folder_field.combo.setCurrentIndex(1)
        assert dlg.get_group_data()["folder"] == "Z"
        dlg._folder_field.combo.setEditText("")
        assert dlg.get_group_data()["folder"] is None
        assert Group.model_validate(dlg.get_group_data()).folder is None

    @pytest.mark.parametrize("bad", ["/Teams", "Teams/", "A//B", "a\nb", "a\tb", "x" * 65])
    def test_invalid_input_blocks_save(self, qtbot, bad: str) -> None:  # type: ignore[no-untyped-def]
        dlg = _group_dlg(qtbot, {**_GROUP})
        assert dlg._btn_save.isEnabled()
        dlg._folder_field.combo.setEditText(bad)
        assert dlg._folder_field.error() and not dlg._btn_save.isEnabled()
        dlg._on_save()
        assert dlg.result() != QDialog.DialogCode.Accepted
        dlg._folder_field.combo.setEditText("")
        assert dlg._btn_save.isEnabled()

    def test_main_window_round_trip_saves_folder(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        grp = env.win._find_group_by_id("g-root")

        def fake_exec(self: GroupEditorDialog) -> int:
            self._folder_field.combo.setEditText("Teams/Core")
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(GroupEditorDialog, "exec", fake_exec)
        env.win._open_group_editor(grp)
        assert env.win._find_group_by_id("g-root").folder == "Teams/Core"
        assert {g.id: g.folder for g in env.saved().groups}["g-root"] == "Teams/Core"
        assert _parent_id(_find(env.sl, "g-root")) == folder_item_id("groups", "Teams/Core")

    def test_editing_a_foldered_group_keeps_its_folder(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(GroupEditorDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
        env.win._open_group_editor(env.win._find_group_by_id("g-core"))
        assert env.win._find_group_by_id("g-core").folder == "Teams/Core"


# ---------------------------------------------------------------------------
# Drag and drop
# ---------------------------------------------------------------------------


def _drop(env: _Env, mime_format: str | None, payload: str, target: QTreeWidgetItem) -> QDropEvent:
    """Drive ``dropEvent`` directly with a synthetic drop on *target*."""
    mime = QMimeData()
    if mime_format is not None:
        mime.setData(mime_format, payload.encode("utf-8"))
    rect = env.sl.tree.visualItemRect(target)
    ev = QDropEvent(
        QPointF(rect.center()),
        Qt.DropAction.MoveAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    env.sl.tree.dropEvent(ev)
    return ev


CONN_MIME = sl_mod._MIME_CONNECTION_ID
GROUP_MIME = sl_mod._MIME_GROUP_ID
FOLDER_MIME = sl_mod._MIME_FOLDER


class TestDragAndDrop:
    def test_connection_into_folder_and_back_to_root(self, env: _Env) -> None:
        ev = _drop(env, CONN_MIME, "top-1", _folder(env.sl, "connections", "Lab"))
        assert ev.isAccepted()
        assert env.win._find_connection_by_id("top-1").folder == "Lab"
        assert {c.id: c.folder for c in env.saved().connections}["top-1"] == "Lab"
        _drop(env, CONN_MIME, "top-1", env.sl._cat_connections)
        assert env.win._find_connection_by_id("top-1").folder is None
        assert _parent_id(_find(env.sl, "top-1")) == CONN

    def test_connection_out_of_nested_folder_to_root(self, env: _Env) -> None:
        _drop(env, CONN_MIME, "edge-1", env.sl._cat_connections)
        assert env.win._find_connection_by_id("edge-1").folder is None

    def test_drop_on_a_sibling_item_files_into_its_folder(self, env: _Env) -> None:
        _drop(env, CONN_MIME, "top-1", _find(env.sl, "lab-1"))
        assert env.win._find_connection_by_id("top-1").folder == "Lab"

    def test_group_into_and_out_of_folder(self, env: _Env) -> None:
        _drop(env, GROUP_MIME, "g-root", _folder(env.sl, "groups", "Teams/Core"))
        assert env.win._find_group_by_id("g-root").folder == "Teams/Core"
        _drop(env, GROUP_MIME, "g-root", env.sl._cat_groups)
        assert env.win._find_group_by_id("g-root").folder is None
        assert {g.id: g.folder for g in env.saved().groups}["g-root"] is None

    def test_multi_selected_connections_move_together(self, env: _Env) -> None:
        for cid in ("top-1", "web-1", "g-core"):
            _find(env.sl, cid).setSelected(True)
        _drop(env, CONN_MIME, "top-1", _folder(env.sl, "connections", "Lab"))
        folders = {c.id: c.folder for c in env.doc.connections}
        assert folders["top-1"] == folders["web-1"] == "Lab"
        assert {g.id: g.folder for g in env.doc.groups}["g-core"] == "Teams/Core"

    def test_unselected_drag_source_moves_only_itself(self, env: _Env) -> None:
        _find(env.sl, "web-1").setSelected(True)
        _drop(env, CONN_MIME, "top-1", _folder(env.sl, "connections", "Lab"))
        folders = {c.id: c.folder for c in env.doc.connections}
        assert folders["top-1"] == "Lab" and folders["web-1"] == "Prod/Web"

    def test_folder_into_folder(self, env: _Env) -> None:
        _drop(env, FOLDER_MIME, "connections:Lab", _folder(env.sl, "connections", "Prod/Web"))
        folders = {c.id: c.folder for c in env.doc.connections}
        assert folders["lab-1"] == "Prod/Web/Lab"
        tree = _folders_in_tree(env.sl, "connections")
        assert "Prod/Web/Lab" in tree and "Lab" not in tree
        assert "Prod/Web/Lab" in {c.folder for c in env.saved().connections}

    def test_folder_with_contents_onto_category_root(self, env: _Env) -> None:
        _drop(env, FOLDER_MIME, "connections:Prod/Web", env.sl._cat_connections)
        folders = {c.id: c.folder for c in env.doc.connections}
        assert folders["web-1"] == "Web" and folders["edge-1"] == "Web/Edge"
        assert folders["db-1"] == "Prod"

    def test_folder_expansion_follows_move(self, env: _Env) -> None:
        env.sl.set_folder_expanded("connections", "Prod/Web", False)
        _drop(env, FOLDER_MIME, "connections:Prod/Web", env.sl._cat_connections)
        assert not _folder(env.sl, "connections", "Web").isExpanded()

    @pytest.mark.parametrize("dest", ["Prod", "Prod/Web", "Prod/Web/Edge"])
    def test_folder_into_itself_or_descendant_rejected(self, env: _Env, dest: str) -> None:
        before = env.doc.model_dump()
        ev = _drop(env, FOLDER_MIME, "connections:Prod", _folder(env.sl, "connections", dest))
        assert not ev.isAccepted()
        assert env.doc.model_dump() == before

    def test_folder_onto_leaf_inside_its_own_subtree_rejected(self, env: _Env) -> None:
        before = env.doc.model_dump()
        ev = _drop(env, FOLDER_MIME, "connections:Prod", _find(env.sl, "edge-1"))
        assert not ev.isAccepted()
        assert env.doc.model_dump() == before

    def test_folder_name_collision_rejected(self, env: _Env) -> None:
        env.doc.connection_folders.append("Lab/Web")
        env.win.load_document(env.doc)
        before = env.doc.model_dump()
        _drop(env, FOLDER_MIME, "connections:Prod/Web", _folder(env.sl, "connections", "Lab"))
        assert env.doc.model_dump() == before
        assert len(env.warnings) == 1 and "already exists" in env.warnings[0]

    @pytest.mark.parametrize(
        ("fmt", "payload", "target_kind", "target"),
        [
            (CONN_MIME, "top-1", "groups", "Teams"),  # connection onto a group folder
            (CONN_MIME, "top-1", "groups", None),  # ... the Groups category root
            (CONN_MIME, "top-1", "groups-leaf", "g-core"),  # ... a group row
            (GROUP_MIME, "g-root", "connections", "Prod"),  # group onto a connection folder
            (GROUP_MIME, "g-root", "connections", None),
            (GROUP_MIME, "g-root", "connections-leaf", "lab-1"),
            (FOLDER_MIME, "connections:Lab", "groups", "Teams"),  # folder across trees
            (FOLDER_MIME, "groups:Spare", "connections", "Prod"),
            (FOLDER_MIME, "groups:Spare", "connections", None),
        ],
    )
    def test_cross_tree_drops_rejected(
        self, env: _Env, fmt: str, payload: str, target_kind: str, target: str | None
    ) -> None:
        before = env.doc.model_dump()
        if target_kind.endswith("-leaf"):
            item = _find(env.sl, target or "")
        elif target is None:
            item = env.sl._cat_connections if target_kind == "connections" else env.sl._cat_groups
        else:
            item = _folder(env.sl, target_kind, target)
        ev = _drop(env, fmt, payload, item)
        assert not ev.isAccepted()
        assert env.doc.model_dump() == before

    def test_drop_on_discovered_row_or_empty_area_or_foreign_mime_rejected(self, env: _Env) -> None:
        env.sl.set_discovered_sessions(
            [
                SimpleNamespace(
                    pid=7,
                    kind="unknown",
                    cwd="",
                    host="",
                    user="",
                    tty="",
                    cmdline="x",
                    suggested_connection_id=None,
                    remote_cwd="",
                )  # type: ignore[list-item]
            ]
        )
        before = env.doc.model_dump()
        assert not _drop(env, CONN_MIME, "top-1", _find(env.sl, "discovered:7")).isAccepted()
        mime = QMimeData()
        mime.setData(CONN_MIME, b"top-1")
        assert env.sl.tree.resolve_drop(mime, QPoint(1, 5000)) is None
        assert not _drop(env, None, "", env.sl._cat_connections).isAccepted()
        assert not _drop(env, "text/plain", "x", env.sl._cat_connections).isAccepted()
        assert env.doc.model_dump() == before

    def test_drop_does_not_use_qt_internal_move(self, env: _Env) -> None:
        tree = env.sl.tree
        assert tree.dragDropMode() != tree.DragDropMode.InternalMove
        assert tree.acceptDrops()
        # The rows are recreated from the document, never reparented in place.
        old = _find(env.sl, "top-1")
        _drop(env, CONN_MIME, "top-1", _folder(env.sl, "connections", "Lab"))
        assert _find(env.sl, "top-1") is not old or _parent_id(old) != CONN

    def test_unknown_ids_are_ignored(self, env: _Env) -> None:
        before = env.doc.model_dump()
        _drop(env, CONN_MIME, "no-such-id", _folder(env.sl, "connections", "Lab"))
        assert env.doc.model_dump() == before

    def test_dragmove_accepts_valid_and_rejects_invalid(self, env: _Env) -> None:
        from PySide6.QtGui import QDragMoveEvent

        def move(fmt: str, payload: str, target: QTreeWidgetItem) -> bool:
            mime = QMimeData()
            mime.setData(fmt, payload.encode())
            rect = env.sl.tree.visualItemRect(target)
            ev = QDragMoveEvent(
                rect.center(),
                Qt.DropAction.MoveAction,
                mime,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ev.ignore()
            env.sl.tree.dragMoveEvent(ev)
            return ev.isAccepted()

        assert move(CONN_MIME, "top-1", _folder(env.sl, "connections", "Lab"))
        assert not move(CONN_MIME, "top-1", _folder(env.sl, "groups", "Teams"))
        assert move(FOLDER_MIME, "connections:Lab", env.sl._cat_connections)
        assert not move(FOLDER_MIME, "connections:Prod", _folder(env.sl, "connections", "Prod/Web"))

    def test_dragenter_only_accepts_sidebar_payloads(self, env: _Env) -> None:
        from PySide6.QtGui import QDragEnterEvent

        def enter(fmt: str) -> bool:
            mime = QMimeData()
            mime.setData(fmt, b"x")
            ev = QDragEnterEvent(
                QPoint(2, 2),
                Qt.DropAction.MoveAction,
                mime,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            ev.ignore()
            env.sl.tree.dragEnterEvent(ev)
            return ev.isAccepted()

        assert enter(CONN_MIME) and enter(GROUP_MIME) and enter(FOLDER_MIME)
        assert not enter("text/plain")


# ---------------------------------------------------------------------------
# Drag source: canvas payload unchanged; folders/groups never carry it
# ---------------------------------------------------------------------------


class _FakeDrag:
    instances: ClassVar[list[_FakeDrag]] = []

    def __init__(self, _src: Any) -> None:
        self.mime: Any = None
        self.action: Any = None
        _FakeDrag.instances.append(self)

    def setMimeData(self, mime: Any) -> None:
        self.mime = mime

    def exec(self, action: Any = None) -> None:
        self.action = action


class TestDragSources:
    @pytest.fixture(autouse=True)
    def _fake_drag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _FakeDrag.instances = []
        monkeypatch.setattr(sl_mod, "QDrag", _FakeDrag)

    def test_connection_inside_a_folder_still_drags_to_the_canvas(self, env: _Env) -> None:
        tree = env.sl.tree
        tree.setCurrentItem(_find(env.sl, "edge-1"))
        tree.startDrag(Qt.DropAction.CopyAction)
        assert len(_FakeDrag.instances) == 1
        mime = _FakeDrag.instances[0].mime
        assert mime.formats() == [CONN_MIME]
        assert bytes(mime.data(CONN_MIME).data()) == b"edge-1"

    def test_folder_row_never_produces_the_canvas_payload(self, env: _Env) -> None:
        tree = env.sl.tree
        tree.setCurrentItem(_folder(env.sl, "connections", "Prod"))
        tree.startDrag(Qt.DropAction.CopyAction)
        assert _FakeDrag.instances == []
        tree.begin_sidebar_drag(_folder(env.sl, "connections", "Prod"))
        mime = _FakeDrag.instances[0].mime
        assert not mime.hasFormat(CONN_MIME)
        assert bytes(mime.data(FOLDER_MIME).data()) == b"connections:Prod"

    def test_group_row_drags_with_its_own_payload_only(self, env: _Env) -> None:
        tree = env.sl.tree
        tree.begin_sidebar_drag(_find(env.sl, "g-core"))
        mime = _FakeDrag.instances[0].mime
        assert mime.formats() == [GROUP_MIME]
        assert bytes(mime.data(GROUP_MIME).data()) == b"g-core"

    @pytest.mark.parametrize("item_id", ["category_cat_connections", "top-1"])
    def test_sidebar_drag_ignores_other_rows(self, env: _Env, item_id: str) -> None:
        env.sl.tree.begin_sidebar_drag(_find(env.sl, item_id))
        assert _FakeDrag.instances == []

    def test_mouse_drag_on_folder_and_group_rows_starts_sidebar_drag(
        self,
        env: _Env,
        qtbot,  # type: ignore[no-untyped-def]
    ) -> None:
        from PySide6.QtGui import QMouseEvent

        tree = env.sl.tree
        for item, expect in (
            (_folder(env.sl, "connections", "Prod"), FOLDER_MIME),
            (_find(env.sl, "g-core"), GROUP_MIME),
        ):
            _FakeDrag.instances.clear()
            center = QPointF(tree.visualItemRect(item).center())
            far = center + QPointF(60, 0)

            def ev(kind: QMouseEvent.Type, pos: QPointF, buttons: Qt.MouseButton) -> QMouseEvent:
                return QMouseEvent(
                    kind,
                    pos,
                    tree.viewport().mapToGlobal(pos.toPoint()),
                    Qt.MouseButton.LeftButton,
                    buttons,
                    Qt.KeyboardModifier.NoModifier,
                )

            tree.mousePressEvent(
                ev(QMouseEvent.Type.MouseButtonPress, center, Qt.MouseButton.LeftButton)
            )
            tree.mouseMoveEvent(ev(QMouseEvent.Type.MouseMove, far, Qt.MouseButton.LeftButton))
            assert len(_FakeDrag.instances) == 1
            assert _FakeDrag.instances[0].mime.formats() == [expect]
            tree.mouseReleaseEvent(
                ev(QMouseEvent.Type.MouseButtonRelease, far, Qt.MouseButton.NoButton)
            )


# ---------------------------------------------------------------------------
# Persistence & expansion
# ---------------------------------------------------------------------------


class TestPersistence:
    def test_saved_yaml_reflects_each_mutation(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env.name_prompt(monkeypatch, "Fresh")
        env.trigger(env.sl._cat_connections, "action_ctx_sidebar_cat_new_folder")
        raw = _safe_load(env.cfg.read_text(encoding="utf-8"))
        assert "Fresh" in raw["connection_folders"]
        env.trigger(_folder(env.sl, "connections", "Fresh"), "action_ctx_sidebar_folder_delete")
        raw = _safe_load(env.cfg.read_text(encoding="utf-8"))
        assert "Fresh" not in raw.get("connection_folders", [])

    def test_collapsed_folders_stay_collapsed_across_a_mutation(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        env.sl.set_folder_expanded("connections", "Prod/Web", False)
        env.sl.set_folder_expanded("groups", "Teams", False)
        env.name_prompt(monkeypatch, "Fresh")
        env.trigger(env.sl._cat_connections, "action_ctx_sidebar_cat_new_folder")
        assert not _folder(env.sl, "connections", "Prod/Web").isExpanded()
        assert not _folder(env.sl, "groups", "Teams").isExpanded()
        assert _folder(env.sl, "connections", "Fresh").isExpanded()

    def test_failed_save_is_reported_but_document_state_kept(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            env.win._services.repository, "save", MagicMock(side_effect=OSError("disk full"))
        )
        env.name_prompt(monkeypatch, "Fresh")
        env.trigger(env.sl._cat_connections, "action_ctx_sidebar_cat_new_folder")
        assert any("disk full" in w for w in env.warnings)

    def test_no_test_uses_the_real_home_config(self, env: _Env) -> None:
        assert env.win._config_path() == env.cfg
        assert Path.home() / ".cpsm.yaml" != env.cfg


# ---------------------------------------------------------------------------
# Expansion state is kept by the itemExpanded/itemCollapsed signals alone
# (the former `_capture_expansion` snapshot was redundant and was removed)
# ---------------------------------------------------------------------------


class TestExpansionStateWithoutSnapshot:
    @pytest.fixture()
    def sl(self, qtbot) -> SessionListWidget:  # type: ignore[no-untyped-def]
        w = SessionListWidget()
        qtbot.addWidget(w)
        w.load_document(_doc())
        w.show()
        return w

    def test_snapshot_helper_is_gone(self, sl: SessionListWidget) -> None:
        assert not hasattr(sl, "_capture_expansion")

    def test_user_collapse_survives_every_kind_of_rebuild(self, sl: SessionListWidget) -> None:
        _folder(sl, "connections", "Prod/Web").setExpanded(False)
        _folder(sl, "groups", "Teams").setExpanded(False)
        for rebuild in (
            sl._render,
            lambda: sl._alpha_only.setChecked(True),
            lambda: sl.load_document(_doc()),
            lambda: sl.set_discovered_sessions([]),
        ):
            rebuild()
            assert not _folder(sl, "connections", "Prod/Web").isExpanded()
            assert not _folder(sl, "groups", "Teams").isExpanded()
            assert _folder(sl, "connections", "Prod").isExpanded()

    def test_user_expand_survives_rebuild(self, sl: SessionListWidget) -> None:
        sl.set_folder_expanded("connections", "Prod", False)
        sl._render()
        _folder(sl, "connections", "Prod").setExpanded(True)
        sl._render()
        assert _folder(sl, "connections", "Prod").isExpanded()

    def test_search_does_not_clobber_saved_state(self, sl: SessionListWidget) -> None:
        _folder(sl, "connections", "Prod/Web").setExpanded(False)
        sl._search.setText("web")
        assert _folder(sl, "connections", "Prod/Web").isExpanded()  # forced open
        _folder(sl, "connections", "Prod/Web").setExpanded(False)  # collapsed while searching
        sl._search.clear()
        assert not _folder(sl, "connections", "Prod/Web").isExpanded()  # original state wins

    def test_reveal_folder_marks_ancestors_and_survives_render(self, sl: SessionListWidget) -> None:
        for p in ("Prod", "Prod/Web", "Prod/Web/Edge"):
            sl.set_folder_expanded("connections", p, False)
        sl.reveal_folder("connections", "Prod/Web/Edge", include_self=False)
        sl._render()
        assert _folder(sl, "connections", "Prod").isExpanded()
        assert _folder(sl, "connections", "Prod/Web").isExpanded()
        assert not _folder(sl, "connections", "Prod/Web/Edge").isExpanded()

    def test_remap_folder_expansion_drops_and_moves_keys(self, sl: SessionListWidget) -> None:
        sl.set_folder_expanded("connections", "Lab", False)
        sl.set_folder_expanded("groups", "Lab", False)
        sl.remap_folder_expansion("connections", lambda p: "Renamed" if p == "Lab" else p)
        assert not sl.is_folder_expanded("connections", "Renamed")
        assert sl.is_folder_expanded("connections", "Lab")  # key moved away -> default
        assert not sl.is_folder_expanded("groups", "Lab")  # other tree untouched
        sl.remap_folder_expansion("connections", lambda p: None)
        assert sl.is_folder_expanded("connections", "Renamed")


# ---------------------------------------------------------------------------
# Implied folders outlive their last item (delete / editor), and a rejected
# edit is reported instead of silently dropped
# ---------------------------------------------------------------------------


class TestImpliedFoldersSurvive:
    """In ``_doc()`` the connection folder ``Lab`` and the group folders
    ``Teams`` / ``Teams/Core`` exist only because an item sits in them."""

    @staticmethod
    def _yes(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes
        )

    def _assert_connection_folder_kept(self, env: _Env, path: str) -> None:
        assert path in env.doc.connection_folders
        assert path in env.saved().connection_folders
        assert _has(env.sl, folder_item_id("connections", path))

    def _assert_group_folders_kept(self, env: _Env, *paths: str) -> None:
        for path in paths:
            assert path in env.doc.group_folders
            assert path in env.saved().group_folders
            assert _has(env.sl, folder_item_id("groups", path))

    def test_preconditions_folders_are_implied_only(self, env: _Env) -> None:
        assert "Lab" not in env.doc.connection_folders
        assert not {"Teams", "Teams/Core"} & set(env.doc.group_folders)

    def test_deleting_last_connection_keeps_its_folder(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._yes(monkeypatch)
        env.win._delete_connection(env.win._find_connection_by_id("lab-1"))
        assert env.win._find_connection_by_id("lab-1") is None
        self._assert_connection_folder_kept(env, "Lab")

    def test_deleting_last_group_keeps_its_folders(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._yes(monkeypatch)
        env.win._delete_group(env.win._find_group_by_id("g-core"))
        assert env.win._find_group_by_id("g-core") is None
        self._assert_group_folders_kept(env, "Teams", "Teams/Core")

    def test_cancelled_delete_changes_nothing(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.No)
        before_doc, before_disk = env.doc.model_dump(), env.cfg.read_bytes()
        env.win._delete_connection(env.win._find_connection_by_id("lab-1"))
        env.win._delete_group(env.win._find_group_by_id("g-core"))
        assert env.doc.model_dump() == before_doc
        assert env.cfg.read_bytes() == before_disk

    def test_editing_connection_out_of_its_folder_keeps_the_folder(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_exec(self: ConnectionEditorDialog) -> int:
            self._folder_field.combo.setEditText("")
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(ConnectionEditorDialog, "exec", fake_exec)
        env.win._open_connection_editor(env.win._find_connection_by_id("lab-1"))
        assert env.win._find_connection_by_id("lab-1").folder is None
        self._assert_connection_folder_kept(env, "Lab")

    def test_editing_group_out_of_its_folder_keeps_the_folders(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_exec(self: GroupEditorDialog) -> int:
            self._folder_field.combo.setEditText("")
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(GroupEditorDialog, "exec", fake_exec)
        env.win._open_group_editor(env.win._find_group_by_id("g-core"))
        assert env.win._find_group_by_id("g-core").folder is None
        self._assert_group_folders_kept(env, "Teams", "Teams/Core")

    def test_rejected_connection_edit_is_reported_not_dropped(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        conn = env.win._find_connection_by_id("lab-1")
        bad = {**conn.model_dump(), "project_folder": None}  # fails the model
        monkeypatch.setattr(
            ConnectionEditorDialog, "exec", lambda self: QDialog.DialogCode.Accepted
        )
        monkeypatch.setattr(ConnectionEditorDialog, "get_connection_data", lambda self: bad)
        before_doc, before_disk = env.doc.model_dump(), env.cfg.read_bytes()
        env.win._open_connection_editor(conn)
        assert len(env.warnings) == 1 and "project_folder" in env.warnings[0]
        assert env.doc.model_dump() == before_doc
        assert env.cfg.read_bytes() == before_disk

    def test_rejected_group_edit_is_reported_not_dropped(
        self, env: _Env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        grp = env.win._find_group_by_id("g-root")
        bad = {**grp.model_dump(), "folder": "bad//path"}  # fails the model
        monkeypatch.setattr(GroupEditorDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
        monkeypatch.setattr(GroupEditorDialog, "get_group_data", lambda self: bad)
        before_doc, before_disk = env.doc.model_dump(), env.cfg.read_bytes()
        env.win._open_group_editor(grp)
        assert len(env.warnings) == 1 and "folder" in env.warnings[0]
        assert env.doc.model_dump() == before_doc
        assert env.cfg.read_bytes() == before_disk
