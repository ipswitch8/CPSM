# -*- coding: utf-8 -*-
"""Shared parsing of the ``bash <tmpfile>`` pane command in tests."""

from __future__ import annotations

import shlex

__all__ = ["split_pane_command"]


def split_pane_command(command: str) -> tuple[str, str]:
    """Return ``(verb, path)`` of a pane command.

    The path is shell-quoted on every platform.
    """
    verb, path = shlex.split(command)
    return verb, path
