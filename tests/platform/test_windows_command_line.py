# -*- coding: utf-8 -*-
"""Command lines as a Cygwin tmux receives them on Windows.

There a program is handed one string and splits it itself.  ``subprocess``
quotes only an argument that is empty or holds a space or a tab, while the
Cygwin runtime under tmux and itmux (``winsup/cygwin/dcrt0.cc``) also splits at
LF and CR and globs an unquoted word, which turns ``#{pid}`` into ``#pid``.
Every argument a backend sends must arrive unchanged.

:func:`_cygwin_words` is a port of that runtime's ``build_argv``, ``quoted``
and ``globify`` for a program started by a non-Cygwin parent.  It is not
Windows: nothing here runs a Cygwin program.  Where the runtime would do
something with an unquoted word that depends on the machine (match it against
files, or read ``@name`` as a file), the model assumes that it does.  The
runtime's limit on the length of a quoted word (``PATH_MAX``) is not modelled.
A quoted word beginning with two slashes or backslashes counts as mangled too:
globbing looks it up on the network, for longer than a command may take.  With
``noglob`` in ``MSYS`` the runtime only takes the quotes away.
"""

from __future__ import annotations

import inspect
import itertools
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from cpsm.platform.base import MultiplexerBackend
from cpsm.platform.cygwin_cmdline import command_line, environment
from cpsm.platform.itmux_backend import ItmuxBackend
from cpsm.platform.process_runner import ProcessRunner
from cpsm.platform.tmux_backend import TmuxBackend
from tests.tmux_cli import native

_SEPARATORS = " \t\n\r"
_MANGLED = "<mangled>"


# ---------------------------------------------------------------------------
# The Cygwin parser
# ---------------------------------------------------------------------------


def _quoted(line: list[str], at: int) -> int:
    """Return the index after the quoted run opening at *at* (``quoted``)."""
    quote = line[at]
    stops = "'" if quote == "'" else '\\"'
    cmd = at
    while cmd < len(line):
        cmd += 1
        found = next((i for i in range(cmd, len(line)) if line[i] in stops), None)
        if found is None:
            return len(line)
        if line[found] == "\\":
            cmd = found + 1
        elif quote == '"' and line[found + 1 : found + 2] == ['"']:
            line[found] = "\\"  # a doubled quote
            cmd = found + 1
        else:
            return found + 1
    return len(line)


def _is_dos_path(word: str) -> bool:
    if re.match(r"[A-Za-z]:", word):
        return True
    return bool(re.match(r"\\\\[A-Za-z]", word)) and "\\" in word[3:]


def _globify(word: str) -> str:
    """Return the one word ``globify`` makes of *word*."""
    if word[:1] != "~" and not set(word) & set("?*[\"'(){}"):
        return word
    dos = _is_dos_path(word) or (word[0] in "\"'" and len(word) > 2 and _is_dos_path(word[1:]))
    chars: list[tuple[str, bool]] = []  # character, and whether it was quoted
    i = 0
    while i < len(word):
        if word[i] not in "\"'":
            chars.append((word[i], False))
        else:
            quote = word[i]
            i += 1
            while i < len(word) and word[i] != quote:
                if not dos and word[i] == "\\" and word[i + 1 : i + 2] in (quote, "\\"):
                    i += 1
                chars.append((word[i], True))
                i += 1
        i += 1
    # Outside quotes, and outside a drive path, glob reads a backslash as an escape.
    unescaped: list[tuple[str, bool]] = []
    rest: Iterator[tuple[str, bool]] = iter(chars)
    for char, protected in rest:
        if char == "\\" and not protected and not dos:
            unescaped.append((next(rest, ("\\", True))[0], True))
        else:
            unescaped.append((char, protected))
    text = "".join(char for char, _ in unescaped)
    if re.match(r"""[\\/]{2}""", text):
        return _MANGLED + text  # looked up as a host on the network
    bare = {char for char, protected in unescaped if not protected}
    if bare & set("?*[") or (unescaped[:1] == [("~", False)]):
        return _MANGLED + text  # matched against whatever files there are
    if text != "{}":
        text = "".join(c for c, protected in unescaped if protected or c not in "{}")
    return text


def _cygwin_words(command: str, env: Mapping[str, str] | None = None) -> list[str]:
    """Return the argv that ``build_argv`` makes of *command* under *env*."""
    glob = "noglob" not in (env or {}).get("MSYS", "").split()
    line = list(command)
    words: list[str] = []
    i = 0
    while i < len(line):
        if line[i] in _SEPARATORS:
            i += 1
            continue
        start, sawquote = i, None
        quotes = '"' if not words else "\"'"
        while i < len(line):
            if line[i] not in quotes:
                i += 1
            else:
                sawquote = i
                if glob and words and line[start] != "@":
                    i = _quoted(line, i)
                else:  # the program name, or globbing off: the quotes are dropped
                    close = next(
                        (j for j in range(i + 1, len(line)) if line[j] == line[i]), len(line)
                    )
                    del line[close : close + 1]
                    del line[i]
                    i = close - 1
            if i < len(line) and line[i] in _SEPARATORS:
                break
        word = "".join(line[start:i])
        i += 1
        if words and sawquote != start and word.startswith("@"):
            words.append(_MANGLED + word)  # replaced by the file of that name
        elif words:
            words.append(_globify(word) if glob else word)
        else:
            words.append(word)
    return words


@pytest.mark.parametrize(
    "line, words",
    [
        ("t a\nb\rc\td e", ["t", "a", "b", "c", "d", "e"]),
        ('t "a\nb #{c}" #{d}|#{e}', ["t", "a\nb #{c}", "#d|#e"]),
        ('t "say \\"hi\\"" "x\\\\y" "x\\y"', ["t", 'say "hi"', "x\\y", "x\\y"]),
        ("t 'a b' x\\y {}", ["t", "a b", "x\\y", "{}"]),
        ('t "a""b"', ["t", 'a"b']),
        ('t "C:\\a\\\\b c"', ["t", "C:\\a\\\\b c"]),
        ("t a?b @3", ["t", _MANGLED + "a?b", _MANGLED + "@3"]),
    ],
)
def test_the_model_follows_the_cygwin_rules(line: str, words: list[str]) -> None:
    assert _cygwin_words(line) == words


# ---------------------------------------------------------------------------
# What the backends send
# ---------------------------------------------------------------------------

# Free text with everything that means something to either parser.
_HOSTILE = [
    "",
    "two words",
    "line\nbreak\rand\ttab",
    "only\nLF",
    "only\rCR",
    "#{session_name}",
    "a{b,c}d",
    "what? [1] *",
    "(x)",
    'say "hi"',
    "it's",
    "@3",
    "~alice",
    "x\\y z",
    "ends in backslash \\",
    'a\\"b',
    "two\\\\ backslashes",
    "C:\\Users\\alice smith\\",
    'c: "quoted" {drive}',
    "\\\\server\\share {x}",
    "caf\u00e9 {\u00fc}",
]
_NAME = "my {web} [1]"
_ARGUMENTS: dict[str, list[tuple[Any, ...]]] = {
    "attach_session": [(_NAME,)],
    "break_pane": [("%1",), (f"{_NAME}:0.1", False)],
    "capture_layout": [(f"{_NAME}:0",)],
    "capture_pane": [("%1",)],
    "join_pane": [("%1", "@2", "h"), ("%1", "%2", "v", True)],
    "kill_pane": [("%1",)],
    "kill_session": [(_NAME,)],
    "kill_window": [("@2",)],
    "list_panes": [(), (_NAME,), ("@2",)],
    "list_panes_available": [()],
    "list_panes_complete": [()],
    "list_sessions": [()],
    "list_sessions_available": [()],
    "list_windows": [(_NAME,)],
    "move_pane": [("%1", "@2")],
    "new_session": [(_NAME, 200, 50), ("s", 80, 24, False)],
    "new_window": [(_NAME, "win {2}"), (_NAME, None)],
    "query_sessions": [()],
    "remove_new_pane": [("%1",)],
    "resize_pane": [("%1", 80, 24)],
    "respawn_pane": [("%1", "bash C:\\Users\\alice smith\\t {1}.sh")],
    "select_layout": [("@2", "b25f,80x24,0,0{40x24,0,0,1,39x24,41,0,2}")],
    "select_pane": [("%1",)],
    "send_keys": [("%1", text) for text in _HOSTILE] + [("%1", "ls", False)],
    "server_pid": [()],
    "set_pane_title": [("%1", text) for text in _HOSTILE],
    "set_window_option": [("@2", "@name", text) for text in _HOSTILE],
    "split_pane": [("%1", "h"), ("@2", "v", True)],
    "swap_panes": [("%1", "%2")],
}
# Methods that ask the multiplexer nothing, or only through one listed above.
_SENDS_NOTHING = {
    "attach_argv",
    "attach_argv_for",
    "sessions_beside",
    "check_server_memory",
    "displaced_panes",
    "is_legacy",
    "launching",
    "own_server_problem",
    "relocate_legacy_servers",
    "same_server",
    "server_problems",
    "unconfirmed_panes",
    "unknown_sessions",
    "set_launch_listener",
}

_BACKENDS: list[tuple[type, dict[str, Any]]] = [
    (TmuxBackend, {}),
    (TmuxBackend, {"socket_path": Path("C:\\Users\\alice smith\\{cpsm}\\sock")}),
    (TmuxBackend, {"socket_name": "cpsm"}),
    (ItmuxBackend, {}),
    (ItmuxBackend, {"socket_path": "\\\\.\\pipe\\itmux-alice"}),
    (ItmuxBackend, {"itmux_binary": "C:\\Program Files\\itmux\\itmux.exe"}),
]


class _Recorder(ProcessRunner):
    def __init__(self) -> None:
        self.argvs: list[list[str]] = []

    def run(self, argv, **kwargs):  # type: ignore[no-untyped-def]
        self.argvs.append(list(argv))
        return super().run(argv, **kwargs)


def _on_windows(
    monkeypatch: pytest.MonkeyPatch, backend_type: type, options: dict[str, Any]
) -> tuple[list[list[str]], list[tuple[str, Mapping[str, str]]]]:
    """Call every method; return what was meant, and each command line sent
    with its environment.
    """
    lines: list[tuple[str, Mapping[str, str]]] = []

    def _create_process(command: str | list[str], **kwargs: Any) -> Any:
        line = command if isinstance(command, str) else subprocess.list2cmdline(command)
        lines.append((line, kwargs["env"]))
        version = "tmux 3.4" if line.endswith(" -V") else ""
        if "stdout" in kwargs:  # tmux and itmux answer into a file
            kwargs["stdout"].write(version.encode("utf-8"))
        return subprocess.CompletedProcess(command, 0, version, "")

    monkeypatch.setattr(subprocess, "run", _create_process)
    monkeypatch.setattr(sys, "platform", "win32")
    runner = _Recorder()
    backend = backend_type(runner=runner, **options)
    for name, calls in _ARGUMENTS.items():
        method = getattr(backend, name, None)
        inherited = getattr(MultiplexerBackend, name, None)
        if method is None or getattr(backend_type, name) is inherited:
            continue  # not offered: the base class does nothing, or refuses
        for arguments in calls:
            if name == "remove_new_pane" and backend_type is TmuxBackend:
                backend._new_panes.add(arguments[0])  # it asks only about its own
            before = len(runner.argvs)
            try:
                method(*arguments)
            except RuntimeError:
                pass  # the fake prints nothing to parse
            assert len(runner.argvs) > before, f"{name} sent nothing"
    monkeypatch.undo()
    return runner.argvs, lines


def _public_methods(backend_type: type) -> set[str]:
    return {n for n, _ in inspect.getmembers(backend_type, callable) if not n.startswith("_")}


@pytest.mark.parametrize("backend_type", [TmuxBackend, ItmuxBackend])
def test_every_public_method_is_driven_or_sends_nothing(backend_type: type) -> None:
    assert _public_methods(backend_type) <= set(_ARGUMENTS) | _SENDS_NOTHING


@pytest.mark.parametrize(
    "backend_type, options",
    _BACKENDS,
    ids=[f"{t.__name__}-{'-'.join(o) or 'default'}" for t, o in _BACKENDS],
)
def test_every_argument_reaches_the_program_unchanged(
    monkeypatch: pytest.MonkeyPatch, backend_type: type, options: dict[str, Any]
) -> None:
    meant, lines = _on_windows(monkeypatch, backend_type, options)
    changed: dict[str, str] = {}
    for argv, (line, env) in zip(meant, lines, strict=True):
        received = _cygwin_words(line, env)
        for sent, got in itertools.zip_longest(argv, received):
            if sent != got:
                changed.setdefault(str(sent), str(got))

    assert changed == {}
    # The collection really did reach the formats.
    sent_arguments = {argument for argv in meant for argument in argv}
    formats = {
        backend_type._SESSION_FMT,  # type: ignore[attr-defined]
        backend_type._WINDOW_FMT,  # type: ignore[attr-defined]
        backend_type._PANE_FMT,  # type: ignore[attr-defined]
        backend_type._SPLIT_PANE_FMT,  # type: ignore[attr-defined]
        "#{window_layout}",
    }
    if backend_type is TmuxBackend:
        formats |= {TmuxBackend._NEW_WINDOW_FMT, TmuxBackend._BARE_FMT}
    if backend_type is ItmuxBackend:
        formats.add(backend_type._CELL_DIM_FMT)
    elif "socket_name" in options or not options:
        formats.add("#{pid}")
    assert formats <= sent_arguments


_UNC_ARGUMENTS = ["\\\\server\\share {x}", "//server/my share", "\\\\server\\it's"]


@pytest.mark.parametrize("unc", _UNC_ARGUMENTS)
def test_a_unc_argument_turns_globbing_off_and_all_arrive(unc: str) -> None:
    argv = ["tmux", "set-option", unc, *_HOSTILE, "@name", "#{pid}", "a'\"b", '"', "'"]
    argv += ['@a "b"', '@a"b', '@a\\"b', '@"', "@it's here"]
    env = environment(argv, {"MSYS": "winsymlinks:lnk", "PATH": "x"})

    assert env == {"MSYS": "winsymlinks:lnk noglob", "CYGWIN": "noglob", "PATH": "x"}
    assert _cygwin_words(command_line(argv), env) == argv


@pytest.mark.parametrize("unc", _UNC_ARGUMENTS)
def test_an_at_word_with_both_quotes_keeps_globbing_on(unc: str) -> None:
    """With globbing off it would be taken for the name of a file to read."""
    argv = ["tmux", "set-option", "@a'b\"c", "@a 'b' \"c\"", unc]
    env = {"PATH": "x"}

    assert environment(argv, env) is env
    # All but the UNC argument, which the model marks as looked up on the network.
    assert _cygwin_words(command_line(argv), env)[:-1] == argv[:-1]


@pytest.mark.parametrize(
    "argument", ["two words", "C:\\a b", "\\\\server\\share", "a //b c", "x\\\\y {z}"]
)
def test_other_arguments_leave_the_environment_alone(argument: str) -> None:
    env = {"PATH": "x"}

    assert environment(["tmux", argument], env) is env


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_globbing_is_turned_off_on_windows_only(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    sent: list[Mapping[str, str]] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kw: sent.append(kw["env"]) or subprocess.CompletedProcess(command, 0),
    )
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.delenv("MSYS", raising=False)
    monkeypatch.delenv("CYGWIN", raising=False)

    ProcessRunner().run(["tmux", "set-option", "@v", _UNC_ARGUMENTS[0]])

    (env,) = sent
    off = "noglob" if platform == "win32" else None
    assert (env.get("MSYS"), env.get("CYGWIN")) == (off, off)


@pytest.mark.parametrize(
    "program", ["tmux", "C:\\Program Files\\itmux\\itmux.EXE", "/usr/bin/tmux"]
)
def test_posix_passes_the_argv_as_it_is(monkeypatch: pytest.MonkeyPatch, program: str) -> None:
    sent: list[object] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **_kw: sent.append(command) or subprocess.CompletedProcess(command, 0),
    )
    monkeypatch.setattr(sys, "platform", "linux")
    argv = [program, "send-keys", "-t", "%1", *_HOSTILE]

    ProcessRunner().run(argv)

    assert sent == [argv]


def test_windows_leaves_other_programs_to_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[object] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **_kw: sent.append(command) or subprocess.CompletedProcess(command, 0),
    )
    monkeypatch.setattr(sys, "platform", "win32")
    argv = ["ssh", "host", "echo {a} b"]

    ProcessRunner().run(argv)

    assert sent == [argv]


@pytest.mark.parametrize(
    "error",
    [subprocess.CalledProcessError(1, "line"), subprocess.TimeoutExpired("line", 5)],
    ids=["failed", "timeout"],
)
def test_windows_reports_the_command_as_a_list(
    monkeypatch: pytest.MonkeyPatch, error: subprocess.SubprocessError
) -> None:
    def _raise(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(subprocess, "run", _raise)
    monkeypatch.setattr(sys, "platform", "win32")

    with pytest.raises(type(error)) as caught:
        ProcessRunner().run(["tmux", "display-message", "-p", "#{pid}"])

    assert caught.value.cmd == ["tmux", "display-message", "-p", "#{pid}"]  # type: ignore[attr-defined]


# The real thing.  On Windows this is an MSYS2 tmux, reading the command line
# that the product builds (the "test-windows-tmux" CI job).
_needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")


def _real_tmux(socket: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    argv = ["tmux", "-S", str(socket), *args]
    done = subprocess.run(native(argv), check=True, capture_output=True, env=env, timeout=30)
    return done.stdout.decode("utf-8")


def _backend(backend_type: type, socket: Path) -> Any:
    if backend_type is TmuxBackend:
        return TmuxBackend(socket_path=socket)
    return ItmuxBackend(socket_path=str(socket), itmux_binary="tmux")


@pytest.fixture
def server() -> Iterator[Path]:
    """The socket of a private tmux server, not yet started."""
    with tempfile.TemporaryDirectory(prefix="cpsm-t-") as directory:
        socket = Path(directory) / "s"
        try:
            yield socket
        finally:
            subprocess.run(["tmux", "-S", str(socket), "kill-server"], check=False)


@pytest.mark.integration
@_needs_tmux
@pytest.mark.parametrize("backend_type", [TmuxBackend, ItmuxBackend])
def test_arguments_are_received_by_a_real_tmux_as_sent(server: Path, backend_type: type) -> None:
    """Stored by tmux from the backend's command line, and printed back."""
    _real_tmux(server, "-f", os.devnull, "new-session", "-d", "-s", "s", "sleep 600")
    backend = _backend(backend_type, server)
    window = backend.list_windows("s")[0].id
    received = {}
    # Each value also beside a UNC start, which is sent with globbing off.
    values = [*_HOSTILE, *(f"//cpsm-no-such-host/x {value}" for value in _HOSTILE)]
    for number, value in enumerate(values):
        backend.set_window_option(window, f"@v{number}", value)
        # show-options prints a CR as "\\r", so it is escaped on the way out.
        stored = f"#{{s/%/%25/;s/\r/%0D/:@v{number}}}"
        shown = _real_tmux(server, "list-windows", "-t", "=s:", "-F", stored)
        received[value] = shown.removesuffix("\n").replace("%0D", "\r").replace("%25", "%")

    assert received == {value: value for value in values}


@pytest.mark.integration
@_needs_tmux
@pytest.mark.parametrize("backend_type", [TmuxBackend, ItmuxBackend])
def test_a_start_command_is_read_back_as_tmux_reports_it(server: Path, backend_type: type) -> None:
    """A start command with every escaped character, braces and spaces."""
    command = "sleep 600 # a  b {c,d} #{e} | %25 %7C\nnext\rlast |."
    _real_tmux(server, "-f", os.devnull, "new-session", "-d", command)
    # As tmux itself reports it, less the line display-message ends.
    reported = _real_tmux(server, "display-message", "-p", "#{pane_start_command}")[:-1]

    (pane,) = _backend(backend_type, server).list_panes()

    assert "a  b {c,d} #{e} | %25 %7C" in reported
    assert pane.start_command == reported
