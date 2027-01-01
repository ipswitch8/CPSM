# -*- coding: utf-8 -*-
"""Whether a button of an Active Sessions row can be seen and clicked."""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QPoint, QRect
from PySide6.QtGui import QFontDatabase, QFontInfo
from PySide6.QtWidgets import QDockWidget, QMainWindow, QPushButton, QTableView


def usable_button(window: QMainWindow, name: str) -> QPushButton:
    """Return button *name*, whole inside the table's view and on top there.

    ``isVisible()`` stays true for a button scrolled or squeezed out of sight.
    """
    # Let the table lay its columns out: until then a new row's buttons sit in
    # the view's corner, wherever they are going to end up.
    QCoreApplication.processEvents()
    button = window.findChild(QPushButton, name)
    assert button is not None, name
    table = window.findChild(QTableView, "table_active_sessions")
    assert table is not None
    view = table.viewport()
    place = QRect(button.mapTo(view, QPoint(0, 0)), button.size())
    detail = (
        f"{name} at {place.getRect()}, view {view.size().toTuple()}, "
        f"columns {[table.columnWidth(i) for i in range(table.model().columnCount())]}, "
        f"window {window.size().toTuple()}, "
        f"docks {[(d.objectName(), d.width()) for d in window.findChildren(QDockWidget)]}, "
        f"font {QFontInfo(button.font()).family()!r} {button.font().pointSizeF()}pt "
        f"of {len(QFontDatabase.families())} families"
    )
    assert button.isVisible(), detail
    assert button.width() >= button.sizeHint().width(), detail
    assert button.height() >= button.sizeHint().height(), detail
    assert view.rect().contains(place), detail
    assert window.childAt(button.mapTo(window, button.rect().center())) is button, detail
    return button
