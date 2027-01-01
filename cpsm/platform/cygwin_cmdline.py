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

``MSYS2_ARG_CONV_EXCL`` has no part in this: it governs what an MSYS2 program
passes to a native one, not what it is given.
"""

from __future__ import annotations

import ntpath
import re
import subprocess
from collections.abc import Mapping, Sequence

_CYGWIN_PROGRAMS = frozenset({"tmux", "itmux"})
# Separators, quotes and the characters that make Cygwin glob a word.
_NEEDS_QUOTES = re.compile(r"""[ \t\n\r"'?*\[(){}]|^[~@]|^$""")
_DRIVE = re.compile(r"[A-Za-z]:")
# A run of backslashes with what follows it, or a quote on its own.
_SPECIAL = re.compile(r'(\\+)("|$)?|"')


def is_cygwin_program(program: str) -> bool:
    """True when *program* (a name or a path) is a tmux or itmux binary."""
    return ntpath.splitext(ntpath.basename(program))[0].lower() in _CYGWIN_PROGRAMS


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
    if not _globbing_off(argv[1:]):
        return env
    # MSYS2 reads MSYS, Cygwin (itmux) reads CYGWIN; the last setting wins.
    changed = dict(env)
    for name in ("MSYS", "CYGWIN"):
        changed[name] = f"{changed.get(name, '')} noglob".strip()
    return changed


def command_line(argv: Sequence[str]) -> str:
    """Return *argv* as the command line a Cygwin program splits back into it."""
    program, *arguments = argv
    # The program name is read by Windows itself, and is never globbed.
    quote = _quote_unglobbed if _globbing_off(arguments) else _quote
    return " ".join([subprocess.list2cmdline([program]), *map(quote, arguments)])
