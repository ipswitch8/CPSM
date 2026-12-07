# -*- coding: utf-8 -*-
"""MainWindow File -> Import legacy must merge, never overwrite a live config."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

from cpsm.data.repository import CpsmRepository
from cpsm.data.schema import (
    ClaudeRemoteConnection,
    CpsmDocument,
    GeometryPct,
    Group,
    Monitor,
    ScreenLayout,
    SshKey,
    Viewport,
)
from cpsm.ui.dialogs.reimport_merge import ReimportMergeDialog
from cpsm.ui.main_window import MainWindow

_LEGACY = """\
projects:
  - name: "alpha"
    group: "Team"
    host: "new.example.com"
    ssh_user: "deploy"
    project_folder: "/srv/alpha"
    claude_options: "--continue"
  - name: "beta"
    group: "Team"
    host: "beta.example.com"
    ssh_user: "deploy"
    project_folder: "/srv/beta"
"""


def _existing_doc() -> CpsmDocument:
    vp = Viewport(id="vp1", geometry_pct=GeometryPct(x=0, y=0, w=100, h=100))
    return CpsmDocument(
        ssh_keys=[
            SshKey(
                id="mykey",
                name="mykey",
                private_path="~/.ssh/mykey",
                public_path="~/.ssh/mykey.pub",
            )
        ],
        connections=[
            ClaudeRemoteConnection(
                id="alpha",
                name="alpha",
                folder="Prod/Web",
                launch_profile="claude-remote",
                host="old.example.com",
                user="ubuntu",
                project_folder="/opt/alpha",
                claude_options="--resume",
                auth_method="key",
                identity_file_ref="mykey",
            )
        ],
        groups=[Group(id="g-main", name="Main", members=["alpha"])],
        screen_layouts=[ScreenLayout(id="lay1", name="Lay", monitors=[Monitor(viewports=[vp])])],
        connection_folders=["Empty"],
    )


class _Env:
    def __init__(self, win: MainWindow, cfg: Path, legacy: Path) -> None:
        self.win = win
        self.cfg = cfg
        self.legacy = legacy
        self.dialogs: list[ReimportMergeDialog] = []


@pytest.fixture()
def env(qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Env:  # type: ignore[no-untyped-def]
    cfg = tmp_path / "cpsm.yaml"
    legacy = tmp_path / "legacy.yaml"
    legacy.write_text(_LEGACY, encoding="utf-8")
    repo = CpsmRepository()
    repo.save(_existing_doc(), cfg)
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
    win = MainWindow(services=services, document=repo.load(cfg))
    qtbot.addWidget(win)
    win.show()
    e = _Env(win, cfg, legacy)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *a, **kw: (str(legacy), ""))
    )
    monkeypatch.setattr(
        QMessageBox, "warning", lambda *a, **kw: pytest.fail(f"unexpected warning: {a}")
    )
    return e


def _accept(monkeypatch: pytest.MonkeyPatch, env: _Env) -> None:
    def fake_exec(self: ReimportMergeDialog) -> int:
        env.dialogs.append(self)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(ReimportMergeDialog, "exec", fake_exec)


def test_import_merges_into_live_config(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _accept(monkeypatch, env)
    env.win._on_import_action()

    assert len(env.dialogs) == 1
    assert env.dialogs[0].objectName() == "dlg_reimport_merge"

    saved = CpsmRepository().load(env.cfg)
    by_id = {c.id: c for c in saved.connections}
    # update applied, CPSM-only data kept
    assert by_id["alpha"].host == "new.example.com"
    assert by_id["alpha"].claude_options == "--continue"
    assert by_id["alpha"].folder == "Prod/Web"
    assert by_id["alpha"].auth_method == "key"
    assert by_id["alpha"].identity_file_ref == "mykey"
    # new connection added
    assert "beta" in by_id
    # everything else survived
    assert any(g.id == "g-main" and g.members == ["alpha"] for g in saved.groups)
    assert any(g.id == "team" for g in saved.groups)
    assert [ly.id for ly in saved.screen_layouts][:1] == ["lay1"]
    assert "mykey" in {k.id for k in saved.ssh_keys}
    assert saved.connection_folders == ["Empty"]
    # window state matches disk
    assert {c.id for c in env.win._document.connections} == {"alpha", "beta"}


def test_import_cancel_leaves_file_and_memory_untouched(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = env.cfg.read_bytes()
    before_doc = env.win._document.model_dump()
    monkeypatch.setattr(ReimportMergeDialog, "exec", lambda self: QDialog.DialogCode.Rejected)
    env.win._on_import_action()
    assert env.cfg.read_bytes() == before
    assert env.win._document.model_dump() == before_doc


def test_import_without_existing_config_still_writes_fresh(
    qtbot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "new.yaml"
    legacy = tmp_path / "legacy.yaml"
    legacy.write_text(_LEGACY, encoding="utf-8")
    repo = CpsmRepository()
    cfgsvc = MagicMock()
    cfgsvc.load.side_effect = lambda p: repo.load(p)
    services = SimpleNamespace(
        config=cfgsvc,
        session=MagicMock(),
        layout=MagicMock(),
        templates=MagicMock(),
        repository=repo,
        key_service=MagicMock(),
        config_path=cfg,
        status_poller=MagicMock(),
        monitor_service=None,
    )
    win = MainWindow(services=services, document=CpsmDocument())
    qtbot.addWidget(win)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(
        QFileDialog, "getOpenFileName", staticmethod(lambda *a, **kw: (str(legacy), ""))
    )
    monkeypatch.setattr(
        ReimportMergeDialog, "exec", lambda self: pytest.fail("merge dialog not expected")
    )
    win._on_import_action()
    assert {c.id for c in repo.load(cfg).connections} == {"alpha", "beta"}
