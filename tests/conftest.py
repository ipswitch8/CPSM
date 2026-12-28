# -*- coding: utf-8 -*-
"""
Suite-wide fixtures.

Per-session scope isolation is process-wide state switched on by the GUI and
CLI entry points.  Tests that drive those entry points must not create real
systemd units or leave wrapping enabled for the next test, so the startup
probe sees an unsupported platform unless a test sets isolation up itself.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from cpsm.platform import scope_isolation


@pytest.fixture(autouse=True)
def _no_scope_isolation(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(scope_isolation, "_platform", lambda: "test")
    scope_isolation.deactivate()
    yield
    scope_isolation.deactivate()
