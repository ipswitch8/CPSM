# -*- coding: utf-8 -*-
"""
cpsm.ui.widgets.folder_field — "Folder" field shared by the connection and
group editors: an editable combo offering the folders that already exist in
the item's own tree, plus an inline error label.

An empty field means the root (``value()`` is ``None``).  Anything else must
pass :func:`cpsm.data.schema.normalize_folder_path`; an invalid entry sets
``error()`` and the owning dialog keeps its Save button disabled.
"""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QComboBox, QLabel, QVBoxLayout, QWidget

from cpsm.data.schema import normalize_folder_path

__all__ = ["FolderField"]


class FolderField(QWidget):
    """Editable folder combo with validation (empty = root)."""

    # Emitted whenever the text (and therefore possibly the validity) changes.
    validity_changed: Signal = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("folder_field")
        self.setAccessibleName("Folder field")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        self.combo = QComboBox(self)
        self.combo.setObjectName("combo_folder")
        self.combo.setAccessibleName("Folder combo")
        self.combo.setAccessibleDescription(
            "Folder this item is filed under; pick an existing folder or type a "
            "new path such as Prod/Web. Leave empty for the top level."
        )
        self.combo.setEditable(True)
        self.combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        line = self.combo.lineEdit()
        if line is not None:
            line.setObjectName("edit_folder")
            line.setPlaceholderText("(top level)")
            line.setAccessibleName("Folder path field")
        layout.addWidget(self.combo)

        self.err = QLabel(self)
        self.err.setObjectName("error_folder")
        self.err.setAccessibleName("Folder error label")
        self.err.setStyleSheet("color: red;")
        self.err.setVisible(False)
        layout.addWidget(self.err)

        self.combo.editTextChanged.connect(self._on_text_changed)

    # -- API -------------------------------------------------------------

    def set_folders(self, folders: list[str]) -> None:
        """Offer *folders* (sorted) as choices; the current text is kept."""
        text = self.combo.currentText()
        self.combo.blockSignals(True)
        self.combo.clear()
        self.combo.addItems(sorted(folders, key=str.casefold))
        self.combo.setEditText(text)
        self.combo.blockSignals(False)
        self._validate()

    def set_value(self, folder: str | None) -> None:
        """Show *folder* (``None`` = root)."""
        self.combo.setEditText(folder or "")
        self._validate()

    def error(self) -> str:
        """Current validation message (``""`` when valid)."""
        return self.err.text()

    def value(self) -> str | None:
        """Normalized folder path, or ``None`` for the root / an invalid entry."""
        text = self.combo.currentText()
        if text.strip() == "" and not any(ord(c) < 0x20 for c in text):
            return None
        try:
            return normalize_folder_path(text)
        except ValueError:
            return None

    # -- internals -------------------------------------------------------

    def _on_text_changed(self, _text: str) -> None:
        self._validate()

    def _validate(self) -> None:
        text = self.combo.currentText()
        message = ""
        if text.strip() != "" or any(ord(c) < 0x20 for c in text):
            try:
                normalize_folder_path(text)
            except ValueError as exc:
                message = str(exc)
        if message:
            self.combo.setStyleSheet("border: 1px solid red;")
        else:
            self.combo.setStyleSheet("")
        self.err.setText(message)
        self.err.setVisible(bool(message))
        self.validity_changed.emit()
