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

The file is kept while a pane may run it again (a dead pane can be respawned
with the same command).  Once CPSM has ended or replaced the pane and no pane
names the file, it is removed (:func:`discard_launchers`, and
:func:`discarding_launchers` around actions that may do so).  Files of panes
that tmux closes by itself, or that are ended outside CPSM, are left in the temp
directory, as are all of them on PSMUX, whose backend cannot report what a pane
runs.

This module imports only the standard library and ``cpsm.platform`` so that
services and controllers can both use it without import cycles.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import stat
import sys
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from cpsm.platform.scope_isolation import active_isolation

__all__ = [
    "build_pane_command",
    "build_shell_command",
    "discard_launchers",
    "discarding_launchers",
    "write_launcher_tmpfile",
]

# The name write_launcher_tmpfile() gives a file.
_LAUNCHER_NAME_RE = re.compile(r"cpsm-launcher-.+-[A-Za-z0-9_]{6,16}\.sh")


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
    # tmux runs the command with sh, on Windows too (MSYS2 or Cygwin), where
    # the quotes keep the backslashes and spaces of a path; bash opens it as is.
    command = f"bash {shlex.quote(path)}"
    isolation = active_isolation() if isolate else None
    return command if isolation is None else isolation.wrap_command(command, label, detail)


def build_shell_command(label: str) -> str:
    """Return the pane command for a bare interactive ``bash``, isolated."""
    isolation = active_isolation()
    return "bash" if isolation is None else isolation.wrap_command("bash", label)


def _launcher_of(start_command: str) -> Path | None:
    """Return the launcher file a pane's start command runs, else None."""
    # tmux reports a command that needs it in double quotes, with backslash
    # escapes: a backslash of the command itself comes doubled.
    if len(start_command) > 1 and start_command[0] == start_command[-1] == '"':
        start_command = re.sub(r"\\(.)", r"\1", start_command[1:-1])
    try:
        words = shlex.split(start_command)
    except ValueError:
        return None
    if len(words) < 2 or words[-2] != "bash":
        return None
    path = Path(words[-1])
    return path if _LAUNCHER_NAME_RE.fullmatch(path.name) else None


def discard_launchers(backend: Any, gone: Iterable[str], tmp_dir: Path | None = None) -> None:
    """Delete the launcher files of panes that have been ended.

    *gone* holds their start commands.  Only a launcher file in *tmp_dir*
    (None: the system temp directory) is deleted, and only if no remaining
    pane names it.  Everything is kept unless *backend* can vouch for the panes
    of every server (:meth:`~cpsm.platform.base.MultiplexerBackend.list_panes_complete`):
    one server that does not answer may still be running the file.  Errors are
    not raised: ending the pane has already succeeded.

    Works on the tmux and itmux backends.  On PSMUX nothing is deleted: its
    ``Get-PsmuxPane`` output has no start command, so *gone* is empty of
    launchers and no listing can show that a file is unused.
    """
    directory = tmp_dir if tmp_dir is not None else Path(tempfile.gettempdir())
    paths = {path for path in map(_launcher_of, gone) if path and path.parent == directory}
    if not paths:
        return
    try:
        used = [pane.start_command or "" for pane in backend.list_panes_complete()]
    except Exception:
        return
    for path in paths:
        if not any(path.name in command for command in used):
            with contextlib.suppress(OSError):
                path.unlink()


@contextlib.contextmanager
def discarding_launchers(backend: Any, tmp_dir: Path | None = None) -> Iterator[None]:
    """Around an action that may end or replace panes, delete what it orphans.

    The start commands are read before the action; afterwards
    :func:`discard_launchers` deletes those launcher files that no pane names
    any more.  So a pane that was moved, or respawned with the same launcher,
    keeps its file, and so does every pane if the action failed or did nothing.
    """
    before: list[str] = []
    with contextlib.suppress(Exception):
        before = [pane.start_command or "" for pane in backend.list_panes(None)]
    try:
        yield
    finally:
        discard_launchers(backend, before, tmp_dir)
