# -*- coding: utf-8 -*-
"""Windows behaviour that can be checked on any platform.

Each test stands in for the Windows side (``sys.platform``, kernel32, the text
mode newline or the path flavour) so a regression shows on Linux too.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tomllib
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import Any

import pytest

from cpsm.platform import win_process
from cpsm.services import discovery_service, template_service
from cpsm.services.pane_command import write_launcher_tmpfile

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 0x102


class _FakeKernel32:
    """The three calls the liveness probe makes, with their arguments recorded."""

    def __init__(self, handle: int, wait: int = _WAIT_TIMEOUT) -> None:
        self.opened: list[tuple[int, bool, int]] = []
        self.closed: list[int] = []
        self.OpenProcess = lambda access, inherit, pid: (
            self.opened.append((access, inherit, pid)) or handle
        )
        self.WaitForSingleObject = lambda _handle, _ms: wait
        self.CloseHandle = self.closed.append


@pytest.fixture
def windows_kill(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """Act as Windows, recording ``os.kill`` instead of delivering anything."""
    calls: list[tuple[int, int]] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "kill", lambda pid, sig: calls.append((pid, sig)))
    return calls


@pytest.mark.parametrize(
    ("handle", "wait", "error", "alive"),
    [
        (44, _WAIT_TIMEOUT, 0, True),
        (44, _WAIT_OBJECT_0, 0, False),
        (0, _WAIT_TIMEOUT, 5, True),  # access denied: exists
        (0, _WAIT_TIMEOUT, 87, False),  # invalid parameter: no such pid
    ],
    ids=["running", "exited", "access-denied", "no-such-process"],
)
def test_the_windows_liveness_probe_never_signals(
    monkeypatch: pytest.MonkeyPatch,
    windows_kill: list[tuple[int, int]],
    handle: int,
    wait: int,
    error: int,
    alive: bool,
) -> None:
    kernel32 = _FakeKernel32(handle, wait)
    monkeypatch.setattr(win_process, "_kernel32", lambda: kernel32)
    monkeypatch.setattr(win_process, "_last_error", lambda: error)

    assert discovery_service.is_pid_alive(1234) is alive

    # os.kill(pid, 0) is Ctrl-C on Windows.
    assert windows_kill == []
    assert kernel32.opened == [(0x00100000, False, 1234)]
    assert kernel32.closed == ([handle] if handle else [])


def test_force_kill_works_where_there_is_no_sigkill(
    monkeypatch: pytest.MonkeyPatch, windows_kill: list[tuple[int, int]]
) -> None:
    monkeypatch.delattr(signal, "SIGKILL", raising=False)

    assert discovery_service.send_sigkill(1234)
    assert discovery_service.send_sigterm(1234)

    assert windows_kill == [(1234, signal.SIGTERM), (1234, signal.SIGTERM)]


def test_liveness_of_a_real_child_process() -> None:
    """Unfaked: on Windows this exercises the real kernel32 calls."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        assert discovery_service.is_pid_alive(child.pid)
    finally:
        child.kill()
        child.wait(timeout=30)
    assert not discovery_service.is_pid_alive(child.pid)


def test_launcher_scripts_are_written_with_lf(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Windows text mode writes CRLF unless told otherwise; bash rejects it."""
    real_fdopen = os.fdopen

    def _windows_fdopen(fd: int, mode: str, **kwargs: Any) -> Any:
        if kwargs.get("newline") is None:
            kwargs["newline"] = "\r\n"
        return real_fdopen(fd, mode, **kwargs)

    monkeypatch.setattr(os, "fdopen", _windows_fdopen)

    path = write_launcher_tmpfile("#!/bin/bash\necho hi\n", "web", tmp_path)

    assert Path(path).read_bytes() == b"#!/bin/bash\necho hi\n"


def test_identity_paths_reach_the_script_with_forward_slashes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _WindowsPath(PureWindowsPath):
        def expanduser(self) -> _WindowsPath:
            return self

    monkeypatch.setattr(template_service, "Path", _WindowsPath)
    template = SimpleNamespace(id="t", bash="echo identity={{identity_file}}\n")
    connection = SimpleNamespace(
        id="c",
        launch_profile="custom",
        custom_template_id="t",
        env={},
        identity_file_ref="k",
    )
    keys = [SimpleNamespace(id="k", private_path=r"C:\Users\alice\.ssh\id_ed25519")]

    rendered = template_service.TemplateService().render(
        "custom", connection, templates=[template], ssh_keys=keys
    )

    assert "C:/Users/alice/.ssh/id_ed25519" in rendered
    assert "\\" not in rendered


def test_encrypted_key_support_is_a_declared_dependency() -> None:
    """cryptography needs bcrypt for passphrase-protected OpenSSH keys."""
    with (_REPO_ROOT / "pyproject.toml").open("rb") as handle:
        dependencies = tomllib.load(handle)["project"]["dependencies"]

    assert any(d.startswith("cryptography[ssh]") for d in dependencies), dependencies
