# -*- coding: utf-8 -*-
"""The main window's ssh probes end ssh's options before the destination."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from cpsm.ui.main_window import MainWindow

_CONN = SimpleNamespace(host="example.com", user="-oProxyCommand=x", port=22)


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    """Every argv handed to ``subprocess.run``; nothing is executed."""
    argvs: list[list[str]] = []

    def run(argv, **kwargs):
        argvs.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "id_ed25519").write_text("not a key", encoding="utf-8")
    return argvs


def _assert_separated(argvs: list[list[str]]) -> None:
    [argv] = argvs
    assert argv[0] == "ssh"
    assert argv[-3:] == ["--", "-oProxyCommand=x@example.com", "true"]


def test_the_system_key_probe(ran: list[list[str]]) -> None:
    MainWindow._identify_working_ssh_key(SimpleNamespace(), _CONN)

    _assert_separated(ran)


def test_the_agent_signing_probe(ran: list[list[str]], tmp_path: Path) -> None:
    key = SimpleNamespace(private_path=str(tmp_path / ".ssh" / "id_ed25519"))

    MainWindow._warn_if_agent_cannot_sign(SimpleNamespace(), key, _CONN)

    _assert_separated(ran)
