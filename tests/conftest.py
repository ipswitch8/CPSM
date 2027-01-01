# -*- coding: utf-8 -*-
"""
Suite-wide fixtures.

Per-session scope isolation is process-wide state switched on by the GUI and
CLI entry points.  Tests that drive those entry points must not create real
systemd units or leave wrapping enabled for the next test, so the startup
probe sees an unsupported platform unless a test sets isolation up itself.

Launcher files go to a temp directory that lasts as long as the run, and a run
that leaves one in the real temp directory fails.

Nor may the suite's tmux servers reach the user's systemd manager: tmux gives
every pane a transient scope there, thousands of them over a run.  Tests of the
systemd integration ask for it back with the ``user_systemd`` fixture.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cpsm.platform import scope_isolation, slice_unit, terminal_launcher, tmux_server
from tests.scope_leaks import (
    stop_scopes_left_by_a_test,
    temp_directories,
    watch_for_launcher_files,
    watch_for_leaks,
)

# Imported for pytest to register: the hooks must live in a conftest to be called.
from tests.visual_skip_control import (  # noqa: F401
    pytest_collection_finish,
    pytest_itemcollected,
)

# Qt's offscreen platform finds fonts on Windows only where this points; with
# none it draws boxes as wide as the font size, about twice the width of text.
_WINDOWS_FONTS = Path(os.environ.get("WINDIR", "C:\\Windows")) / "Fonts"
if sys.platform == "win32" and _WINDOWS_FONTS.is_dir():
    os.environ.setdefault("QT_QPA_FONTDIR", str(_WINDOWS_FONTS))

_TERMINALS = frozenset(
    {"wezterm", "alacritty", "kitty", "konsole", "gnome-terminal", "xterm", "wt", "wt.exe"}
)
_REAL_POPEN = subprocess.Popen
_USER_BUS = os.environ.get("DBUS_SESSION_BUS_ADDRESS")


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


@pytest.fixture(scope="session")
def scope_leak_guard() -> Iterator[None]:
    yield from watch_for_leaks()


@pytest.fixture(scope="session")
def launcher_file_guard() -> Iterator[None]:
    yield from watch_for_launcher_files(temp_directories())


@pytest.fixture(autouse=True, scope="session")
def _private_temp_dir(
    launcher_file_guard: None, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """Send temp files, launchers above all, to a directory removed with the run.

    The product keeps a launcher file while its pane may need it, so tests
    would otherwise leave thousands in the system temp directory.  ``TMPDIR``
    covers the processes the tests start.
    """
    tmp_path_factory.getbasetemp()  # pytest's own directory stays where it was
    directory = tempfile.mkdtemp(prefix="cpsm-r-")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tempfile, "tempdir", directory)
        patch.setenv("TMPDIR", directory)
        yield
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture(autouse=True, scope="session")
def _private_tmux_sockets(scope_leak_guard: None, _private_temp_dir: None) -> Iterator[None]:
    """Point ``tmux -L`` (the legacy default and the dedicated socket) elsewhere.

    ``TMUX_TMPDIR`` moves every named socket into a private directory, ``TMUX``
    is dropped so a plain ``tmux`` cannot reach the server running the tests,
    and the dedicated socket gets a unique name so that its systemd unit can
    never be the real one.  The directory is short because socket paths are.

    A server started from here inherits a D-Bus address with nothing behind it,
    so tmux does not ask systemd for a scope for each pane.  Unsetting the
    variable would not do: it then falls back to ``$XDG_RUNTIME_DIR/bus``.
    """
    directory = tempfile.mkdtemp(prefix="cpsm-t-")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TMUX_TMPDIR", directory)
        patch.delenv("TMUX", raising=False)
        patch.delenv("TMUX_PANE", raising=False)
        patch.setenv("DBUS_SESSION_BUS_ADDRESS", f"unix:path={directory}/no-bus")
        patch.setattr(tmux_server, "DEDICATED_SOCKET", f"cpsm-test-{uuid.uuid4().hex[:8]}")
        yield
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture
def user_systemd(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Let this test's tmux servers reach the user's systemd manager.

    Empty ``tmux-spawn`` scopes their teardown leaves behind are stopped
    afterwards (``tests/scope_leaks.py``): request this
    before the fixture that starts a server, so that it is torn down after it.
    """
    if _USER_BUS is None:
        monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    else:
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", _USER_BUS)
    if not sys.platform.startswith("linux") or shutil.which("systemctl") is None:
        yield
        return
    yield from stop_scopes_left_by_a_test(dict(os.environ))
