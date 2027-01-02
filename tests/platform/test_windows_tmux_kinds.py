# -*- coding: utf-8 -*-
"""Which tmux.exe is which, what a terminal emulator passes on, and how long a
command line may be.

Nothing here is Windows: the files are fakes, and the two splitters are models
(the Microsoft C rules below, Cygwin's in ``test_windows_command_line``).
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from cpsm.platform import cygwin_cmdline, terminal_launcher
from cpsm.platform.cygwin_cmdline import (
    UnsendableArgument,
    alacritty_command,
    is_cygwin_program,
    wezterm_command,
)
from cpsm.platform.process_runner import CommandTooLongError, ProcessRunner
from cpsm.platform.terminal_launcher import AlacrittyLauncher, TerminalLauncher, WezTermLauncher
from cpsm.platform.tmux_backend import (
    TmuxBackend,
    TmuxCommandTooLongError,
    session_target,
)
from cpsm.services.session_service import NO_TERMINAL, SessionService
from tests.platform.test_windows_command_line import _cygwin_words

_UNC = "\\\\server\\share {x}"


def _install(directory: Path, name: str, image: bytes = b"MZ", *beside: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for extra in beside:
        (directory / extra).write_bytes(b"MZ")
    path = directory / name
    path.write_bytes(image)
    return path


_NATIVE = b"MZ\x90\x00 KERNEL32.dll\x00"
_LINKED = b"MZ\x90\x00 KERNEL32.dll\x00MSYS-2.0.dll\x00"


@pytest.mark.parametrize(
    "name, image, beside, cygwin",
    [
        ("msys64/usr/bin/tmux.exe", _NATIVE, ["msys-2.0.dll"], True),
        ("msys64/usr/bin/tmux.exe", _LINKED, [], True),
        ("itmux/bin/tmux.exe", _NATIVE, ["cygwin1.dll"], True),
        ("itmux/itmux.exe", b"MZ cygwin1.dll", [], True),
        ("psmux/tmux.exe", _NATIVE, [], False),
        # Undeterminable: taken for the Cygwin kind.
        ("scripts/tmux.exe", b"#!/bin/sh\n", [], True),
        ("choco/tmux.exe", _NATIVE + "shimgen".encode("utf-16-le"), [], True),
    ],
    ids=["msys2-dll", "msys2-import", "itmux-dll", "itmux-import", "native", "script", "shim"],
)
def test_the_runtime_decides_not_the_name(
    tmp_path: Path, name: str, image: bytes, beside: list[str], cygwin: bool
) -> None:
    directory = tmp_path / Path(name).parent
    path = _install(directory, Path(name).name, image, *beside)

    assert is_cygwin_program(str(path)) is cygwin


def test_a_bare_name_is_looked_up_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(tmp_path / "native", "tmux.exe", _NATIVE)
    _install(tmp_path / "msys", "tmux.exe", _NATIVE, "msys-2.0.dll")

    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "native"), str(tmp_path / "msys")]))
    assert is_cygwin_program("tmux") is False
    monkeypatch.setenv("PATH", os.pathsep.join([str(tmp_path / "msys"), str(tmp_path / "native")]))
    assert is_cygwin_program("tmux") is True
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    assert is_cygwin_program("tmux") is True


@pytest.mark.parametrize("target, cygwin", [("native", False), ("msys", True), ("gone", True)])
def test_a_scoop_shim_is_followed(tmp_path: Path, target: str, cygwin: bool) -> None:
    _install(tmp_path / "native", "tmux.exe", _NATIVE)
    _install(tmp_path / "msys", "tmux.exe", _NATIVE, "msys-2.0.dll")
    shim = _install(tmp_path / "shims", "tmux.exe", _NATIVE)
    shim.with_suffix(".shim").write_text(f'path = "{tmp_path / target / "tmux.exe"}"\n', "utf-8")

    assert is_cygwin_program(str(shim)) is cygwin


def test_no_share_is_looked_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    looked: list[str] = []
    real = os.path.isfile

    def _isfile(path: str) -> bool:
        looked.append(str(path))
        return real(path)

    monkeypatch.setattr(os.path, "isfile", _isfile)
    monkeypatch.setenv("PATH", os.pathsep.join(["//host/share", str(tmp_path / "empty")]))

    assert is_cygwin_program("tmux") is True
    assert is_cygwin_program("\\\\host\\share\\tmux.exe") is True
    assert is_cygwin_program("//host/share/other/tmux.exe") is True
    assert not [p for p in looked if p.startswith(("\\\\", "//"))]


def test_a_program_is_examined_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = str(_install(tmp_path, "tmux.exe", _NATIVE))
    examined = MagicMock(wraps=cygwin_cmdline._examine)
    monkeypatch.setattr(cygwin_cmdline, "_examine", examined)

    assert [is_cygwin_program(path) for _ in range(3)] == [False] * 3
    examined.assert_called_once()


# ---------------------------------------------------------------------------
# The Microsoft C rules
# ---------------------------------------------------------------------------


def _microsoft_words(line: str) -> list[str]:
    words: list[str] = []
    i, end = 0, len(line)
    while True:
        while i < end and line[i] in " \t":
            i += 1
        if i >= end:
            return words
        word, quoted = "", False
        while i < end and (quoted or line[i] not in " \t"):
            slashes = len(line[i:]) - len(line[i:].lstrip("\\"))
            i += slashes
            if line[i : i + 1] != '"':
                word += "\\" * slashes
                if not slashes:
                    word += line[i]
                    i += 1
                continue
            word += "\\" * (slashes // 2)
            if slashes % 2:
                word += '"'
            elif quoted and line[i + 1 : i + 2] == '"':
                word += '"'
                i += 1
            else:
                quoted = not quoted
            i += 1
        words.append(word)


@pytest.mark.parametrize(
    "words", [["a b", 'c"d', "e\\", "f \\", '\\\\"', "", "g\\\\h", "\\\\x y\\"]]
)
def test_the_model_reads_what_list2cmdline_writes(words: list[str]) -> None:
    assert _microsoft_words(subprocess.list2cmdline(words)) == words


def _through_wezterm(argv: list[str], env: Mapping[str, str], split: Any = None) -> list[str]:
    """What tmux receives: CPSM starts WezTerm, which splits its line and quotes
    the pieces again for its child.
    """
    told = _microsoft_words(subprocess.list2cmdline(argv))
    line = " ".join(_append_quoted(word) for word in told)
    return split(line) if split else _cygwin_words(line, env)


def _through_alacritty(argv: list[str], env: Mapping[str, str], split: Any = None) -> list[str]:
    """The same for Alacritty, which only puts spaces between the pieces."""
    line = " ".join(_microsoft_words(subprocess.list2cmdline(argv)))
    return split(line) if split else _cygwin_words(line, env)


def _append_quoted(word: str) -> str:
    """``append_quoted`` of WezTerm's ``portable-pty``."""
    if word and not any(c in word for c in ' \t\n\x0b"'):
        return word
    quoted, slashes = '"', 0
    for c in word:
        if c == "\\":
            slashes += 1
            continue
        quoted += "\\" * (slashes * 2 + 1 if c == '"' else slashes) + c
        slashes = 0
    return quoted + "\\" * (slashes * 2) + '"'


def _attach(socket: str, name: str) -> list[str]:
    return ["tmux", "-S", socket, "attach", "-t", session_target(name)]


@pytest.mark.parametrize(
    "socket",
    [
        "C:\\Users\\alice smith\\sock",
        "C:\\Users\\alice\\{cpsm}\\sock",
        "C:\\a\\\\b c\\sock",
        "/home/alice/s ock",
        "/tmp/a\\b*c",
        "\\\\server\\share\\sock",
        "\\\\server\\my share\\sock",
        "//server/share {x}/sock",
    ],
)
@pytest.mark.parametrize(
    "name",
    ["cpsm-web", "my web", "a{b,c}", "what? [1] *", "x\\y", "x\\\\y z", "{\\", "@3", "~alice"],
)
def test_a_terminal_hands_tmux_the_attach_command(socket: str, name: str) -> None:
    argv = _attach(socket, name)

    told, env = wezterm_command(argv, {"PATH": "x"})

    assert _through_wezterm(told, env) == argv
    # The acceptance criterion's model of a terminal: list2cmdline again.
    rebuilt = subprocess.list2cmdline(_microsoft_words(subprocess.list2cmdline(told)))
    assert _cygwin_words(rebuilt, env) == argv

    told, env = alacritty_command(argv, {"PATH": "x"})

    assert _through_alacritty(told, env) == argv


@pytest.mark.parametrize("name", ['say "hi"', "it's here"])
def test_quotes_beside_a_space_arrive(name: str) -> None:
    argv = _attach("C:\\Users\\alice\\sock", name)

    told, env = wezterm_command(argv, {})

    assert _through_wezterm(told, env) == argv

    told, env = alacritty_command(argv, {})

    assert _through_alacritty(told, env) == argv


_DRIVE_WHY = "it is a drive path with a quote or a final backslash"


@pytest.mark.parametrize(
    ("argv", "why"),
    [
        (_attach("sock", 'a"b'), "it has a quote and no space"),
        (_attach("sock", "a'b{"), "it has a quote and no space"),
        (_attach("sock", "line\nbreak"), "it has a line break"),
        (_attach('C:\\a "b"\\sock', "s"), _DRIVE_WHY),
        (_attach("C:\\a b\\", "s"), _DRIVE_WHY),
        (_attach("\\\\server\\my share\\sock", 'say "hi"'), "it has a double quote"),
        (_attach("\\\\server\\my share\\", "s"), "it has a space and ends in a backslash"),
        (_attach("\\\\server\\my share\\sock", "a'b"), "it has a quote and no space"),
    ],
)
def test_what_cannot_arrive_through_wezterm_is_refused(argv: list[str], why: str) -> None:
    with pytest.raises(UnsendableArgument) as caught:
        wezterm_command(argv, {})

    assert str(caught.value).endswith(f" cannot be passed through a terminal: {why}.")


@pytest.mark.parametrize(
    "argv",
    [
        _attach("sock", 'a"b'),
        _attach("sock", "a'b{"),
        _attach("sock", "line\nbreak"),
        _attach('C:\\a "b"\\sock', "s"),
        _attach("C:\\a b\\", "s"),
        _attach("\\\\server\\my share\\sock", 'say "hi"'),
        _attach("\\\\server\\my share\\", "s"),
    ],
)
def test_what_wezterm_cannot_take_arrives_through_alacritty(argv: list[str]) -> None:
    told, env = alacritty_command(argv, {})

    assert _through_alacritty(told, env) == argv


_ALPHABET = ["a", " ", "\\", "/", '"', "'", "{", "*", "@", "~", "C", ":", "\t", "\n", "\x0b"]
_STARTS = ["", "\\\\", "C:\\", "@", "//"]


def _short_arguments() -> Any:
    for start, length in itertools.product(_STARTS, range(4)):
        for letters in itertools.product(_ALPHABET, repeat=length):
            yield start + "".join(letters)


def test_every_short_argument_arrives_through_wezterm_or_is_refused() -> None:
    wrong = []
    for argument in _short_arguments():
        argv = ["tmux", argument]
        try:
            told, env = wezterm_command(argv, {})
        except UnsendableArgument:
            continue
        if _through_wezterm(told, env) != argv:
            wrong.append(argument)
    assert wrong == []


def test_every_short_argument_arrives_through_alacritty() -> None:
    wrong = []
    for argument in _short_arguments():
        argv = ["tmux", argument]
        told, env = alacritty_command(argv, {})
        if _through_alacritty(told, env) != argv:
            wrong.append(argument)
    assert wrong == []


@pytest.mark.parametrize("launcher", ["WezTermLauncher", "AlacrittyLauncher"])
@pytest.mark.parametrize("native", [False, True], ids=["msys", "native"])
@pytest.mark.parametrize("socket", ["C:\\Users\\alice smith\\sock", "\\\\server\\my share\\sock"])
def test_each_terminal_runs_a_program_whose_path_has_a_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launcher: str, native: bool, socket: str
) -> None:
    program = str(_install(tmp_path / "Program Files", "tmux.exe", _NATIVE if native else _LINKED))
    argv = [program, *_attach(socket, "my web {1} *")[1:]]

    told, env = _spawned(monkeypatch, "win32", launcher, argv)

    through = _through_wezterm if launcher == "WezTermLauncher" else _through_alacritty
    assert through(told, env, _microsoft_words if native else None) == argv


@pytest.mark.parametrize("name", ['a"b', 'say "hi"', "it's", "a b\\", ""])
@pytest.mark.parametrize("launcher", ["WezTermLauncher", "AlacrittyLauncher"])
def test_a_native_tmux_gets_the_attach_command_from_each_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launcher: str, name: str
) -> None:
    program = str(_install(tmp_path, "tmux.exe", _NATIVE))
    argv = [program, "-S", "\\\\server\\my share\\sock", "attach", "-t", name]

    told, env = _spawned(monkeypatch, "win32", launcher, argv)

    through = _through_wezterm if launcher == "WezTermLauncher" else _through_alacritty
    assert through(told, env, _microsoft_words) == argv
    assert "MSYS" not in env and "CYGWIN" not in env


@pytest.mark.parametrize("variable", ["MSYS", "CYGWIN"])
def test_wezterm_is_refused_a_unc_path_when_a_saved_setting_would_win(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    saved = {variable: "winsymlinks:nativestrict"}
    monkeypatch.setattr(cygwin_cmdline, "_saved_variable", saved.get)
    unc = _attach("\\\\server\\my share\\sock", "s")

    with pytest.raises(UnsendableArgument) as caught:
        wezterm_command(unc, {})
    assert str(caught.value) == (
        f"A UNC path cannot be passed through WezTerm while the {variable} "
        "variable saved in Windows lacks noglob."
    )
    # Nothing needs globbing off, or the saved setting has it already.
    wezterm_command(_attach("C:\\a b\\sock", "s"), {})
    saved[variable] += " noglob"
    assert wezterm_command(unc, {})[0]


@pytest.mark.parametrize("hive", ["user", "system", "neither"])
def test_a_saved_setting_is_read_from_the_registry(
    monkeypatch: pytest.MonkeyPatch, hive: str
) -> None:
    keys = {
        "user": ("HKCU", "Environment"),
        "system": ("HKLM", r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    }

    def _open(root: str, key: str) -> Any:
        if (root, key) != keys.get(hive):
            raise OSError("no such value")
        return contextlib.nullcontext(key)

    winreg = SimpleNamespace(
        HKEY_CURRENT_USER="HKCU",
        HKEY_LOCAL_MACHINE="HKLM",
        OpenKey=_open,
        QueryValueEx=lambda _handle, name: (f"{name}-value", 1),
    )
    monkeypatch.setitem(sys.modules, "winreg", winreg)
    monkeypatch.setattr(sys, "platform", "win32")

    assert cygwin_cmdline._saved_variable("MSYS") == (None if hive == "neither" else "MSYS-value")


def test_a_failed_command_is_reported_as_the_list_it_was_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail(command: str | list[str], **_kwargs: Any) -> Any:
        raise subprocess.CalledProcessError(1, command, "", "no")

    monkeypatch.setattr(subprocess, "run", _fail)
    monkeypatch.setattr(sys, "platform", "win32")
    argv = ["tmux", "kill-session", "-t", "a{b}"]  # quoted into one line

    with pytest.raises(subprocess.CalledProcessError) as caught:
        ProcessRunner().run(argv)

    assert caught.value.cmd == argv


def _spawned(
    monkeypatch: pytest.MonkeyPatch, platform: str, launcher: str, argv: list[str]
) -> tuple[list[str], Mapping[str, str]]:
    seen: dict[str, Any] = {}

    def _popen(command: list[str], **kwargs: Any) -> Any:
        seen.update(command=command, env=kwargs["env"])
        return MagicMock(pid=1)

    monkeypatch.setattr(terminal_launcher.subprocess, "Popen", _popen)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.delenv("MSYS", raising=False)
    monkeypatch.delenv("CYGWIN", raising=False)
    getattr(terminal_launcher, launcher)().spawn(argv, title="t")
    monkeypatch.undo()
    command = seen["command"]
    # What follows WezTerm's "--" or Alacritty's "-e" is the child's command.
    mark = "--" if launcher == "WezTermLauncher" else "-e"
    return command[command.index(mark) + 1 :], seen["env"]


@pytest.mark.parametrize("launcher", ["WezTermLauncher", "AlacrittyLauncher"])
@pytest.mark.parametrize(
    "socket", ["C:\\Users\\alice\\{cpsm} 1\\sock", "\\\\server\\my share\\sock"]
)
def test_the_launchers_prepare_the_command_on_windows(
    monkeypatch: pytest.MonkeyPatch, launcher: str, socket: str
) -> None:
    argv = _attach(socket, "a{b,c}")

    told, env = _spawned(monkeypatch, "win32", launcher, argv)

    through = _through_wezterm if launcher == "WezTermLauncher" else _through_alacritty
    assert through(told, env) == argv


@pytest.mark.parametrize("launcher", ["WezTermLauncher", "AlacrittyLauncher"])
@pytest.mark.parametrize("native", [False, True], ids=["linux", "native-windows"])
def test_other_command_lines_are_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launcher: str, native: bool
) -> None:
    program = str(_install(tmp_path, "tmux.exe", _NATIVE)) if native else "tmux"
    argv = [program, *_attach("\\\\server\\my share\\sock", 'a{b} "c"')[1:]]

    told, env = _spawned(monkeypatch, "win32" if native else "linux", launcher, argv)

    if native and launcher == "AlacrittyLauncher":
        assert told != argv  # quoted, as the native test above checks
    else:
        assert told == argv
    assert "MSYS" not in env and "CYGWIN" not in env


def test_the_user_is_told_why_no_terminal_opened(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    refusing = MagicMock()
    refusing.spawn.side_effect = UnsendableArgument("'a\"b' cannot be passed through a terminal.")
    monkeypatch.setattr(terminal_launcher, "discover_launchers", lambda: [refusing])
    backend = MagicMock()
    backend.attach_argv.return_value = ["tmux", "attach"]
    service = SessionService(MagicMock(), backend, MagicMock(), MagicMock())
    warnings: list[str] = []

    with caplog.at_level(logging.WARNING):
        service._open_terminal(warnings, "cpsm-web", "web")

    (warning,) = warnings
    assert "cannot be passed through a terminal" in warning and warning.endswith(NO_TERMINAL)


def test_attaching_from_active_sessions_says_why_no_terminal_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refusing = MagicMock()
    refusing.spawn.side_effect = UnsendableArgument("'a\"b' cannot be passed through a terminal.")
    monkeypatch.setattr(terminal_launcher, "discover_launchers", lambda: [refusing])
    backend = MagicMock()
    backend.attach_argv.return_value = ["tmux", "attach"]
    backend.list_panes.return_value = [
        SimpleNamespace(id="%1", start_command="c", session="cpsm-web", window_index=0)
    ]
    backend.list_sessions.return_value = []
    backend.is_legacy.return_value = False
    service = SessionService(MagicMock(), backend, MagicMock(), MagicMock())

    with pytest.raises(RuntimeError) as caught:
        service.attach_pane("%1", "c", "web")

    assert "cannot be passed through a terminal" in str(caught.value)
    assert "No terminal could be opened for session 'cpsm-web'." in str(caught.value)


# ---------------------------------------------------------------------------
# A native tmux
# ---------------------------------------------------------------------------


def _run_on_windows(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], error: OSError | None = None
) -> list[tuple[str | list[str], Mapping[str, str]]]:
    sent: list[tuple[str | list[str], Mapping[str, str]]] = []

    def _run(command: str | list[str], **kwargs: Any) -> Any:
        sent.append((command, kwargs["env"]))
        if error is not None:
            raise error
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", _run)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("MSYS", raising=False)
    monkeypatch.delenv("CYGWIN", raising=False)
    ProcessRunner().run(argv)
    return sent


@pytest.mark.parametrize(
    ("name", "content", "through_files"),
    [("tmux.exe", _NATIVE, True), ("tmux.exe", None, True), ("git.exe", _NATIVE, False)],
    ids=["native-tmux", "tmux-unexaminable", "another-program"],
)
def test_tmux_output_goes_to_files_and_other_output_to_pipes(
    name: str,
    content: bytes | None,
    through_files: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    program = str(tmp_path / name if content is None else _install(tmp_path, name, content))
    given: list[dict[str, Any]] = []

    def _run(command: str | list[str], **kwargs: Any) -> Any:
        given.append(kwargs)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", _run)
    monkeypatch.setattr(sys, "platform", "win32")

    ProcessRunner().run([program, "list-sessions"])

    (kwargs,) = given
    assert ("stdout" in kwargs and "stderr" in kwargs) == through_files
    assert kwargs.get("capture_output", False) != through_files


def test_a_native_tmux_gets_ordinary_windows_quoting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = str(_install(tmp_path, "tmux.exe", _NATIVE))
    argv = [program, "set-option", "@v", _UNC, "#{pid}", "C:\\a\\\\b"]

    ((command, env),) = _run_on_windows(monkeypatch, argv)

    assert command == argv  # subprocess writes the line, with list2cmdline
    assert _microsoft_words(subprocess.list2cmdline(command)) == argv
    assert "MSYS" not in env and "CYGWIN" not in env


# ---------------------------------------------------------------------------
# Length
# ---------------------------------------------------------------------------

_LIMIT = 32766


def _argv_of_length(units: int, filler: str = "a") -> list[str]:
    # "tmux send-keys " and then one argument that needs no quotes.
    rest = units - len("tmux send-keys ")
    width = len(filler.encode("utf-16-le")) // 2
    return ["tmux", "send-keys", filler * (rest // width) + "a" * (rest % width)]


@pytest.mark.parametrize("filler", ["a", "\U0001f600"], ids=["ascii", "two-units"])
def test_the_longest_command_line_is_sent(monkeypatch: pytest.MonkeyPatch, filler: str) -> None:
    assert _run_on_windows(monkeypatch, _argv_of_length(_LIMIT, filler))


@pytest.mark.parametrize("filler", ["a", "\U0001f600"], ids=["ascii", "two-units"])
@pytest.mark.parametrize("program", ["tmux", "ssh"])
def test_a_longer_one_is_refused_before_anything_runs(
    monkeypatch: pytest.MonkeyPatch, filler: str, program: str
) -> None:
    argv = [program, *_argv_of_length(_LIMIT + 1, filler)[1:]]
    if program == "ssh":
        argv[-1] += "a"  # "ssh" is one shorter than "tmux"
    ran = MagicMock()
    monkeypatch.setattr(subprocess, "run", ran)
    monkeypatch.setattr(sys, "platform", "win32")

    with pytest.raises(CommandTooLongError) as caught:
        ProcessRunner().run(argv)

    ran.assert_not_called()
    assert str(caught.value) == (
        f"The command line for {program} is too long: {_LIMIT + 1} characters, "
        f"where Windows takes {_LIMIT}. Nothing was run."
    )
    assert not isinstance(caught.value, FileNotFoundError)


def test_the_quoting_counts_towards_the_length(monkeypatch: pytest.MonkeyPatch) -> None:
    # Short enough as it is, too long once each quote is escaped.
    with pytest.raises(CommandTooLongError):
        _run_on_windows(monkeypatch, ["tmux", "send-keys", '"' * 20000])


def test_windows_refusing_the_length_is_not_a_missing_program(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = FileNotFoundError(2, "The filename or extension is too long")
    error.winerror = 206  # type: ignore[attr-defined]

    with pytest.raises(CommandTooLongError, match="too long") as caught:
        _run_on_windows(monkeypatch, ["tmux", "send-keys", "secret-text"], error)

    assert "secret" not in str(caught.value)


def test_a_missing_program_stays_one(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(FileNotFoundError):
        _run_on_windows(monkeypatch, ["tmux", "-V"], FileNotFoundError(2, "not found"))


def test_the_backend_reports_the_length_not_a_missing_tmux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **_kw: subprocess.CompletedProcess(command, 0, "", ""),
    )
    monkeypatch.setattr(sys, "platform", "win32")
    backend = TmuxBackend()

    with pytest.raises(CommandTooLongError):
        backend.send_keys("%1", "a" * 40000)


@pytest.mark.parametrize("launcher", [AlacrittyLauncher, WezTermLauncher])
def test_a_terminal_command_over_the_limit_is_refused_too(
    monkeypatch: pytest.MonkeyPatch, launcher: type[TerminalLauncher]
) -> None:
    opened = MagicMock()
    monkeypatch.setattr(subprocess, "Popen", opened)
    monkeypatch.setattr(sys, "platform", "win32")

    with pytest.raises(CommandTooLongError) as caught:
        launcher().spawn(["tmux", "attach", "-t", "a" * 40000], title="t")

    opened.assert_not_called()
    assert f"The command line for {launcher.name} is too long" in str(caught.value)
    assert "aaaa" not in str(caught.value)


@pytest.mark.parametrize(
    ("said", "length", "too_long"),
    [
        ("command too long", 10, True),
        ("failed to send command", 16400, True),
        ("failed to send command", 10, False),  # some other reason
        ("no such window", 16400, False),
    ],
)
def test_only_a_refusal_for_length_is_called_one(said: str, length: int, too_long: bool) -> None:
    class _Refuses(ProcessRunner):
        def run(self, argv, **kwargs):  # type: ignore[no-untyped-def]
            if "-V" in argv:
                return subprocess.CompletedProcess(argv, 0, "tmux 3.4", "")
            raise subprocess.CalledProcessError(1, argv, "", said)

    backend = TmuxBackend(runner=_Refuses())

    with pytest.raises(subprocess.CalledProcessError) as caught:
        backend.select_layout("@1", "a" * length)

    assert isinstance(caught.value, TmuxCommandTooLongError) is too_long
    if too_long:
        assert "select-layout failed: the command is too long for tmux" in str(caught.value)
        assert str(caught.value).endswith("which takes 16364 bytes. Nothing was run.")
        assert "aaaa" not in str(caught.value)
