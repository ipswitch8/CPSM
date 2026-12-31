# -*- coding: utf-8 -*-
"""A config that exists but cannot be loaded is never written over without a backup."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QWidget,
)

import cpsm.app
from cpsm.cli import dispatch
from cpsm.data.importer import ImportTransform
from cpsm.data.repository import CpsmRepository
from cpsm.data.schema import CpsmDocument
from cpsm.services.config_service import ConfigService
from cpsm.services.import_service import ImportService
from cpsm.ui.dialogs.config_load_error import ConfigLoadErrorDialog
from cpsm.ui.dialogs.import_skipped import show_skipped_entries
from cpsm.ui.dialogs.welcome import WelcomeDialog
from cpsm.ui.main_window import MainWindow
from tests.lint.test_object_names import check_object_names

_GOOD_AND_BAD = """\
schema_version: 1
connections:
  - id: keep-me
    launch_profile: ssh-shell
    host: good.example.com
    user: alice
  - id: broken
    name: Broken box
    launch_profile: ssh-shell
    host: bad.example.com
    user: -oProxyCommand=x
"""

_UNLOADABLE = {
    "leading-dash": _GOOD_AND_BAD.encode(),
    "unknown-key": b"schema_version: 1\nnot_a_key: 1\n",
    "bad-yaml": b"connections: [\n",
    "not-utf8": b"\xff\xfe\x00",
    "a-list": b"- one\n- two\n",
}

_LEGACY = """\
projects:
  - name: alpha
    host: alpha.example.com
    ssh_user: deploy
    project_folder: /srv/alpha
  - name: dashed
    host: beta.example.com
    ssh_user: -oProxyCommand=x
    project_folder: /srv/beta
"""


class _Start:
    """``run_gui`` on a scratch config, its dialogs driven by clicking."""

    def __init__(self, qtbot, tmp_path: Path, monkeypatch) -> None:
        self.config = tmp_path / "cpsm.yaml"
        repository = CpsmRepository()
        self.services = SimpleNamespace(
            repository=repository,
            config=ConfigService(repository),
            isolation=SimpleNamespace(available=False),
        )
        self.press = "btn_config_error_quit"
        self.welcome = WelcomeDialog.Choice.CANCEL
        self.legacy: Path | None = None
        self.shown: list[str] = []  # object names, in the order shown
        self.text = ""
        self.boxes: list[QMessageBox] = []
        self.windows: list[CpsmDocument] = []
        self.backups_at_welcome: list[bytes] = []

        monkeypatch.setattr(cpsm.app, "_make_services", lambda: self.services)
        monkeypatch.setattr(cpsm.app, "_start_isolation", lambda services: None)
        monkeypatch.setattr(cpsm.app, "_attach_monitor_service", lambda services: None)

        def window(*, services, document):
            self.windows.append(document)
            return MagicMock()

        monkeypatch.setattr("cpsm.ui.main_window.MainWindow", window)
        monkeypatch.setattr("PySide6.QtWidgets.QApplication.exec", lambda *a: 0)

        def drive(dialog) -> int:
            qtbot.addWidget(dialog)
            self.shown.append(dialog.objectName())
            self.text = "\n".join(
                [label.text() for label in dialog.findChildren(QLabel)]
                + [edit.toPlainText() for edit in dialog.findChildren(QPlainTextEdit)]
            )
            dialog.show()
            if self.press == "escape":
                qtbot.keyClick(dialog, Qt.Key.Key_Escape)
            elif self.press == "enter":
                qtbot.keyClick(dialog, Qt.Key.Key_Return)
            else:
                button = dialog.findChild(QPushButton, self.press)
                assert button.isVisible() and button.accessibleName()
                qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
            assert not dialog.isVisible(), "the dialog did not close"
            return dialog.result()

        monkeypatch.setattr("cpsm.ui.dialogs.config_load_error.ConfigLoadErrorDialog.exec", drive)

        def welcome(dialog) -> int:
            self.shown.append(dialog.objectName())
            self.backups_at_welcome = [p.read_bytes() for p in self.backups()]
            dialog._choice = self.welcome
            dialog._source_path = self.legacy
            return QDialog.DialogCode.Accepted

        monkeypatch.setattr(WelcomeDialog, "exec", welcome)

        def message(box, *args) -> int:
            qtbot.addWidget(box)
            self.shown.append(box.objectName())
            self.boxes.append(box)
            self.text = box.text()
            return 0

        monkeypatch.setattr(QMessageBox, "exec", message)
        # The static helpers make boxes that cannot be named.
        for name in ("information", "critical", "warning"):
            monkeypatch.setattr(
                QMessageBox,
                name,
                staticmethod(lambda parent, title, text, *a, n=name: self.shown.append(n)),
            )

    def backups(self) -> list[Path]:
        return sorted(self.config.parent.glob(self.config.name + ".*.bak"))

    def run(self) -> int:
        return cpsm.app.run_gui(["cpsm"], config_path=self.config)


@pytest.fixture
def start(qtbot, tmp_path: Path, monkeypatch) -> _Start:
    return _Start(qtbot, tmp_path, monkeypatch)


@pytest.mark.parametrize("press", ["btn_config_error_quit", "escape", "enter"])
def test_quitting_leaves_the_file_as_it_was(start: _Start, press: str) -> None:
    start.config.write_bytes(_GOOD_AND_BAD.encode())
    start.press = press

    assert start.run() == 1

    assert start.shown == ["dlg_config_load_error"]
    assert start.config.read_bytes() == _GOOD_AND_BAD.encode()
    assert start.backups() == [] and start.windows == []


def test_the_dialog_names_the_file_connection_field_and_reason(start: _Start) -> None:
    start.config.write_bytes(_GOOD_AND_BAD.encode())

    start.run()

    assert str(start.config) in start.text
    assert (
        "connection 'broken' (name 'Broken box'), field 'user': user must not start with '-'"
    ) in start.text
    assert "keep-me" not in start.text


@pytest.mark.parametrize("content", list(_UNLOADABLE.values()), ids=list(_UNLOADABLE))
def test_an_unloadable_file_is_not_a_first_run(start: _Start, content: bytes) -> None:
    start.config.write_bytes(content)
    start.welcome = WelcomeDialog.Choice.EMPTY

    assert start.run() == 1

    assert start.shown == ["dlg_config_load_error"]
    assert start.config.read_bytes() == content


@pytest.mark.parametrize("content", list(_UNLOADABLE.values()), ids=list(_UNLOADABLE))
def test_starting_fresh_backs_the_file_up_first(start: _Start, content: bytes) -> None:
    start.config.write_bytes(content)
    start.press = "btn_config_error_backup"
    start.welcome = WelcomeDialog.Choice.EMPTY

    assert start.run() == 0

    assert start.shown == ["dlg_config_load_error", "msg_config_backed_up", "dlg_welcome"]
    assert start.backups_at_welcome == [content]
    assert [p.read_bytes() for p in start.backups()] == [content]
    # A clean empty config: nothing of the rejected file was merged into it.
    assert CpsmRepository().load(start.config) == CpsmDocument()
    assert start.windows == [CpsmDocument()]


def test_cancelling_the_welcome_after_the_backup_changes_nothing(start: _Start) -> None:
    start.config.write_bytes(_GOOD_AND_BAD.encode())
    start.press = "btn_config_error_backup"

    assert start.run() == 0

    assert start.config.read_bytes() == _GOOD_AND_BAD.encode()


def test_a_failed_backup_quits_without_writing(start: _Start, monkeypatch) -> None:
    start.config.write_bytes(_GOOD_AND_BAD.encode())
    start.press = "btn_config_error_backup"
    start.welcome = WelcomeDialog.Choice.EMPTY

    def fail(path: Path) -> Path:
        raise OSError("disk full")

    monkeypatch.setattr("cpsm.data.repository.back_up_file", fail)

    assert start.run() == 1

    assert start.shown == ["dlg_config_load_error", "msg_config_backup_failed"]
    assert start.config.read_bytes() == _GOOD_AND_BAD.encode()


def test_a_missing_file_is_a_first_run(start: _Start) -> None:
    start.welcome = WelcomeDialog.Choice.EMPTY

    assert start.run() == 0

    assert start.shown == ["dlg_welcome"]


def test_the_first_run_import_lists_what_it_skipped(start: _Start, tmp_path: Path) -> None:
    start.legacy = tmp_path / "legacy.yaml"
    start.legacy.write_text(_LEGACY, encoding="utf-8")
    start.welcome = WelcomeDialog.Choice.IMPORT

    assert start.run() == 0

    assert start.shown == ["dlg_welcome", "msg_import_skipped"]
    assert "projects[name='dashed']: ssh_user must not start with '-'" in start.text
    assert [c.id for c in start.windows[0].connections] == ["alpha"]


@pytest.mark.parametrize("existing", [False, True], ids=["fresh", "merge"])
def test_the_window_import_lists_what_it_skipped(
    qtbot, tmp_path: Path, monkeypatch, existing: bool
) -> None:
    config, legacy = tmp_path / "cpsm.yaml", tmp_path / "legacy.yaml"
    legacy.write_text(_LEGACY, encoding="utf-8")
    repository = CpsmRepository()
    if existing:
        repository.save(CpsmDocument(connection_folders=["Empty"]), config)
    services = SimpleNamespace(
        config=ConfigService(repository),
        session=MagicMock(),
        layout=MagicMock(),
        templates=MagicMock(),
        repository=repository,
        key_service=MagicMock(),
        config_path=config,
        status_poller=MagicMock(),
        monitor_service=None,
    )
    document = repository.load(config) if existing else CpsmDocument()
    window = MainWindow(services=services, document=document)
    qtbot.addWidget(window)
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a: (str(legacy), ""))
    monkeypatch.setattr(
        "cpsm.ui.dialogs.reimport_merge.ReimportMergeDialog.exec",
        lambda self: QDialog.DialogCode.Accepted,
    )
    monkeypatch.setattr(
        QMessageBox, "exec", lambda box: shown.append(f"{box.objectName()}|{box.text()}")
    )

    window._on_import_action()

    (message,) = shown
    assert message.startswith("msg_import_skipped|1 entry(ies) were not imported")
    assert "projects[name='dashed']: ssh_user must not start with '-'" in message
    assert window.statusBar().currentMessage().endswith("(1 skipped)")
    assert [c.id for c in CpsmRepository().load(config).connections] == ["alpha"]


def _unnamed(widget: QWidget) -> list[str]:
    """The widget and every control in it that automation could not find."""
    controls = [widget, *widget.findChildren(QPushButton), *widget.findChildren(QPlainTextEdit)]
    missing = [
        f"{type(c).__name__}({c.text() if isinstance(c, QPushButton) else ''})"
        for c in controls
        if not c.objectName() or not c.accessibleName()
    ]
    return missing + check_object_names(widget)


@pytest.mark.parametrize("fails", [False, True], ids=["backed-up", "backup-failed"])
def test_the_backup_messages_are_named(start: _Start, monkeypatch, fails: bool) -> None:
    start.config.write_bytes(_GOOD_AND_BAD.encode())
    start.press = "btn_config_error_backup"
    if fails:
        monkeypatch.setattr(
            "cpsm.data.repository.back_up_file", MagicMock(side_effect=OSError("disk full"))
        )

    start.run()

    (box,) = start.boxes
    assert box.objectName().startswith("msg_config_")
    assert _unnamed(box) == []


def test_the_load_error_dialog_is_named(qtbot, tmp_path: Path) -> None:
    dialog = ConfigLoadErrorDialog(tmp_path / "cpsm.yaml", "a problem")
    qtbot.addWidget(dialog)

    assert _unnamed(dialog) == []


@pytest.mark.parametrize("count", [1, 12], ids=["short", "with-details"])
def test_the_skipped_entries_message_is_named(qtbot, monkeypatch, count: int) -> None:
    boxes: list[QMessageBox] = []
    monkeypatch.setattr(QMessageBox, "exec", lambda box: boxes.append(box))
    transforms = [ImportTransform("skipped", f"projects[{n}]", "no") for n in range(count)]
    parent = QWidget()
    qtbot.addWidget(parent)

    assert show_skipped_entries(parent, transforms) == count

    (box,) = boxes
    assert len(box.findChildren(QPushButton)) == (2 if count > 10 else 1)
    assert _unnamed(box) == []


_SECRET_CONFIG = """\
schema_version: 1
connections:
  - id: box
    name: "evil\\e]0;title\\a"
    launch_profile: ssh-shell
    host: example.com
    user: alice
    password: Hunter2-SECRET-value
"""


def test_the_log_holds_the_problem_but_no_values(start: _Start, caplog) -> None:
    start.config.write_text(_SECRET_CONFIG, encoding="utf-8")

    assert start.run() == 1

    assert "Failed to load" in caplog.text and "password" in caplog.text
    assert "SECRET" not in caplog.text and "\x1b" not in caplog.text
    assert "SECRET" not in start.text and "\x1b" not in start.text
    assert all(record.exc_info is None for record in caplog.records)


@pytest.mark.parametrize("action", ["_on_open_config_action", "_on_import_action"])
def test_the_window_reports_a_load_failure_without_values(
    tmp_path: Path, monkeypatch, action: str
) -> None:
    config = tmp_path / "cpsm.yaml"
    config.write_text(_SECRET_CONFIG, encoding="utf-8")
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: warnings.append(text))
    monkeypatch.setattr(QMessageBox, "information", lambda *a: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a: (str(config), ""))
    service = ConfigService(CpsmRepository())

    def load_the_config(source, target):
        service.load(config)

    monkeypatch.setattr(
        "cpsm.services.import_service.ImportService.import_legacy_to",
        staticmethod(load_the_config),
    )
    window = SimpleNamespace(
        _services=SimpleNamespace(config=service, config_path=tmp_path / "new.yaml"),
        _document=CpsmDocument(schema_version=1),
        _config_path=lambda: tmp_path / "new.yaml",
    )

    getattr(MainWindow, action)(window)

    [message] = warnings
    assert "password" in message
    assert "SECRET" not in message and "\x1b" not in message


def test_skipped_entry_lines_are_safe_to_show(qtbot, monkeypatch) -> None:
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "exec", lambda box: shown.append(box.text()))
    transform = ImportTransform(
        kind="skipped", target_path="projects[name='\x1b" + "n" * 100_000 + "']", detail="why"
    )

    show_skipped_entries(None, [transform])

    assert "\x1b" not in shown[0] and r"\x1b" in shown[0]
    assert len(shown[0]) < 500


@pytest.mark.parametrize(
    "line",
    [
        "port: !!int Hunter2SECRET",
        "port: !!float Hunter2SECRET",
        "port: !!bool Hunter2SECRET",
        "name: {password: Hunter2SECRET}",
    ],
    ids=["int-tag", "float-tag", "bool-tag", "mapping-name"],
)
def test_no_value_reaches_the_dialog_the_cli_or_the_log(
    start: _Start, monkeypatch, capsys, caplog, line: str
) -> None:
    start.config.write_text(
        "schema_version: 1\nconnections:\n  - id: box\n    launch_profile: ssh-shell\n"
        f"    host: example.com\n    user: alice\n    {line}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("cpsm.cli._make_services", lambda: start.services)
    monkeypatch.setattr("cpsm.cli._activate_isolation", lambda: None)

    assert start.run() == 1
    assert dispatch(["validate", "--config", str(start.config)]) == 3
    assert dispatch(["launch", "box", "--config", str(start.config), "--json"]) == 3

    out, err = capsys.readouterr()
    assert start.shown == ["dlg_config_load_error"]
    assert "cannot be loaded" in out
    for text in (start.text, out, err, caplog.text):
        assert "secret" not in text.lower(), text


@pytest.mark.parametrize(
    "name, shown",
    [("{password: Hunter2SECRET}", "<mapping>"), ("[Hunter2SECRET]", "<list>")],
    ids=["mapping", "list"],
)
def test_a_legacy_name_that_is_not_text_is_skipped_without_its_contents(
    qtbot, tmp_path: Path, monkeypatch, capsys, name: str, shown: str
) -> None:
    legacy = tmp_path / "legacy.yaml"
    legacy.write_text(
        _LEGACY + f"  - name: {name}\n    host: c.example.com\n    extra: 1\n",
        encoding="utf-8",
    )

    assert dispatch(["import", str(legacy), "-o", str(tmp_path / "out.yaml")]) == 0

    out, err = capsys.readouterr()
    assert shown in out
    assert "secret" not in (out + err).lower()

    texts: list[str] = []
    monkeypatch.setattr(QMessageBox, "exec", lambda box: texts.append(box.text()))
    preview = ImportService().import_legacy(legacy)

    assert show_skipped_entries(None, preview.transforms) == 2
    assert f"projects[name='{shown}']" in texts[0]
    assert "secret" not in texts[0].lower()
    assert [c.id for c in preview.document.connections] == ["alpha"]


def test_the_window_lists_the_first_200_skipped_entries(qtbot, monkeypatch) -> None:
    boxes: list[QMessageBox] = []
    monkeypatch.setattr(QMessageBox, "exec", lambda box: boxes.append(box))
    transforms = [
        ImportTransform(kind="skipped", target_path=f"entry-{i}", detail="why") for i in range(203)
    ]

    assert show_skipped_entries(None, transforms) == 203

    lines = boxes[0].detailedText().split("\n")
    assert lines[199] == "entry-199: why" and lines[200:] == ["... and 3 more"]


@pytest.mark.parametrize("field", ["id", "name"])
def test_a_label_that_cannot_be_printed_is_still_reported(
    start: _Start, caplog, field: str
) -> None:
    labels = {"id": "box", "name": "box", field: "0x" + "f" * 5000}
    start.config.write_text(
        f"schema_version: 1\nconnections:\n  - id: {labels['id']}\n    name: {labels['name']}\n"
        "    launch_profile: ssh-shell\n    host: example.com\n    user: alice\n"
        "    password: Hunter2SECRET\n",
        encoding="utf-8",
    )

    assert start.run() == 1

    assert start.shown == ["dlg_config_load_error"]
    assert "password" in start.text and "password" in caplog.text
    assert "SECRET" not in start.text + caplog.text


def test_a_dialog_failure_is_not_chained_to_the_load_error(start: _Start, monkeypatch) -> None:
    start.config.write_text(_SECRET_CONFIG, encoding="utf-8")

    def explode(dialog) -> int:
        raise RuntimeError("dialog broke")

    monkeypatch.setattr("cpsm.ui.dialogs.config_load_error.ConfigLoadErrorDialog.exec", explode)

    with pytest.raises(RuntimeError) as raised:
        start.run()

    assert raised.value.__context__ is None


@pytest.mark.parametrize("action", ["_on_open_config_action", "_on_import_action"])
def test_a_window_message_failure_is_not_chained_to_the_load_error(
    tmp_path: Path, monkeypatch, action: str
) -> None:
    config = tmp_path / "cpsm.yaml"
    config.write_text(_SECRET_CONFIG, encoding="utf-8")

    def explode(*args) -> None:
        raise RuntimeError("message box broke")

    monkeypatch.setattr(QMessageBox, "warning", explode)
    monkeypatch.setattr(QMessageBox, "information", lambda *a: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a: (str(config), ""))
    service = ConfigService(CpsmRepository())
    monkeypatch.setattr(
        "cpsm.services.import_service.ImportService.import_legacy_to",
        staticmethod(lambda source, target: service.load(config)),
    )
    window = SimpleNamespace(
        _services=SimpleNamespace(config=service, config_path=tmp_path / "new.yaml"),
        _document=CpsmDocument(schema_version=1),
        _config_path=lambda: tmp_path / "new.yaml",
    )

    with pytest.raises(RuntimeError) as raised:
        getattr(MainWindow, action)(window)

    # An open action may report its own failure once more; nothing may carry
    # the load error itself.
    context = raised.value.__context__
    while context is not None:
        assert "SECRET" not in str(context)
        context = context.__context__


def test_the_first_run_import_logs_a_reused_anchor_once(
    start: _Start, tmp_path: Path, caplog
) -> None:
    start.legacy = tmp_path / "legacy.yaml"
    start.legacy.write_text(_LEGACY + "x: [&a 1, &a 2]\n", encoding="utf-8")
    start.welcome = WelcomeDialog.Choice.IMPORT

    assert start.run() == 0

    # The legacy file is read twice (checked, then written); it logs once.
    logged = [r.getMessage() for r in caplog.records if "anchor" in r.getMessage()]
    assert logged == ["the file uses a reused YAML anchor"]


def _boxes(monkeypatch) -> list[tuple[str, str]]:
    """``(object name, text)`` of every message box, none of them shown."""
    shown: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox, "exec", lambda box: shown.append((box.objectName(), box.text()))
    )
    return shown


@pytest.mark.parametrize("stage", ["read", "write"])
def test_a_failed_first_run_import_shows_and_logs_no_values(
    start: _Start, tmp_path: Path, monkeypatch, caplog, stage: str
) -> None:
    start.legacy = tmp_path / "legacy.yaml"
    content = "projects: !!int Hunter2SECRET\n" if stage == "read" else _LEGACY
    start.legacy.write_text(content, encoding="utf-8")
    start.welcome = WelcomeDialog.Choice.IMPORT
    if stage == "write":
        monkeypatch.setattr(
            "cpsm.services.import_service.ImportService.import_legacy_to",
            MagicMock(side_effect=RuntimeError("Hunter2SECRET")),
        )
    boxes = _boxes(monkeypatch)

    assert start.run() == 0

    [(name, text)] = boxes
    assert name == "msg_import_failed"
    assert "Could not import" in caplog.text
    assert "secret" not in (text + caplog.text).lower()
    assert all(record.exc_info is None for record in caplog.records)


def test_a_load_failure_after_the_welcome_dialog_shows_and_logs_no_values(
    start: _Start, tmp_path: Path, monkeypatch, caplog
) -> None:
    start.legacy = tmp_path / "other.yaml"
    start.legacy.write_text(_SECRET_CONFIG, encoding="utf-8")
    start.welcome = WelcomeDialog.Choice.OPEN
    boxes = _boxes(monkeypatch)

    assert start.run() == 1

    [(name, text)] = boxes
    assert name == "msg_config_load_failed" and "password" in text
    assert "Failed to load" in caplog.text and "password" in caplog.text
    assert "SECRET" not in text + caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    assert start.windows == []


def test_a_config_that_cannot_be_looked_at_is_not_a_first_run(start: _Start, monkeypatch) -> None:
    start.config.write_bytes(_GOOD_AND_BAD.encode())
    real, refused = Path.exists, []

    def exists(path: Path, **kwargs) -> bool:
        if path == start.config and not refused:
            refused.append(path)
            raise OSError(13, "Permission denied")
        return real(path, **kwargs)

    monkeypatch.setattr(Path, "exists", exists)

    assert start.run() == 1

    assert refused and start.shown == ["dlg_config_load_error"]
