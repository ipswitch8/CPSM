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
"""

from __future__ import annotations

import ntpath
import re
import subprocess
from collections.abc import Sequence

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


def command_line(argv: Sequence[str]) -> str:
    """Return *argv* as the command line a Cygwin program splits back into it."""
    program, *arguments = argv
    # The program name is read by Windows itself, and is never globbed.
    return " ".join([subprocess.list2cmdline([program]), *map(_quote, arguments)])
