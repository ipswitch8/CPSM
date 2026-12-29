# -*- coding: utf-8 -*-
"""
Per-session systemd user scopes (docs/SESSION-SCOPE-ISOLATION.md R2, R3, R6, R7).

Every session workload runs in its own capped, collected transient scope inside
``cpsm.slice``, so that one runaway session is OOM-killed on its own.  This
module builds the ``systemd-run`` command, probes at startup whether it works,
and verifies that a launched pane really landed in its scope.

Observed systemd behaviour that shapes the design is recorded in
``docs/SESSION-SCOPE-PROBE.md``.

Only the standard library and :mod:`cpsm.platform.child_env` are imported, so
services, controllers and backends can all use it.
"""

from __future__ import annotations

import dataclasses
import itertools
import logging
import os
import re
import shlex
import subprocess
import sys
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cpsm.platform.child_env import child_env

__all__ = [
    "ISOLATION_WARNING",
    "PLACEMENT_RECHECK_S",
    "TMUX_SETTLE",
    "IsolationStatus",
    "ScopeIsolation",
    "ScopeLaunchError",
    "SessionCaps",
    "activate",
    "active_isolation",
    "configure_caps",
    "deactivate",
    "is_tmux_attach_only",
    "journal_unit_started",
    "placement_problem",
    "read_meminfo",
    "renew_unit",
    "safe_description",
    "scope_unit_of",
    "session_unit_name",
    "set_active",
    "total_ram_bytes",
    "verify_launch",
    "wrap_terminal_argv",
]

logger = logging.getLogger(__name__)

ISOLATION_WARNING = "Sessions are not isolated: one runaway session can take down all of them."

_SLICE = "cpsm.slice"
_UNIT_PREFIX = "cpsm-session-"
# systemd limits unit names to 255 characters; leave room for prefix and suffix.
_MAX_ID_CHARS = 160
_MAX_DESCRIPTION_CHARS = 200
_MIB = 1024**2
_GIB = 1024**3
_MEMORY_FRACTION = 0.40
_SWAP_CEILING = 2 * _GIB
# Used only when physical RAM cannot be read.
_FALLBACK_MEMORY_MAX = 4 * _GIB

_unit_counter = itertools.count(1)

# Run by every wrapped pane command before systemd-run.  tmux moves each new
# pane into a ``tmux-spawn-*.scope`` asynchronously; if that job runs after
# ours it pulls the pane back out of the session scope (seen on tmux 3.4 with
# systemd 256, docs/SESSION-SCOPE-PROBE.md).  So wait until the pane's shell
# has left the tmux server's cgroup.  Bounded at about 2 s for a tmux that
# never moves panes.  It runs under ``sh`` whatever tmux's default-shell is.
_SETTLE_SCRIPT = (
    "read -r a b c s d < /proc/$PPID/stat; n=0; "
    "while [ $n -lt 100 ] && cmp -s /proc/$PPID/cgroup /proc/$s/cgroup; "
    "do sleep 0.02; n=$((n+1)); done"
)
TMUX_SETTLE = f"sh -c {shlex.quote(_SETTLE_SCRIPT)}; "


class ScopeLaunchError(RuntimeError):
    """A session launch did not get its systemd scope."""


# ---------------------------------------------------------------------------
# Caps
# ---------------------------------------------------------------------------


def read_meminfo() -> str:
    """Return the text of ``/proc/meminfo``."""
    return Path("/proc/meminfo").read_text(encoding="ascii", errors="replace")


def total_ram_bytes(meminfo: Callable[[], str] = read_meminfo) -> int | None:
    """Return the size of physical RAM, or None if it cannot be read."""
    try:
        match = re.search(r"^MemTotal:\s+(\d+)\s+kB", meminfo(), re.MULTILINE)
    except OSError as exc:
        logger.warning("Could not read physical RAM size: %s", exc)
        return None
    if match is None or int(match.group(1)) <= 0:
        return None
    return int(match.group(1)) * 1024


@dataclass(frozen=True)
class SessionCaps:
    """Per-session limits in bytes.  ``MemoryHigh`` is deliberately absent."""

    memory_max: int
    memory_swap_max: int

    @classmethod
    def from_meminfo(cls, meminfo: Callable[[], str] = read_meminfo) -> SessionCaps:
        """Return ~40% of physical RAM, with swap ``min(2 GiB, memory_max / 3)``."""
        return cls.configured(None, None, meminfo)

    @classmethod
    def configured(
        cls,
        memory_mb: int | None,
        swap_mb: int | None,
        meminfo: Callable[[], str] = read_meminfo,
    ) -> SessionCaps:
        """Return the caps for the settings' values in MiB, None meaning automatic."""
        if memory_mb is None:
            ram = total_ram_bytes(meminfo)
            memory_max = _FALLBACK_MEMORY_MAX if ram is None else int(ram * _MEMORY_FRACTION)
        else:
            memory_max = memory_mb * _MIB
        swap = min(_SWAP_CEILING, memory_max // 3) if swap_mb is None else swap_mb * _MIB
        return cls(memory_max, swap)


# ---------------------------------------------------------------------------
# Names and descriptions
# ---------------------------------------------------------------------------


def session_unit_name(connection_id: str) -> str:
    """Return ``cpsm-session-<id>-<epoch>-<pid>-<n>`` (without ``.scope``).

    The process id and per-process counter keep names distinct when the same
    connection is launched repeatedly, concurrently or from two CPSM processes
    within one second.
    """
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", connection_id)[:_MAX_ID_CHARS] or "unnamed"
    return f"{_UNIT_PREFIX}{safe}-{int(time.time())}-{os.getpid()}-{next(_unit_counter)}"


def safe_description(text: str) -> str:
    """Make *text* usable as ``--description``.

    Control and line-separator characters become spaces.  ``|`` is replaced
    because tmux pane listings, which include the start command, are split on
    it.  ``\\`` is replaced too: tmux hands the pane command to the user's
    ``default-shell``, and fish treats ``\\'`` and ``\\\\`` as escapes even
    inside the single quotes ``shlex`` produces, so a backslash could break
    out of the quoting.  ``%`` is doubled so it can never be read as a unit
    specifier.
    """
    cleaned = "".join(
        " " if unicodedata.category(ch)[0] in "CZ" else ("/" if ch in "|\\" else ch) for ch in text
    )
    return cleaned[:_MAX_DESCRIPTION_CHARS].replace("%", "%%")


_UNIT_IN_COMMAND_RE = re.compile(
    rf"^{re.escape(TMUX_SETTLE)}exec systemd-run .*?--unit=({_UNIT_PREFIX}[A-Za-z0-9_.-]+)(?=\s)",
    re.DOTALL,
)


def scope_unit_of(command: str) -> str | None:
    """Return the unit name a wrapped pane command asks for, else None."""
    match = _UNIT_IN_COMMAND_RE.match(command)
    return match.group(1) if match else None


def renew_unit(command: str) -> str:
    """Return *command* with a fresh unit name, for running it again.

    A scope that still holds a background process keeps its name, and
    ``systemd-run`` refuses a second unit of the same name.  Unwrapped commands
    are returned unchanged.
    """
    unit = scope_unit_of(command)
    if unit is None:
        return command
    connection_id = unit.removeprefix(_UNIT_PREFIX).rsplit("-", 3)[0]
    return command.replace(f"--unit={unit} ", f"--unit={session_unit_name(connection_id)} ", 1)


# ---------------------------------------------------------------------------
# The wrapper
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScopeIsolation:
    """Builds ``systemd-run --user --scope`` invocations with fixed caps."""

    caps: SessionCaps
    slice_name: str = _SLICE

    def argv(self, unit: str, description: str) -> list[str]:
        """Return the ``systemd-run`` argv up to and including ``--``."""
        return [
            "systemd-run",
            "--user",
            "--scope",
            "--quiet",
            "--collect",
            f"--slice={self.slice_name}",
            f"--unit={unit}",
            "-p",
            f"MemoryMax={self.caps.memory_max}",
            "-p",
            f"MemorySwapMax={self.caps.memory_swap_max}",
            "-p",
            "OOMPolicy=continue",
            f"--description={safe_description(description)}",
            "--",
        ]

    def wrap_command(self, command: str, connection_id: str, detail: str = "") -> str:
        """Return the pane shell command that runs *command* in its own scope."""
        description = f"CPSM session {connection_id}"
        if detail:
            description += f": {detail}"
        argv = self.argv(session_unit_name(connection_id), description)
        return f"{TMUX_SETTLE}exec {shlex.join(argv)} {command}"


# ---------------------------------------------------------------------------
# Startup probe and process-wide state
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IsolationStatus:
    """Outcome of the startup probe."""

    supported: bool  # False on platforms where isolation does not apply
    available: bool
    reason: str = ""

    @property
    def warning(self) -> str | None:
        """The user-facing warning, or None when there is nothing to warn about."""
        return ISOLATION_WARNING if self.supported and not self.available else None


Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]

_active: ScopeIsolation | None = None
# What was activated, before any caps from the settings.
_automatic: ScopeIsolation | None = None


def _platform() -> str:
    return sys.platform


def _run_probe(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=10,
        check=False,
        env=child_env(),
    )


def activate(
    *,
    runner: Runner | None = None,
    meminfo: Callable[[], str] = read_meminfo,
) -> IsolationStatus:
    """Probe ``systemd-run`` and, if it works, wrap every later launch.

    The probe runs ``true`` with the same properties as a real launch, so an
    unsupported property is found here rather than in a user's pane.
    """
    set_active(None)
    if not _platform().startswith("linux"):
        return IsolationStatus(supported=False, available=False)

    isolation = ScopeIsolation(SessionCaps.from_meminfo(meminfo))
    unit = f"cpsm-probe-{os.getpid()}-{next(_unit_counter)}"
    try:
        result = (runner or _run_probe)([*isolation.argv(unit, "CPSM isolation probe"), "true"])
    except (OSError, subprocess.SubprocessError) as exc:
        reason = str(exc)
    else:
        if result.returncode == 0:
            set_active(isolation)
            return IsolationStatus(supported=True, available=True)
        reason = (result.stderr or "").strip() or f"systemd-run exited {result.returncode}"
    logger.warning("%s (%s)", ISOLATION_WARNING, reason)
    return IsolationStatus(supported=True, available=False, reason=reason)


def active_isolation() -> ScopeIsolation | None:
    """Return the isolation applied to launches, or None for unwrapped."""
    return _active


def set_active(isolation: ScopeIsolation | None) -> None:
    """Replace the isolation applied to launches."""
    global _active, _automatic
    _active = _automatic = isolation


def configure_caps(
    memory_mb: int | None,
    swap_mb: int | None,
    meminfo: Callable[[], str] = read_meminfo,
) -> None:
    """Apply the settings' session caps (MiB) to later launches.

    None for a value restores its automatic default.  Does nothing while
    launches are not isolated.
    """
    global _active
    if _automatic is None:
        return
    if memory_mb is None and swap_mb is None:
        _active = _automatic
        return
    caps = SessionCaps.configured(memory_mb, swap_mb, meminfo)
    _active = dataclasses.replace(_automatic, caps=caps)


def deactivate() -> None:
    """Stop wrapping launches."""
    set_active(None)


# ---------------------------------------------------------------------------
# External terminals
# ---------------------------------------------------------------------------


def is_tmux_attach_only(argv: list[str]) -> bool:
    """True when *argv* only attaches a tmux client, so runs no workload."""
    if not argv or Path(argv[0]).name != "tmux" or ";" in argv:
        return False
    rest = argv[1:]
    while len(rest) >= 2 and rest[0] in ("-S", "-L"):
        rest = rest[2:]
    return bool(rest) and rest[0] in ("attach", "attach-session")


def wrap_terminal_argv(argv: list[str], title: str) -> list[str]:
    """Return the argv an external terminal should run.

    Workloads get their own scope; a plain tmux attach is left alone because
    the session it shows already has one.

    Gap: a ``systemd-run`` failure inside an external terminal is not detected.
    The process CPSM starts is the terminal emulator, whose exit status does not
    carry that of the command it runs (``gnome-terminal`` exits at once
    whatever happens), and there is no placement check.  Only the startup probe
    covers this path.  The one wrapped use today is the Remote Control sign-in
    ``ssh``, where the error shows in the terminal, if it stays open.
    """
    isolation = _active
    if isolation is None or is_tmux_attach_only(argv):
        return argv
    # "_" cannot occur in a connection id, so this is never taken for a session.
    return [*isolation.argv(session_unit_name("_terminal"), f"CPSM terminal: {title}"), *argv]


# ---------------------------------------------------------------------------
# Launch verification
# ---------------------------------------------------------------------------

# What systemd-run (or the shell looking for it) prints when no scope was made.
_FAILURE_RE = re.compile(
    r"^.*(?:Failed to (?:start transient|connect to|create bus|set unit propert|parse)"
    r"|Unknown assignment|systemd-run: (?:command )?not found).*$",
    re.MULTILINE,
)


def read_pid_cgroup(pid: int, proc_root: Path = Path("/proc")) -> str:
    """Return the contents of ``/proc/<pid>/cgroup``, or "" if unreadable."""
    # A plain string path: this runs for every pane on every poll, and pathlib
    # interns each new component.
    try:
        with open(f"{proc_root}/{pid}/cgroup", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


# systemd's MESSAGE_ID for "unit started".
_UNIT_STARTED_MESSAGE_ID = "39f53479d3a045ac8e11786248231fbf"


def journal_unit_started(
    unit: str, *, attempts: int = 20, sleep: Callable[[float], None] = time.sleep
) -> bool:
    """True if the user journal records that ``<unit>.scope`` was started.

    A collected scope leaves nothing else behind, so this is how a command that
    ran and exited at once is told from a ``systemd-run`` that never ran it.
    Retries for about a second because the journal is written asynchronously.
    Where the user cannot read their journal this is False, and a command that
    exits non-zero at once is then reported as a failed launch.
    """
    argv = [
        "journalctl",
        "--user",
        "--quiet",
        "--output=cat",
        f"USER_UNIT={unit}.scope",
        f"MESSAGE_ID={_UNIT_STARTED_MESSAGE_ID}",
    ]
    for attempt in range(attempts):
        if attempt:
            sleep(0.05)
        try:
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=5,
                check=False,
                env=child_env(),
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if result.stdout.strip():
            return True
    return False


# How long after a launch the placement is checked again.  Longer than the wait
# in TMUX_SETTLE can run.
PLACEMENT_RECHECK_S = 3.0


def placement_problem(
    unit: str,
    pid: int,
    state: tuple[int | None, bool, int | None] | None,
    read_cgroup: Callable[[int], str] = read_pid_cgroup,
) -> str | None:
    """Describe how the launched pane has left its scope, or None.

    A pane that is gone, dead or respawned since (another pid), or whose cgroup
    cannot be read, is not a finding.
    """
    if state is None or state[1] or state[0] != pid:
        return None
    cgroup = read_cgroup(pid).strip()
    if not cgroup or cgroup.endswith(f"/{unit}.scope"):
        return None
    return (
        f"Session is not in {unit}.scope and is not capped by it "
        f"(it is in {cgroup.rsplit('/', 1)[-1]})"
    )


def verify_launch(
    unit: str,
    *,
    pane_state: Callable[[], tuple[int | None, bool, int | None] | None],
    capture: Callable[[], str],
    read_cgroup: Callable[[int], str] = read_pid_cgroup,
    unit_started: Callable[[str], bool] = journal_unit_started,
    timeout_s: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int | None:
    """Wait until the pane runs inside ``<unit>.scope`` or has ended.

    *pane_state* returns ``(pid, dead, exit_status)``, or None once the pane is
    gone.  Returns the pid of a pane still running, or None for a command that
    ran in its scope and has already exited.

    A launch failed when the pane ended without ever being seen in the scope,
    its exit status is not 0 (``systemd-run`` never fails with 0), and the
    scope was never started.  That raises :class:`ScopeLaunchError`; the pane
    text only supplies the message.  On timeout the launch is only logged: the
    pane is alive and nothing says it failed.
    """
    deadline = clock() + timeout_s
    while True:
        state = pane_state()
        if state is None:
            if unit_started(unit):
                return None
            raise ScopeLaunchError(f"The pane closed and {unit}.scope was never started")
        pid, dead, status = state
        if pid is not None and read_cgroup(pid).rstrip().endswith(f"/{unit}.scope"):
            return None if dead else pid
        if dead:
            if status == 0 or unit_started(unit):
                return None
            match = _FAILURE_RE.search(capture())
            if match:
                reason = match.group(0).strip()
            else:
                reason = "the command was killed" if status is None else f"exit status {status}"
            raise ScopeLaunchError(f"Session did not start in {unit}.scope: {reason}")
        if clock() >= deadline:
            logger.warning("Could not confirm the pane is in %s.scope", unit)
            return pid
        sleep(0.02)
