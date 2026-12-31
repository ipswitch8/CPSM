# -*- coding: utf-8 -*-
"""
cpsm.ui.widgets.double_click — tell a plain left double-click from the others.

A view's ``doubleClicked`` / ``itemDoubleClicked`` signals carry neither the
button nor the keyboard modifiers, and fire for more than the left button.
Launching a session on one of those is too much, so slots that launch ask
this filter first.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QAbstractItemView


class DoubleClickGesture(QObject):
    """Remembers whether the last double-click on *view* was a plain left one.

    :attr:`plain` is True until a double-click says otherwise, so a slot called
    without a mouse event behind it is not refused.
    """

    def __init__(self, view: QAbstractItemView) -> None:
        super().__init__(view)
        self.plain = True
        # The filter runs before the view emits its double-click signals.
        view.viewport().installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.MouseButtonDblClick and isinstance(event, QMouseEvent):
            self.plain = (
                event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() == Qt.KeyboardModifier.NoModifier
            )
        return False
