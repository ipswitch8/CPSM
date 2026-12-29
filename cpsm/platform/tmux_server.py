# -*- coding: utf-8 -*-
"""
The dedicated tmux server as its own systemd service
(docs/SESSION-SCOPE-ISOLATION.md R1, R7).

The server must not live in the GUI's cgroup, so it is started by the user
manager as the transient unit ``cpsm-tmux-<socket>``.  The unit name is also
the mutex between CPSM processes: a second start of the same name is refused.

The unit is ``Type=forking`` because tmux daemonises: ``systemd-run`` returns
once the parent has exited, which is when the socket accepts connections.  The
server is started with no session and ``exit-empty off``; the first
``new-session`` turns ``exit-empty`` back on, so no bootstrap session exists and
the server still exits with its last session.  Measurements behind this are in
``docs/SESSION-SCOPE-PROBE.md``.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Mapping

from cpsm.platform.child_env import child_env
from cpsm.platform.process_runner import ProcessRunner

logger = logging.getLogger(__name__)

# The ``-L`` name of the socket new sessions go to.  Read at call time so the
# test suite can point it elsewhere.
DEDICATED_SOCKET = "cpsm"

SERVER_MEMORY_MAX = 512 * 1024**2
# A server holds a few MB.  Far more means a workload is running inside it.
SERVER_MEMORY_ALERT = 64 * 1024**2

# The server is started with these.  Panes get the rest of CPSM's environment
# over stdin, because a unit's environment can be read back.  They are unset on
# the server when CPSM does not have them.
PANE_ENV_VARS = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "SSH_AUTH_SOCK",
    "PATH",
    "LANG",
    "LANGUAGE",
    "LC_ALL",
    "LC_ADDRESS",
    "LC_COLLATE",
    "LC_CTYPE",
    "LC_IDENTIFICATION",
    "LC_MEASUREMENT",
    "LC_MESSAGES",
    "LC_MONETARY",
    "LC_NAME",
    "LC_NUMERIC",
    "LC_PAPER",
    "LC_TELEPHONE",
    "LC_TIME",
)
# Also given to the server at start: they decide which config it reads, which
# shell panes use and where ``-L`` sockets live.
_SERVER_ONLY_ENV_VARS = ("HOME", "XDG_CONFIG_HOME", "SHELL", "TMUX_TMPDIR")

# CPSM's whole environment is copied to new panes, except these.  Each describes
# the terminal, multiplexer, shell or service that started CPSM, not the pane.
PANE_ENV_EXCLUDED = frozenset(
    {
        # The multiplexer CPSM was started from (tmux, screen).
        "TMUX",
        "TMUX_PANE",
        "STY",
        "WINDOW",
        "TERMCAP",
        # The outer terminal; tmux sets TERM and TERM_PROGRAM itself.
        "TERM",
        "TERM_PROGRAM",
        "TERM_PROGRAM_VERSION",
        "COLUMNS",
        "LINES",
        "WINDOWID",
        "GNOME_TERMINAL_SCREEN",
        "GNOME_TERMINAL_SERVICE",
        "KONSOLE_DBUS_SERVICE",
        "KONSOLE_DBUS_SESSION",
        "KONSOLE_DBUS_WINDOW",
        "KITTY_LISTEN_ON",
        "KITTY_PID",
        "KITTY_WINDOW_ID",
        "WEZTERM_PANE",
        "WEZTERM_UNIX_SOCKET",
        "ALACRITTY_SOCKET",
        "ALACRITTY_WINDOW_ID",
        # Shell bookkeeping.
        "PWD",
        "OLDPWD",
        "SHLVL",
        "_",
        # CPSM's own systemd unit and one-shot desktop launch tokens.
        "INVOCATION_ID",
        "JOURNAL_STREAM",
        "SYSTEMD_EXEC_PID",
        "MANAGERPID",
        "NOTIFY_SOCKET",
        "LISTEN_PID",
        "LISTEN_FDS",
        "LISTEN_FDNAMES",
        "WATCHDOG_PID",
        "WATCHDOG_USEC",
        "MEMORY_PRESSURE_WATCH",
        "MEMORY_PRESSURE_WRITE",
        "DESKTOP_STARTUP_ID",
        "XDG_ACTIVATION_TOKEN",
        "GIO_LAUNCHED_DESKTOP_FILE",
        "GIO_LAUNCHED_DESKTOP_FILE_PID",
        # CPSM's packaging.
        "APPDIR",
        "APPIMAGE",
        "ARGV0",
        "OWD",
        "_MEIPASS2",
        # Makes a claude started in a pane think it is nested in another.
        "CLAUDECODE",
    }
)

# Variables with these prefixes are left out too (PyInstaller's bootloader).
PANE_ENV_EXCLUDED_PREFIXES = ("_PYI_",)

# Server option naming the variables CPSM last copied, so that ones since removed
# can be unset without touching what the server got from elsewhere.
ENV_NAMES_OPTION = "@cpsm-env-names"

_START_TIMEOUT_S = 10.0
_GONE_RE = re.compile(
    r"no server running|error connecting to .*\((?:No such file or directory|Connection refused)\)"
)
# The connection dropped mid-request.  A server on its way out does that, but so
# may a live one, so these do not by themselves mean there is no server.
_LOST_RE = re.compile(r"server exited unexpectedly|lost server")

_start_lock = threading.Lock()


class ServerStartError(RuntimeError):
    """The dedicated tmux server could not be started."""


def is_server_gone(stderr: str | None) -> bool:
    """True if tmux's *stderr* says there is no server behind the socket."""
    return bool(stderr and _GONE_RE.search(str(stderr)))


def is_connection_lost(stderr: str | None) -> bool:
    """True if tmux's *stderr* says the server dropped the connection."""
    return bool(stderr and _LOST_RE.search(str(stderr)))


def _quote(text: str) -> str:
    """Quote *text* as one literal word of a tmux command file.

    Newlines are written as escapes: tmux joins a line ending in a backslash
    to the next one even inside quotes.
    """
    return '"\\n"'.join("'" + line.replace("'", "'\"'\"'") + "'" for line in text.split("\n"))


def _copyable(name: str, value: str) -> bool:
    if not name or name.startswith(("-", *PANE_ENV_EXCLUDED_PREFIXES)) or name.split() != [name]:
        return False
    try:
        (name + value).encode("utf-8")
    except UnicodeEncodeError:
        return False
    return name not in PANE_ENV_EXCLUDED


def environment_script(
    env: Mapping[str, str], previous: Iterable[str], target: str | None = None
) -> str:
    """Return tmux commands giving the server, and session *target*, *env*.

    *previous* names what was copied last time.  The result holds the values, so
    it goes to ``tmux source-file -`` on stdin: command lines are visible to
    other users, and it must not be logged.
    """
    copied = {name: value for name, value in env.items() if _copyable(name, value)}
    # A plain-started server has CPSM's environment, prefixed names included.
    prefixed = {
        name
        for name in env
        if name.startswith(PANE_ENV_EXCLUDED_PREFIXES) and name.isascii() and name.split() == [name]
    }
    unset = {*PANE_ENV_EXCLUDED, *PANE_ENV_VARS, *previous, *prefixed} - set(copied) - {"PATH"}
    lines = [f"set-environment -g {_quote(name)} {_quote(value)}" for name, value in copied.items()]
    lines += [f"set-environment -g -u {_quote(name)}" for name in sorted(unset)]
    if target is not None:
        # Drop the session's own entries, which would win over the global ones.
        lines += [
            f"set-environment -t {_quote(target)} -u {_quote(name)}"
            for name in sorted({*copied, *unset})
        ]
    lines.append(f"set-option -g {ENV_NAMES_OPTION} {_quote(' '.join(sorted(copied)))}")
    return "\n".join(lines) + "\n"


def server_unit_name(socket_name: str) -> str:
    """Return the systemd unit (without ``.service``) for *socket_name*."""
    return "cpsm-tmux-" + re.sub(r"[^A-Za-z0-9_.-]", "_", socket_name)


def server_start_argv(
    socket_name: str, tmux_path: str, env: Mapping[str, str] | None = None
) -> list[str]:
    """Return the ``systemd-run`` argv that starts the server for *socket_name*."""
    values = child_env() if env is None else env
    argv = [
        "systemd-run",
        "--user",
        "--quiet",
        "--collect",
        "--slice=cpsm.slice",
        f"--unit={server_unit_name(socket_name)}",
        "-p",
        "Type=forking",
        "-p",
        "KillMode=process",
        "-p",
        "OOMPolicy=continue",
        "-p",
        f"MemoryMax={SERVER_MEMORY_MAX}",
        "-p",
        "MemorySwapMax=0",
        f"--description=CPSM tmux server ({server_unit_name(socket_name)})",
    ]
    for name in (*PANE_ENV_VARS, *_SERVER_ONLY_ENV_VARS):
        if name in values:
            argv.append(f"--setenv={name}={values[name]}")
        elif name == "TMUX_TMPDIR":
            # The manager's own value would move the socket; empty means unset.
            argv.append("--setenv=TMUX_TMPDIR=")
    return [
        *argv,
        "--",
        tmux_path,
        "-L",
        socket_name,
        "start-server",
        ";",
        "set-option",
        "-s",
        "exit-empty",
        "off",
    ]


def ensure_server(
    socket_name: str,
    *,
    tmux_binary: str,
    runner: ProcessRunner,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Make sure a server answers on *socket_name*, starting the unit if not.

    A running server is left as it is.  Retries while another process holds
    the unit name (it is starting the server, or the old one is still going).
    Raises :class:`ServerStartError` rather than starting a server any other way.
    """
    ping = [tmux_binary, "-L", socket_name, "-N", "list-sessions"]
    with _start_lock:
        deadline = clock() + _START_TIMEOUT_S
        reason = ""
        while True:
            if runner.run(ping, timeout=5.0, check=False).returncode == 0:
                return
            tmux_path = shutil.which(tmux_binary) or tmux_binary
            try:
                result = runner.run(
                    server_start_argv(socket_name, tmux_path), timeout=30.0, check=False
                )
            except subprocess.TimeoutExpired as exc:
                # Its text holds the whole command line, environment included.
                reason = f"systemd-run did not finish within {exc.timeout:g} s"
            except (OSError, subprocess.SubprocessError) as exc:
                strerror = exc.strerror if isinstance(exc, OSError) else None
                reason = strerror or type(exc).__name__
            else:
                if result.returncode == 0:
                    if runner.run(ping, timeout=5.0, check=False).returncode == 0:
                        return
                    reason = "the unit started but the socket does not answer"
                else:
                    reason = (result.stderr or "").strip() or f"exit {result.returncode}"
            if clock() >= deadline:
                unit = server_unit_name(socket_name)
                raise ServerStartError(f"Could not start the tmux server ({unit}): {reason}")
            sleep(0.1)


def server_memory_problem(socket_name: str, runner: ProcessRunner) -> str | None:
    """Describe a server unit holding far more memory than a server should."""
    unit = f"{server_unit_name(socket_name)}.service"
    try:
        result = runner.run(
            ["systemctl", "--user", "show", unit, "-p", "MemoryCurrent", "--value"],
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = str(result.stdout).strip()
    # "[not set]" for a unit that is not loaded.
    if not value.isdigit() or int(value) <= SERVER_MEMORY_ALERT:
        return None
    return (
        f"The tmux server unit {unit} is using more than "
        f"{SERVER_MEMORY_ALERT // 1024**2} MB: a session is probably running inside it"
    )
