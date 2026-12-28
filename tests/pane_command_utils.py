# -*- coding: utf-8 -*-
"""Shared parsing of the ``bash <tmpfile>`` pane command in tests."""

from __future__ import annotations

import shlex
import sys

__all__ = ["split_pane_command"]


def split_pane_command(command: str) -> tuple[str, str]:
    """Return ``(verb, path)`` as the platform's command form encodes them.

    POSIX commands carry a shell-quoted path.  On win32 the path is unquoted,
    and POSIX parsing would eat its backslashes, so it is split once instead.
    """
    if sys.platform == "win32":
        verb, _, path = command.partition(" ")
    else:
        verb, path = shlex.split(command)
    return verb, path
