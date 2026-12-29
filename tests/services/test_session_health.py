# -*- coding: utf-8 -*-
"""OOM kills and misplaced panes, from a fake process tree, cgroup tree and journal."""

from __future__ import annotations

import dataclasses
import json
import re
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cpsm.platform import oom_journal
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.session_health import OomEvent, SessionHealth
from cpsm.services.session_service import SessionService
from cpsm.workers.status_poller import PaneState, PaneStatus

_UNIT = "cpsm-session-web-1000-7-1"


def _command(conn: str = "web", unit: str | None = _UNIT, suffix: str = "aaaaaaaa") -> str:
    wrap = f"exec systemd-run --user --scope --unit={unit} -- " if unit else ""
    return f"{wrap}bash /nowhere/cpsm-launcher-{conn}-{suffix}.sh"


def _status(
    *,
    pane_id: str = "%1",
    pid: int | None = 500,
    command: str | None = None,
    state: PaneState = PaneState.CONNECTED,
    exit_code: int | None = None,
    window: int = 0,
) -> PaneStatus:
    return PaneStatus(
        pane_id=pane_id,
        session="cpsm-web",
        state=state,
        last_seen=datetime.now(tz=UTC),
        exit_code=exit_code,
        last_output_tail=None,
        window_index=window,
        pane_index=0,
        current_command="bash",
        start_command=_command() if command is None else command,
        pid=pid,
    )


class _System:
    """A fake process tree, cgroup tree, journal and clock."""

    def __init__(self, tmp: Path) -> None:
        self.proc = tmp / "processes"
        self.cgroup = tmp / "cgroups"
        self.events: list[OomEvent] = []
        self.queries: list[float] = []
        self.now = 1000.0
        self.isolated = True
        self.health = self.restarted()

    def restarted(self) -> SessionHealth:
        """A new tracker over the same system, as after a CPSM restart."""
        return SessionHealth(
            isolated=lambda: self.isolated,
            proc_root=self.proc,
            cgroup_root=self.cgroup,
            journal=self._journal,
            clock=lambda: self.now,
        )

    def _journal(self, since: float) -> list[OomEvent]:
        self.queries.append(since)
        return [e for e in self.events if e.time >= since]

    def place(self, pid: int, unit: str = _UNIT, leaf: str | None = None) -> None:
        path = f"user.slice/cpsm.slice/{leaf or unit + '.scope'}"
        (self.proc / str(pid)).mkdir(parents=True, exist_ok=True)
        (self.proc / str(pid) / "cgroup").write_text(f"0::/{path}\n")
        (self.cgroup / path).mkdir(parents=True, exist_ok=True)

    def oom_kills(self, count: int, unit: str = _UNIT) -> None:
        path = self.cgroup / "user.slice" / "cpsm.slice" / f"{unit}.scope" / "memory.events"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"low 0\nhigh 0\nmax 3\noom {count}\noom_kill {count}\n")

    def poll(self, *statuses: PaneStatus) -> list[PaneStatus]:
        out = self.health.annotate(list(statuses))
        self.now += 3
        return out


@pytest.fixture
def system(tmp_path: Path) -> _System:
    return _System(tmp_path)


def test_a_kill_inside_a_running_session_is_reported(system: _System) -> None:
    system.place(500)
    system.oom_kills(0)
    system.poll(_status())
    assert system.health.cause("web") is None

    system.oom_kills(1)
    system.poll(_status())

    cause = system.health.cause("web")
    assert cause is not None and cause.unit == _UNIT and not cause.from_exit_status


def test_a_session_ended_by_an_oom_kill_is_found_in_the_journal(system: _System) -> None:
    """The scope, and its counter, are gone before any poll can look."""
    system.poll()
    system.events.append(OomEvent(_UNIT, system.now - 1))
    system.now += 60

    system.poll()

    cause = system.health.cause("web")
    assert cause is not None and cause.unit == _UNIT


def test_the_journal_is_asked_again_after_a_pane_disappears(system: _System) -> None:
    """The line may be written after the pane is already gone."""
    system.place(500)
    system.poll(_status())
    system.poll(_status(state=PaneState.UNKNOWN, pid=None))
    system.events.append(OomEvent(_UNIT, system.now - 3))

    system.poll()

    assert system.health.cause("web") is not None


def test_the_journal_is_not_asked_on_every_quiet_poll(system: _System) -> None:
    system.place(500)
    for _ in range(100):  # 300 s of nothing happening
        system.poll(_status())

    assert len(system.queries) <= 15


def test_exit_status_137_of_a_dead_pane_is_reported(system: _System) -> None:
    """A remote session leaves no local counter or journal line."""
    system.poll(_status(state=PaneState.ERROR, exit_code=137))

    cause = system.health.cause("web")
    assert cause is not None and cause.from_exit_status


@pytest.mark.parametrize("code", [0, 1, 143, None])
def test_other_exit_statuses_are_not_an_oom_kill(system: _System, code: int | None) -> None:
    system.poll(_status(state=PaneState.ERROR, exit_code=code))

    assert system.health.cause("web") is None


@pytest.mark.parametrize("window", [0, 2])
@pytest.mark.parametrize("source", ["journal", "counter", "exit-status"])
def test_the_cause_survives_the_reaper_and_the_pane(
    system: _System, window: int, source: str
) -> None:
    system.place(500)
    system.poll(_status(window=window))
    if source == "counter":
        system.oom_kills(1)
        system.poll(_status(window=window))
    dead = _status(
        state=PaneState.ERROR,
        exit_code=137 if source == "exit-status" else 1,
        window=window,
        pid=None,
    )
    snapshot = system.poll(dead)
    backend = MagicMock()
    backend.is_legacy.return_value = False
    service = SessionService(MagicMock(), backend, MagicMock(), MagicMock())

    assert service.cleanup_dead_panes(snapshot) == 1
    backend.kill_pane.assert_called_once_with("%1")
    if source == "journal":
        system.events.append(OomEvent(_UNIT, system.now - 2))
    system.poll(_status(state=PaneState.UNKNOWN, pid=None, window=window))
    for _ in range(5):
        system.poll()

    assert system.health.cause("web") is not None


def test_a_successful_launch_clears_the_cause_for_good(system: _System) -> None:
    system.place(500)
    system.oom_kills(1)
    system.events.append(OomEvent(_UNIT, system.now - 1))
    system.poll(_status())
    assert system.health.cause("web") is not None

    fresh = "cpsm-session-web-1100-7-2"
    system.health.note_launch(_command(unit=fresh, suffix="bbbbbbbb"), system.now)
    assert system.health.cause("web") is None

    system.place(600, fresh)
    new = _status(pane_id="%2", pid=600, command=_command(unit=fresh, suffix="bbbbbbbb"))
    # The old pane, its counter and its journal line are all still there.
    for _ in range(20):
        system.poll(_status(), new)
    assert system.health.cause("web") is None

    system.oom_kills(2)  # a further kill in the old scope is news
    system.poll(_status(), new)
    assert system.health.cause("web") is not None


def test_a_dead_pane_seen_before_the_launch_does_not_come_back(system: _System) -> None:
    dead = _status(state=PaneState.ERROR, exit_code=137)
    system.poll(dead)
    system.health.note_launch(_command(suffix="bbbbbbbb", unit=None), system.now)

    system.poll(dead)

    assert system.health.cause("web") is None


def test_a_launch_by_another_process_clears_the_cause(system: _System) -> None:
    system.poll(_status(state=PaneState.ERROR, exit_code=137))
    system.now += 10
    fresh = f"cpsm-session-web-{int(system.now)}-9-1"
    system.place(600, fresh)

    system.poll(_status(pane_id="%2", pid=600, command=_command(unit=fresh, suffix="cccccccc")))

    assert system.health.cause("web") is None


def test_placeholder_launches_clear_nothing(system: _System) -> None:
    system.poll(_status(state=PaneState.ERROR, exit_code=137))

    system.health.note_launch("bash /nowhere/cpsm-launcher-placeholder-web-aaaaaaaa.sh", system.now)

    assert system.health.cause("web") is not None


def test_a_pane_outside_its_scope_is_flagged_after_the_settle_time(system: _System) -> None:
    system.place(500, leaf="app-cpsm-1.scope")

    first = system.poll(_status())
    later = system.poll(_status())

    assert [s.unisolated for s in first] == [False]  # tmux may still be moving it
    assert [s.unisolated for s in later] == [True]

    system.place(500)
    assert [s.unisolated for s in system.poll(_status())] == [False]


@pytest.mark.parametrize("why", ["not-isolating", "no-cgroup", "placeholder", "not-cpsm"])
def test_panes_that_are_not_flagged(system: _System, why: str) -> None:
    if why != "no-cgroup":
        system.place(500, leaf="app-cpsm-1.scope")
    system.isolated = why != "not-isolating"
    command = {
        "placeholder": "bash /nowhere/cpsm-launcher-placeholder-v-aaaaaaaa.sh",
        "not-cpsm": "bash",
    }.get(why)

    statuses = [system.poll(_status(command=command))[0] for _ in range(3)]

    assert not any(s.unisolated for s in statuses)


def test_the_tracker_does_not_grow_with_churn(system: _System) -> None:
    for n in range(300):
        unit = f"cpsm-session-web-{1000 + n}-7-{n}"
        system.place(1000 + n, unit)
        system.oom_kills(1, unit)
        system.events.append(OomEvent(unit, system.now))
        system.poll(_status(pane_id=f"%{n}", pid=1000 + n, command=_command(unit=unit)))

    assert system.health.tracked() < 100


def test_cause_can_be_read_while_another_thread_annotates(system: _System) -> None:
    system.place(500)
    stop = threading.Event()
    errors: list[Exception] = []

    def _read() -> None:
        try:
            while not stop.is_set():
                system.health.cause("web")
                system.health.note_launch(_command(), system.now)
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=_read)
    thread.start()
    try:
        for n in range(200):
            system.oom_kills(n)
            system.poll(_status())
    finally:
        stop.set()
        thread.join()

    assert errors == []


def test_the_poller_annotates_with_the_pane_pid(system: _System) -> None:
    from cpsm.platform.base import Pane
    from cpsm.workers.status_poller import StatusPoller

    pane = Pane(
        id="%1",
        session="cpsm-web",
        window_index=0,
        pane_index=0,
        pid=500,
        dead=False,
        current_command="bash",
        width=80,
        height=24,
        start_command=_command(),
    )
    backend = MagicMock()
    backend.list_panes.return_value = [pane]
    backend.list_sessions.return_value = []
    system.place(500)
    system.oom_kills(1)
    poller = StatusPoller(backend, interval_ms=100, health=system.health)
    seen: list[list[PaneStatus]] = []

    def _done(statuses: list[PaneStatus]) -> None:
        seen.append(statuses)
        poller.stop()

    poller.poll_complete.connect(_done)
    poller.run()

    assert seen[0][0].pid == 500 and system.health.cause("web") is not None


def test_a_failing_health_check_does_not_stop_the_poll() -> None:
    from cpsm.workers.status_poller import StatusPoller

    backend = MagicMock()
    backend.list_panes.return_value = []
    backend.list_sessions.return_value = []
    health = MagicMock()
    health.annotate.side_effect = RuntimeError("boom")
    poller = StatusPoller(backend, interval_ms=100, health=health)
    seen: list[object] = []

    def _done(statuses: object) -> None:
        seen.append(statuses)
        poller.stop()

    poller.poll_complete.connect(_done)
    poller.run()

    assert seen == [[]]


@pytest.mark.parametrize("unit", [_UNIT, None], ids=["wrapped", "unwrapped"])
def test_a_respawn_tells_the_listener(unit: str | None) -> None:
    runner = MagicMock()
    runner.run.return_value = subprocess.CompletedProcess([], 0, "tmux 3.4", "")
    cgroup = f"0::/cpsm.slice/{unit}.scope"
    backend = TmuxBackend(socket_name="s", runner=runner, cgroup_reader=lambda pid: cgroup)
    backend._pane_state = lambda pane_id: (500, False, None)  # type: ignore[method-assign]
    launched: list[str] = []
    backend.launch_listener = lambda command, started_at: launched.append(command)

    backend.respawn_pane("%1", _command(unit=unit))

    assert launched == [_command(unit=unit)]


def test_a_failed_respawn_tells_nobody() -> None:
    runner = MagicMock()
    runner.run.return_value = subprocess.CompletedProcess([], 0, "tmux 3.4", "")
    backend = TmuxBackend(socket_name="s", runner=runner)
    launched: list[str] = []
    backend.launch_listener = lambda command, started_at: launched.append(command)
    runner.run.side_effect = subprocess.CalledProcessError(1, ["tmux"], "", "no pane")

    with pytest.raises(subprocess.CalledProcessError):
        backend.respawn_pane("%1", _command(unit=None))

    assert launched == []


def test_the_journal_query_and_its_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = "\n".join(
        [
            '{"USER_UNIT":"cpsm-session-web-1-2-3.scope","__REALTIME_TIMESTAMP":"5000000"}',
            "not json",
            '{"USER_UNIT":"other.service","__REALTIME_TIMESTAMP":"6000000"}',
            '{"__REALTIME_TIMESTAMP":"7000000"}',
        ]
    )
    calls: list[list[str]] = []

    def _run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, lines, "")

    monkeypatch.setattr(oom_journal.subprocess, "run", _run)

    assert oom_journal.read_oom_events(4.0) == [OomEvent("cpsm-session-web-1-2-3", 5.0)]
    (argv,) = calls
    assert argv[:2] == ["journalctl", "--user"] and "--since=@4.000000" in argv
    assert "MESSAGE_ID=fe6faa94e7774663a0da52717891d8ef" in argv
    assert "MESSAGE_ID=d989611b15e44c9dbf31e3c81256e4ed" in argv


@pytest.mark.parametrize("failure", ["missing", "exit"])
def test_an_unreadable_journal_is_no_events(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    def _run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if failure == "missing":
            raise FileNotFoundError("journalctl")
        return subprocess.CompletedProcess(argv, 1, "", "no access")

    monkeypatch.setattr(oom_journal.subprocess, "run", _run)

    assert oom_journal.read_oom_events(0.0) == []


@pytest.mark.parametrize(
    "leaf",
    ["tmux-spawn-0000.scope", "cpsm-session-legacy-500.scope"],
    ids=["left-by-tmux", "moved"],
)
def test_a_pre_upgrade_pane_is_marked_and_never_flagged(
    system: _System, leaf: str, caplog: pytest.LogCaptureFixture
) -> None:
    system.place(500, leaf=leaf)
    pane = _status(pane_id="%1~0", command=_command(unit=None))

    for _ in range(4):
        (seen,) = system.poll(pane)

    assert seen.pre_upgrade and not seen.unisolated
    assert caplog.text.count("started before upgrade") == 1


def test_a_dedicated_pane_outside_its_scope_is_not_pre_upgrade(
    system: _System, caplog: pytest.LogCaptureFixture
) -> None:
    system.place(500, leaf="tmux-spawn-0000.scope")

    for _ in range(4):
        (seen,) = system.poll(_status())

    assert seen.unisolated and not seen.pre_upgrade
    assert caplog.text.count("not in its session scope") == 1


def test_a_dismissed_warning_stays_gone_until_another_kill(system: _System) -> None:
    system.place(500)
    system.oom_kills(1)
    system.events.append(OomEvent(_UNIT, system.now - 0.5))
    system.poll(_status())
    assert system.health.cause("web") is not None

    system.health.dismiss("web")
    system.poll(_status())
    system.now += 60
    system.poll(_status())
    assert system.health.cause("web") is None

    system.oom_kills(2)
    system.poll(_status())
    assert system.health.cause("web") is not None


def _as_tmux_reports(command: str) -> str:
    """Quote *command* as tmux 3.4 reports these test commands.

    Only an imitation: it escapes every backslash, quote and ``$``, while tmux
    leaves some ``$`` alone (as in ``$((``).  Do not rely on it for those.
    """
    escaped = re.sub(r'([\\"$])', r"\\\1", command)
    return f'"{escaped}"'


def test_the_same_command_launched_again_can_be_killed_again(system: _System) -> None:
    command = f"echo '\"$HOME\"' ; {_command(unit=None)}"
    dead = _status(state=PaneState.ERROR, exit_code=137, command=_as_tmux_reports(command))
    system.poll(dead)
    assert system.health.cause("web") is not None

    system.health.note_launch(command, system.now)
    system.now += 10
    system.poll(dead)  # the new run died the same way

    assert system.health.cause("web") is not None


def test_a_restart_forgets_ended_sessions_and_brings_back_live_warnings(
    system: _System,
) -> None:
    """What README and SPEC say: the state is held in memory only."""
    system.place(500)
    system.oom_kills(1)
    system.events.append(OomEvent("cpsm-session-gone-1-2-3", system.now - 0.5))
    system.poll(_status())
    system.health.dismiss("web")
    assert system.health.cause("gone") is not None and system.health.cause("web") is None

    system.now += 60
    system.health = system.restarted()
    system.poll(_status())

    assert system.health.cause("gone") is None  # its journal line is older
    assert system.health.cause("web") is not None  # the counter is still above zero


@pytest.mark.parametrize(
    "forged",
    [
        {"_TRANSPORT": "syslog"},
        {"_SYSTEMD_USER_UNIT": "app-something.scope"},
        {"_COMM": "python3"},
    ],
    ids=["transport", "unit", "program"],
)
def test_only_the_user_managers_own_journal_entries_count(
    monkeypatch: pytest.MonkeyPatch, forged: dict[str, str]
) -> None:
    """A stand-in journalctl that matches fields as the real one does."""
    genuine = {
        "MESSAGE_ID": "fe6faa94e7774663a0da52717891d8ef",
        "_TRANSPORT": "journal",
        "_SYSTEMD_USER_UNIT": "init.scope",
        "_COMM": "systemd",
        "USER_UNIT": "cpsm-session-web-1-2-3.scope",
        "__REALTIME_TIMESTAMP": "5000000",
    }
    entries = [genuine, {**genuine, **forged, "USER_UNIT": "cpsm-session-bad-1-2-3.scope"}]

    def _journalctl(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        wanted: dict[str, set[str]] = {}
        for arg in argv[1:]:
            if not arg.startswith("-"):
                field, _, value = arg.partition("=")
                wanted.setdefault(field, set()).add(value)
        lines = [json.dumps(e) for e in entries if all(e.get(f) in v for f, v in wanted.items())]
        return subprocess.CompletedProcess(argv, 0, "\n".join(lines), "")

    monkeypatch.setattr(oom_journal.subprocess, "run", _journalctl)

    assert oom_journal.read_oom_events(0.0) == [OomEvent("cpsm-session-web-1-2-3", 5.0)]


@pytest.mark.parametrize("unit", [_UNIT, None], ids=["scoped", "unwrapped"])
def test_a_status_that_arrives_late_is_still_read(system: _System, unit: str | None) -> None:
    """tmux may show a pane dead before it has reaped it: no status yet."""
    command = _command(unit=unit)
    system.poll(_status(state=PaneState.ERROR, exit_code=None, command=command))
    assert system.health.cause("web") is None

    system.poll(_status(state=PaneState.ERROR, exit_code=137, command=command))

    assert system.health.cause("web") is not None


def test_a_pane_that_stays_unreaped_does_not_keep_the_journal_busy(system: _System) -> None:
    for _ in range(100):
        system.poll(_status(state=PaneState.ERROR, exit_code=None))

    assert len(system.queries) <= 20


def test_a_dismissed_warning_stays_gone_on_a_listed_dead_pane(system: _System) -> None:
    """A dead pane on a legacy server is never reaped, so it is seen again."""
    command = _as_tmux_reports(_command(unit=None))
    dead = _status(pane_id="%1~0", state=PaneState.ERROR, exit_code=137, command=command)
    system.poll(dead)
    assert system.health.cause("web") is not None

    system.health.dismiss("web")
    system.now += 10
    for _ in range(3):
        system.poll(dead)

    assert system.health.cause("web") is None


def test_ended_panes_that_share_one_command_do_not_pile_up(system: _System) -> None:
    command = _command(unit=None)
    for number in range(50):
        system.poll(
            _status(pane_id=f"%{number}", state=PaneState.ERROR, exit_code=1, command=command)
        )

    assert len(system.health._ended) == 1


# ---------------------------------------------------------------------------
# Sessions run as another user (R4)
# ---------------------------------------------------------------------------


def _run_as(value: str) -> PaneStatus:
    return dataclasses.replace(_status(), run_as=value)


def _target_kills(system: _System, count: int, unit: str) -> None:
    path = system.cgroup / (f"user.slice/user-4242.slice/user@4242.service/cpsm.slice/{unit}.scope")
    path.mkdir(parents=True, exist_ok=True)
    (path / "memory.events").write_text(f"oom_kill {count}\n")


def test_a_session_charged_to_the_launching_user_is_marked(system: _System) -> None:
    system.place(500)

    (seen,) = system.poll(_run_as("500:launching"))

    assert seen.charged_to_launcher and not seen.unisolated


@pytest.mark.parametrize(
    "value",
    ["", "499:launching", "500:elsewhere", "launching", "9" * 5000 + ":launching"],
    ids=["empty", "other-pid", "unknown", "no-pid", "over-long-pid"],
)
def test_a_note_that_is_not_this_launchers_is_ignored(system: _System, value: str) -> None:
    system.place(500)

    (seen,) = system.poll(_run_as(value))

    assert not seen.charged_to_launcher


def test_a_kill_in_the_target_users_scope_is_reported(system: _System) -> None:
    unit = "cpsm-session-web-1000-500-1"
    system.place(500)
    _target_kills(system, 0, unit)
    note = f"500:4242:{unit}"
    (seen,) = system.poll(_run_as(note))
    assert system.health.cause("web") is None and not seen.charged_to_launcher

    _target_kills(system, 1, unit)
    system.poll(_run_as(note))

    cause = system.health.cause("web")
    assert cause is not None and cause.unit == unit


def test_a_unit_with_a_slash_reads_nothing(system: _System) -> None:
    system.place(500)
    real = "cpsm-session-web-1-2-3"
    _target_kills(system, 3, real)
    slice_dir = system.cgroup / "user.slice/user-4242.slice/user@4242.service/cpsm.slice"
    # With this directory, "cpsm-session-x/../<real>" is a path to the counter.
    (slice_dir / "cpsm-session-x").mkdir()
    unit = f"cpsm-session-x/../{real}"
    assert (slice_dir / f"{unit}.scope" / "memory.events").is_file()

    system.poll(_run_as(f"500:4242:{unit}"))

    assert system.health.cause("web") is None


def test_an_over_long_uid_is_ignored(system: _System) -> None:
    unit = "cpsm-session-web-1-2-3"
    uid = "4" * 11
    system.place(500)
    path = system.cgroup / f"user.slice/user-{uid}.slice/user@{uid}.service/cpsm.slice"
    (path / f"{unit}.scope").mkdir(parents=True)
    (path / f"{unit}.scope" / "memory.events").write_text("oom_kill 3\n")

    system.poll(_run_as(f"500:{uid}:{unit}"))

    assert system.health.cause("web") is None


@pytest.mark.parametrize(
    "note", ["500:4242:cpsm-session-../../x", "500:x:cpsm-session-web-1-2-3", "500:4242:init"]
)
def test_a_note_cannot_point_the_reader_elsewhere(system: _System, note: str) -> None:
    system.place(500)
    _target_kills(system, 3, "cpsm-session-web-1-2-3")

    system.poll(_run_as(note))

    assert system.health.cause("web") is None
