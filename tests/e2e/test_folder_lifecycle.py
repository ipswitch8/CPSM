# -*- coding: utf-8 -*-
"""End-to-end folder lifecycle against a real MainWindow (offscreen).

Starting from a document with no folders, drive the same handlers the sidebar
context menus trigger (name prompt and folder picker patched, never a modal
dialog), save, then build a FRESH MainWindow from the same temporary config and
check that the rendered tree, the item ``folder`` values and the empty folders
all survived.  The config path is injected; the real ``~/.cpsm.yaml`` is only
ever ``os.stat``-ed (never opened) and the test fails if anything tries to open
it.
"""

from __future__ import annotations

import builtins
import io
import os
import re

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu, QMessageBox, QTreeWidgetItem

from cpsm.data.repository import CpsmRepository
from cpsm.data.schema import ClaudeLocalConnection, CpsmDocument, Group
from cpsm.ui.main_window import MainWindow
from cpsm.ui.widgets.session_list import SessionListWidget, folder_item_id

UR = Qt.ItemDataRole.UserRole
Tree = list[Any]  # nested: "item-id" or ("folder", path, [children])

REAL_CONFIG = Path(os.path.expanduser("~")) / ".cpsm.yaml"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _conn(cid: str) -> ClaudeLocalConnection:
    return ClaudeLocalConnection(
        id=cid,
        name=cid,
        launch_profile="claude-local",
        project_folder="~",
        claude_options="--resume",
    )


def _start_doc() -> CpsmDocument:
    return CpsmDocument(
        connections=[_conn("web-1"), _conn("db-1"), _conn("lab-1")],
        groups=[
            Group(id="g-a", name="alpha", members=["web-1"]),
            Group(id="g-b", name="beta", members=["db-1"]),
        ],
    )


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return st.st_mtime_ns, st.st_size


def _render(item: QTreeWidgetItem, sl: SessionListWidget) -> Tree:
    """Folder/leaf structure beneath *item* in display order."""
    out: Tree = []
    for i in range(item.childCount()):
        child = item.child(i)
        assert child is not None
        parsed = sl.folder_of_item(child)
        if parsed is not None:
            out.append(("folder", parsed[1], _render(child, sl)))
        else:
            out.append(str(child.data(0, UR)))
    return out


def _rendered(sl: SessionListWidget) -> dict[str, Tree]:
    return {
        "connections": _render(sl._cat_connections, sl),
        "groups": _render(sl._cat_groups, sl),
    }


def _find(sl: SessionListWidget, item_id: str) -> QTreeWidgetItem:
    stack = [sl.tree.topLevelItem(i) for i in range(sl.tree.topLevelItemCount())]
    while stack:
        it = stack.pop()
        if it is None:
            continue
        if it.data(0, UR) == item_id:
            return it
        stack.extend(it.child(i) for i in range(it.childCount()))
    raise AssertionError(f"{item_id} is not in the tree")


class _App:
    """MainWindow bound to *cfg* with captured menus / warnings."""

    def __init__(self, qtbot: Any, cfg: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = CpsmRepository()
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
        self.cfg = cfg
        self.menus: list[QMenu] = []
        self.warnings: list[str] = []
        monkeypatch.setattr(
            MainWindow, "_exec_menu", lambda _self, menu, _pos: self.menus.append(menu)
        )
        monkeypatch.setattr(
            QMessageBox, "warning", lambda *a, **kw: self.warnings.append(str(a[2]))
        )
        self.win = MainWindow(services=services, document=repo.load(cfg))
        qtbot.addWidget(self.win)
        self.win.show()
        self.monkeypatch = monkeypatch

    @property
    def sl(self) -> SessionListWidget:
        return self.win._session_list

    @property
    def doc(self) -> CpsmDocument:
        return self.win._document

    def trigger(self, item: QTreeWidgetItem, action_name: str) -> None:
        self.win._show_sidebar_item_menu(item, QPoint(0, 0))
        menu = self.menus[-1]
        act: QAction | None = next(
            (a for a in menu.actions() if a.objectName() == action_name), None
        )
        assert act is not None, f"{action_name} not in {[a.objectName() for a in menu.actions()]}"
        act.trigger()

    def answer_name(self, name: str | None) -> None:
        self.monkeypatch.setattr(self.win, "_ask_folder_name", lambda *a, **kw: name)

    def answer_picker(self, dest: str | None) -> None:
        self.monkeypatch.setattr(self.win, "_pick_folder", lambda *a, **kw: (True, dest))

    def new_root_folder(self, kind: str, name: str) -> None:
        cat = self.sl._cat_connections if kind == "connections" else self.sl._cat_groups
        self.answer_name(name)
        self.trigger(cat, "action_ctx_sidebar_cat_new_folder")

    def new_sub_folder(self, kind: str, parent: str, name: str) -> None:
        self.answer_name(name)
        self.trigger(
            _find(self.sl, folder_item_id(kind, parent)), "action_ctx_sidebar_folder_new_folder"
        )

    def move(self, kind: str, item_id: str, dest: str | None) -> None:
        self.answer_picker(dest)
        name = (
            "action_ctx_move_connection_to_folder"
            if kind == "connections"
            else "action_ctx_move_group_to_folder"
        )
        self.trigger(_find(self.sl, item_id), name)

    def rename(self, kind: str, path: str, new_name: str) -> None:
        self.answer_name(new_name)
        self.trigger(_find(self.sl, folder_item_id(kind, path)), "action_ctx_sidebar_folder_rename")

    def delete(self, kind: str, path: str) -> None:
        self.trigger(_find(self.sl, folder_item_id(kind, path)), "action_ctx_sidebar_folder_delete")


@pytest.fixture()
def guarded_home(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record (and fail on) any attempt to open the real ~/.cpsm.yaml."""
    real = os.path.realpath(REAL_CONFIG)
    attempts: list[str] = []
    orig_open, orig_os_open = builtins.open, os.open

    def _check(file: Any) -> None:
        try:
            if isinstance(file, (str, bytes, os.PathLike)) and os.path.realpath(file) == real:
                attempts.append(str(file))
        except (OSError, ValueError, TypeError):
            pass

    def spy_open(file: Any, *a: Any, **kw: Any) -> Any:
        _check(file)
        return orig_open(file, *a, **kw)

    def spy_os_open(path: Any, *a: Any, **kw: Any) -> Any:
        _check(path)
        return orig_os_open(path, *a, **kw)

    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(io, "open", spy_open)
    monkeypatch.setattr(os, "open", spy_os_open)
    return attempts


# ---------------------------------------------------------------------------
# The lifecycle
# ---------------------------------------------------------------------------


def test_folder_lifecycle_survives_a_restart(
    qtbot: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guarded_home: list[str]
) -> None:
    real_before = _stat_sig(REAL_CONFIG)
    cfg = tmp_path / "cpsm-e2e.yaml"
    CpsmRepository().save(_start_doc(), cfg)
    assert cfg.resolve() != REAL_CONFIG.resolve()
    # Opening any config lets the window add pre-existing, folder-unrelated
    # startup defaults (a default screen layout per group). Settle that once so
    # the starting document already carries them; the "unchanged until a folder
    # action" checks below then compare against a real no-folder document
    # rather than one the window would rewrite on open regardless of folders.
    original = cfg.read_bytes()
    settle = _App(qtbot, cfg, monkeypatch)
    settle.win.close()
    pristine = cfg.read_bytes()
    assert not re.search(rb"(?m)^\s*(folder|connection_folders|group_folders):", pristine)
    # Prove that settling only added layout defaults: strip them and the
    # settled document equals the original one.
    before = CpsmRepository().load(_write(tmp_path / "orig.yaml", original))
    after = CpsmRepository().load(cfg)
    assert {sl.id for sl in after.screen_layouts} >= {sl.id for sl in before.screen_layouts}
    stripped = after.model_copy(
        update={
            "screen_layouts": before.screen_layouts,
            "groups": [
                g.model_copy(update={"default_layout_id": b.default_layout_id})
                for g, b in zip(after.groups, before.groups, strict=True)
            ],
        }
    )
    assert stripped.model_dump() == before.model_dump()
    # A second open of the settled document writes nothing at all.
    reopen = _App(qtbot, cfg, monkeypatch)
    reopen.win.close()
    assert cfg.read_bytes() == pristine

    app = _App(qtbot, cfg, monkeypatch)
    assert app.win._config_path() == cfg  # the injected temp path, not ~/.cpsm.yaml

    # --- No folder action yet: nothing is written, nothing is rendered. ---
    assert cfg.read_bytes() == pristine
    start_tree = _rendered(app.sl)
    assert all(isinstance(n, str) for n in start_tree["connections"] + start_tree["groups"])
    app.answer_name(None)  # cancelled prompt is not a folder action
    app.trigger(app.sl._cat_connections, "action_ctx_sidebar_cat_new_folder")
    app.answer_name("bad/name")  # rejected prompt changes nothing either
    app.trigger(app.sl._cat_connections, "action_ctx_sidebar_cat_new_folder")
    assert len(app.warnings) == 1
    assert cfg.read_bytes() == pristine

    # --- Connections tree ---
    app.new_root_folder("connections", "Prod")
    assert cfg.read_bytes() != pristine  # first real folder action writes
    app.new_sub_folder("connections", "Prod", "Web")
    app.new_sub_folder("connections", "Prod/Web", "Edge")
    app.new_root_folder("connections", "Empty")
    app.move("connections", "web-1", "Prod/Web")
    app.move("connections", "lab-1", "Prod/Web/Edge")
    app.move("connections", "db-1", "Prod")
    app.rename("connections", "Prod", "Production")
    assert {c.id: c.folder for c in app.doc.connections} == {
        "web-1": "Production/Web",
        "lab-1": "Production/Web/Edge",
        "db-1": "Production",
    }
    app.delete("connections", "Production/Web")  # contents move up one level

    # --- Groups tree (separate namespace) ---
    app.new_root_folder("groups", "Teams")
    app.new_sub_folder("groups", "Teams", "Core")
    app.move("groups", "g-a", "Teams/Core")
    app.new_root_folder("groups", "Spare")
    app.rename("groups", "Teams", "Squads")

    assert len(app.warnings) == 1 and "'/'" in app.warnings[0]

    expected_conn_folders = {
        "web-1": "Production",
        "lab-1": "Production/Edge",
        "db-1": "Production",
    }
    expected_grp_folders = {"g-a": "Squads/Core", "g-b": None}
    expected_tree = {
        "connections": [
            ("folder", "Empty", []),
            (
                "folder",
                "Production",
                [("folder", "Production/Edge", ["lab-1"]), "db-1", "web-1"],
            ),
        ],
        "groups": [
            ("folder", "Spare", []),
            ("folder", "Squads", [("folder", "Squads/Core", ["g-a"])]),
            "g-b",
        ],
    }

    def check_doc(doc: CpsmDocument) -> None:
        assert {c.id: c.folder for c in doc.connections} == expected_conn_folders
        assert {g.id: g.folder for g in doc.groups} == expected_grp_folders
        # Empty folders are explicit; ones holding items are implied (not listed).
        assert "Empty" in doc.connection_folders and "Spare" in doc.group_folders
        assert len(doc.connections) == 3 and len(doc.groups) == 2  # delete never drops items
        assert doc.groups[0].members == ["web-1"] and doc.groups[1].members == ["db-1"]

    check_doc(app.doc)
    live_tree = _rendered(app.sl)
    assert _normalise(live_tree) == _normalise(expected_tree)

    # --- Persisted file ---
    saved = CpsmRepository().load(cfg)
    check_doc(saved)
    assert saved.schema_version == 1

    # --- A FRESH window from the same temp config renders the same thing. ---
    fresh = _App(qtbot, cfg, monkeypatch)
    check_doc(fresh.doc)
    assert _normalise(_rendered(fresh.sl)) == _normalise(expected_tree)
    assert _rendered(fresh.sl) == live_tree
    assert fresh.win._config_path() == cfg
    # The empty folders are real rows after a restart.
    assert _find(fresh.sl, folder_item_id("connections", "Empty")).childCount() == 0
    assert _find(fresh.sl, folder_item_id("groups", "Spare")).childCount() == 0

    # --- The real ~/.cpsm.yaml was neither opened nor modified. ---
    assert guarded_home == []
    assert _stat_sig(REAL_CONFIG) == real_before


def _normalise(tree: dict[str, Tree]) -> dict[str, Tree]:
    """Item order inside a folder follows the sidebar sort; compare as sets of
    children per level so the test pins structure, not the sort mode."""

    def norm(nodes: Tree) -> Tree:
        folders = sorted(
            (("folder", n[1], norm(n[2])) for n in nodes if isinstance(n, tuple)),
            key=lambda n: n[1],
        )
        leaves = sorted(n for n in nodes if isinstance(n, str))
        return [*folders, *leaves]

    return {k: norm(v) for k, v in tree.items()}
