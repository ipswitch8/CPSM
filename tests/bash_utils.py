# -*- coding: utf-8 -*-
"""The bash that tests run scripts with.

On Windows a bare ``bash`` resolves to the WSL launcher in System32 (searched
before ``PATH``), which fails without an installed distribution.  Git for
Windows ships a real bash, so use that one.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

__all__ = ["BASH", "find_bash"]


def find_bash() -> str:
    """Return the bash to run; ``"bash"`` when nothing better is known."""
    if sys.platform == "win32":
        git = shutil.which("git")
        for parent in Path(git).parents if git else ():
            candidate = parent / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
    return "bash"


BASH = find_bash()
