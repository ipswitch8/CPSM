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
    CustomConnection,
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
    # A dialog no test asked for would wait for a click for ever.
    monkeypatch.setattr(
        ReimportMergeDialog, "exec", lambda self: pytest.fail("merge dialog not expected")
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


def _choose_update(monkeypatch: pytest.MonkeyPatch, env: _Env) -> None:
    _accept(monkeypatch, env)
    monkeypatch.setattr(
        ReimportMergeDialog, "merge_decisions", property(lambda self: {"alpha": "update"})
    )


def test_updating_a_custom_connection_with_no_port_succeeds(
    env: _Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = CustomConnection(
        id="alpha", launch_profile="custom", custom_template_id="tmpl", folder="Prod"
    )
    env.win.load_document(env.win._document.model_copy(update={"connections": [custom]}))
    _choose_update(monkeypatch, env)

    env.win._on_import_action()  # the fixture fails the test on any warning

    [alpha] = CpsmRepository().load(env.cfg).connections
    assert (alpha.launch_profile, alpha.host, alpha.port) == (
        "claude-remote",
        "new.example.com",
        22,
    )
    assert alpha.folder == "Prod"
    assert env.win.statusBar().currentMessage().startswith("Merged import from ")


def test_a_merge_failure_names_the_connection_and_field_but_no_value(
    env: _Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A connection that does not validate, as one edited in memory could be.
    broken = env.win._document.connections[0].model_copy(update={"port": "Hunter2SECRET"})
    env.win._document = env.win._document.model_copy(update={"connections": [broken]})
    before = env.cfg.read_bytes()
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: warnings.append(text))
    _choose_update(monkeypatch, env)

    env.win._on_import_action()

    [message] = warnings
    for text in (message, caplog.text):
        assert "alpha" in text and "port" in text and "valid integer" in text
        assert "SECRET" not in text
    assert "could not be read" not in message and env.cfg.read_bytes() == before


@pytest.mark.parametrize(
    "error, shown",
    [
        (RuntimeError("Hunter2SECRET"), "RuntimeError"),
        (PermissionError(13, "Permission denied"), "Permission denied"),
    ],
    ids=["other", "os"],
)
def test_a_save_failure_is_reported_as_a_save_failure_without_values(
    env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    shown: str,
) -> None:
    warnings: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox, "warning", lambda parent, title, text: warnings.append((title, text))
    )
    monkeypatch.setattr(env.win._services.repository, "save", MagicMock(side_effect=error))
    _accept(monkeypatch, env)

    env.win._on_import_action()

    # Loading the merged config saves too (it adds missing layouts), so there
    # can be more than one report; all of them must be save failures.
    assert warnings and {title for title, _ in warnings} == {"Save Failed"}
    assert all(shown in message for _, message in warnings) and shown in caplog.text
    assert "SECRET" not in str(warnings) + caplog.text
    assert not env.win.statusBar().currentMessage().startswith("Merged import")


@pytest.mark.parametrize("fails", [True, False], ids=["save-fails", "save-works"])
def test_save_says_saved_only_when_it_saved(
    env: _Env, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    titles: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: titles.append(title))
    if fails:
        error = PermissionError(13, "Permission denied")
        monkeypatch.setattr(env.win._services.repository, "save", MagicMock(side_effect=error))
    env.win.statusBar().clearMessage()

    env.win._on_save_config_action()

    assert titles == (["Save Failed"] if fails else [])
    assert env.win.statusBar().currentMessage().startswith("Saved to ") is not fails


@pytest.mark.parametrize(
    "broken, doing",
    [
        ("cpsm.ui.dialogs.import_skipped.show_skipped_entries", "show the skipped entries"),
        ("cpsm.ui.dialogs.reimport_merge.ReimportMergeDialog.__init__", "show the merge choices"),
        ("cpsm.ui.dialogs.reimport_merge.ReimportMergeDialog.exec", "show the merge choices"),
    ],
    ids=["skipped-list", "dialog-build", "dialog-run"],
)
def test_a_failure_after_reading_is_not_reported_as_unreadable(
    env: _Env, monkeypatch: pytest.MonkeyPatch, broken: str, doing: str
) -> None:
    messages: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: messages.append(text))

    def explode(*args: object, **kwargs: object) -> None:
        raise RuntimeError("Hunter2SECRET")

    monkeypatch.setattr(broken, explode)

    env.win._on_import_action()

    [message] = messages
    assert f"Could not {doing}" in message and "RuntimeError" in message
    assert "read" not in message and "SECRET" not in message


@pytest.mark.parametrize("has_config", [True, False], ids=["merge", "fresh"])
def test_the_window_import_logs_a_reused_anchor_once(
    env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    has_config: bool,
) -> None:
    env.legacy.write_text(_LEGACY + "x: [&a 1, &a 2]\n", encoding="utf-8")
    if not has_config:
        env.win._document = CpsmDocument()
        env.win._services.config_path = tmp_path / "new.yaml"
        env.win._services.config.load.side_effect = lambda path: CpsmRepository().load(path)
    _accept(monkeypatch, env)

    env.win._on_import_action()

    logged = [r.getMessage() for r in caplog.records if "anchor" in r.getMessage()]
    assert logged == ["the file uses a reused YAML anchor"]


def _no_config_yet(env: _Env, path: Path) -> None:
    env.win._document = CpsmDocument()
    env.win._services.config_path = path


def _warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: shown.append(text))
    return shown


@pytest.mark.parametrize("has_config", [True, False], ids=["merge", "fresh"])
def test_an_unparseable_legacy_file_shows_and_logs_no_values(
    env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    has_config: bool,
) -> None:
    env.legacy.write_text("projects: !!int Hunter2SECRET\n", encoding="utf-8")
    if not has_config:
        _no_config_yet(env, tmp_path / "new.yaml")
    shown = _warnings(monkeypatch)

    env.win._on_import_action()

    [message] = shown
    assert "Could not read the legacy file" in message and "ValueError" in message
    assert "SECRET" not in message + caplog.text


def test_a_new_config_that_fails_to_load_shows_and_logs_no_values(
    env: _Env,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    _no_config_yet(env, tmp_path / "new.yaml")
    env.win._services.config.load.side_effect = ValueError("Hunter2SECRET")
    shown = _warnings(monkeypatch)

    env.win._on_import_action()

    [message] = shown
    assert "Could not load the new config" in message and "ValueError" in message
    assert "SECRET" not in message + caplog.text
    # The log still says where it happened.
    assert "Traceback" not in caplog.text and 'File "' in caplog.text
    assert "in _on_import_action" in caplog.text
