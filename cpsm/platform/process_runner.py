# -*- coding: utf-8 -*-
"""
ProcessRunner — subprocess wrapper with per-platform quoting and UTF-8 hygiene.

Spec: §8, §9.3
"""

from __future__ import annotations

import ntpath
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import IO

from cpsm.platform.child_env import child_env
from cpsm.platform.cygwin_cmdline import (
    command_line,
    environment,
    is_cygwin_program,
    is_multiplexer,
)

# CreateProcessW takes 32767 UTF-16 units in lpCommandLine, its final NUL
# included (Microsoft's documentation of CreateProcessW).
#
# A Cygwin or MSYS2 program started by a native one, as CPSM starts tmux, has no
# lower limit: it reads GetCommandLineW() and splits it with no length test
# (winsup/cygwin/dcrt0.cc, build_argv; Cygwin 3.5.4, msys2-runtime branch
# msys2-3.5.4).  Their ARG_MAX of 32000 (include/cygwin/limits.h) is not tested
# there or in spawn.cc, and sysconf(_SC_ARG_MAX) answers -1 (sysconf.cc).  Read
# from source; not run on Windows.  tmux's own limit, far lower, is reached
# first: see TmuxCommandTooLongError in tmux_backend.
_MAX_COMMAND_LINE = 32766
# What CreateProcess answers for a longer one (ERROR_FILENAME_EXCED_RANGE).
# Python raises it as FileNotFoundError, which reads as a missing program.
_TOO_LONG_WINERROR = 206


class CommandTooLongError(OSError):
    """A command line longer than Windows takes; nothing was run."""

    def __init__(self, program: str, length: int) -> None:
        # The arguments are not quoted: they can be long, and private.
        super().__init__(
            f"The command line for {ntpath.basename(program)} is too long: {length} "
            f"characters, where Windows takes {_MAX_COMMAND_LINE}. Nothing was run."
        )


def check_command_line(program: str, command: str | Sequence[str]) -> int:
    """Return the length Windows counts for *command*, a line or an argv.

    Raises :class:`CommandTooLongError` for *program* when it is over the limit.
    """
    line = command if isinstance(command, str) else subprocess.list2cmdline(command)
    length = len(line.encode("utf-16-le", errors="surrogatepass")) // 2
    if length > _MAX_COMMAND_LINE:
        raise CommandTooLongError(program, length)
    return length


class ProcessRunner:
    """Run subprocesses with consistent UTF-8 I/O and per-platform quoting.

    All invocations use ``text=True``, ``encoding="utf-8"``, and
    ``errors="replace"`` so that non-UTF-8 bytes in subprocess output are
    replaced rather than raising ``UnicodeDecodeError``.

    On Windows, ``subprocess.CREATE_NO_WINDOW`` is applied to background
    subprocess.run calls so no console window flashes on the screen.
    There the command line of a Cygwin or MSYS2 tmux or itmux is also quoted
    for the runtime that reads it (:mod:`cpsm.platform.cygwin_cmdline`), tmux's
    output goes to temporary files, not pipes (see :func:`_run_through_files`),
    and a command line over Windows' limit is refused
    (:class:`CommandTooLongError`).
    Foreground terminal-emulator launches go through ``TerminalLauncher``,
    not this class.
    """

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float = 5.0,
        check: bool = True,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
        input: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run *argv* as a subprocess and return the completed process.

        Args:
            argv: Command and arguments.  Must be a non-empty sequence.
            timeout: Seconds to wait before raising ``subprocess.TimeoutExpired``.
            check: If True, raise ``subprocess.CalledProcessError`` on non-zero
                exit code.
            env: Environment mapping passed to the child process.  ``None``
                means "inherit, sanitised" -- see :func:`cpsm.platform.child_env`.
                When CPSM runs frozen, PyInstaller points ``LD_LIBRARY_PATH``
                and ``QT_PLUGIN_PATH`` at the bundle; handing those to a system
                binary makes it resolve libraries out of our bundle and can
                break it outright (konsole dies with a Qt symbol lookup error).
                Pass an explicit mapping to bypass the sanitising entirely.
            cwd: Working directory for the child.  ``None`` inherits the caller's
                cwd.
            input: Optional text to pass to the child's stdin.

        Returns:
            ``subprocess.CompletedProcess`` with ``stdout`` and ``stderr`` as
            strings.

        Raises:
            subprocess.TimeoutExpired: if the process does not finish within
                *timeout* seconds.
            subprocess.CalledProcessError: if *check* is True and the exit code
                is non-zero.
        """
        # None means "inherit" to subprocess, which would hand the child our
        # PyInstaller-injected library paths. Sanitise instead. An explicit env
        # is the caller's business and passes through untouched.
        run_env = child_env() if env is None else env

        if sys.platform == "win32":
            # Suppress console window flash for background subprocesses.
            # CREATE_NO_WINDOW is Windows-only; use getattr to avoid AttributeError
            # when this branch is exercised in tests on non-Windows platforms.
            no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            arguments = list(argv)
            cygwin = is_cygwin_program(arguments[0])
            run = _run_through_files if is_multiplexer(arguments[0]) else _run_through_pipes
            command = command_line(arguments) if cygwin else arguments
            length = check_command_line(arguments[0], command)
            try:
                result = run(
                    command,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=check,
                    env=environment(arguments, run_env) if cygwin else run_env,
                    cwd=cwd,
                    input=input,
                    creationflags=no_window,
                )
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                exc.cmd = arguments  # callers report the command as a list
                raise
            except OSError as exc:
                if getattr(exc, "winerror", None) == _TOO_LONG_WINERROR:
                    raise CommandTooLongError(arguments[0], length) from None
                raise
            result.args = arguments
            return result
        return subprocess.run(
            list(argv),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
            check=check,
            env=run_env,
            cwd=cwd,
            input=input,
        )

    def quote_argv(self, argv: Sequence[str]) -> str:
        """Return *argv* as a quoted shell string.

        On POSIX (Linux / macOS) each argument is quoted with ``shlex.quote``
        and joined with spaces.  On Windows ``subprocess.list2cmdline`` is used
        instead (the Windows CreateProcess convention).
        """
        if sys.platform == "win32":
            return subprocess.list2cmdline(list(argv))
        return " ".join(shlex.quote(arg) for arg in argv)


def _run_through_pipes(
    command: str | list[str], **kwargs: object
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, **kwargs)  # type: ignore[call-overload, no-any-return]


def _run_through_files(
    command: str | list[str], **kwargs: object
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run``, capturing output without waiting for its holders.

    A pipe is read until every process holding it has closed it.  On Windows
    the server that a tmux client starts can keep the client's pipes open after
    the client has exited, which turns a command that worked into a timeout.
    Through files, only the client itself is waited for.
    """
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            result: subprocess.CompletedProcess[str] = subprocess.run(  # type: ignore[call-overload]
                command, stdout=out, stderr=err, **kwargs
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            exc.output, exc.stderr = _read_text(out), _read_text(err)
            raise
        result.stdout, result.stderr = _read_text(out), _read_text(err)
        return result


def _read_text(stream: IO[bytes]) -> str:
    """Return *stream* from its start, as ``subprocess`` text mode reads a pipe."""
    stream.seek(0)
    text = stream.read().decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")
