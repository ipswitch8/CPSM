# -*- coding: utf-8 -*-
"""The session cap fields of the settings dialog."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QDialog, QLabel, QSpinBox

from cpsm.data.schema import CpsmDocument, Settings
from cpsm.platform import scope_isolation
from cpsm.platform.scope_isolation import ScopeIsolation, SessionCaps
from cpsm.ui.dialogs.settings import SettingsDialog

_MIB = 1024**2


def _spins(dialog: SettingsDialog) -> tuple[QSpinBox, QSpinBox]:
    memory = dialog.findChild(QSpinBox, "spin_session_memory_max_mb")
    swap = dialog.findChild(QSpinBox, "spin_session_swap_max_mb")
    assert memory is not None and swap is not None
    assert memory.accessibleName() and swap.accessibleName()
    return memory, swap


def test_unset_caps_show_as_automatic_and_stay_unset(qapp) -> None:
    settings = Settings()
    dialog = SettingsDialog(settings)
    memory, swap = _spins(dialog)

    assert memory.text().startswith("Automatic") and swap.text().startswith("Automatic")
    dialog._on_accept()

    assert dialog.result() == QDialog.DialogCode.Accepted
    assert settings.session_memory_max_mb is None and settings.session_swap_max_mb is None
    assert dialog.collect_data()["session_memory_max_mb"] is None


def test_edited_caps_are_stored(qapp) -> None:
    settings = Settings()
    dialog = SettingsDialog(settings)
    memory, swap = _spins(dialog)
    memory.setValue(2048)
    swap.setValue(0)

    dialog._on_accept()

    assert (settings.session_memory_max_mb, settings.session_swap_max_mb) == (2048, 0)
    again = SettingsDialog(settings)
    assert [s.value() for s in _spins(again)] == [2048, 0]


def test_a_cap_below_the_minimum_is_refused(qapp) -> None:
    settings = Settings()
    dialog = SettingsDialog(settings)
    memory, _swap = _spins(dialog)
    memory.setValue(100)

    dialog._on_accept()

    assert dialog.result() != QDialog.DialogCode.Accepted
    assert settings.session_memory_max_mb is None
    error = dialog.findChild(QLabel, "label_session_caps_error")
    assert error is not None and "256" in error.text()


def test_the_window_applies_the_documents_caps_to_launches(qapp) -> None:
    from cpsm.ui.main_window import MainWindow

    scope_isolation.set_active(ScopeIsolation(SessionCaps(10**10, 0)))
    services = MagicMock()
    services.status_poller = None
    window = MainWindow(
        services=services,
        document=CpsmDocument(settings=Settings(session_memory_max_mb=1000)),
    )

    active = scope_isolation.active_isolation()
    assert active is not None and active.caps.memory_max == 1000 * _MIB

    window.load_document(CpsmDocument())
    active = scope_isolation.active_isolation()
    assert active is not None and active.caps.memory_max == 10**10
    window.close()


@pytest.mark.parametrize("accepted", [True, False])
def test_the_settings_action_applies_new_caps(qapp, monkeypatch, accepted: bool) -> None:
    from cpsm.ui.main_window import MainWindow

    scope_isolation.set_active(ScopeIsolation(SessionCaps(10**10, 0)))
    window = MainWindow()

    def _exec(dialog: SettingsDialog) -> QDialog.DialogCode:
        _spins(dialog)[0].setValue(900)
        if accepted:
            dialog._on_accept()
            return QDialog.DialogCode.Accepted
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(SettingsDialog, "exec", _exec)
    monkeypatch.setattr(window, "_save_document", lambda: None)

    window._on_settings_action()

    active = scope_isolation.active_isolation()
    assert active is not None
    assert active.caps.memory_max == (900 * _MIB if accepted else 10**10)
    window.close()
