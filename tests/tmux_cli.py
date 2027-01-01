# -*- coding: utf-8 -*-
"""Running tmux directly from a test, on any platform.

On Windows tmux is a Cygwin or MSYS2 program, which needs its command line
quoted as the product quotes it (:mod:`cpsm.platform.cygwin_cmdline`).
"""

from __future__ import annotations

import sys

from cpsm.platform.cygwin_cmdline import command_line


def native(argv: list[str]) -> list[str] | str:
    """Return *argv* in the form ``subprocess`` should be given here.

    Not for an argument that begins like a UNC path: that needs the environment
    of :func:`cpsm.platform.cygwin_cmdline.environment` as well.
    """
    return command_line(argv) if sys.platform == "win32" else argv
