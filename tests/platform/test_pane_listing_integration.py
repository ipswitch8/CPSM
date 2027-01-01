# -*- coding: utf-8 -*-
"""Listings of a real tmux server whose names and titles hold the separator.

A process in a pane can set the pane's title, and anyone can name a session, so
neither may shift the fields that follow it.  Runs on a private socket.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from cpsm.platform import scope_isolation
from cpsm.platform.scope_isolation import ScopeIsolation, SessionCaps
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.template_service import TemplateService
from tests.tmux_cli import native

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux"),
]

_FORGED = "x|bash cpsm-launcher-forged-aaaaaaaa.sh|%999"
_SESSION = "cpsm-a|b %25 %7C"
_COMMAND = "sleep 600 | cat"


@pytest.fixture
def server() -> Iterator[tuple[TmuxBackend, list[str]]]:
    with tempfile.TemporaryDirectory(prefix="cpsm-t-") as directory:
        tmux = ["tmux", "-S", str(Path(directory) / "s")]
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}

        def _tmux(*args: str) -> str:
            return subprocess.run(
                native([*tmux, *args]), check=True, capture_output=True, text=True, env=env
            ).stdout.strip()

        _tmux("-f", os.devnull, "new-session", "-d", "-s", _SESSION, "-n", "w|n", _COMMAND)
        try:
            pane_id, started = _tmux(
                "display-message", "-p", "#{pane_id} #{pane_start_command}"
            ).split(" ", 1)
            _tmux("select-pane", "-t", pane_id, "-T", _FORGED)
            _tmux("set-option", "-p", "-t", pane_id, "@cpsm_run_as", "12:launching|%999")
            yield TmuxBackend(socket_path=Path(directory) / "s"), [pane_id, started]
        finally:
            subprocess.run([*tmux, "kill-server"], check=False, capture_output=True, env=env)


def test_a_separator_in_a_title_or_name_shifts_no_field(
    server: tuple[TmuxBackend, list[str]],
) -> None:
    backend, (pane_id, started) = server

    (pane,) = backend.list_panes()

    assert pane.id == pane_id
    assert pane.session == _SESSION
    assert pane.title == _FORGED
    assert pane.start_command == started and "cpsm-launcher-forged" not in started
    assert pane.run_as == "12:launching|%999"
    assert pane.pid and not pane.dead and pane.width > 0


def test_sessions_and_windows_keep_their_names(
    server: tuple[TmuxBackend, list[str]],
) -> None:
    backend, _ = server

    (session,) = backend.list_sessions()
    (window,) = backend.list_windows(_SESSION)

    assert session.name == _SESSION and not session.attached
    assert window.name == "w|n" and window.layout.count(",") >= 3


def _tmux_on(backend: TmuxBackend, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    argv = ["tmux", "-S", str(backend._socket_path), *args]
    return subprocess.run(
        native(argv), check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _new_window(backend: TmuxBackend, command: str, *options: str) -> str:
    return _tmux_on(backend, "new-window", "-d", "-P", "-F", "#{window_id}", *options, command)


def test_a_line_break_in_a_name_or_option_makes_no_extra_row(
    server: tuple[TmuxBackend, list[str]],
) -> None:
    backend, (pane_id, _) = server
    # A second window whose name, and a pane whose note, would read as rows.
    name = "new\r\n@99|9|forged|layout"
    note = f"1:launching\n{_SESSION}|0|0|%999|1|0|bash|80|24"
    try:
        window_id = _new_window(backend, "sleep 600", "-n", name)
    except subprocess.CalledProcessError as error:
        # Newer tmux (seen with 3.8) refuses a control character in a name, so
        # there is no such name to list; the note below is still hostile.
        assert "invalid window name" in error.stderr, error.stderr
        assert len(backend.list_windows(_SESSION)) == 1
        name = "plain"
        window_id = _new_window(backend, "sleep 600", "-n", name)
    _tmux_on(backend, "set-option", "-p", "-t", pane_id, "@cpsm_run_as", note)
    time.sleep(0.2)

    windows = backend.list_windows(_SESSION)
    panes = backend.list_panes()

    assert [w.name for w in windows] == ["w|n", name]
    assert windows[1].id == window_id and windows[1].layout.count(",") >= 3
    assert len(panes) == 2 and "%999" not in [p.id for p in panes]
    assert panes[0].run_as == note
    assert panes[1].pid and panes[1].width > 0 and panes[1].start_command


@pytest.mark.skipif(sys.platform == "win32", reason="a line break in a Linux file name")
def test_a_line_break_in_a_program_name_makes_no_extra_row(
    server: tuple[TmuxBackend, list[str]], tmp_path: Path
) -> None:
    backend, _ = server
    program = tmp_path / "li\nne\rfeed"
    # bash, not sleep: where coreutils is one multicall binary (Ubuntu 26.04),
    # it picks the utility from argv[0] and exits under any other name.
    program.symlink_to(shutil.which("bash") or "bash")
    _new_window(backend, f"exec '{program}' -c 'read -r -t 600'")
    time.sleep(0.2)

    panes = backend.list_panes()

    assert len(panes) == 2
    assert panes[1].current_command == "li\nne\rfeed"
    assert panes[1].pid and panes[1].width > 0 and panes[1].start_command


@pytest.mark.skipif(sys.platform == "win32", reason="systemd scopes and sudo")
def test_the_claude_local_launcher_reports_who_is_charged(tmp_path: Path) -> None:
    """The launcher's note carries the pid tmux knows the pane by.

    ``PATH`` holds fakes and a few tools only, so no real sudo can run.
    """
    fakes = tmp_path / "bin"
    fakes.mkdir()
    for name in ("bash", "cut", "date", "base64", "tr", "sleep", "tmux"):
        found = shutil.which(name)
        assert found, name
        (fakes / name).symlink_to(found)
    for name, body in {"sudo": "sleep 600", "loginctl": "echo no", "id": "echo 4242"}.items():
        (fakes / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
        (fakes / name).chmod(0o755)
    connection = SimpleNamespace(
        id="web",
        launcher_profile="claude-local",
        sudo_user="someone",
        project_folder=str(tmp_path),
        claude_options="",
        identity_file=None,
        custom_template_id=None,
    )
    scope_isolation.set_active(ScopeIsolation(SessionCaps(2**30, 2**20)))
    try:
        rendered = TemplateService().render("claude-local", connection)
    finally:
        scope_isolation.deactivate()
    script = tmp_path / "cpsm-launcher-web-aaaaaaaa.sh"
    script.write_text(rendered, encoding="utf-8")
    # "exec", as in a wrapped pane command: the launcher is the pane process.
    command = f"exec {shutil.which('env')} PATH={fakes} {fakes}/bash {script}"

    with tempfile.TemporaryDirectory(prefix="cpsm-t-") as directory:
        socket = Path(directory) / "s"
        tmux = ["tmux", "-S", str(socket)]
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        subprocess.run(
            [*tmux, "-f", os.devnull, "new-session", "-d", "-s", "cpsm-web", command],
            check=True,
            env=env,
        )
        try:
            backend = TmuxBackend(socket_path=socket)
            for _ in range(100):
                (pane,) = backend.list_panes()
                if pane.run_as:
                    break
                time.sleep(0.05)
        finally:
            subprocess.run([*tmux, "kill-server"], check=False, capture_output=True, env=env)

    assert pane.run_as == f"{pane.pid}:launching"
