# -*- coding: utf-8 -*-
"""Fake ``ssh``, ``scp`` and ``claude``: no launcher test reaches a network or claude.

They are executables rather than shell functions because ``exec ssh`` bypasses
functions.  :func:`path_preamble` puts them first on ``PATH`` from inside bash
(Git for Windows' bash puts its own directories, with a real ssh, ahead of the
inherited ``PATH``) and stops the script unless all three names resolve to them.

Every ``ssh`` and ``scp`` call is recorded.  With ``CPSM_FAKE_REMOTE_HOME`` set, ``ssh`` also does
what a real one does with the command: joins its words with spaces and has a
shell (``CPSM_FAKE_REMOTE_SHELL``, default ``bash``) parse the result, starting
in that home.  Otherwise it just succeeds.  ``CPSM_FAKE_SSH_FAILS`` (a part of
the command line) and ``CPSM_FAKE_SCP_STATUS`` make a call fail.
"""

from __future__ import annotations

import shlex
from pathlib import Path

__all__ = ["path_preamble", "read_calls", "write_executable", "write_fake_net"]

_RECORD = """#!/bin/bash
printf '%s\\0' {name} "$@" $'\\036' >> {log}
"""

_SSH = """if [ -n "$CPSM_FAKE_SSH_FAILS" ]; then
    case "$*" in *"$CPSM_FAKE_SSH_FAILS"*) exit 1 ;; esac
fi
[ -n "$CPSM_FAKE_REMOTE_HOME" ] || exit 0
# Options may stand on either side of the destination, unless "--" came first:
# then, as OpenSSH does, everything after the destination is the command.
destination=""
while [ $# -gt 0 ]; do
    case "$1" in
        -o | -i | -p) shift 2 ;;
        --)
            shift
            [ -n "$destination" ] || shift
            break
            ;;
        -*) shift ;;
        *) [ -n "$destination" ] && break; destination=$1; shift ;;
    esac
done
export HOME="$CPSM_FAKE_REMOTE_HOME"
cd "$HOME" || exit 255
exec "${CPSM_FAKE_REMOTE_SHELL:-bash}" -c "$*"
"""


def write_executable(path: Path, text: str) -> None:
    """Write a script that a bash finds on ``PATH`` and runs."""
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def write_fake_net(bindir: Path, log: Path) -> None:
    """Create the fake ``ssh`` and ``scp``, recording into *log*, and ``claude``."""
    quoted = shlex.quote(log.as_posix())
    write_executable(bindir / "ssh", _RECORD.format(name="ssh", log=quoted) + _SSH)
    write_executable(
        bindir / "scp",
        _RECORD.format(name="scp", log=quoted) + 'exit "${CPSM_FAKE_SCP_STATUS:-0}"\n',
    )
    write_executable(bindir / "claude", '#!/bin/bash\necho "stub-claude $*"\n')


def path_preamble(bindir: Path) -> str:
    """Bash lines that put *bindir* first on ``PATH``, or else exit 99."""
    return (
        f"_fakes={shlex.quote(bindir.as_posix())}\n"
        'if command -v cygpath >/dev/null; then _fakes=$(cygpath -u "$_fakes"); fi\n'
        'export PATH="$_fakes:$PATH"\n'
        "for _name in ssh scp claude; do\n"
        '    [ "$(command -v "$_name")" = "$_fakes/$_name" ] || exit 99\n'
        "done\n"
    )


def read_calls(log: Path) -> list[list[str]]:
    """The recorded calls, each as ``[program, argument, ...]``."""
    if not log.exists():
        return []
    records = log.read_bytes().decode("utf-8").split("\x1e\0")
    return [record.split("\0")[:-1] for record in records if record]
