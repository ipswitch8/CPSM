# -*- coding: utf-8 -*-
"""
cpsm.ui.dialogs.folder_picker — "Move to Folder" picker.

Lists the top level plus every existing folder of ONE tree (connections or
groups).  ``selected_folder()`` is the chosen folder path, or ``None`` for the
top level.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

__all__ = ["FolderPickerDialog"]

ROOT_LABEL = "(top level)"


class FolderPickerDialog(QDialog):
    """Modal list picker for a destination folder."""

    def __init__(
        self,
        folders: list[str],
        *,
        title: str = "Move to Folder",
        prompt: str = "Move to:",
        current: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("dlg_folder_picker")
        self.setAccessibleName("Folder Picker Dialog")
        self.setAccessibleDescription("Choose the folder to move the selected items into")
        self.setWindowTitle(title)
        self.setMinimumWidth(320)

        layout = QVBoxLayout(self)
        label = QLabel(prompt)
        label.setObjectName("lbl_folder_picker_prompt")
        label.setAccessibleName("Folder picker prompt")
        layout.addWidget(label)

        self._list = QListWidget(self)
        self._list.setObjectName("list_folder_picker")
        self._list.setAccessibleName("Folder list")
        self._list.setAccessibleDescription("Top level plus every existing folder")
        root = QListWidgetItem(ROOT_LABEL)
        root.setData(Qt.ItemDataRole.UserRole, "")
        self._list.addItem(root)
        for path in sorted(folders, key=lambda p: [seg.casefold() for seg in p.split("/")]):
            depth = path.count("/")
            item = QListWidgetItem("    " * depth + "📁 " + path.rsplit("/", 1)[-1])
            item.setData(Qt.ItemDataRole.UserRole, path)
            item.setToolTip(path)
            self._list.addItem(item)
        self._list.setCurrentRow(0)
        for row in range(self._list.count()):
            if current and self._list.item(row).data(Qt.ItemDataRole.UserRole) == current:
                self._list.setCurrentRow(row)
        self._list.itemDoubleClicked.connect(lambda _i: self.accept())
        layout.addWidget(self._list)

        box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        box.setObjectName("btn_box_folder_picker")
        box.setAccessibleName("Folder picker buttons")
        ok = box.button(QDialogButtonBox.StandardButton.Ok)
        cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
        if ok is not None:
            ok.setObjectName("btn_folder_picker_ok")
            ok.setAccessibleName("Move button")
        if cancel is not None:
            cancel.setObjectName("btn_folder_picker_cancel")
            cancel.setAccessibleName("Cancel button")
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout.addWidget(box)

    @property
    def list_widget(self) -> QListWidget:
        """The underlying list (for tests and automation)."""
        return self._list

    def choices(self) -> list[str | None]:
        """Every offered destination in display order (``None`` = top level)."""
        out: list[str | None] = []
        for row in range(self._list.count()):
            value = str(self._list.item(row).data(Qt.ItemDataRole.UserRole))
            out.append(value or None)
        return out

    def selected_folder(self) -> str | None:
        """The chosen folder path, or ``None`` for the top level."""
        item = self._list.currentItem()
        value = str(item.data(Qt.ItemDataRole.UserRole)) if item is not None else ""
        return value or None
