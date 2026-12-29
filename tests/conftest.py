# -*- coding: utf-8 -*-
"""
Suite-wide fixtures.

Per-session scope isolation is process-wide state switched on by the GUI and
CLI entry points.  Tests that drive those entry points must not create real
systemd units or leave wrapping enabled for the next test, so the startup
probe sees an unsupported platform unless a test sets isolation up itself.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cpsm.platform import scope_isolation, slice_unit, terminal_launcher, tmux_server

# Imported for pytest to register: the hooks must live in a conftest to be called.
from tests.visual_skip_control import (  # noqa: F401
    pytest_collection_finish,
    pytest_itemcollected,
)

_TERMINALS = frozenset(
    {"wezterm", "alacritty", "kitty", "konsole", "gnome-terminal", "xterm", "wt", "wt.exe"}
)
_REAL_POPEN = subprocess.Popen


@pytest.fixture(autouse=True)
def spawned_terminals(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record terminal launches instead of opening windows on the desktop.

    A test that replaces ``subprocess.Popen`` itself gets its own fake called.
    """
    launched: list[list[str]] = []

    def _popen(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if subprocess.Popen is _REAL_POPEN and os.path.basename(str(argv[0])) in _TERMINALS:
            launched.append(list(argv))
            return SimpleNamespace(pid=0)
        return subprocess.Popen(argv, *args, **kwargs)

    guarded = SimpleNamespace(**vars(subprocess))
    guarded.Popen = _popen
    monkeypatch.setattr(terminal_launcher, "subprocess", guarded)
    return launched


@pytest.fixture(autouse=True)
def slice_reloads(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    """Keep cpsm.slice out of the user's unit directory, and systemctl unrun."""
    calls: list[list[str]] = []

    def _fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(slice_unit, "default_unit_dir", lambda: tmp_path / "systemd-user")
    monkeypatch.setattr(slice_unit, "_run_systemctl", _fake)
    return calls


@pytest.fixture(autouse=True)
def _no_scope_isolation(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(scope_isolation, "_platform", lambda: "test")
    scope_isolation.deactivate()
    yield
    scope_isolation.deactivate()


@pytest.fixture(autouse=True, scope="session")
def _private_tmux_sockets() -> Iterator[None]:
    """Point ``tmux -L`` (the legacy default and the dedicated socket) elsewhere.

    ``TMUX_TMPDIR`` moves every named socket into a private directory, ``TMUX``
    is dropped so a plain ``tmux`` cannot reach the server running the tests,
    and the dedicated socket gets a unique name so that its systemd unit can
    never be the real one.  The directory is short because socket paths are.
    """
    directory = tempfile.mkdtemp(prefix="cpsm-t-")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TMUX_TMPDIR", directory)
        patch.delenv("TMUX", raising=False)
        patch.delenv("TMUX_PANE", raising=False)
        patch.setattr(tmux_server, "DEDICATED_SOCKET", f"cpsm-test-{uuid.uuid4().hex[:8]}")
        yield
    shutil.rmtree(directory, ignore_errors=True)
