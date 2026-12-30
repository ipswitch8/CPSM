# -*- coding: utf-8 -*-
"""Writing cpsm.slice.  Always a temp directory and a fake systemctl."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cpsm.platform import slice_unit

_GIB = 1024**3


def _meminfo(kib: int = 16 * 1024 * 1024) -> str:
    return f"MemTotal:       {kib} kB\nMemFree: 1 kB\n"


class _Systemctl:
    def __init__(self, returncode: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.returncode = returncode

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.returncode, "", "no bus")


def _fake_ram(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give install_slice() a RAM size on hosts that have no meminfo."""
    monkeypatch.setattr(slice_unit, "total_ram_bytes", lambda _meminfo: 16 * _GIB)


def _install(directory: Path, runner: _Systemctl, meminfo: str | None = None) -> str | None:
    return slice_unit.install_slice(directory, meminfo=lambda: meminfo or _meminfo(), runner=runner)


def test_the_slice_is_written_with_every_limit_and_reloaded(tmp_path: Path) -> None:
    runner = _Systemctl()

    assert _install(tmp_path / "user", runner) is None

    lines = (tmp_path / "user" / "cpsm.slice").read_text(encoding="utf-8").splitlines()
    assert "[Slice]" in lines
    assert f"MemoryMax={int(16 * _GIB * 0.65)}" in lines
    assert f"MemorySwapMax={16 * _GIB * 3 // 8}" in lines
    assert "ManagedOOMSwap=kill" in lines
    assert "ManagedOOMMemoryPressure=kill" in lines
    assert "ManagedOOMMemoryPressureLimit=80%" in lines
    assert not any(line.startswith("MemoryHigh") for line in lines)
    assert runner.calls == [["systemctl", "--user", "daemon-reload"]]


def test_an_unchanged_slice_is_not_rewritten_or_reloaded(tmp_path: Path) -> None:
    runner = _Systemctl()
    _install(tmp_path, runner)
    before = (tmp_path / "cpsm.slice").stat()

    assert _install(tmp_path, runner) is None

    assert len(runner.calls) == 1
    assert (tmp_path / "cpsm.slice").stat().st_mtime_ns == before.st_mtime_ns


def test_changed_content_is_rewritten_and_reloaded(tmp_path: Path) -> None:
    runner = _Systemctl()
    _install(tmp_path, runner)

    assert _install(tmp_path, runner, _meminfo(8 * 1024 * 1024)) is None

    assert f"MemoryMax={int(8 * _GIB * 0.65)}" in (tmp_path / "cpsm.slice").read_text()
    assert len(runner.calls) == 2


@pytest.mark.parametrize("edit", ["edited-value", "no-marker", "symlink"])
def test_a_user_customised_slice_is_left_alone_with_a_warning(tmp_path: Path, edit: str) -> None:
    runner = _Systemctl()
    target = tmp_path / "cpsm.slice"
    if edit == "edited-value":
        _install(tmp_path, runner)
        target.write_text(target.read_text().replace("=80%", "=50%"), encoding="utf-8")
    elif edit == "no-marker":
        target.write_text("[Slice]\nMemoryMax=1G\n", encoding="utf-8")
    else:
        target.symlink_to("/dev/null")  # how a unit is masked
    before = None if edit == "symlink" else target.read_bytes()
    runner.calls.clear()

    warning = _install(tmp_path, runner, _meminfo(8 * 1024 * 1024))

    assert warning is not None and "cpsm.slice" in warning
    assert runner.calls == []
    if edit == "symlink":
        assert target.is_symlink()
    else:
        assert target.read_bytes() == before


def test_a_failed_reload_is_reported(tmp_path: Path) -> None:
    warning = _install(tmp_path, _Systemctl(returncode=1))

    assert warning is not None and "daemon-reload" in warning


def test_an_unwritable_directory_is_reported(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("x")
    runner = _Systemctl()

    warning = _install(tmp_path / "file" / "user", runner)

    assert warning is not None and runner.calls == []


def test_unknown_ram_writes_nothing(tmp_path: Path) -> None:
    runner = _Systemctl()

    warning = _install(tmp_path, runner, "nothing here")

    assert warning is not None and not (tmp_path / "cpsm.slice").exists() and runner.calls == []


def test_the_default_directory_follows_xdg_config_home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.undo()  # drop the suite's redirection
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    assert slice_unit.default_unit_dir() == tmp_path / "systemd" / "user"


@pytest.mark.parametrize("available", [True, False])
def test_the_cli_installs_the_slice_only_when_isolation_works(
    monkeypatch, capsys, slice_reloads: list[list[str]], available: bool
) -> None:
    _fake_ram(monkeypatch)
    from cpsm import cli
    from cpsm.platform import scope_isolation

    status = scope_isolation.IsolationStatus(supported=True, available=available)
    monkeypatch.setattr(scope_isolation, "activate", lambda: status)

    cli._activate_isolation()

    assert bool(slice_reloads) is available
    assert (slice_unit.default_unit_dir() / "cpsm.slice").exists() is available


def test_the_cli_prints_the_slice_warning(monkeypatch, capsys) -> None:
    from cpsm import cli
    from cpsm.platform import scope_isolation

    status = scope_isolation.IsolationStatus(supported=True, available=True)
    monkeypatch.setattr(scope_isolation, "activate", lambda: status)
    monkeypatch.setattr(slice_unit, "install_slice", lambda: "cpsm.slice is customised")

    cli._activate_isolation()

    captured = capsys.readouterr()
    assert "cpsm.slice is customised" in captured.err and captured.out == ""


@pytest.mark.parametrize("available", [True, False])
def test_gui_startup_installs_the_slice_only_when_isolation_works(
    qapp, monkeypatch, slice_reloads: list[list[str]], available: bool
) -> None:
    _fake_ram(monkeypatch)
    from cpsm import app
    from cpsm.platform import scope_isolation

    status = scope_isolation.IsolationStatus(supported=True, available=available)
    monkeypatch.setattr(scope_isolation, "activate", lambda: status)

    services = SimpleNamespace(session=MagicMock())

    app._start_isolation(services)

    assert bool(slice_reloads) is available
    assert services.slice_warning is None


def test_the_window_shows_the_slice_warning(qapp) -> None:
    from cpsm.ui.main_window import MainWindow

    services = MagicMock()
    services.status_poller = None
    services.slice_warning = "cpsm.slice <b>is</b> customised"
    window = MainWindow(services=services)

    notice = window._slice_notice
    assert notice.objectName() == "message_slice_not_updated" and not notice.isModal()
    assert "<b>is</b> customised" in notice.text()
    window.close()


_REAL_DEFAULT_UNIT_DIR = slice_unit.default_unit_dir  # before conftest redirects it


@pytest.mark.parametrize("points_at", ["nothing", "a-slice-cpsm-wrote"])
def test_a_linked_slice_is_left_alone(tmp_path: Path, points_at: str) -> None:
    """Neither link is refused by the ownership check."""
    real = tmp_path / "elsewhere" / "cpsm.slice"
    real.parent.mkdir()
    if points_at == "a-slice-cpsm-wrote":
        real.write_text(slice_unit.slice_content(8 * _GIB), encoding="utf-8")
    directory = tmp_path / "user"
    directory.mkdir()
    (directory / "cpsm.slice").symlink_to(real)
    runner = _Systemctl()

    warning = _install(directory, runner)

    assert warning is not None and "link" in warning
    assert (directory / "cpsm.slice").is_symlink()
    assert runner.calls == []


@pytest.mark.parametrize("value", ["relative/config", ".", ""])
def test_a_relative_xdg_config_home_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", value)

    assert _REAL_DEFAULT_UNIT_DIR() == tmp_path / ".config" / "systemd" / "user"


def test_an_absolute_xdg_config_home_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    assert _REAL_DEFAULT_UNIT_DIR() == tmp_path / "systemd" / "user"
