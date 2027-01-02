# -*- coding: utf-8 -*-
"""
TmuxBackend — concrete MultiplexerBackend implementation for tmux.

Spec: §7.1, §7.2, §5.7, §5.3
"""

from __future__ import annotations

import dataclasses
import logging
import ntpath
import re
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Literal

from cpsm.platform.base import (
    BackendCapabilities,
    MultiplexerBackend,
    Pane,
    PaneListingError,
    Session,
    Window,
)
from cpsm.platform.child_env import child_env
from cpsm.platform.process_runner import ProcessRunner
from cpsm.platform.scope_isolation import (
    PLACEMENT_RECHECK_S,
    active_isolation,
    journal_unit_started,
    placement_problem,
    read_pid_cgroup,
    scope_unit_of,
    verify_launch,
)
from cpsm.platform.spawn_scopes import stop_if_left_empty
from cpsm.platform.tmux_server import (
    ENV_NAMES_OPTION,
    PANE_ENV_EXCLUDED_PREFIXES,
    ServerStartError,
    ensure_server,
    environment_script,
    is_connection_lost,
    is_server_gone,
    server_memory_problem,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_NUMERIC_FIELDS = frozenset(
    {
        "pane_pid",
        "pane_width",
        "pane_height",
        "window_index",
        "pane_index",
        "pane_dead_status",
        "pane_dead_signal",
    }
)
_BOOL_FIELDS = frozenset({"pane_dead", "session_attached"})


def _parse_int(value: str) -> int | None:
    """Return int from *value* or None for empty / non-numeric strings."""
    v = value.strip()
    if not v:
        return None
    try:
        return int(v)
    except ValueError:
        return None


def _parse_bool(value: str) -> bool:
    """Return False for empty / "0", True for any other non-empty value."""
    v = value.strip()
    return not (not v or v == "0")


# Fields holding text that a user or a process in a pane chooses.  tmux escapes
# "|" and line breaks in them (see :func:`_free`), so none of them can shift the
# fields of a row or start a new one.
_FREE_FIELDS = frozenset(
    {
        "session_name",
        "window_name",
        "pane_current_command",
        "pane_title",
        "pane_start_command",
        "@cpsm_run_as",
    }
)
_PANE_ID_RE = re.compile(r"%\d+")
_WINDOW_ID_RE = re.compile(r"@\d+")


def _free(name: str) -> str:
    """Return the format for free-text variable *name*, with ``%``, ``|``, LF and
    CR escaped.  The line breaks go to tmux as themselves, not as ``\\n``.
    """
    return f"#{{s/%/%25/;s/[|]/%7C/;s/\n/%0A/;s/\r/%0D/:{name}}}"


# Markers in the row formats.  tmux from 3.7 gives up on a format after 100 ms
# (FORMAT_TIME_LIMIT in format.c, counted afresh for each row): it refuses the
# next variable it comes to and drops the rest, literal text included.  So a
# marker printed by #{l:...} says that every field before it was read in time.
# A literal one in the format would not be checked against the time: a field
# read as empty could still be followed by it.
#
# A field read as the time runs out is printed unescaped, and a pane's title can
# be set by a remote host: the marker is new in every process so that no title
# can hold it.  Letters and digits only, which mean nothing to a tmux format or
# to a Windows command line.  It shows in the process list while tmux runs,
# which a remote host cannot read.
_MARKER = f"cpsm{secrets.token_hex(8)}"
_END_FMT = f"|#{{l:{_MARKER}}}"
# What _END_FMT prints.
_ROW_END = f"|{_MARKER}"
# The pane formats end like this.  tmux asks the system what a pane is running,
# which alone can take over 100 ms (MSYS2), so what precedes the command has a
# marker of its own.
_COMMAND_FMT = f"{_END_FMT}|{_free('pane_current_command')}{_END_FMT}"


def _unmarked_row(fmt: str, row: str) -> str | None:
    """Return *row*, printed for *fmt*, without its markers; None if cut short."""
    if not fmt.endswith(_COMMAND_FMT):
        return row.removesuffix(_ROW_END) if row.endswith(_ROW_END) else None
    # Not counting the "|" an escaping modifier names.
    before = fmt.removesuffix(_COMMAND_FMT).replace("[|]", "").count("|") + 1
    parts = row.split("|", before)
    if len(parts) <= before or not parts[before].startswith(f"{_MARKER}|"):
        return None
    tail = parts[before].removeprefix(f"{_MARKER}|")
    if tail.endswith(_ROW_END):
        command = tail.removesuffix(_ROW_END)
    elif len(tail) > 1 and tail.endswith("|"):
        # Reading the command took the rest of the time.  tmux still printed all
        # of it, and the "|" after it, but no longer escaped it.
        command = tail[:-1].replace("%", "%25").replace("|", "%7C")
    else:
        return None
    return "|".join([*parts[:before], command])


def _unmarked(fmt: str, output: str) -> str:
    """Return *output*, printed for *fmt*, without the markers of its rows."""
    rows = (line.rstrip("\r") for line in output.split("\n"))
    # A reply that is not checked for cut rows is read as far as it goes.
    return "\n".join(_unmarked_row(fmt, row) or row for row in rows)


def _unfree(value: str) -> str:
    value = value.replace("%7C", "|").replace("%0A", "\n").replace("%0D", "\r")
    return value.replace("%25", "%")


def _parse_format(output: str, fields: list[str]) -> list[dict[str, str | int | bool | None]]:
    """Split each non-empty line of *output* on ``|`` and zip with *fields*.

    Numeric fields (pane_pid, pane_width, pane_height, window_index,
    pane_index) are coerced to ``int | None``.  Boolean fields
    (pane_dead, session_attached) are coerced to ``bool``.
    """
    records: list[dict[str, str | int | bool | None]] = []
    # Only a line feed ends a row: splitlines() would also split at U+2028 and
    # other characters that a name or title may hold.
    for raw_line in output.split("\n"):
        line = raw_line.rstrip("\r")
        if not line:
            continue
        parts = line.split("|", len(fields) - 1)
        # Pad or trim to match fields length so zip always covers all fields.
        while len(parts) < len(fields):
            parts.append("")
        row: dict[str, str | int | bool | None] = {}
        for field, part in zip(fields, parts, strict=False):
            if field in _NUMERIC_FIELDS:
                row[field] = _parse_int(part)
            elif field in _BOOL_FIELDS:
                row[field] = _parse_bool(part)
            else:
                row[field] = _unfree(part) if field in _FREE_FIELDS else part
        records.append(row)
    return records


def _version_at_least(version_string: str, min_version: str) -> bool:
    """Return True if *version_string* (e.g. ``"tmux 3.4"``) >= *min_version*.

    Handles trailing alpha chars in the patch segment (e.g. ``"3.5a"``).
    """
    match = re.search(r"(\d+)\.(\d+)([a-zA-Z]?)", version_string)
    if not match:
        return False
    major, minor = int(match.group(1)), int(match.group(2))
    # Trailing alpha chars are ignored — they indicate release candidates /
    # patch builds that are >= the numeric version.

    min_match = re.search(r"(\d+)\.(\d+)", min_version)
    if not min_match:
        return False
    min_major, min_minor = int(min_match.group(1)), int(min_match.group(2))
    return (major, minor) >= (min_major, min_minor)


def session_target(name: str, rest: str = "") -> str:
    """Return a ``-t`` target that matches session *name* exactly.

    tmux resolves a bare name by prefix, so ``cpsm-web`` would reach
    ``cpsm-web01``.  The ``=`` prefix turns that off, but window and pane
    commands only honour it when the ``:`` is present, so it always is.
    *rest* is the ``window`` or ``window.pane`` part.
    """
    return f"={name}:{rest}"


def exact_target(target: str) -> str:
    """Return *target* with its ``session:`` part, if any, matched exactly.

    Ids (``%N``, ``@N``, ``$N``), targets that are already exact and targets
    that name no session are returned unchanged.
    """
    if target.startswith(("%", "@", "$", "=")):
        return target
    name, separator, rest = target.partition(":")
    if not name or not separator:
        return target
    return session_target(name, rest)


def pane_list_target(target: str) -> str:
    """Like :func:`exact_target`, where a bare name means a session."""
    if ":" not in target and not target.startswith(("%", "@", "$", "=")):
        return session_target(target)
    return exact_target(target)


# How much of tmux's error output goes into a message.
_MAX_ERROR_CHARS = 500


def brief_error(stderr: object) -> str:
    """Return tmux's *stderr*, stripped and cut to a length fit for a message."""
    text = str(stderr or "").strip()
    if len(text) <= _MAX_ERROR_CHARS:
        return text
    return f"{text[:_MAX_ERROR_CHARS]}..."


# What a tmux client can send its server, as bytes of the command's words, each
# with a NUL: one message of MAX_IMSGSIZE (16384) less its header (16) and the
# argument count (4).  compat/imsg.h and client.c, tmux 3.4 to 3.7b.
_MAX_TMUX_COMMAND = 16364


class TmuxCommandTooLongError(subprocess.CalledProcessError):
    """tmux refused to send a command this long; nothing was run."""

    def __str__(self) -> str:
        # The words are not quoted: they can be long, and private.
        command = self.cmd[-1]
        return (
            f"tmux {command} failed: the command is too long for tmux, which takes "
            f"{_MAX_TMUX_COMMAND} bytes. Nothing was run."
        )


def _too_long(args: list[str], stderr: object) -> bool:
    """True when *stderr* is tmux refusing *args* for their length."""
    said = str(stderr or "").strip()
    if said == "command too long":
        return True
    # A little under its own limit, the client fails in sending instead.
    size = sum(len(word.encode("utf-8", errors="surrogatepass")) + 1 for word in args)
    return said == "failed to send command" and size > _MAX_TMUX_COMMAND


class ServerQueryError(subprocess.CalledProcessError):
    """A tmux server is there but did not say what it holds."""

    def __str__(self) -> str:
        return f"{' '.join(self.cmd)} failed: {brief_error(self.stderr)}"


OWN_SERVER_PROBLEM = "CPSM's tmux server is not responding"


class DedicatedServerError(ServerQueryError):
    """CPSM's own server answers with an error; the text is for the user."""

    def __init__(self, error: subprocess.CalledProcessError, socket: str) -> None:
        super().__init__(error.returncode, error.cmd, error.stdout, error.stderr)
        self.socket = socket

    def __str__(self) -> str:
        reply = brief_error(self.stderr) or f"exit {self.returncode}"
        return (
            f"{OWN_SERVER_PROBLEM} ({reply}). Its sessions can't be managed until it "
            f"exits; attach manually with `tmux {self.socket}` or end it."
        )


# Wait before asking again when a listing lost its connection.
_LOST_RETRY_S = 0.1

# A listing with a row cut short (see _END_FMT) is asked for again.
_LISTINGS = frozenset({"list-sessions", "list-windows", "list-panes"})
_LISTING_ATTEMPTS = 3
_CUT_SHORT = "tmux cut a listing row short (its 100 ms format time limit)"

# How long a new pane's shell is given to be the only thing it runs.
_BARE_ATTEMPTS = 10
# What a default-command may start and still count as a bare shell.
_SHELLS = frozenset({"bash", "csh", "dash", "fish", "ksh", "sh", "tcsh", "zsh"})


_GIVEN_A_COMMAND = "it has been given a command"


def _reply_pane(output: str) -> str:
    """Return the pane id the reply *output* starts with, "" if it has none."""
    pane_id = output.split("\n", 1)[0].split("|", 1)[0].strip()
    return pane_id if _PANE_ID_RE.fullmatch(pane_id) else ""


def _program(command: str) -> str:
    """Return the program name in *command*'s first word."""
    words = command.split()
    name = ntpath.basename(words[0]).lower() if words else ""
    return name.removesuffix(".exe").lstrip("-")


def _unquoted(start_command: str) -> str:
    """Undo the quotes tmux puts around a start command that needs them."""
    if len(start_command) > 1 and start_command[0] == start_command[-1] == '"':
        return re.sub(r"\\(.)", r"\1", start_command[1:-1])
    return start_command


def _cut_row(args: list[str], output: object) -> str | None:
    """Return the first row of the listing *args* that is cut short, if any."""
    if args[0] not in _LISTINGS or "-F" not in args or not isinstance(output, str):
        return None
    fmt = args[args.index("-F") + 1]
    if not fmt.endswith(_END_FMT):
        return None
    rows = [line.rstrip("\r") for line in output.split("\n")]
    # What follows the last newline is no row; no output at all is no rows.
    if not rows[-1]:
        rows.pop()
    return next((row for row in rows if _unmarked_row(fmt, row) is None), None)


def _where_cut(fmt: str, row: str) -> str:
    """Say how far *row*, printed for *fmt*, got, without a character of it.

    The listing takes in panes CPSM did not start, and a command line can hold
    a password.
    """
    names = [
        part.rstrip("}").rsplit(":", 1)[-1].removeprefix("#{").replace(_MARKER, "marker")
        for part in fmt.replace("[|]", "").split("|")
    ]
    # Fields followed by their "|".
    printed = min(row.count("|"), len(names) - 1)
    return (
        f"{printed} of {len(names)} fields printed, stopped at {names[printed]}; "
        f"row of {len(row)} characters"
    )


class RowCutShortError(subprocess.CalledProcessError):
    """A listing with a row that tmux kept cutting short."""

    def __init__(self, args: list[str], where: str) -> None:
        # tmux's output is not kept: nothing may show what a pane runs.
        super().__init__(1, args, "", _CUT_SHORT)
        # Kept out of stderr, which is searched for tmux's own messages.
        self.detail = f"{_CUT_SHORT}: {where}"

    def __str__(self) -> str:
        return f"{super().__str__()} {self.detail}"


# The reap nudge is only a courtesy: give up on it quickly, and after it hung
# leave that server alone for a while.
_NUDGE_TIMEOUT_S = 1.0
_NUDGE_BACKOFF_S = 60.0

# How often the dedicated server's memory use is looked at.
_SERVER_MEMORY_CHECK_S = 60.0


# ---------------------------------------------------------------------------
# TmuxBackend
# ---------------------------------------------------------------------------


class TmuxBackend(MultiplexerBackend):
    """Concrete tmux backend.

    Runs every operation via :class:`ProcessRunner` using the tmux binary.
    Capabilities are probed at construction time by running ``tmux -V``.

    Args:
        socket_path: If provided, every tmux invocation adds ``-S <path>``.
        runner: Inject a custom :class:`ProcessRunner`; defaults to a fresh
            instance.
        tmux_binary: Path or name of the tmux binary (default ``"tmux"``).
        socket_name: If provided (and no *socket_path*), add ``-L <name>``.
        dedicated: This is CPSM's own server.  With scope isolation active it
            is started as a systemd service and no client may start it; new
            panes get CPSM's whole current environment, secrets included, except
            ``PANE_ENV_EXCLUDED`` and names with an excluded prefix.
        start_server: False for a server CPSM only manages (the legacy one):
            no client is allowed to start it.
    """

    # ------------------------------------------------------------------
    # Format-string constants (ClassVar to satisfy ruff RUF012)
    # ------------------------------------------------------------------

    _SESSION_FIELDS: ClassVar[list[str]] = [
        "session_id",
        "session_name",
        "session_attached",
        "session_created",
    ]
    _SESSION_FMT: ClassVar[str] = (
        f"#{{session_id}}|{_free('session_name')}|#{{session_attached}}|#{{session_created}}{_END_FMT}"
    )

    _WINDOW_FIELDS: ClassVar[list[str]] = [
        "window_id",
        "window_index",
        "window_name",
        "window_layout",
    ]
    _WINDOW_FMT: ClassVar[str] = (
        f"#{{window_id}}|#{{window_index}}|{_free('window_name')}|#{{window_layout}}{_END_FMT}"
    )

    _PANE_FIELDS: ClassVar[list[str]] = [
        "session_name",
        "window_index",
        "pane_index",
        "pane_id",
        "pane_pid",
        "pane_dead",
        "pane_width",
        "pane_height",
        "pane_dead_status",
        "pane_dead_signal",
        "pane_title",
        "pane_start_command",
        "@cpsm_run_as",
        "pane_current_command",
    ]
    _PANE_FMT: ClassVar[str] = (
        f"{_free('session_name')}|#{{window_index}}|#{{pane_index}}|#{{pane_id}}"
        "|#{pane_pid}|#{pane_dead}"
        "|#{pane_width}|#{pane_height}|#{pane_dead_status}|#{pane_dead_signal}"
        f"|{_free('pane_title')}|{_free('pane_start_command')}|{_free('@cpsm_run_as')}"
        f"{_COMMAND_FMT}"
    )

    # new-window and break-pane -P: the pane's id leads, so a row cut short
    # still says which pane to ask about.
    _NEW_WINDOW_FMT: ClassVar[str] = f"#{{pane_id}}|{_WINDOW_FMT}"

    # Whether a new pane still holds only its shell.  Few fields, so that it is
    # read in time even where the full row is not.
    _BARE_FMT: ClassVar[str] = (
        f"#{{pane_id}}|#{{pane_dead}}|{_free('pane_start_command')}"
        f"|{_free('default-command')}|{_free('default-shell')}{_COMMAND_FMT}"
    )

    # Pane fields returned by split-window / join-pane -P
    _SPLIT_PANE_FIELDS: ClassVar[list[str]] = [
        "pane_id",
        "session_name",
        "window_index",
        "pane_index",
        "pane_pid",
        "pane_dead",
        "pane_width",
        "pane_height",
        "pane_dead_status",
        "pane_dead_signal",
        "pane_title",
        "pane_start_command",
        "@cpsm_run_as",
        "pane_current_command",
    ]
    _SPLIT_PANE_FMT: ClassVar[str] = (
        f"#{{pane_id}}|{_free('session_name')}|#{{window_index}}|#{{pane_index}}"
        "|#{pane_pid}|#{pane_dead}"
        "|#{pane_width}|#{pane_height}|#{pane_dead_status}|#{pane_dead_signal}"
        f"|{_free('pane_title')}|{_free('pane_start_command')}|{_free('@cpsm_run_as')}"
        f"{_COMMAND_FMT}"
    )

    def __init__(
        self,
        *,
        socket_path: Path | None = None,
        runner: ProcessRunner | None = None,
        tmux_binary: str = "tmux",
        socket_name: str | None = None,
        dedicated: bool = False,
        start_server: bool = True,
        cgroup_reader: Callable[[int], str] = read_pid_cgroup,
        unit_started: Callable[[str], bool] = journal_unit_started,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._tmux = tmux_binary
        self._read_cgroup = cgroup_reader
        self._unit_started = unit_started
        self._clock = clock
        self._sleep = sleep
        # Told of each successful respawn: (command, epoch it was started).
        self.launch_listener: Callable[[str, float], None] | None = None
        # Launched panes awaiting their second placement check:
        # (due time, pane id, unit, pane pid).
        self._placements: list[tuple[float, str, str, int]] = []
        self._placements_lock = threading.Lock()
        self._socket_path = socket_path
        self._socket_name = socket_name
        # What CPSM's own server last answered, if that was an error.
        self.problem: str | None = None
        self._dedicated = dedicated and socket_name is not None
        # Panes this object made and has given no command: the only ones
        # remove_new_pane() may kill.
        self._new_panes: set[str] = set()
        # Why others cannot be, "" once nothing more is to be said about one.
        self._not_new: dict[str, str] = {}
        self._may_start = start_server
        self._memory_checked: float | None = None
        self._alerts: list[str] = []
        self._runner = runner or ProcessRunner()
        # ``-N`` (never start a server) appeared in tmux 3.2.
        self._has_no_start = False
        self.capabilities: BackendCapabilities = self._probe_capabilities()
        self._has_no_start = _version_at_least(self.capabilities.version, "3.2")
        # ``#{pane_dead_signal}`` appeared in tmux 3.3.
        self._has_dead_signal = _version_at_least(self.capabilities.version, "3.3")
        # Unreaped panes already nudged (before 3.3), and when to nudge again
        # after a nudge hung.
        self._nudged: set[str] = set()
        self._nudge_after = 0.0

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _socket_argv(self) -> list[str]:
        """Return the tmux binary and the flags naming its socket."""
        if self._socket_path is not None:
            return [self._tmux, "-S", str(self._socket_path)]
        if self._socket_name is not None:
            return [self._tmux, "-L", self._socket_name]
        return [self._tmux]

    def _managed(self) -> bool:
        """True when the dedicated server must run as its own service."""
        return self._dedicated and active_isolation() is not None

    def _prefix(self) -> list[str]:
        """Return the argv prefix for every tmux invocation."""
        argv = self._socket_argv()
        if self._has_no_start and (not self._may_start or self._managed()):
            argv.append("-N")
        return argv

    def _ensure_server(self) -> None:
        assert self._socket_name is not None
        ensure_server(self._socket_name, tmux_binary=self._tmux, runner=self._runner)

    def _sync_environment(self, target: str | None = None) -> None:
        """Give the dedicated server CPSM's current environment.

        A service does not inherit CPSM's environment, and a server outlives
        the CPSM that started it, so this runs before every new pane.  *target*
        names the session the pane is in; its own environment, filled by tmux
        from whichever client created or attached it, would otherwise win.
        """
        if not self._dedicated:
            return
        if target is not None and target.startswith("="):
            target = target.partition(":")[0] + ":"
        previous = self._run(["show-options", "-gqv", ENV_NAMES_OPTION], check=False)
        if previous.returncode != 0:
            return  # no server yet
        # A frozen CPSM that plain-started this server left its bootloader
        # variables in it.  The listing holds values, so it is not logged.
        shown = self._run(["show-environment", "-g"], check=False).stdout
        stale = [
            name
            for name in (line.partition("=")[0] for line in shown.splitlines())
            if name.startswith(PANE_ENV_EXCLUDED_PREFIXES) and name.split() == [name]
        ]
        script = environment_script(child_env(), [*previous.stdout.split(), *stale], target)
        result = self._run(["source-file", "-"], check=False, input=script)
        if result.returncode != 0:
            # tmux's message is not logged: it may quote a value.
            logger.warning("Could not set the pane environment (tmux %s)", result.returncode)

    def attach_argv(self, session: str) -> list[str]:
        """Return the argv that attaches a terminal to *session* here."""
        return [*self._socket_argv(), "attach", "-t", session_target(session)]

    def query_sessions(self) -> list[Session] | None:
        """Like :meth:`list_sessions`, but None when there is no server.

        Raises :class:`ServerQueryError` when the server answers with an error,
        which must not be mistaken for a server without sessions.
        """
        args = ["list-sessions", "-F", self._SESSION_FMT]
        result = self._run(args, check=False)
        if result.returncode != 0 and is_connection_lost(result.stderr):
            # Ask again: a server that was exiting is gone by now.
            self._sleep(_LOST_RETRY_S)
            result = self._run(args, check=False)
        if result.returncode != 0:
            if is_server_gone(result.stderr) or self._no_reply(result.returncode, result.stderr):
                self.problem = None
                return None
            raise self._query_error(
                subprocess.CalledProcessError(
                    result.returncode, result.args, result.stdout, result.stderr
                )
            )
        self.problem = None
        return self._parse_sessions(result.stdout)

    def _no_reply(self, returncode: int, stderr: str | None) -> bool:
        """True for CPSM's own server: exit 1 without a word means no server."""
        return self._dedicated and returncode == 1 and not str(stderr or "").strip()

    def _query_error(self, error: subprocess.CalledProcessError) -> ServerQueryError:
        """Return what to raise when the server answers a listing with *error*."""
        if not self._dedicated:
            return ServerQueryError(error.returncode, error.cmd, error.stdout, error.stderr)
        socket = " ".join(self._socket_argv()[1:])
        found = DedicatedServerError(error, socket)
        if self.problem is None:
            logger.error("%s", found)
        self.problem = str(found)
        return found

    def own_server_problem(self) -> str | None:
        """Ask CPSM's own server and describe its error reply, if it gives one."""
        if not self._dedicated:
            return None
        try:
            self.query_sessions()
        except DedicatedServerError as exc:
            return str(exc)
        except (OSError, subprocess.SubprocessError):
            return None  # no reply at all: whatever needs one says so
        return None

    def server_problems(self) -> list[str]:
        return [self.problem] if self.problem else []

    def server_pid(self) -> int | None:
        """Return the pid of the running server, or None."""
        result = self._run(["display-message", "-p", "#{pid}"], check=False)
        return _parse_int(result.stdout) if result.returncode == 0 else None

    def _run(
        self,
        args: list[str],
        *,
        timeout: float = 5.0,
        check: bool = True,
        input: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Build the full argv and delegate to :class:`ProcessRunner`.

        A listing with a row cut short is asked for again.  If it stays so, it
        fails like any listing tmux could not answer: a row without its later
        fields would pass for a pane that CPSM did not start.
        """
        for attempt in range(_LISTING_ATTEMPTS):
            if attempt:
                self._sleep(_LOST_RETRY_S)
            try:
                result = self._runner.run(
                    [*self._prefix(), *args],
                    timeout=timeout,
                    check=check,
                    input=input,
                )
            except subprocess.CalledProcessError as exc:
                if not _too_long(args, exc.stderr):
                    raise
                # Only the subcommand is kept of the command.
                raise TmuxCommandTooLongError(
                    exc.returncode, [self._tmux, args[0]], exc.stdout, exc.stderr
                ) from None
            row = None if result.returncode != 0 else _cut_row(args, result.stdout)
            if row is None:
                return result
        assert row is not None  # every attempt ended with one
        error = RowCutShortError(result.args, _where_cut(args[args.index("-F") + 1], row))
        if check:
            raise error
        logger.warning("%s", error.detail)
        return subprocess.CompletedProcess(result.args, 1, "", _CUT_SHORT)

    def _probe_capabilities(self) -> BackendCapabilities:
        """Probe tmux version and populate :class:`BackendCapabilities`.

        Without a tmux to run, every feature reads as unsupported: commands that
        never touch a session (``validate``, ``import``) must still work.
        """
        try:
            result = self._runner.run(
                [*self._socket_argv(), "-V"],
                timeout=5.0,
                check=False,
            )
            version = result.stdout.strip()  # e.g. "tmux 3.4"
        except OSError as exc:
            logger.warning("cannot run %s: %s", self._tmux, exc)
            version = ""

        return BackendCapabilities(
            name="tmux",
            version=version,
            supports_split_before=_version_at_least(version, "1.8"),
            supports_remain_on_exit=_version_at_least(version, "1.8"),
            supports_capture_pane=_version_at_least(version, "1.5"),
            supports_format_pane_dead=_version_at_least(version, "1.6"),
        )

    # ------------------------------------------------------------------
    # Parsing helpers
    # ------------------------------------------------------------------

    def _parse_sessions(self, output: str) -> list[Session]:
        sessions = []
        for row in _parse_format(_unmarked(self._SESSION_FMT, output), self._SESSION_FIELDS):
            ts_raw = str(row.get("session_created") or "")
            try:
                created_at = datetime.fromtimestamp(int(ts_raw), tz=UTC)
            except (ValueError, TypeError):
                created_at = datetime.now(tz=UTC)
            sessions.append(
                Session(
                    id=str(row.get("session_id") or ""),
                    name=str(row.get("session_name") or ""),
                    attached=bool(row.get("session_attached")),
                    created_at=created_at,
                )
            )
        return sessions

    def _parse_windows(self, session: str, output: str) -> list[Window]:
        windows = []
        for row in _parse_format(_unmarked(self._WINDOW_FMT, output), self._WINDOW_FIELDS):
            if not _WINDOW_ID_RE.fullmatch(str(row.get("window_id") or "")):
                continue
            windows.append(
                Window(
                    id=str(row.get("window_id") or ""),
                    session=session,
                    index=int(row.get("window_index") or 0),
                    name=str(row.get("window_name") or ""),
                    layout=str(row.get("window_layout") or ""),
                )
            )
        return windows

    def _parse_panes_from_fields(self, output: str, fields: list[str]) -> list[Pane]:
        panes = []
        # _SPLIT_PANE_FMT has as many fields, and the same end.
        for row in _parse_format(_unmarked(self._PANE_FMT, output), fields):
            # A line that is no pane row (tmux noise) must not become a target.
            if not _PANE_ID_RE.fullmatch(str(row.get("pane_id") or "")):
                continue
            pid_raw = row.get("pane_pid")
            dead_status_raw = row.get("pane_dead_status")
            dead_signal_raw = row.get("pane_dead_signal")
            panes.append(
                Pane(
                    id=str(row.get("pane_id") or ""),
                    session=str(row.get("session_name") or ""),
                    window_index=int(row.get("window_index") or 0),
                    pane_index=int(row.get("pane_index") or 0),
                    pid=pid_raw if isinstance(pid_raw, int) else None,
                    dead=bool(row.get("pane_dead")),
                    current_command=str(row.get("pane_current_command") or ""),
                    width=int(row.get("pane_width") or 0),
                    height=int(row.get("pane_height") or 0),
                    dead_status=dead_status_raw if isinstance(dead_status_raw, int) else None,
                    dead_signal=dead_signal_raw if isinstance(dead_signal_raw, int) else None,
                    title=str(row.get("pane_title") or ""),
                    start_command=str(row.get("pane_start_command") or ""),
                    run_as=str(row.get("@cpsm_run_as") or ""),
                )
            )
        return panes

    # ------------------------------------------------------------------
    # Session management
    # ------------------------------------------------------------------

    def list_sessions(self) -> list[Session]:
        """Return all active tmux sessions; empty when there is no server.

        Raises :class:`ServerQueryError` when the server answers with an error.
        """
        try:
            return self.query_sessions() or []
        except ServerQueryError as exc:
            # A client that exits 1 without a word has had no reply to report.
            if exc.returncode == 1 and not str(exc.stderr or "").strip():
                self.problem = None
                return []
            raise

    def new_session(
        self,
        name: str,
        width: int,
        height: int,
        detached: bool = True,
    ) -> Session:
        """Create a new tmux session and return it."""
        args = ["new-session"]
        if detached:
            args.append("-d")
        args += ["-s", name, "-x", str(width), "-y", str(height), "-P", "-F", "#{pane_id}"]
        if self._dedicated:
            made = self._new_dedicated_session(args)
        else:
            made = self._note_new_session(self._run_making(args).stdout)
        # Re-query to obtain full session data.
        try:
            sessions = self.list_sessions()
        except Exception:
            self._give_up_pane("new-session", made)
            raise
        for s in sessions:
            if s.name == name:
                return dataclasses.replace(s, pane_id=made)
        # Fallback — construct a minimal Session if re-query misses it.
        return Session(
            id="",
            name=name,
            attached=not detached,
            created_at=datetime.now(tz=UTC),
            pane_id=made,
        )

    def _note_new_session(self, output: str) -> str:
        """Remember and return the pane of a session just made, "" if unnamed."""
        # new-session fails for a name that is taken, so the pane is a new one.
        return self._note_new_pane(output, set())

    def _new_dedicated_session(self, args: list[str]) -> str:
        """Run ``new-session``, first starting the server service if needed.

        Returns the new session's pane, as :meth:`_note_new_session` does.
        """
        for attempt in range(3):
            # A server that answers with an error is there: never start another.
            own = self.own_server_problem()
            if own is not None:
                raise ServerStartError(own)
            if self._managed():
                self._ensure_server()
            self._sync_environment()
            # The service starts with ``exit-empty off`` so it can wait for
            # this; from here on the server ends with its last session.
            extra = [";", "set-option", "-s", "exit-empty", "on"] if self._managed() else []
            try:
                made = self._note_new_session(self._run_making([*args, *extra]).stdout)
                if not self._managed():
                    # A server started this way did not exist a moment ago.
                    try:
                        self._sync_environment()
                    except Exception:
                        self._give_up_pane("new-session", made)
                        raise
                return made
            except subprocess.CalledProcessError as exc:
                # The last session ended between the check and new-session.
                ended = is_server_gone(exc.stderr) or is_connection_lost(exc.stderr)
                if attempt == 2 or not (self._managed() and ended):
                    raise
        raise AssertionError("unreachable")  # the last attempt returns or raises

    def attach_session(self, name: str) -> None:
        """Attach the current terminal to *name*."""
        self._run(["attach-session", "-t", session_target(name)])

    def kill_session(self, name: str) -> None:
        """Kill the named session."""
        self._run(["kill-session", "-t", session_target(name)])

    # ------------------------------------------------------------------
    # Window management
    # ------------------------------------------------------------------

    def list_windows(self, session: str) -> list[Window]:
        """Return all windows in *session*."""
        result = self._run(
            ["list-windows", "-t", session_target(session), "-F", self._WINDOW_FMT],
        )
        return self._parse_windows(session, result.stdout)

    def new_window(
        self, session: str, name: str | None = None, *, index: int | None = None
    ) -> Window:
        """Create a new window in *session*, at *index* if given, and return it."""
        self._sync_environment(session_target(session))
        target = session_target(session, "" if index is None else str(index))
        args = ["new-window", "-t", target, "-P", "-F", self._NEW_WINDOW_FMT]
        if name is not None:
            args += ["-n", name]
        existing = self._existing_pane_ids()
        result = self._run_making(args)
        self._note_new_pane(result.stdout, existing)
        try:
            return self._window_from_reply("new-window", session, result.stdout)
        except Exception:
            self._give_up_pane("new-window", _reply_pane(result.stdout))
            raise

    def _window_from_reply(
        self, command: str, session: str, output: str, pane_id: str = ""
    ) -> Window:
        """Return the window that *output*, printed by *command*, describes.

        A row cut short is asked for again by the id of the window's pane, which
        the caller or the row itself gives.  *command* is never run again.
        """
        for attempt in range(_LISTING_ATTEMPTS + 1):
            if attempt:
                self._sleep(_LOST_RETRY_S)
                output = self._run(
                    ["display-message", "-p", "-t", pane_id, self._NEW_WINDOW_FMT]
                ).stdout
            row = output.rstrip("\r\n")
            cut = _unmarked_row(self._NEW_WINDOW_FMT, row) is None
            head, _, rest = row.partition("|")
            named = head if _PANE_ID_RE.fullmatch(head) else ""
            pane_id = pane_id or named
            # display-message answers about another pane if this one is gone.
            if (named and named != pane_id) or (attempt and not cut and not named):
                raise RuntimeError(f"{command}: tmux answered about another pane")
            windows = self._parse_windows(session, rest if named else row)
            if windows and not cut:
                return dataclasses.replace(windows[0], pane_id=pane_id)
            if not cut or not pane_id:
                break
        # Nothing tmux printed is shown: names and titles are the user's.
        reason = (
            f"{_CUT_SHORT}: {_where_cut(self._NEW_WINDOW_FMT, row)}"
            if cut
            else f"no parseable output ({len(output)} characters)"
        )
        raise RuntimeError(f"{command}: {reason}")

    def kill_window(self, target: str) -> None:
        """Kill the window identified by *target*."""
        self._run(["kill-window", "-t", exact_target(target)])

    def select_layout(self, window: str, layout: str) -> None:
        """Apply a layout preset or custom string to *window*."""
        self._run(["select-layout", "-t", exact_target(window), layout])

    def capture_layout(self, window: str) -> str:
        """Return the current ``#{window_layout}`` string for *window*.

        Raises if *window* does not exist, rather than returning the layout of
        whichever window display-message falls back to.
        """
        target = exact_target(window)
        self._run(["show-options", "-p", "-t", target])
        result = self._run(["display-message", "-p", "-t", target, "#{window_layout}"])
        return result.stdout.strip()

    def set_window_option(self, target: str, name: str, value: str) -> None:
        """Set a window option on *target* (e.g. ``remain-on-exit on``)."""
        self._run(["set-window-option", "-t", exact_target(target), name, value])

    # ------------------------------------------------------------------
    # Pane management
    # ------------------------------------------------------------------

    def _run_pane_listing(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        """Run a ``list-panes``, asking again where the failure says nothing.

        A dropped connection is asked once more.  So is ``-a`` failing for want
        of a current target, which tmux looks for before it runs the command:
        a server without sessions (``exit-empty off``) has none to give, and
        has no panes.  One that has a session by now is listed again.
        """
        try:
            try:
                return self._run(args)
            except subprocess.CalledProcessError as exc:
                if not is_connection_lost(exc.stderr):
                    raise
                self._sleep(_LOST_RETRY_S)
                return self._run(args)
        except subprocess.CalledProcessError as exc:
            if args[1] != "-a" or "no current target" not in (exc.stderr or ""):
                raise
            try:
                listed = self._run(["list-sessions", "-F", "#{session_id}"], check=False)
            except (OSError, subprocess.SubprocessError):
                raise exc from None
            if listed.returncode != 0:
                raise
        if not listed.stdout.strip():
            return subprocess.CompletedProcess(args, 0, "", "")
        return self._run(args)

    def list_panes(self, target: str | None = None) -> list[Pane]:
        """Return panes.  If *target* is None, return panes across all sessions."""
        if target is None:
            args = ["list-panes", "-a", "-F", self._PANE_FMT]
        else:
            args = ["list-panes", "-t", pane_list_target(target), "-F", self._PANE_FMT]
        try:
            result = self._run_pane_listing(args)
        except subprocess.CalledProcessError as exc:
            # A listing of one target also fails for a target that is not there.
            if target is None and self._dedicated and not is_server_gone(exc.stderr):
                if self._no_reply(exc.returncode, exc.stderr):
                    return []
                raise self._query_error(exc) from None
            raise
        panes = self._parse_panes_from_fields(result.stdout, self._PANE_FIELDS)
        unreaped = {
            p.id for p in panes if p.dead and p.dead_status is None and p.dead_signal is None
        }
        if target is None:
            self._nudged &= unreaped
        # Before 3.3 a pane ended by a signal never shows a status, so asking on
        # every listing would go on for ever: ask once for each pane.
        wanted = unreaped if self._has_dead_signal else unreaped - self._nudged
        if wanted and self._clock() >= self._nudge_after:
            if not self._has_dead_signal:
                self._nudged |= wanted
            panes = self._list_again_after_reaping(args) or panes
        return panes

    def list_panes_complete(self) -> list[Pane]:
        """Every pane on this server; none if there is no server.

        Any other failure raises, no reply included: :meth:`list_panes` answers
        that with an empty list.
        """
        args = ["list-panes", "-a", "-F", self._PANE_FMT]
        try:
            result = self._run_pane_listing(args)
        except subprocess.CalledProcessError as exc:
            if is_server_gone(exc.stderr):
                return []
            if isinstance(exc, RowCutShortError):
                raise PaneListingError(exc.detail) from None
            raise PaneListingError(brief_error(exc.stderr)) from None
        except (OSError, subprocess.SubprocessError) as exc:
            raise PaneListingError(str(exc)) from None
        return self._parse_panes_from_fields(result.stdout, self._PANE_FIELDS)

    def _list_again_after_reaping(self, args: list[str]) -> list[Pane]:
        """Nudge tmux to reap its exited children, then run *args* once more.

        tmux 3.4 can leave a pane dead with no exit status until another child
        of the server exits.  Once per listing, however many panes wait.  Empty
        when it could not be done.
        """
        try:
            self._run(["run-shell", "true"], timeout=_NUDGE_TIMEOUT_S)
            result = self._run(args)
        except (OSError, subprocess.SubprocessError) as exc:
            if isinstance(exc, subprocess.TimeoutExpired):
                self._nudge_after = self._clock() + _NUDGE_BACKOFF_S
            logger.debug("Could not nudge tmux to reap: %s", exc)
            return []
        return self._parse_panes_from_fields(result.stdout, self._PANE_FIELDS)

    def split_pane(
        self,
        target: str,
        direction: Literal["h", "v"],
        before: bool = False,
    ) -> Pane:
        """Split *target* pane.

        ``direction="h"`` → ``-h`` (side-by-side).
        ``direction="v"`` → ``-v`` (stacked).
        ``before=True`` → adds ``-b`` flag.
        """
        self._sync_environment(exact_target(target))
        args = ["split-window"]
        if direction == "h":
            args.append("-h")
        else:
            args.append("-v")
        if before:
            args.append("-b")
        args += ["-t", exact_target(target), "-P", "-F", self._SPLIT_PANE_FMT]
        existing = self._existing_pane_ids()
        result = self._run_making(args)
        self._note_new_pane(result.stdout, existing)
        try:
            return self._pane_from_reply("split-window", result.stdout)
        except Exception:
            self._give_up_pane("split-window", _reply_pane(result.stdout))
            raise

    # ------------------------------------------------------------------
    # Panes made by a failed operation
    # ------------------------------------------------------------------

    def _existing_pane_ids(self) -> set[str] | None:
        """Return the ids of the server's panes, None if it cannot say.

        Asked before a pane is made: a reply naming one of these is not about
        the new pane.
        """
        result = self._run(["list-panes", "-a", "-F", f"#{{pane_id}}{_END_FMT}"], check=False)
        if result.returncode != 0:
            return set() if is_server_gone(result.stderr) else None
        return {row.split("|", 1)[0].strip() for row in result.stdout.split("\n")}

    def _run_making(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        """Run *args*, which make a pane."""
        try:
            return self._run(args)
        except subprocess.TimeoutExpired:
            # Without a reply there is no telling which pane is the new one.
            logger.warning("%s timed out; any pane it made was left", args[0])
            raise
        except (OSError, subprocess.CalledProcessError):
            logger.warning("%s failed; if tmux made a pane, it was left", args[0])
            raise

    def _note_new_pane(self, output: str, existing: set[str] | None) -> str:
        """Remember and return the new pane *output* starts with, "" if none.

        The id is the first field, which tmux reads first and prints whole or
        not at all; nothing else in the row is relied on.
        """
        pane_id = _reply_pane(output)
        if not pane_id:
            return ""
        # A server started again numbers its panes from the beginning.
        self._new_panes.discard(pane_id)
        self._not_new.pop(pane_id, None)
        if existing is None:
            self._not_new[pane_id] = "the panes there before it could not be listed"
            return ""
        if pane_id in existing:
            return ""
        self._new_panes.add(pane_id)
        return pane_id

    def _give_up_pane(self, command: str, pane_id: str) -> None:
        """Remove what *command*, now failing, made.  *pane_id* is the one its
        reply named, or "" for none."""
        if pane_id in self._new_panes or self._not_new.get(pane_id):
            self.remove_new_pane(pane_id)
        else:
            logger.warning("%s failed and its new pane is unknown; any it made was left", command)

    def _pane_named(self, target: str) -> str | None:
        """Return the id of the pane *target* names: "" when it does not matter,
        no pane here being new, and None when tmux cannot say."""
        if target.startswith("%"):
            return target
        if not self._new_panes:
            return ""
        # display-message answers about the active pane for a missing target.
        if self._run(["show-options", "-p", "-t", target], check=False).returncode != 0:
            return None
        return self._display(target, "#{pane_id}") or None

    def _given_a_command(self, pane_id: str | None) -> None:
        """Note that *pane_id*, or some pane if None, has been given a command."""
        for one in list(self._new_panes) if pane_id is None else [pane_id]:
            self._no_longer_new(one, _GIVEN_A_COMMAND)

    def _no_longer_new(self, pane_id: str, why: str) -> None:
        """Keep :meth:`remove_new_pane` off *pane_id*.  *why* is what it logs if
        asked to remove it, "" when there is nothing left to say."""
        if pane_id in self._new_panes or not why:
            self._new_panes.discard(pane_id)
            self._not_new[pane_id] = why

    def remove_new_pane(self, pane_id: str) -> bool:
        """Kill *pane_id* if this object made it and it holds only its shell.

        False when it was left: it is not one of ours, has been given a command,
        or cannot be shown to hold nothing else.
        """
        if pane_id not in self._new_panes:
            why = self._not_new.get(pane_id, "it was not shown to be a new pane")
            if why:
                logger.warning("Left pane %s: %s", pane_id, why)
                self._not_new[pane_id] = ""  # once is enough
            return False
        self._no_longer_new(pane_id, "")
        try:
            kept = self._why_not_bare(pane_id)
            if kept is None:
                self._run(["kill-pane", "-t", pane_id])
                logger.info("Removed pane %s, made by an operation that failed", pane_id)
                return True
        except (OSError, subprocess.SubprocessError):
            kept = "tmux could not be asked"
        logger.warning("Left pane %s: %s", pane_id, kept)
        return False

    def _why_not_bare(self, pane_id: str) -> str | None:
        """Return why *pane_id* may hold more than its initial shell, else None."""
        kept = ""
        for attempt in range(_BARE_ATTEMPTS):
            if attempt:
                self._sleep(_LOST_RETRY_S)
            result = self._run(
                ["display-message", "-p", "-t", pane_id, self._BARE_FMT], check=False
            )
            if result.returncode != 0:
                return "its state could not be queried"
            row = _unmarked_row(self._BARE_FMT, result.stdout.rstrip("\r\n"))
            if row is None:
                kept = "its state could not be read whole"
                continue
            parts = row.split("|")
            if len(parts) != 6 or parts[0] != pane_id:
                return "tmux did not answer about it"
            _, dead, started, default_command, shell, running = map(_unfree, parts)
            if dead != "0":
                return "its process has exited, and what it printed is still there"
            if _unquoted(started) not in ("", default_command):
                return _GIVEN_A_COMMAND
            if _program(running) in {_program(shell)} | ({_program(default_command)} & _SHELLS):
                return None
            # The shell may still be starting.
            kept = "it is running something other than its initial shell"
        return kept

    def select_pane(self, target: str) -> None:
        """Make *target* the active pane."""
        self._run(["select-pane", "-t", exact_target(target)])

    def set_pane_title(self, target: str, title: str) -> None:
        """Set the displayed title of *target* pane (``select-pane -T``).

        CPSM sets ``cpsm:<connection_id>`` titles for user-visible
        labeling.  Note that long-running processes (claude, ssh) can
        overwrite the title via terminal escape sequences, so this is
        NOT a reliable identification mechanism — ownership is
        determined from ``pane_start_command`` instead.
        """
        self._run(["select-pane", "-t", exact_target(target), "-T", title])

    def join_pane(
        self,
        src: str,
        target: str,
        direction: Literal["h", "v"],
        before: bool = False,
    ) -> Pane:
        """Move *src* pane into *target*'s window as a split.

        ``direction="h"`` produces a horizontal split (side-by-side);
        ``direction="v"`` produces a vertical split (stacked).
        ``before=True`` puts the moved pane before the target rather
        than after.

        The src pane's process is preserved (no kill/respawn). After a
        successful join, *src* no longer exists in its original session.
        Returns the moved Pane in its new location.
        """
        source = exact_target(src)
        if source.startswith("%"):
            pane_id = source
        else:
            # display-message falls back to another pane for a missing one.
            self._run(["show-options", "-p", "-t", source])
            pane_id = self._display(source, "#{pane_id}")
        args = ["join-pane", "-s", pane_id, "-t", exact_target(target)]
        args.append("-h" if direction == "h" else "-v")
        if before:
            args.append("-b")
        args.append("-d")
        # join-pane cannot print, but the pane keeps its id: ask in the same call.
        args += [";", "display-message", "-p", "-t", pane_id, self._SPLIT_PANE_FMT]
        result = self._run(args)
        return self._pane_from_reply("join-pane", result.stdout, pane_id)

    def _pane_from_reply(self, command: str, output: str, pane_id: str = "") -> Pane:
        """Return the pane that *output*, printed by *command*, describes.

        A row cut short is asked for again by the pane's id, which the caller
        or the row itself gives.  *command* is never run again.
        """
        for attempt in range(_LISTING_ATTEMPTS + 1):
            if attempt:
                self._sleep(_LOST_RETRY_S)
                output = self._run(
                    ["display-message", "-p", "-t", pane_id, self._SPLIT_PANE_FMT]
                ).stdout
            cut = _unmarked_row(self._SPLIT_PANE_FMT, output.rstrip("\r\n")) is None
            panes = self._parse_panes_from_fields(output, self._SPLIT_PANE_FIELDS)
            pane_id = pane_id or (panes[0].id if panes else "")
            # display-message answers about another pane if this one is gone.
            if attempt and panes and panes[0].id != pane_id:
                break
            if panes and not cut:
                return panes[0]
            if not cut or not pane_id:
                break
        reason = (
            f"{_CUT_SHORT}: {_where_cut(self._SPLIT_PANE_FMT, output.rstrip())}"
            if cut
            else f"no parseable output ({len(output)} characters)"
        )
        raise RuntimeError(f"{command}: {reason}")

    def swap_panes(self, src: str, dst: str) -> None:
        """Swap the positions of *src* and *dst* panes."""
        self._run(["swap-pane", "-s", exact_target(src), "-t", exact_target(dst)])

    def break_pane(self, src: str, detached: bool = True) -> Window:
        """Break *src* pane into its own window.  Returns the new window."""
        source = exact_target(src)
        args = ["break-pane", "-s", source]
        if detached:
            args.append("-d")
        args += ["-P", "-F", self._NEW_WINDOW_FMT]
        result = self._run(args)
        # break-pane -P returns window info; session field is unknown here so
        # we use an empty string — callers should re-query if they need it.
        # The pane keeps its id.
        pane_id = source if source.startswith("%") else ""
        return self._window_from_reply("break-pane", "", result.stdout, pane_id)

    def move_pane(self, src: str, dst_window: str) -> None:
        """Move *src* pane into *dst_window*."""
        self._run(["move-pane", "-s", exact_target(src), "-t", exact_target(dst_window)])

    def resize_pane(self, target: str, width: int, height: int) -> None:
        """Resize *target* pane to *width* x *height* cells."""
        self._run(["resize-pane", "-t", exact_target(target), "-x", str(width), "-y", str(height)])

    def send_keys(self, target: str, keys: str, enter: bool = True) -> None:
        """Send *keys* to *target* pane.

        *keys* is passed as a single positional argument to avoid shell
        interpretation by tmux's argument parser.  When *enter* is True the
        literal string ``"Enter"`` is appended as a separate argument.
        """
        pane_id = self._pane_named(exact_target(target))
        args = ["send-keys", "-t", exact_target(target), keys]
        if enter:
            args.append("Enter")
        try:
            self._run(args)
        except (OSError, subprocess.SubprocessError):
            if pane_id:  # it is there, and may have been sent the keys
                self._given_a_command(pane_id)
            raise
        self._given_a_command(pane_id)

    def kill_pane(self, target: str) -> None:
        """Kill *target* pane."""
        pane_id = self._pane_named(exact_target(target))
        self._run(["kill-pane", "-t", exact_target(target)])
        if pane_id:
            self._no_longer_new(pane_id, "")

    def respawn_pane(
        self,
        target: str,
        command: str,
        kill_existing: bool = True,
    ) -> None:
        """Respawn *target* pane running *command*.

        When *kill_existing* is True, ``-k`` is passed to ``respawn-pane``.
        *command* is passed as a single positional argument.

        When *command* asks for a session scope, wait for the pane to be in it
        and raise ``ScopeLaunchError`` if ``systemd-run`` failed.
        """
        started_at = time.time()
        self._respawn(exact_target(target), command, kill_existing)
        if self.launch_listener is not None:
            self.launch_listener(command, started_at)

    def set_launch_listener(self, listener: Callable[[str, float], None]) -> None:
        self.launch_listener = listener

    def _respawn(self, target: str, command: str, kill_existing: bool) -> None:
        """Do the work of :meth:`respawn_pane` on an exact *target*."""
        self._sync_environment(target)
        args = ["respawn-pane"]
        if kill_existing:
            args.append("-k")
        replaced = self._replaced_process(target) if kill_existing else None
        unit = scope_unit_of(command)
        if unit is None:
            pane_id = self._pane_named(target)
            self._run([*args, "-t", target, command])
            self._given_a_command(pane_id)
            self._stop_empty_spawn_scope(replaced)
            return

        # display-message falls back to the active pane when the window or pane
        # in *target* is missing, which would respawn some other (possibly
        # live) pane.  show-options fails for a missing target, so check first.
        self._run(["show-options", "-p", "-t", target])
        # Pin the pane id, and keep a failed pane long enough to read why.  The
        # pane-level remain-on-exit is only for that, so it is always restored.
        pane_id = self._display(target, "#{pane_id}") or target
        previous = self._run(
            ["show-options", "-p", "-v", "-t", pane_id, "remain-on-exit"], check=False
        ).stdout.strip()
        self._run(["set-option", "-p", "-t", pane_id, "remain-on-exit", "on"], check=False)
        respawned = was_new = failed = False
        try:
            self._run([*args, "-t", pane_id, command])
            respawned = True
            was_new = pane_id in self._new_panes
            self._no_longer_new(pane_id, _GIVEN_A_COMMAND)
            pid = verify_launch(
                unit,
                pane_state=lambda: self._pane_state(pane_id),
                capture=lambda: (
                    self._run(
                        ["capture-pane", "-p", "-J", "-t", pane_id, "-S", "-50"], check=False
                    ).stdout
                ),
                read_cgroup=self._read_cgroup,
                unit_started=self._unit_started,
            )
        except Exception:
            failed = True
            raise
        finally:
            gone = self._restore_remain_on_exit(pane_id, previous, respawned)
            if failed and was_new:
                if not gone:
                    logger.warning("Left pane %s: its launcher had started", pane_id)
                self._no_longer_new(pane_id, "")
            if respawned:
                self._stop_empty_spawn_scope(replaced)
        if pid is not None:
            with self._placements_lock:
                due = self._clock() + PLACEMENT_RECHECK_S
                self._placements.append((due, pane_id, unit, pid))

    def _replaced_process(self, target: str) -> tuple[int, int] | None:
        """Return ``(pane pid, server pid)`` of the process a respawn will end.

        None when there is none, or when it cannot be holding a ``tmux-spawn``
        scope open: no cgroups here, or it already runs in its session scope.
        """
        if not sys.platform.startswith("linux"):
            return None
        parts = self._display(target, "#{pane_pid}|#{pane_dead}|#{pid}").split("|")
        if len(parts) != 3 or _parse_bool(parts[1]):
            return None
        pane_pid, server_pid = _parse_int(parts[0]), _parse_int(parts[2])
        if pane_pid is None or server_pid is None:
            return None
        cgroup = self._read_cgroup(pane_pid)
        if not cgroup or "/cpsm-session-" in cgroup:
            return None
        return pane_pid, server_pid

    def _stop_empty_spawn_scope(self, replaced: tuple[int, int] | None) -> None:
        if replaced is not None:
            stop_if_left_empty(*replaced, runner=self._runner, sleep=self._sleep)

    def _restore_remain_on_exit(self, pane_id: str, previous: str, respawned: bool) -> bool:
        """Put the pane option back, and drop a pane only it was keeping.

        True when the pane was dropped.
        """
        if previous:
            restore = ["set-option", "-p", "-t", pane_id, "remain-on-exit", previous]
        else:
            restore = ["set-option", "-p", "-u", "-t", pane_id, "remain-on-exit"]
        self._run(restore, check=False)
        if not respawned:
            return False
        # A pane that died while the option was on stays dead after unsetting it.
        state = self._pane_state(pane_id)
        if state is None or not state[1]:
            return False
        keep = self._display(pane_id, "#{remain-on-exit}")
        if keep in ("off", "0") or (keep == "failed" and state[2] == 0):
            self._run(["kill-pane", "-t", pane_id], check=False)
            return True
        return False

    def check_server_memory(self) -> None:
        """Once a minute, ask systemd how much the server unit holds.

        Runs ``systemctl``, so the GUI leaves this to its poller thread; the
        alert is returned by the next :meth:`displaced_panes`.
        """
        if not self._managed():
            return
        last = self._memory_checked
        if last is not None and self._clock() - last < _SERVER_MEMORY_CHECK_S:
            return
        self._memory_checked = self._clock()
        assert self._socket_name is not None
        alert = server_memory_problem(self._socket_name, self._runner)
        if alert:
            logger.error(alert)
            with self._placements_lock:
                self._alerts.append(alert)

    def displaced_panes(self, *, wait: bool = False) -> list[str]:
        """Re-check launched panes once tmux's own pane move has had time to land.

        Returns one message for each pane found outside its session scope.
        Only checks that are due are made, unless *wait* is True, which sleeps
        until all of them are.
        """
        if wait:
            # A caller that waits (the CLI) has no poller to look for it.
            self.check_server_memory()
        with self._placements_lock:
            problems, self._alerts = self._alerts, []
            if wait and self._placements:
                remaining = max(due for due, *_ in self._placements) - self._clock()
                if remaining > 0:
                    self._sleep(remaining)
            now = self._clock()
            ready = [p for p in self._placements if wait or p[0] <= now]
            self._placements = [p for p in self._placements if p not in ready]
        for _due, pane_id, unit, pid in ready:
            problem = placement_problem(unit, pid, self._pane_state(pane_id), self._read_cgroup)
            if problem:
                logger.error("Pane %s: %s", pane_id, problem)
                problems.append(problem)
        return problems

    def _display(self, target: str, fmt: str) -> str:
        result = self._run(["display-message", "-p", "-t", exact_target(target), fmt], check=False)
        return result.stdout.strip() if result.returncode == 0 else ""

    def _pane_state(self, pane_id: str) -> tuple[int | None, bool, int | None] | None:
        """Return ``(pid, dead, exit_status)`` for *pane_id*, None if it is gone."""
        line = self._display(pane_id, "#{pane_id}|#{pane_pid}|#{pane_dead}|#{pane_dead_status}")
        parts = line.split("|")
        if len(parts) != 4 or parts[0] != pane_id:
            return None
        return _parse_int(parts[1]), _parse_bool(parts[2]), _parse_int(parts[3])

    def capture_pane(self, target: str, lines: int = 200) -> str:
        """Return the last *lines* lines of output from *target* pane.

        Uses ``capture-pane -p -S -<lines>`` per §7.2.
        """
        result = self._run(
            ["capture-pane", "-p", "-t", exact_target(target), "-S", f"-{lines}"],
        )
        return result.stdout
