# -*- coding: utf-8 -*-
"""The CLI's launch commands apply the config's session memory caps."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from cpsm.cli import dispatch
from cpsm.platform import scope_isolation
from cpsm.platform.scope_isolation import ScopeIsolation, SessionCaps
from cpsm.services.session_service import SessionService

_FIXTURE = Path(__file__).parent / "data" / "fixtures" / "valid-cpsm.yaml"


@pytest.mark.parametrize(
    ("command", "method", "target"),
    [
        ("launch", "launch", "web01"),
        ("launch-group", "launch_group", "project-1"),
        ("launch-scene", "launch_scene", "workday"),
    ],
)
def test_the_configured_caps_reach_the_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, method: str, target: str
) -> None:
    text = _FIXTURE.read_text(encoding="utf-8")
    config = tmp_path / "cpsm.yaml"
    config.write_text(
        text.replace(
            "settings:\n",
            "settings:\n  session_memory_max_mb: 1234\n  session_swap_max_mb: 56\n",
            1,
        ),
        encoding="utf-8",
    )
    # As the probe leaves it: isolation on, with the automatic caps.
    monkeypatch.setattr(
        "cpsm.cli._activate_isolation",
        lambda: scope_isolation.set_active(ScopeIsolation(SessionCaps(1, 0))),
    )
    monkeypatch.setattr("cpsm.platform.tmux_backend.TmuxBackend", MagicMock())
    seen: list[SessionCaps] = []

    def _launch(*_args: Any, **_kwargs: Any) -> Any:
        active = scope_isolation.active_isolation()
        assert active is not None
        seen.append(active.caps)
        raise RuntimeError("stop here")

    monkeypatch.setattr(SessionService, method, _launch)
    try:
        dispatch([command, target, "--config", str(config)])
    finally:
        scope_isolation.deactivate()

    assert seen == [SessionCaps(1234 * 1024**2, 56 * 1024**2)]
