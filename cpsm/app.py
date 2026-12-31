# -*- coding: utf-8 -*-
"""
cpsm.app — QApplication setup and GUI entry point.

Spec sections: §1.3, §3.1, §4.2

This module is the boundary between the headless service layer and the Qt
event loop.  It must NOT be imported at the top level of any headless module
so that PySide6 is never imported in a headless context.
"""

from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from cpsm.data.load_errors import describe_failure, describe_load_error, safe_text

if TYPE_CHECKING:
    from PySide6.QtWidgets import QMessageBox

__all__ = ["run_gui"]

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Service factory
# ---------------------------------------------------------------------------


def _make_services() -> SimpleNamespace:
    """Build the headless service stack (no Qt required)."""
    from cpsm.data.repository import CpsmRepository
    from cpsm.platform.routing_backend import create_tmux_backend
    from cpsm.services.config_service import ConfigService
    from cpsm.services.layout_service import LayoutService
    from cpsm.services.session_service import SessionService
    from cpsm.services.template_service import TemplateService

    repository = CpsmRepository()
    config = ConfigService(repository)
    backend = create_tmux_backend()
    templates = TemplateService()
    layout = LayoutService(backend)
    session = SessionService(config, backend, templates, layout)
    from cpsm.services.key_service import KeyService
    from cpsm.workers.status_poller import StatusPoller

    key_service = KeyService()
    from cpsm.services.session_health import SessionHealth

    session_health = SessionHealth()
    backend.set_launch_listener(session_health.note_launch)
    status_poller = StatusPoller(backend, interval_ms=3000, health=session_health)
    from cpsm.services.correlation_service import CorrelationService
    from cpsm.services.discovery_service import DiscoveryService

    discovery = DiscoveryService()
    correlation = CorrelationService()
    return SimpleNamespace(
        config=config,
        session=session,
        layout=layout,
        templates=templates,
        repository=repository,
        key_service=key_service,
        monitor_service=None,  # populated by run_gui after QApplication exists
        config_path=None,  # populated by run_gui after config is resolved
        status_poller=status_poller,
        session_health=session_health,
        discovery=discovery,
        correlation=correlation,
    )


def _attach_monitor_service(services: SimpleNamespace) -> None:
    """Wire a MonitorService to the services namespace.

    Must be called *after* a QApplication exists (MonitorService binds to Qt's
    screen list).  Headless callers (CLI) skip this step.
    """
    try:
        from PySide6.QtGui import QGuiApplication

        from cpsm.services.monitor_service import MonitorService
    except ImportError:
        return
    app = QGuiApplication.instance()
    if app is None or not isinstance(app, QGuiApplication):
        return
    try:
        services.monitor_service = MonitorService(app)
    except Exception:
        logger.exception("Failed to attach MonitorService")


def _relocate_legacy_servers(services: SimpleNamespace) -> threading.Thread:
    """Move a server left in a GUI scope by an earlier CPSM, off the GUI thread."""

    def _move() -> None:
        try:
            units = services.session._backend.relocate_legacy_servers()
            if units:
                logger.info("Moved a legacy tmux server into %s", ", ".join(units))
        except Exception:
            logger.warning("Could not move the legacy tmux server", exc_info=True)

    thread = threading.Thread(target=_move, name="cpsm-legacy-move", daemon=True)
    thread.start()
    return thread


def _start_isolation(services: SimpleNamespace) -> None:
    """Probe for per-session scopes (R6) and, if they work, prepare for them."""
    from cpsm.platform import scope_isolation, slice_unit

    services.isolation = scope_isolation.activate()
    services.slice_warning = None
    if services.isolation.available:
        services.slice_warning = slice_unit.install_slice()
        if services.slice_warning:
            logger.warning("%s", services.slice_warning)
        _relocate_legacy_servers(services)


def _report_inotify_in_background() -> threading.Thread:
    """Log inotify watch usage (R7); it reads many files, so off the GUI thread."""
    from cpsm.platform import inotify_diag

    thread = threading.Thread(
        target=inotify_diag.report_inotify_usage, name="cpsm-inotify-report", daemon=True
    )
    thread.start()
    return thread


# ---------------------------------------------------------------------------
# First-run welcome dispatch
# ---------------------------------------------------------------------------


def _resolve_initial_config(services: SimpleNamespace, explicit_config: Path | None) -> Path:
    """Return the path that should be opened on startup.

    If ``--config`` was supplied, that always wins.  Otherwise we run the §2.1
    fallback ladder.  This *does not* require the file to exist — the caller
    decides what to do when it doesn't.
    """
    from cpsm.data.repository import resolve_config_path

    return resolve_config_path(explicit_config)


def _run_first_run_flow(services: SimpleNamespace, explicit_config: Path | None) -> Path | None:
    """Show the welcome dialog and act on the user's choice.

    Returns
    -------
    Path | None
        Resolved `.cpsm.yaml` path to open in the main window, or ``None`` if
        the user cancelled (caller should exit without showing the main window).
    """
    from PySide6.QtWidgets import QMessageBox

    from cpsm.services.import_service import ImportService
    from cpsm.ui.dialogs.import_skipped import show_skipped_entries
    from cpsm.ui.dialogs.welcome import WelcomeDialog

    target = _resolve_initial_config(services, explicit_config)

    dialog = WelcomeDialog()
    dialog.exec()

    choice = dialog.choice
    source = dialog.source_path

    if choice is WelcomeDialog.Choice.CANCEL:
        return None

    if choice is WelcomeDialog.Choice.IMPORT:
        if source is None:
            return None
        failure: Exception | None = None
        reading = True
        try:
            ImportService().import_legacy(source, log_warnings=False)  # the next read logs
            reading = False
            target.parent.mkdir(parents=True, exist_ok=True)
            preview = ImportService().import_legacy_to(source, target)
        except Exception as exc:
            failure = exc
        if failure is not None:
            # No traceback: it would carry values from the file into the log.
            problems = (
                describe_load_error(source, failure) if reading else describe_failure(failure)
            )
            logger.error("Could not import %s:\n%s", safe_text(source, 300), problems)
            _show_message(
                QMessageBox.Icon.Critical,
                "msg_import_failed",
                "Import failed",
                f"Could not import {safe_text(source, 300)}:\n\n{problems}",
            )
            return None
        show_skipped_entries(None, preview.transforms)
        return target

    if choice is WelcomeDialog.Choice.EMPTY:
        from cpsm.data.schema import CpsmDocument, Settings

        doc = CpsmDocument(
            schema_version=1,
            settings=Settings(),
            ssh_keys=[],
            connections=[],
            groups=[],
            screen_layouts=[],
            scenes=[],
            launch_templates=[],
        )
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            services.repository.save(doc, target)
        except Exception as exc:  # pragma: no cover
            logger.exception("Failed to write empty config")
            QMessageBox.critical(
                None,
                "Couldn't create config",
                f"Could not write {target}:\n\n{exc}",
            )
            return None
        return target

    if choice is WelcomeDialog.Choice.OPEN:
        return source

    return None


def _show_message(icon: QMessageBox.Icon, object_name: str, title: str, text: str) -> None:
    """Show a modal message box that UI automation can find by name."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QMessageBox

    box = QMessageBox()
    box.setObjectName(object_name)
    box.setAccessibleName(title)
    box.setIcon(icon)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(text)
    ok = box.addButton(QMessageBox.StandardButton.Ok)
    ok.setObjectName(f"{object_name}_ok")
    ok.setAccessibleName(f"Close {title} message")
    box.exec()


def _log_load_failure(path: Path, error: BaseException) -> None:
    """Log why *path* did not load, without the values the file holds."""
    logger.error("Failed to load %s:\n%s", safe_text(path, 300), describe_load_error(path, error))


def _set_aside_unloadable_config(target: Path, error: BaseException) -> bool:
    """Explain why *target* did not load and ask what to do.

    Returns True once a verified backup of the file exists and the user wants to
    start fresh; False to quit.  Nothing here changes *target*.
    """
    from PySide6.QtWidgets import QDialog, QMessageBox

    from cpsm.data.repository import back_up_file
    from cpsm.ui.dialogs.config_load_error import ConfigLoadErrorDialog

    dialog = ConfigLoadErrorDialog(target, describe_load_error(target, error))
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return False
    try:
        backup = back_up_file(target)
    except OSError as exc:
        logger.exception("Could not back up %s", target)
        _show_message(
            QMessageBox.Icon.Critical,
            "msg_config_backup_failed",
            "Backup failed",
            f"{safe_text(target, 300)} has not been changed, but it could not be "
            f"backed up:\n\n{safe_text(exc, 300)}",
        )
        return False
    logger.warning("Backed up the unloadable config %s to %s", target, backup)
    _show_message(
        QMessageBox.Icon.Information,
        "msg_config_backed_up",
        "Config backed up",
        f"Your config was copied to:\n{safe_text(backup, 300)}",
    )
    return True


# ---------------------------------------------------------------------------
# GUI entry point
# ---------------------------------------------------------------------------


def run_gui(argv: list[str] | None = None, *, config_path: Path | None = None) -> int:
    """Create the QApplication, build the main window, and start the event loop.

    Parameters
    ----------
    argv:
        Argument vector to pass to QApplication.  Defaults to ``sys.argv``.
    config_path:
        Optional explicit `.cpsm.yaml` path supplied via ``--config``.  When
        ``None``, the §2.1 fallback ladder is used; if the resolved path
        doesn't exist, the welcome dialog runs.

    Logging:
        Setting ``CPSM_LOG_LEVEL=DEBUG`` (or INFO/WARNING/ERROR) in the
        environment routes all CPSM loggers to stderr at that level.  Useful
        for diagnosing flows like the correlation probe (D6) which emit
        per-host status lines at INFO. Default (env var unset) leaves the
        root logger untouched, so only WARNING+ from caught exceptions is
        visible.
    """
    import os as _os

    log_level = (_os.environ.get("CPSM_LOG_LEVEL") or "").strip().upper()
    if log_level:
        logging.basicConfig(
            level=log_level,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )

    from PySide6.QtWidgets import QApplication

    from cpsm.ui.main_window import MainWindow

    effective_argv: list[str] = sys.argv if argv is None else argv

    app: QApplication = QApplication.instance() or QApplication(effective_argv)  # type: ignore[assignment]
    app.setApplicationName("CPSM")
    app.setApplicationDisplayName("CPSM — Cross-Platform Session Manager")
    app.setOrganizationName("CPSM")
    app.setOrganizationDomain("cpsm.local")

    services = _make_services()
    _start_isolation(services)  # before anything can launch
    if services.isolation.available:
        _report_inotify_in_background()
    _attach_monitor_service(services)  # GUI-only — needs QApplication

    # Fix #2 — start the status poller after QApplication exists
    status_poller = getattr(services, "status_poller", None)
    if status_poller is not None:
        status_poller.start()

        def _stop_poller() -> None:
            """Stop the poller and wait for the thread to exit cleanly."""
            status_poller.stop()
            # Give the thread up to 2 s to finish its current poll cycle.
            status_poller.quit()
            if not status_poller.wait(2000):
                # Thread still running after 2 s — forcefully terminate so Qt
                # doesn't abort with "QThread: Destroyed while thread is still running".
                status_poller.terminate()
                status_poller.wait(500)

        app.aboutToQuit.connect(_stop_poller)

    target = _resolve_initial_config(services, config_path)
    document = None

    # Only a missing file is a first run.  One that is there but cannot be
    # loaded (or even looked at) must never be written over without a backup.
    try:
        present = target.exists()
    except OSError:
        present = True
    if present:
        failure: Exception | None = None
        try:
            document = services.config.load(target)
            services.config_path = target  # Fix #8
        except Exception as exc:
            failure = exc
        # Outside the except block: see load_errors.describe_load_error.
        if failure is not None:
            _log_load_failure(target, failure)
            if not _set_aside_unloadable_config(target, failure):
                return 1

    if document is None:
        # First run, or the unloadable file has been backed up: welcome dialog
        chosen = _run_first_run_flow(services, config_path)
        if chosen is None:
            return 0  # User cancelled — don't open the main window
        services.config_path = chosen  # Fix #8
        load_failure: Exception | None = None
        try:
            document = services.config.load(chosen)
        except Exception as exc:
            load_failure = exc
        if load_failure is not None:
            _log_load_failure(chosen, load_failure)
            from PySide6.QtWidgets import QMessageBox

            _show_message(
                QMessageBox.Icon.Critical,
                "msg_config_load_failed",
                "Could not load config",
                f"{safe_text(chosen, 300)}\n\n{describe_load_error(chosen, load_failure)}",
            )
            return 1

    window = MainWindow(services=services, document=document)
    window.show()

    return app.exec()
