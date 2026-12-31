# -*- coding: utf-8 -*-
"""Tell the user which entries of a legacy config were not imported."""

from __future__ import annotations

from collections.abc import Iterable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox, QPushButton, QWidget

from cpsm.data.importer import ImportTransform
from cpsm.data.load_errors import safe_text

__all__ = ["show_skipped_entries", "skipped_entries"]


def skipped_entries(transforms: Iterable[ImportTransform]) -> list[str]:
    """One line per skipped entry: what it was and why."""
    return [
        f"{safe_text(t.target_path, 120)}: {safe_text(t.detail, 400)}"
        for t in transforms
        if t.kind == "skipped"
    ]


def show_skipped_entries(parent: QWidget | None, transforms: Iterable[ImportTransform]) -> int:
    """Show a warning listing the skipped entries, if any; return their number."""
    lines = skipped_entries(transforms)
    if not lines:
        return 0
    box = QMessageBox(parent)
    box.setObjectName("msg_import_skipped")
    box.setAccessibleName("Skipped import entries")
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("Some entries were not imported")
    box.setTextFormat(Qt.TextFormat.PlainText)
    shown = "\n".join(lines[:10])
    more = f"\n... and {len(lines) - 10} more (see details)" if len(lines) > 10 else ""
    box.setText(f"{len(lines)} entry(ies) were not imported:\n\n{shown}{more}")
    if more:
        rest = f"\n... and {len(lines) - 200} more" if len(lines) > 200 else ""
        box.setDetailedText("\n".join(lines[:200]) + rest)
        # Qt makes its own "Show Details..." button and leaves it unnamed.
        for details in box.findChildren(QPushButton):
            details.setObjectName("btn_import_skipped_details")
            details.setAccessibleName("Show skipped entry details button")
    ok = box.addButton(QMessageBox.StandardButton.Ok)
    ok.setObjectName("btn_import_skipped_ok")
    ok.setAccessibleName("Close skipped entries button")
    box.exec()
    return len(lines)
