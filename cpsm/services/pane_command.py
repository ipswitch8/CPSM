# -*- coding: utf-8 -*-
"""
Pane launch command construction — the route from script text to tmux.

Every pane launch (connection launcher, custom template or placeholder) goes
through :func:`build_pane_command`: the rendered script text is written to a
0700 tmpfile and the multiplexer is handed ``bash <quoted path>`` via
``respawn-pane``.  Script text is never passed to ``respawn-pane`` or typed
with ``send-keys``, so this is where the command is wrapped: when the startup
probe succeeded (:mod:`cpsm.platform.scope_isolation`) the result is a short
wait for tmux's own pane move followed by
``exec systemd-run --user --scope ... -- bash <quoted path>``, giving each
session its own capped scope.  Placeholder panes pass ``isolate=False``: they
only run ``exec sleep infinity``, so a scope would cap nothing and would list a
non-session under ``cpsm-session-*``.
``tests/lint/test_pane_launch_choke_point.py`` checks direct and by-name use of
those primitives outside ``cpsm/platform/``.  It is a static check, not a
proof; its docstring lists what it cannot see.

The tmpfile name (``cpsm-launcher-<label>-<random>.sh``) ends up in tmux's
``#{pane_start_command}``; ``session_service`` matches it to recognise panes
that CPSM owns.

This module imports only the standard library and ``cpsm.platform`` so that
services and controllers can both use it without import cycles.
"""

from __future__ import annotations

import os
import shlex
import stat
import sys
import tempfile
from pathlib import Path

from cpsm.platform.scope_isolation import active_isolation

__all__ = ["build_pane_command", "build_shell_command", "write_launcher_tmpfile"]


def write_launcher_tmpfile(script_content: str, label: str, tmp_dir: Path | None = None) -> str:
    """Write *script_content* to a secure tmpfile and return its path.

    The file is written with 0700 permissions per §7.6.  When *tmp_dir* is
    None the system temporary directory is used.
    """
    prefix = f"cpsm-launcher-{label}-"
    suffix = ".sh"

    if tmp_dir is not None:
        tmp_dir.mkdir(parents=True, exist_ok=True)
        # Manually create the temp file in the specified directory
        fd, tmp_path_str = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=str(tmp_dir))
    else:
        fd, tmp_path_str = tempfile.mkstemp(prefix=prefix, suffix=suffix)

    try:
        # LF on every platform: bash rejects the CRLF Windows would write.
        fh = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
    except Exception:
        os.close(fd)
        os.unlink(tmp_path_str)
        raise
    try:
        with fh:
            fh.write(script_content)
    except Exception:
        # The with-block has already closed the descriptor; just drop the
        # partial file so a half-written launcher can never be run.
        os.unlink(tmp_path_str)
        raise

    if sys.platform != "win32":
        try:
            os.chmod(tmp_path_str, stat.S_IRWXU)  # 0700
        except OSError:
            os.unlink(tmp_path_str)
            raise

    return tmp_path_str


def build_pane_command(
    script_content: str,
    label: str,
    tmp_dir: Path | None = None,
    *,
    detail: str = "",
    isolate: bool = True,
) -> str:
    """Return the pane command that runs *script_content*.

    Parameters
    ----------
    script_content:
        Rendered script text, written to the tmpfile unchanged.
    label:
        The connection id, or ``placeholder-<viewport_id>``.
    tmp_dir:
        Directory for the tmpfile; None means the system temporary directory.
    detail:
        Project folder, shown in the scope's description.
    isolate:
        False only for placeholders, which run no workload.
    """
    path = write_launcher_tmpfile(script_content, label, tmp_dir)
    # Windows backends do not parse the command with POSIX shell rules (and a
    # backslash path would be needlessly quoted), so the path stays as-is there.
    if sys.platform == "win32":
        return f"bash {path}"
    command = f"bash {shlex.quote(path)}"
    isolation = active_isolation() if isolate else None
    return command if isolation is None else isolation.wrap_command(command, label, detail)


def build_shell_command(label: str) -> str:
    """Return the pane command for a bare interactive ``bash``, isolated."""
    isolation = active_isolation()
    return "bash" if isolation is None else isolation.wrap_command("bash", label)
