# -*- coding: utf-8 -*-
"""Server start argv, socket selection, memory alert and window qualification."""

from __future__ import annotations

import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cpsm import cli
from cpsm.data.schema import CpsmDocument, Group, Pane, Viewport
from cpsm.platform import legacy_scope, scope_isolation, tmux_server
from cpsm.platform.legacy_scope import ProcessView, move_server_out_of_gui_scope, plan_moves
from cpsm.platform.process_runner import ProcessRunner
from cpsm.platform.routing_backend import RoutingTmuxBackend, create_tmux_backend, socket_file
from cpsm.platform.scope_isolation import ScopeIsolation, SessionCaps
from cpsm.platform.tmux_backend import _MARKER, ServerQueryError, TmuxBackend
from cpsm.services.session_service import SessionService
from cpsm.workers.status_poller import PaneState
from tests.ui.test_screen_map_gestures import (
    _make_controller,
    _make_layout,
    _make_pane,
    _make_viewport,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="tmux sockets")


def _done(out: str = "", code: int = 0, err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, out, err)


def test_server_environment_replaces_the_managers_socket_directory() -> None:
    env = {"PATH": "/bin", "HOME": "/h", "SECRET_TOKEN": "x"}

    argv = tmux_server.server_start_argv("s", "/usr/bin/tmux", env)

    assert [a for a in argv if a.startswith("--setenv=")] == [
        "--setenv=PATH=/bin",
        "--setenv=HOME=/h",
        "--setenv=TMUX_TMPDIR=",
    ]
    assert "--unit=cpsm-tmux-s" in argv and "--collect" in argv


def test_start_is_retried_while_the_unit_name_is_taken() -> None:
    runner = MagicMock()
    runner.run.side_effect = [
        _done(code=1),  # no server
        _done(code=1, err="Unit cpsm-tmux-s.service was already loaded"),
        _done(),  # the other process's server now answers
    ]
    slept: list[float] = []

    tmux_server.ensure_server("s", tmux_binary="tmux", runner=runner, sleep=slept.append)

    assert slept == [0.1]
    assert runner.run.call_count == 3


def test_a_server_that_cannot_be_started_is_an_error() -> None:
    runner = MagicMock()
    runner.run.return_value = _done(code=1, err="no bus")
    now = [0.0]

    def _sleep(seconds: float) -> None:
        now[0] += 1.0

    with pytest.raises(tmux_server.ServerStartError, match="no bus"):
        tmux_server.ensure_server(
            "s", tmux_binary="tmux", runner=runner, clock=lambda: now[0], sleep=_sleep
        )


@pytest.mark.parametrize(
    ("memory", "alerted"), [("5000000", False), ("70000000", True), ("[not set]", False)]
)
def test_server_memory_alert(memory: str, alerted: bool) -> None:
    runner = MagicMock()
    runner.run.side_effect = lambda argv, **kw: _done(
        "tmux 3.4" if argv[-1] == "-V" else f"{memory}\n"
    )
    now = [100.0]
    backend = TmuxBackend(socket_name="s", dedicated=True, runner=runner, clock=lambda: now[0])
    scope_isolation.set_active(ScopeIsolation(SessionCaps(1, 0)))

    def looked() -> list[str]:
        backend.check_server_memory()  # the poller thread's part
        return backend.displaced_panes()  # the GUI thread's part

    problems = looked()

    assert bool(problems) is alerted
    assert looked() == []  # not looked at again so soon
    now[0] += 61
    assert bool(looked()) is alerted


def _systemctl_calls(runner: MagicMock) -> int:
    return sum(call.args[0][0] == "systemctl" for call in runner.run.call_args_list)


@pytest.mark.parametrize("wait", [False, True])
def test_only_a_waiting_caller_runs_systemctl_for_the_server_memory(wait: bool) -> None:
    """The GUI never waits; the CLI does, and has no poller to look for it."""
    runner = MagicMock()
    runner.run.side_effect = lambda argv, **kw: _done(
        "tmux 3.4" if argv[-1] == "-V" else f"{100 * 1024**2}\n"
    )
    backend = TmuxBackend(socket_name="s", dedicated=True, runner=runner)
    scope_isolation.set_active(ScopeIsolation(SessionCaps(1, 0)))

    problems = backend.displaced_panes(wait=wait)

    assert bool(problems) is wait
    assert _systemctl_calls(runner) == int(wait)


def test_the_poller_thread_looks_at_the_server_memory(qapp) -> None:
    import threading

    from cpsm.workers.status_poller import StatusPoller

    seen: list[threading.Thread] = []
    backend = MagicMock()
    backend.list_panes.return_value = []
    backend.list_sessions.return_value = []
    poller = StatusPoller(backend, interval_ms=10)
    backend.check_server_memory.side_effect = lambda: (
        seen.append(threading.current_thread()),
        poller.stop(),
    )

    poller.start()
    stopped = poller.wait(3000)
    poller.stop()
    assert poller.wait(5000)

    assert stopped and seen[0] is not threading.main_thread()


@pytest.mark.parametrize("current", ["", "other", "default", "dedicated"])
def test_backend_covers_the_default_socket_and_a_custom_current_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, current: str
) -> None:
    dedicated = tmux_server.DEDICATED_SOCKET
    paths = {
        "other": tmp_path / "other",
        "default": socket_file("default"),
        "dedicated": socket_file(dedicated),
    }
    if current:
        monkeypatch.setenv("TMUX", f"{paths[current]},123,0")

    backend = create_tmux_backend()

    assert isinstance(backend, RoutingTmuxBackend)
    assert backend.primary.attach_argv("a")[:3] == ["tmux", "-L", dedicated]
    legacy = [b.attach_argv("a")[1:3] for _i, b in backend.live_legacy()]
    extra = [["-S", str(paths["other"])]] if current == "other" else []
    assert legacy == [["-L", "default"], *extra]


@pytest.mark.parametrize(
    ("running", "first", "second"),
    [
        (["cpsm-group-two-mon-0"], "cpsm-group-two-mon-0:0", "cpsm-group-two-mon-0:right"),
        ([], "left", "right"),
    ],
)
def test_layout_windows_are_named_with_their_session(
    running: list[str], first: str, second: str
) -> None:
    viewports = [
        Viewport(
            id=name,
            tmux_window_name=name,
            geometry_pct={"x": x, "y": 0, "w": 50, "h": 100},
            panes=[Pane(connection_id=f"conn-{name}")],
        )
        for x, name in ((0, "left"), (50, "right"))
    ]
    layout = _make_layout(viewports=viewports)
    controller, backend = _make_controller(layout=layout)
    controller.set_document(
        CpsmDocument(
            groups=[
                Group(id=i, name=i, members=[], default_layout_id=layout.id) for i in ("one", "two")
            ]
        )
    )
    backend.list_sessions.return_value = []
    for name in running:
        session = MagicMock()
        session.name = name
        backend.list_sessions.return_value.append(session)

    controller.on_kill_pane("conn-left")
    controller.on_kill_pane("conn-right")

    targets = [
        call.kwargs["window_target"] for call in controller._layout.apply_change.call_args_list
    ]
    assert targets == [first, second]


@pytest.mark.parametrize("same", [True, False])
def test_a_pane_is_not_broken_out_when_it_cannot_reach_the_destination(same: bool) -> None:
    viewports = [
        Viewport(
            id=name,
            geometry_pct={"x": x, "y": 0, "w": 50, "h": 100},
            panes=[Pane(connection_id=name)],
        )
        for x, name in ((0, "src"), (50, "dst"))
    ]
    controller, backend = _make_controller(layout=_make_layout(viewports=viewports))
    backend.same_server.return_value = same

    controller.on_drop_pane("src", "dst", "center", 0)

    assert backend.break_pane.called is same
    assert backend.move_pane.called is same


_GUI = "0::/user.slice/app.slice/app-gnome-cpsm-42.scope\n"
_TERMINAL = "0::/user.slice/app.slice/vte-spawn-abc.scope\n"
_ELSEWHERE = "0::/user.slice/app.slice/other.scope\n"
_UNLISTED = "0::/user.slice/app.slice/unlisted.scope\n"
_OWN_UNLISTED = "0::/user.slice/app.slice/own.scope\n"


_PARENTS = {10: 1, 20: 10, 21: 20, 30: 10, 40: 1, 900: 1, 901: 900}


def _view(
    cgroups: dict[int, str],
    *,
    uids: dict[int, int] | None = None,
    own: int = 900,
    now: dict[int, tuple[int, int]] | None = None,
    parents: dict[int, int] = _PARENTS,
) -> ProcessView:
    # server 10; panes 20 and 30; 21 runs under pane 20; CPSM is 900 with child 901.
    # *now* is what a pid turns out to be after the table was read.
    table = {pid: (parent, 1000 + pid) for pid, parent in parents.items()}
    return ProcessView(
        processes=lambda: table,
        identity=lambda pid: {**table, **(now or {})}.get(pid),
        uid=lambda pid: (uids or {}).get(pid, os.getuid()),
        cgroup=lambda pid: cgroups.get(pid, _OWN_UNLISTED if pid == own else _UNLISTED),
        own_pid=lambda: own,
    )


def _pids(moves: list[tuple[str, list[int]]]) -> list[list[int]]:
    return [pids for _prefix, pids in moves]


def test_server_panes_and_their_processes_leave_a_gui_scope() -> None:
    own = "0::/user.slice/app.slice/app-gnome-cpsm-99.scope\n"
    view = _view({10: _GUI, 20: _GUI, 21: _GUI, 30: _TERMINAL, 40: _GUI, 900: own})

    moves = plan_moves(10, [20, 30], view)

    assert _pids(moves) == [[10], [20, 21]]
    assert [prefix for prefix, _ in moves] == ["cpsm-tmux-legacy-10", "cpsm-session-legacy-20"]


@pytest.mark.parametrize("own_cgroup", [_TERMINAL, _ELSEWHERE], ids=["shared", "another"])
def test_sharing_a_cgroup_with_cpsm_does_not_make_it_movable(own_cgroup: str) -> None:
    view = _view({10: _TERMINAL, 20: _TERMINAL, 900: own_cgroup})

    assert plan_moves(10, [20], view) == []


def test_processes_that_must_not_move() -> None:
    everywhere = {pid: _GUI for pid in (1, 10, 20, 21, 30, 40, 900, 901)}
    # 40 is not a child of the server, 1 is init.
    assert _pids(plan_moves(10, [40, 1], _view(everywhere))) == [[10]]
    # Another user's processes.
    other = _view(everywhere, uids={10: os.getuid() + 1, 21: os.getuid() + 1})
    assert _pids(plan_moves(10, [20], other)) == [[20]]
    # CPSM itself, when it was started inside a pane.
    assert _pids(plan_moves(10, [20], _view(everywhere, own=21))) == [[10], [20]]


def test_a_refused_move_is_logged_and_leaves_processes_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    runner = MagicMock()
    runner.run.return_value = _done(code=1, err="No such process")

    assert move_server_out_of_gui_scope(10, [20], runner, _view({10: _GUI, 20: _GUI})) == []

    assert "No such process" in caplog.text
    assert "left in the GUI cgroup: [10, 20]" in caplog.text


def test_a_server_error_is_not_an_empty_server() -> None:
    runner = MagicMock()
    runner.run.return_value = _done(code=1, err="protocol version mismatch")
    backend = TmuxBackend(socket_name="x", start_server=False, runner=runner)

    with pytest.raises(subprocess.CalledProcessError) as caught:
        backend.query_sessions()

    assert "protocol version mismatch" in str(caught.value)
    runner.run.return_value = _done(code=1, err="no server running")
    assert backend.query_sessions() is None


@pytest.mark.parametrize(
    "unit",
    [
        "app-cpsm-4242.scope",
        "app-gnome-cpsm-4242.scope",
        "app-gnome-net.itwerx.cpsm-4242.scope",
        "app-net.itwerx.cpsm-0f3a9c1d2b4e4f6a8c0d1e2f3a4b5c6d.scope",
        "app-cpsm@0f3a9c1d.service",
        "app-gnome-cpsm@autostart.service",
        "app-cpsm.service",
    ],
)
def test_the_application_units_of_cpsm_are_recognised(unit: str) -> None:
    view = _view({10: f"0::/user.slice/app.slice/{unit}\n"})

    assert _pids(plan_moves(10, [], view)) == [[10]]


@pytest.mark.parametrize(
    "unit",
    [
        "app-gnome-mycpsm-12.scope",
        "app-cpsmtool-12.scope",
        "app-cpsm-viewer-12.scope",
        "app-gnome-cpsm\\x2dhelper-12.scope",
        "app-org.example.cpsm-12.scope",
        "cpsm-tmux-cpsm.service",
        "app-cpsm-12.scope.d",
        "cpsm-session-web-1.scope",
    ],
)
def test_an_unrelated_unit_merely_containing_cpsm_is_not(unit: str) -> None:
    view = _view({10: f"0::/user.slice/app.slice/{unit}\n"})

    assert plan_moves(10, [], view) == []


@pytest.mark.parametrize("changed", [(20, 9999), (1, 1021)], ids=["pid-reused", "reparented"])
def test_a_process_that_changed_since_planning_is_not_moved(changed: tuple[int, int]) -> None:
    view = _view({10: _GUI, 20: _GUI, 21: _GUI}, now={21: changed})
    runner = MagicMock()
    runner.run.return_value = _done(code=1, err="refused")

    move_server_out_of_gui_scope(10, [20], runner, view)

    asked = [call.args[0] for call in runner.run.call_args_list]
    assert any("20" in argv for argv in asked)
    assert not any("21" in argv for argv in asked)


def test_a_process_that_left_the_unit_since_planning_is_not_moved() -> None:
    view = _view({10: _GUI})
    reads: list[int] = []

    def _cgroup(pid: int) -> str:
        reads.append(pid)
        return _GUI if len(reads) == 1 else _TERMINAL

    runner = MagicMock()
    moving = ProcessView(view.processes, view.identity, view.uid, _cgroup, view.own_pid)

    assert move_server_out_of_gui_scope(10, [], runner, moving) == []

    runner.run.assert_not_called()


def test_every_pid_is_read_back_and_the_missing_ones_named(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(legacy_scope, "_JOB_WAIT_S", 0.05)
    runner = MagicMock()
    runner.run.return_value = _done()
    arrived = {20}

    def _cgroup(pid: int) -> str:
        unit = runner.run.call_args.args[0][8]
        return f"0::/cpsm.slice/{unit}\n" if pid in arrived else _GUI

    assert legacy_scope.start_scope("p", [20, 21], runner, cgroup=_cgroup) is not None
    assert "not in it: [21]" in caplog.text

    arrived.clear()
    assert legacy_scope.start_scope("p", [20, 21], runner, cgroup=_cgroup) is None


def test_a_loop_in_the_process_table_ends() -> None:
    def _stuck(_signum: int, _frame: object) -> None:
        raise AssertionError("the walk did not end")

    previous = signal.signal(signal.SIGALRM, _stuck)
    signal.setitimer(signal.ITIMER_REAL, 0.5)
    try:
        moves = plan_moves(
            10,
            [20],
            _view({10: _GUI, 20: _GUI, 21: _GUI}, parents={10: 1, 20: 10, 21: 20, 22: 21, 900: 1}),
        )
        looped = legacy_scope._descendants(20, {21: 20, 20: 21})
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)

    assert _pids(moves) == [[10], [20, 21]]
    assert looped == [21]


def test_a_start_timeout_names_the_unit_without_the_command_line() -> None:
    def _run(argv: list[str], **_kwargs: object) -> object:
        if "list-sessions" in argv:
            return _done(code=1)
        raise subprocess.TimeoutExpired([*argv, "--setenv=SECRET=sk-fake"], 30.0)

    runner = MagicMock()
    runner.run.side_effect = _run
    times = iter([0.0, 1000.0])

    with pytest.raises(tmux_server.ServerStartError) as caught:
        tmux_server.ensure_server(
            "x", tmux_binary="tmux", runner=runner, clock=lambda: next(times), sleep=lambda _s: None
        )

    text = str(caught.value)
    assert tmux_server.server_unit_name("x") in text and "30 s" in text
    assert "sk-fake" not in text and "--setenv" not in text
    assert caught.value.__context__ is None and caught.value.__cause__ is None


# ---------------------------------------------------------------------------
# What the other tests rely on
# ---------------------------------------------------------------------------


def test_the_suite_runs_on_private_sockets() -> None:
    directory = Path(os.environ["TMUX_TMPDIR"])
    assert directory.parent == Path(tempfile.gettempdir()) and directory.name.startswith("cpsm-t-")
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    # Names only: a failure must not print the environment.
    inherited = [name for name in ("TMUX", "TMUX_PANE") if name in os.environ]
    assert inherited == []
    assert re.fullmatch(r"cpsm-test-[0-9a-f]{8}", tmux_server.DEDICATED_SOCKET)
    assert socket_file("default").is_relative_to(directory.resolve())


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


def test_a_failed_environment_load_does_not_repeat_what_tmux_said(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG")
    runner = MagicMock()
    runner.run.side_effect = lambda argv, **_kw: (
        _done(code=1, err="-:3: bad value sk-fake-secret") if "source-file" in argv else _done()
    )
    backend = TmuxBackend(socket_name="x", dedicated=True, runner=runner)

    with warnings.catch_warnings(record=True) as raised:
        warnings.simplefilter("always")
        backend._sync_environment()

    assert "Could not set the pane environment" in caplog.text
    assert "sk-fake" not in caplog.text
    assert not any("sk-fake" in str(w.message) for w in raised)


def _spec_exclusions() -> tuple[set[str], set[str]]:
    """The names and prefixes SPEC 7.2 says are not copied."""
    spec = Path(__file__).parents[2] / "docs" / "SPEC-v1.3.md"
    text = spec.read_text(encoding="utf-8")
    listed = text.split("because they describe whatever started CPSM:", 1)[1].split("\n", 1)[0]
    names = set(re.findall(r"`([A-Za-z0-9_*]+)`", listed))
    prefixes = {name[:-1] for name in names if name.endswith("*")}
    return {name for name in names if not name.endswith("*")}, prefixes


def test_the_spec_lists_exactly_what_is_not_copied() -> None:
    names, prefixes = _spec_exclusions()

    assert names == set(tmux_server.PANE_ENV_EXCLUDED)
    assert prefixes == set(tmux_server.PANE_ENV_EXCLUDED_PREFIXES)


def test_nothing_the_spec_excludes_is_copied_and_all_of_it_is_unset() -> None:
    names, prefixes = _spec_exclusions()
    excluded = names | {f"{prefix}X" for prefix in prefixes}

    env = {name: "v" for name in excluded}
    lines = tmux_server.environment_script(env, []).splitlines()

    assert {f"set-environment -g -u '{name}'" for name in excluded} <= set(lines)
    assert not [
        line
        for line in lines
        if line.startswith("set-environment -g '") and line.split("'")[1] in excluded
    ]


# ---------------------------------------------------------------------------
# Legacy servers and the move
# ---------------------------------------------------------------------------


def test_a_server_that_keeps_failing_is_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    runner = MagicMock()
    runner.run.return_value = _done(code=1, err="protocol version mismatch")
    legacy = TmuxBackend(socket_name="old", start_server=False, runner=runner)
    primary = MagicMock()
    primary.list_sessions.return_value = []
    primary.query_sessions.return_value = []
    backend = RoutingTmuxBackend(primary, [legacy])

    backend.list_sessions()
    backend.list_sessions()

    assert caplog.text.count("is not responding") == 1


def test_what_cpsm_itself_started_is_not_moved() -> None:
    # CPSM (21) runs in pane 20 and has a child (22).
    parents = {10: 1, 20: 10, 21: 20, 22: 21}
    view = _view({10: _GUI, 20: _GUI, 21: _GUI, 22: _GUI}, own=21, parents=parents)

    assert _pids(plan_moves(10, [20], view)) == [[10], [20]]


def test_a_process_forked_while_the_others_moved_is_moved_too() -> None:
    table = {10: (1, 1010), 20: (10, 1020), 900: (1, 1900)}
    moved: dict[int, str] = {}

    def _run(argv: list[str], **_kwargs: object) -> object:
        at = argv.index("au")
        pids = [int(p) for p in argv[at + 2 : at + 2 + int(argv[at + 1])]]
        moved.update(dict.fromkeys(pids, argv[8]))
        if 20 in pids:
            table[21] = (20, 1021)  # forked before its parent landed
        return _done()

    def _cgroup(pid: int) -> str:
        if pid in moved:
            return f"0::/cpsm.slice/{moved[pid]}\n"
        return _OWN_UNLISTED if pid == 900 else _GUI

    runner = MagicMock()
    runner.run.side_effect = _run
    view = ProcessView(
        lambda: dict(table), table.get, lambda _pid: os.getuid(), _cgroup, lambda: 900
    )

    units = move_server_out_of_gui_scope(10, [20], runner, view)

    assert 21 in moved and len(units) == 3


def test_the_spec_lists_exactly_what_is_unset_when_missing() -> None:
    spec = Path(__file__).parents[2] / "docs" / "SPEC-v1.3.md"
    text = spec.read_text(encoding="utf-8")
    listed = text.split("even if it was never copied:", 1)[1].split(". ", 1)[0]

    # PATH is given to the server too, but is never unset.
    assert "PATH" in tmux_server.PANE_ENV_VARS
    assert set(re.findall(r"`([A-Z_]+)`", listed)) == set(tmux_server.PANE_ENV_VARS) - {"PATH"}


# ---------------------------------------------------------------------------
# CPSM's own server answering with an error
# ---------------------------------------------------------------------------

_REPLY = "protocol version mismatch (client 8, server 7)"
_REFUSAL = (
    f"CPSM's tmux server is not responding ({_REPLY}). Its sessions can't be managed "
    "until it exits; attach manually with `tmux -L x` or end it."
)
_READ_ONLY = {"list-sessions", "list-panes", "list-windows"}


class _Server(ProcessRunner):
    """A stand-in tmux server that answers everything with an error while broken."""

    def __init__(self, broken: bool = True, sessions: str = "") -> None:
        self.broken = broken
        self.sessions = sessions
        self.calls: list[list[str]] = []

    def run(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:  # type: ignore[override]
        self.calls.append(list(argv))
        if "-V" in argv:
            return subprocess.CompletedProcess(list(argv), 0, "tmux 3.4", "")
        if self.broken and Path(argv[0]).name == "tmux":
            if kwargs.get("check", True):
                raise subprocess.CalledProcessError(1, list(argv), "", _REPLY)
            return subprocess.CompletedProcess(list(argv), 1, "", _REPLY)
        out = self.sessions if "list-sessions" in argv else ""
        return subprocess.CompletedProcess(list(argv), 0, out, "")

    def commands(self) -> list[str]:
        """The tmux commands sent, and any other program run."""
        sent = []
        for argv in self.calls:
            if Path(argv[0]).name != "tmux":
                sent.append(argv[0])
            elif "-V" not in argv:
                words = argv[3:]
                sent.append(words[1] if words[0] == "-N" else words[0])
        return sent


def _own(server: _Server, legacy: _Server | None = None) -> RoutingTmuxBackend:
    primary = TmuxBackend(socket_name="x", dedicated=True, runner=server)
    others = []
    if legacy is not None:
        others.append(TmuxBackend(socket_name="old", start_server=False, runner=legacy))
    return RoutingTmuxBackend(primary, others)


def _session_service(backend: RoutingTmuxBackend, tmp: Path) -> SessionService:
    return SessionService(MagicMock(), backend, MagicMock(), MagicMock(), launcher_tmp_dir=tmp)


def test_an_error_reply_from_the_own_server_is_not_an_empty_server() -> None:
    server = _Server()
    backend = TmuxBackend(socket_name="x", dedicated=True, runner=server)

    for listing in (backend.list_sessions, backend.list_panes, backend.query_sessions):
        with pytest.raises(ServerQueryError) as caught:
            listing()
        assert str(caught.value) == _REFUSAL

    assert backend.server_problems() == [_REFUSAL]
    server.broken = False
    assert backend.list_sessions() == []
    assert backend.server_problems() == []


@pytest.mark.parametrize("isolated", [False, True], ids=["plain", "service"])
def test_nothing_is_written_to_an_erroring_own_server(
    isolated: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if isolated:
        monkeypatch.setattr(scope_isolation, "_active", ScopeIsolation(SessionCaps(1024**3, 0)))
    server = _Server()
    backend = _own(server)

    with pytest.raises(ServerQueryError):
        backend.list_sessions()
    assert backend.list_sessions_available() == []
    assert backend.list_panes_available() == []
    assert backend.server_problems() == [_REFUSAL]
    writes = [
        lambda: backend.respawn_pane("%0", "true"),
        lambda: backend.kill_pane("%0"),
        lambda: backend.split_pane("%0", "h"),
        lambda: backend.new_window("cpsm-web"),
        lambda: backend.kill_session("cpsm-web"),
        lambda: backend.new_session("cpsm-web", 200, 50),
    ]
    for write in writes:
        with pytest.raises((ServerQueryError, tmux_server.ServerStartError)) as caught:
            write()
        assert str(caught.value) == _REFUSAL

    assert set(server.commands()) <= _READ_ONLY, server.commands()


def test_legacy_sessions_stay_usable_while_the_own_server_errors() -> None:
    server, legacy = _Server(), _Server(broken=False, sessions=f"$1|cpsm-old|0|0|{_MARKER}")
    backend = _own(server, legacy)

    assert [s.name for s in backend.list_sessions_available()] == ["cpsm-old"]
    backend.kill_session("cpsm-old")

    assert legacy.commands()[-1] == "kill-session"
    assert set(server.commands()) <= _READ_ONLY


def test_the_reaper_leaves_an_erroring_own_server_alone(tmp_path: Path) -> None:
    server = _Server()
    backend = _own(server)
    service = _session_service(backend, tmp_path)
    assert backend.list_panes_available() == []
    dead = MagicMock(session="cpsm-web", pane_id="%0", state=PaneState.ERROR)

    assert service.cleanup_dead_panes([dead]) == 0
    assert set(server.commands()) <= _READ_ONLY


@pytest.mark.parametrize("kind", ["launch", "launch_group", "launch_scene"])
def test_every_launch_is_refused_while_the_own_server_errors(kind: str, tmp_path: Path) -> None:
    server = _Server()
    service = _session_service(_own(server), tmp_path)

    result = getattr(service, kind)(MagicMock(), "web")

    assert not result.success
    assert result.errors == [_REFUSAL]
    assert server.commands() == ["list-sessions"]


@pytest.mark.parametrize("command", ["launch", "launch-group", "launch-scene"])
def test_the_cli_says_why_a_launch_was_refused(
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = _Server()
    services = MagicMock()
    services.session = _session_service(_own(server), tmp_path)
    monkeypatch.setattr(cli, "_make_services", lambda: services)
    monkeypatch.setattr(cli, "_activate_isolation", lambda: None)

    assert cli.dispatch([command, "web"]) == cli.EXIT_LAUNCH_FAILED

    assert f"ERROR: {_REFUSAL}" in capsys.readouterr().err
    assert set(server.commands()) <= _READ_ONLY


def test_path_is_never_unset_on_the_server() -> None:
    script = tmux_server.environment_script({}, ["PATH"], "=s:")

    assert "-u 'PATH'" not in script


class _Answers(ProcessRunner):
    """Answers each listing with the next of *replies*, repeating the last."""

    def __init__(self, *replies: tuple[int, str]) -> None:
        self.replies = list(replies)
        self.asked = 0

    def run(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:  # type: ignore[override]
        if "-V" in argv:
            return subprocess.CompletedProcess(list(argv), 0, "tmux 3.4", "")
        code, err = self.replies[min(self.asked, len(self.replies) - 1)]
        self.asked += 1
        if code and kwargs.get("check", True):
            raise subprocess.CalledProcessError(code, list(argv), "", err)
        return subprocess.CompletedProcess(list(argv), code, "", err)


def _dedicated(runner: ProcessRunner) -> TmuxBackend:
    return TmuxBackend(socket_name="x", dedicated=True, runner=runner, sleep=lambda _s: None)


def test_a_silent_exit_one_means_no_server_to_every_question() -> None:
    backend = _dedicated(_Answers((1, "")))

    assert backend.list_sessions() == []
    assert backend.own_server_problem() is None
    assert backend.list_panes() == []
    assert backend.server_problems() == []


def test_a_silent_death_of_the_client_is_still_an_error() -> None:
    backend = _dedicated(_Answers((-9, "")))

    for listing in (backend.list_sessions, backend.list_panes):
        with pytest.raises(ServerQueryError):
            listing()
    assert backend.own_server_problem() is not None


_LOST = ["server exited unexpectedly", "lost server"]


@pytest.mark.parametrize("reply", _LOST)
def test_a_server_that_keeps_dropping_the_connection_is_not_gone(reply: str) -> None:
    for listing in ("list_sessions", "list_panes"):
        backend = _dedicated(_Answers((1, reply)))

        with pytest.raises(ServerQueryError):
            getattr(backend, listing)()
        assert backend.server_problems()


@pytest.mark.parametrize("reply", _LOST)
def test_a_server_that_was_only_exiting_is_gone(reply: str) -> None:
    runner = _Answers((1, reply), (1, "no server running on s"))
    backend = _dedicated(runner)

    assert backend.list_sessions() == []
    assert backend.server_problems() == [] and runner.asked == 2

    again = _Answers((1, reply), (0, ""))
    assert _dedicated(again).list_panes() == [] and again.asked == 2


@pytest.mark.parametrize("asked_before", [False, True], ids=["unasked", "known"])
@pytest.mark.parametrize("gesture", ["drag-out", "drop-connection"])
def test_a_refused_drop_is_reported_and_writes_nothing(asked_before: bool, gesture: str) -> None:
    server = _Server()
    backend = _own(server)
    layout = _make_layout(viewports=[_make_viewport(panes=[_make_pane("db")])])
    controller, _ = _make_controller(backend, layout=layout)
    refused: list[str] = []
    controller.server_refused.connect(refused.append)
    if asked_before:
        backend.list_sessions_available()

    if gesture == "drag-out":
        applied = controller.on_drop_pane("%0", "", "center", 0)
    else:
        applied = controller.on_drop_connection("web", "db", "right", 0)

    assert applied is False
    assert refused == [_REFUSAL]
    writes = [c for c in server.commands() if c not in {*_READ_ONLY, "show-options"}]
    # Unasked, the first write itself is what draws the error reply.
    assert len(writes) <= (0 if asked_before else 1), writes


@pytest.mark.parametrize("reply", _LOST)
def test_a_launch_that_loses_the_exiting_server_tries_again(reply: str) -> None:
    scope_isolation.set_active(ScopeIsolation(SessionCaps(1024**3, 0)))
    sent: list[list[str]] = []

    def _run(argv: list[str], **_kwargs: object) -> object:
        if "new-session" in argv:
            sent.append(argv)
            if len(sent) == 1:
                raise subprocess.CalledProcessError(1, argv, "", reply)
        return _done()

    runner = MagicMock()
    runner.run.side_effect = _run

    _dedicated(runner).new_session("cpsm-web", 200, 50)

    assert len(sent) == 2


@pytest.mark.parametrize(
    ("memory", "alerted"), [(64 * 1024**2, False), (64 * 1024**2 + 1, True)], ids=["at", "over"]
)
def test_the_server_alert_starts_just_over_64_mb(memory: int, alerted: bool) -> None:
    runner = MagicMock()
    runner.run.side_effect = lambda argv, **kw: _done(f"{memory}\n")

    assert (tmux_server.server_memory_problem("s", runner) is not None) is alerted


@pytest.mark.parametrize(
    "failure",
    [subprocess.TimeoutExpired(["tmux"], 5.0), FileNotFoundError("tmux"), OSError("no")],
    ids=["timeout", "missing", "cannot-run"],
)
def test_listing_available_panes_leaves_out_an_own_server_that_cannot_answer(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    legacy = _Server(broken=False)
    backend = _own(_Server(), legacy)

    def _fail(target: str | None = None) -> list[object]:
        raise failure

    monkeypatch.setattr(backend.primary, "list_panes", _fail)

    assert backend.list_panes_available() == []
    assert "list-panes" in legacy.commands(), "the legacy server was not asked"
