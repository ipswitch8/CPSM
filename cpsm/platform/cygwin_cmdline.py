# -*- coding: utf-8 -*-
"""
The Windows command line for a Cygwin tmux.

Windows hands a program one string, and the program splits it itself.
``subprocess`` builds that string with ``list2cmdline``, which quotes only an
argument that is empty or holds a space or a tab.  The Cygwin runtime under
tmux and itmux (``winsup/cygwin/dcrt0.cc``, ``build_argv``) also splits at LF
and CR, and globs an unquoted word: ``#{pid}`` would arrive as ``#pid``.

:func:`command_line` quotes every argument that Cygwin would change.  The
quoting is that of ``list2cmdline`` (double quotes, ``\\"`` for a quote), with
two differences that the Cygwin parser needs:

* Inside quotes Cygwin reads two backslashes as one, wherever they are, so a
  run of two or more is always doubled.
* A quoted word beginning like a drive path (``"x:``) is read under other
  rules, in which a backslash cannot escape a quote.  The drive letter is
  therefore left outside the quotes.

Globbing looks every quoted word up as a file name.  For one beginning with two
slashes or backslashes that is a network lookup of a host, which can outlast the
command's timeout.  A command line with such an argument is written for a
runtime with globbing off (:func:`environment`), which reads quoted text exactly
as it stands, in double or single quotes, and knows no escapes.

There a word beginning with ``@`` is replaced by the file of that name unless
one quoted run, starting the word, is its last.  Such an argument with a double
quote is therefore put in single quotes.  With both kinds of quote it cannot be
written that way, and globbing is left on for the whole command line: its
argument arriving intact comes before the speed of the lookup.

A native ``tmux.exe`` (PSMUX installs one) splits its line by the Microsoft
rules, which ``list2cmdline`` writes for; :func:`is_cygwin_program` tells the
two apart by the runtime the executable needs, not by its name.

A tmux started by a terminal emulator gets its line from the emulator, and each
emulator makes it differently: :func:`wezterm_command` and
:func:`alacritty_command`.

``MSYS2_ARG_CONV_EXCL`` has no part in this: it governs what an MSYS2 program
passes to a native one, not what it is given.
"""

from __future__ import annotations

import functools
import ntpath
import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence

_MULTIPLEXERS = frozenset({"tmux", "itmux"})
# What an MSYS2 program and a Cygwin one cannot run without.
_RUNTIMES = ("msys-2.0.dll", "cygwin1.dll")
# Chocolatey's shim, as its resources spell it: not the program that gets run.
_SHIM_MARK = "shimgen".encode("utf-16-le")
_SHIM_PATH = re.compile(r"""^\s*path\s*=\s*"?([^"\r\n]+)"?\s*$""", re.MULTILINE)
_MAX_EXAMINED = 64 * 1024 * 1024
# Separators, quotes and the characters that make Cygwin glob a word.
_NEEDS_QUOTES = re.compile(r"""[ \t\n\r"'?*\[(){}]|^[~@]|^$""")
_DRIVE = re.compile(r"[A-Za-z]:")
# A run of backslashes with what follows it, or a quote on its own.
_SPECIAL = re.compile(r'(\\+)("|$)?|"')


def is_multiplexer(program: str) -> bool:
    """True when *program* (a name or a path) is a tmux or itmux binary."""
    return ntpath.splitext(ntpath.basename(program))[0].lower() in _MULTIPLEXERS


def is_cygwin_program(program: str) -> bool:
    """True when *program* is a tmux or itmux that needs Cygwin's quoting.

    One that cannot be examined is taken for Cygwin or MSYS2, as the tmux
    builds CPSM supports on Windows are.
    """
    return is_multiplexer(program) and _runtime(program, os.environ.get("PATH", "")) != "native"


@functools.lru_cache(maxsize=16)  # asked for every command
def _runtime(program: str, search_path: str) -> str:
    """Return "cygwin", "native" or "unknown" for *program*."""
    found = _find(program, search_path)
    try:
        return "unknown" if found is None else _examine(found)
    except OSError:
        return "unknown"


def _find(program: str, search_path: str) -> str | None:
    """Return the file *program* names, never looking on a network share."""
    if ntpath.dirname(program):
        candidates = [program]
    else:
        candidates = [os.path.join(d, program) for d in search_path.split(os.pathsep) if d]
    for candidate in candidates:
        name = candidate if candidate.lower().endswith(".exe") else f"{candidate}.exe"
        if not _UNC.match(name) and os.path.isfile(name):
            return name
    return None


def _examine(path: str, *, follow: bool = True) -> str:
    real = os.path.realpath(path)
    if _UNC.match(real):
        return "unknown"
    # Scoop's shim names the program it runs in a file beside it.
    shim = f"{os.path.splitext(real)[0]}.shim"
    if follow and os.path.isfile(shim):
        with open(shim, encoding="utf-8", errors="replace") as handle:
            target = _SHIM_PATH.search(handle.read(4096))
        if target is None or _UNC.match(target[1]) or not os.path.isfile(target[1]):
            return "unknown"
        return _examine(target[1], follow=False)
    directory = os.path.dirname(real)
    if any(os.path.isfile(os.path.join(directory, dll)) for dll in _RUNTIMES):
        return "cygwin"
    with open(real, "rb") as handle:
        image = handle.read(_MAX_EXAMINED)
    if not image.startswith(b"MZ"):
        return "unknown"  # a script, or not a Windows program
    # The names of imported DLLs are plain text in the file.
    lowered = image.lower()
    if any(dll.encode("ascii") in lowered for dll in _RUNTIMES):
        return "cygwin"
    return "unknown" if _SHIM_MARK in lowered else "native"


def _escape(match: re.Match[str]) -> str:
    backslashes, following = match.group(1), match.group(2)
    if backslashes is None:
        return '\\"'
    if following == '"':
        return backslashes * 2 + '\\"'
    if following == "" or len(backslashes) > 1:
        return backslashes * 2
    return backslashes


def _quote(argument: str) -> str:
    if not _NEEDS_QUOTES.search(argument):
        return argument
    letter = argument[:1] if _DRIVE.match(argument) else ""
    return f'{letter}"{_SPECIAL.sub(_escape, argument[len(letter) :])}"'


_UNC = re.compile(r"""[\\/]{2}""")


def _quote_unglobbed(argument: str) -> str:
    if not _NEEDS_QUOTES.search(argument):
        return argument
    if argument.startswith("@") and '"' in argument:
        return f"'{argument}'"  # _globbing_off has ruled out a single quote
    # Each double quote goes in single quotes, the rest in double quotes.
    return "'\"'".join(f'"{part}"' if part else "" for part in argument.split('"')) or '""'


def _globbing_off(arguments: Sequence[str]) -> bool:
    if any(a.startswith("@") and '"' in a and "'" in a for a in arguments):
        return False
    return any(_UNC.match(a) and _NEEDS_QUOTES.search(a) for a in arguments)


def environment(argv: Sequence[str], env: Mapping[str, str]) -> Mapping[str, str]:
    """Return *env* as the program needs it to read :func:`command_line`'s result."""
    return _noglob(env) if _globbing_off(argv[1:]) else env


def _noglob(env: Mapping[str, str]) -> Mapping[str, str]:
    # MSYS2 reads MSYS, Cygwin (itmux) reads CYGWIN; the last setting wins.
    changed = dict(env)
    for name in ("MSYS", "CYGWIN"):
        changed[name] = f"{changed.get(name, '')} noglob".strip()
    return changed


def command_line(argv: Sequence[str]) -> str:
    """Return *argv* as the command line a Cygwin program splits back into it."""
    return " ".join(_words(argv))


def _words(argv: Sequence[str]) -> list[str]:
    """Return each of *argv* as :func:`command_line` writes it."""
    program, *arguments = argv
    # The program name is read by Windows itself, and is never globbed.
    quote = _quote_unglobbed if _globbing_off(arguments) else _quote
    return [subprocess.list2cmdline([program]), *map(quote, arguments)]


class UnsendableArgument(ValueError):
    """An argument that cannot reach tmux through a terminal emulator."""


def _doubled(run: re.Match[str]) -> str:
    return run[0] * 2


# A run of backslashes that Cygwin would halve and list2cmdline leaves single.
_HALVED = re.compile(r"""\\{2,}(?![\\"]|$)""")
# In single quotes, which list2cmdline does not see, a final backslash too.
_HALVED_IN_SINGLE = re.compile(r"""\\{2,}|\\+$""")


def _for_terminal(argument: str, unglobbed: bool) -> str:
    """Return what to tell a terminal, so that tmux receives *argument*."""

    def _refuse(why: str) -> UnsendableArgument:
        return UnsendableArgument(f"{argument!r} cannot be passed through a terminal: {why}.")

    if any(c in argument for c in "\n\r\v"):
        raise _refuse("it has a line break")
    # These get double quotes around them.  WezTerm also quotes an argument for a
    # double quote in it, which is refused below unless a space is there too.
    spaced = not argument or " " in argument or "\t" in argument
    if unglobbed:
        # Cygwin takes pairs of quotes away and changes nothing else.
        if '"' in argument:
            raise _refuse("it has a double quote")
        if spaced:
            if argument.endswith("\\"):
                raise _refuse("it has a space and ends in a backslash")
            return argument
        if "'" in argument:
            raise _refuse("it has a quote and no space")
        return f"'{argument}'" if argument.startswith("@") else argument
    drive = _DRIVE.match(argument)
    if spaced:
        if not drive:
            return _HALVED.sub(_doubled, argument)
        # Backslashes stand as they are after a drive letter, and escape nothing.
        if '"' in argument or argument.endswith("\\"):
            raise _refuse("it is a drive path with a quote or a final backslash")
        return argument
    if not _NEEDS_QUOTES.search(argument):
        return argument
    if '"' in argument or "'" in argument:
        raise _refuse("it has a quote and no space")
    # Single quotes are Cygwin's alone: list2cmdline and the terminal keep them.
    return f"'{argument if drive else _HALVED_IN_SINGLE.sub(_doubled, argument)}'"


def alacritty_command(
    argv: Sequence[str], env: Mapping[str, str]
) -> tuple[list[str], Mapping[str, str]]:
    """Return the argv and environment to start Alacritty with on Windows, so
    that the program it runs for it receives *argv*.

    Alacritty joins the words after ``-e`` with spaces and quotes none of them,
    the program's path included (``cmdline`` in
    ``alacritty_terminal/src/tty/windows/mod.rs``, 0.13 to 0.16; later sources
    make it an option its command line leaves off).  So each word is given
    already quoted for the program that reads the joined line.  The child gets
    Alacritty's own environment, except what its ``[env]`` settings replace.
    """
    if not is_cygwin_program(argv[0]):
        return [subprocess.list2cmdline([a]) for a in argv], env
    return _words(argv), environment(argv, env)


def wezterm_command(
    argv: Sequence[str], env: Mapping[str, str]
) -> tuple[list[str], Mapping[str, str]]:
    """Return the argv and environment to start WezTerm with on Windows, so that
    the program it runs for it receives *argv*.

    WezTerm quotes its child's command line itself, by the Microsoft rules
    (``append_quoted`` in ``pty/src/cmdbuilder.rs``), which a native program
    reads as it is.  For a Cygwin one each argument carries what quoting Cygwin
    needs inside it.  Refused, with :class:`UnsendableArgument`: line breaks; a
    quote in an argument without a space; a double quote, or a space and a final
    backslash, with a drive path; and on a command line that needs globbing off
    (a UNC argument with a space or glob character) any double quote, a final
    backslash after a space, and a ``MSYS`` or ``CYGWIN`` setting saved in
    Windows without ``noglob``, which WezTerm gives its child instead of ours.
    """
    if not is_cygwin_program(argv[0]):
        return list(argv), env
    program, *arguments = argv
    unglobbed = any(_UNC.match(a) and _NEEDS_QUOTES.search(a) for a in arguments)
    told = [_for_terminal(a, unglobbed) for a in arguments]
    if not unglobbed:
        return [program, *told], env
    for name in ("MSYS", "CYGWIN"):
        saved = _saved_variable(name)
        if saved is not None and "noglob" not in saved.split():
            raise UnsendableArgument(
                f"A UNC path cannot be passed through WezTerm while the {name} "
                "variable saved in Windows lacks noglob."
            )
    return [program, *told], _noglob(env)


def _saved_variable(name: str) -> str | None:
    """Return the user's or system's variable *name* from the registry."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:  # a test posing as Windows
        return None
    for root, key in (
        (winreg.HKEY_CURRENT_USER, "Environment"),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ),
    ):
        try:
            with winreg.OpenKey(root, key) as handle:
                return str(winreg.QueryValueEx(handle, name)[0])
        except OSError:
            continue
    return None
