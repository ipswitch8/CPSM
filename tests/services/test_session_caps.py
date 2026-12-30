# -*- coding: utf-8 -*-
"""The per-session caps in settings, and what launches make of them."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from cpsm.data.repository import CpsmRepository
from cpsm.data.schema import CpsmDocument, Settings
from cpsm.platform import scope_isolation
from cpsm.platform.scope_isolation import ScopeIsolation, SessionCaps
from cpsm.services.pane_command import build_pane_command

_MIB = 1024**2
_GIB = 1024**3
_KEYS = ("session_memory_max_mb", "session_swap_max_mb")


def _meminfo() -> str:
    return f"MemTotal: {16 * 1024 * 1024} kB\n"


def test_unset_caps_are_not_serialised() -> None:
    dumped = Settings().model_dump(mode="python")

    assert not set(_KEYS) & set(dumped)


def test_set_caps_round_trip_and_zero_swap_is_a_value(tmp_path: Path) -> None:
    path = tmp_path / "doc.yaml"
    doc = CpsmDocument(settings=Settings(session_memory_max_mb=3000, session_swap_max_mb=0))

    CpsmRepository().save(doc, path)
    loaded = CpsmRepository().load(path)

    assert loaded.settings.session_memory_max_mb == 3000
    assert loaded.settings.session_swap_max_mb == 0


def test_unsetting_a_cap_removes_it_from_the_file(tmp_path: Path) -> None:
    path = tmp_path / "doc.yaml"
    repository = CpsmRepository()
    repository.save(
        CpsmDocument(settings=Settings(session_memory_max_mb=3000, session_swap_max_mb=10)), path
    )
    repository.load(path)

    repository.save(CpsmDocument(), path)

    text = path.read_text(encoding="utf-8")
    assert not any(key in text for key in _KEYS)


def test_a_config_without_the_caps_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "doc.yaml"
    path.write_text("schema_version: 1\nsettings:\n  log_level: INFO\n", encoding="utf-8")

    settings = CpsmRepository().load(path).settings

    assert settings.session_memory_max_mb is None and settings.session_swap_max_mb is None


@pytest.mark.parametrize(
    ("key", "value"),
    [(_KEYS[0], 0), (_KEYS[0], 255), (_KEYS[0], -1), (_KEYS[1], -1), (_KEYS[0], 2**40)],
)
def test_bad_caps_are_rejected(key: str, value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(**{key: value})


@pytest.mark.parametrize(
    ("memory", "swap", "expected"),
    [
        (None, None, (int(16 * _GIB * 0.40), 2 * _GIB)),
        (3000, None, (3000 * _MIB, 1000 * _MIB)),
        (None, 0, (int(16 * _GIB * 0.40), 0)),
        (512, 4096, (512 * _MIB, 4096 * _MIB)),
    ],
)
def test_unset_caps_default_from_ram(
    memory: int | None, swap: int | None, expected: tuple[int, int]
) -> None:
    caps = SessionCaps.configured(memory, swap, _meminfo)

    assert (caps.memory_max, caps.memory_swap_max) == expected


def test_configured_caps_reach_launches_and_can_be_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows never wraps in a scope, so the composition is checked as on Linux.
    monkeypatch.setattr("sys.platform", "linux")
    scope_isolation.set_active(ScopeIsolation(SessionCaps(7 * _GIB, 5)))

    scope_isolation.configure_caps(3000, 100)
    command = build_pane_command("#!/bin/bash\n", "web", tmp_path)

    assert f"MemoryMax={3000 * _MIB}" in command
    assert f"MemorySwapMax={100 * _MIB}" in command
    assert "MemoryHigh" not in command

    scope_isolation.configure_caps(None, None)
    assert f"MemoryMax={7 * _GIB}" in build_pane_command("#!/bin/bash\n", "web", tmp_path)


def test_configuring_caps_without_isolation_does_not_enable_it(tmp_path: Path) -> None:
    scope_isolation.configure_caps(3000, None)

    assert scope_isolation.active_isolation() is None


@pytest.mark.parametrize(
    ("memory_mb", "swap_mb", "memory", "swap"),
    [
        (3000, None, 3000 * _MIB, 1000 * _MIB),  # swap is a third of memory
        (None, 100, int(16 * _GIB * 0.40), 100 * _MIB),  # swap alone applies
        (3000, 0, 3000 * _MIB, 0),  # 0 allows no swap
        (10_000, None, 10_000 * _MIB, 2048 * _MIB),  # the ceiling
    ],
    ids=["memory-only", "swap-only", "no-swap", "ceiling"],
)
def test_the_caps_the_gui_and_cli_apply(
    memory_mb: int | None, swap_mb: int | None, memory: int, swap: int
) -> None:
    """Through configure_caps, which is what both of them call."""
    scope_isolation.set_active(ScopeIsolation(SessionCaps(int(16 * _GIB * 0.40), 7)))

    scope_isolation.configure_caps(memory_mb, swap_mb, meminfo=_meminfo)

    active = scope_isolation.active_isolation()
    assert active is not None and active.caps == SessionCaps(memory, swap)
