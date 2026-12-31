# -*- coding: utf-8 -*-
"""
The dialog for a config file that exists but cannot be loaded.

It offers only choices that cannot lose the file: quit (the default, also on
Escape or closing the window), or back the file up and start fresh.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from cpsm.data.load_errors import safe_text

__all__ = ["ConfigLoadErrorDialog"]


class ConfigLoadErrorDialog(QDialog):
    """``exec()`` is ``Accepted`` only for "Back up and start fresh"."""

    def __init__(self, path: Path, problems: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("dlg_config_load_error")
        self.setAccessibleName("Config load error dialog")
        self.setWindowTitle("Could not load your config")
        self.setMinimumSize(640, 360)

        layout = QVBoxLayout(self)

        message = QLabel(
            f"This config file exists but could not be loaded:\n{safe_text(path, 300)}\n\n"
            "It has not been changed. Quit to correct it by hand, or keep a backup "
            "copy next to it and start fresh."
        )
        message.setObjectName("lbl_config_load_error")
        message.setAccessibleName("Config load error message")
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        message.setWordWrap(True)
        layout.addWidget(message)

        details = QPlainTextEdit()
        details.setObjectName("txt_config_load_problems")
        details.setAccessibleName("Config load problems")
        details.setReadOnly(True)
        details.setPlainText(problems)
        layout.addWidget(details)

        buttons = QDialogButtonBox()
        quit_button = buttons.addButton("Quit", QDialogButtonBox.ButtonRole.RejectRole)
        quit_button.setObjectName("btn_config_error_quit")
        quit_button.setAccessibleName("Quit button")
        quit_button.setDefault(True)
        fresh = buttons.addButton("Back up and start fresh", QDialogButtonBox.ButtonRole.AcceptRole)
        fresh.setObjectName("btn_config_error_backup")
        fresh.setAccessibleName("Back up and start fresh button")
        fresh.setAutoDefault(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        quit_button.setFocus()
