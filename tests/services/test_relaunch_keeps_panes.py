# -*- coding: utf-8 -*-
"""No failed tmux command during a relaunch costs a running pane.

A group is running on real tmux (private sockets); its layout then moves panes
between monitors and it is launched again while one tmux command is refused,
loses its reply or times out, once or from then on.  Whatever happens, every
pane that was running keeps its process.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cpsm.data.schema import (
    CpsmDocument,
    GeometryPct,
    Group,
    LocalShellConnection,
    Monitor,
    Pane,
    Scene,
    ScreenLayout,
    Viewport,
)
from cpsm.platform.process_runner import ProcessRunner
from cpsm.platform.routing_backend import RoutingTmuxBackend, socket_file
from cpsm.platform.tmux_backend import (
    PaneListingError,
    ServerQueryError,
    TmuxBackend,
    TmuxCommandTooLongError,
)
from cpsm.services.session_service import (
    LEFT_RUNNING,
    NOT_ARRANGED,
    GroupLaunchResult,
    LaunchResult,
    SessionService,
)
from tests.tmux_cli import native

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux"),
]

#: A second server is only ever looked for on POSIX.
posix_only = pytest.mark.skipif(
    sys.platform == "win32",
    reason="create_tmux_backend() uses one server on Windows; there is no legacy routing",
)

_RUNS = "exec sleep 600\n"
_IDS = ("web", "db", "api")

#: "lost" and "timeout" run the command first: tmux did it, the answer is gone.
KINDS = ("refused", "lost", "timeout", "hang")


@dataclass(frozen=True)
class Fault:
    command: str
    kind: str
    persistent: bool
    nth: int = 0  # which call of the command fails first
    legacy: bool = False  # fail, and count, only calls to the legacy server

    def __str__(self) -> str:
        often = "always" if self.persistent else "once"
        where = "-legacy" if self.legacy else ""
        return f"{self.command}-{self.kind}-{often}{where}" + (f"-{self.nth}" if self.nth else "")


class Faults(ProcessRunner):
    def __init__(self) -> None:
        self.fault: Fault | None = None
        self.calls: dict[str, int] = {}
        self.legacy_calls: dict[str, int] = {}
        self.timeouts = 0  # how many a caller has had to wait out

    def run(self, argv, **kwargs):  # type: ignore[no-untyped-def]
        argv = list(argv)
        # tmux -S <socket> <command>; systemctl calls are not counted or failed.
        command = argv[3] if argv[1:2] == ["-S"] and len(argv) > 3 else ""
        seen = self.calls.get(command, 0)
        self.calls[command] = seen + 1
        fault = self.fault
        legacy = argv[1:2] == ["-S"] and argv[2].endswith("old")
        if legacy:
            before = self.legacy_calls.get(command, 0)
            self.legacy_calls[command] = before + 1
            seen = before if fault is not None and fault.legacy else seen
        if (
            fault is None
            or fault.command != command
            or (fault.legacy and not legacy)
            or (seen < fault.nth if fault.persistent else seen != fault.nth)
        ):
            return super().run(argv, **kwargs)
        if fault.kind in ("lost", "timeout"):
            with contextlib.suppress(subprocess.SubprocessError):
                super().run(argv, **kwargs)
        if fault.kind in ("timeout", "hang"):
            self.timeouts += 1
            raise subprocess.TimeoutExpired(argv, 5)
        error = "refused by the test" if fault.kind == "refused" else "server exited unexpectedly"
        if fault.kind == "silent":
            error = ""
        if kwargs.get("check", True):
            raise subprocess.CalledProcessError(1, argv, "", error)
        return subprocess.CompletedProcess(argv, 1, "", error)


# ---------------------------------------------------------------------------
# Scenarios: what is running, then what the layout asks for
# ---------------------------------------------------------------------------

Layout = tuple[tuple[str, ...], ...]  # per monitor, the connections of its viewport


@dataclass(frozen=True)
class Scenario:
    running: Layout
    wanted: Layout
    legacy: bool = False  # the running group is on a legacy server
    single: str = ""  # a connection launched by itself first


SCENARIOS = {
    "to-new-session": Scenario((("web", "db"),), (("web",), ("db",))),
    "to-existing-session": Scenario((("web", "db"), ("api",)), (("web",), ("api", "db"))),
    "back-from-monitor-1": Scenario((("web",), ("db", "api")), (("web", "db"), ("api",))),
    "emptying-monitor-1": Scenario((("web",), ("db",)), (("web", "db"), ())),
    "swapping-monitors": Scenario((("web",), ("db",)), (("db",), ("web",))),
    "from-its-own-session": Scenario((("web",),), (("web",), ("db",)), single="db"),
    "back-to-new-session": Scenario(((), ("web", "db")), (("db",), ("web",))),
    "legacy-back": Scenario((("web",), ("db", "api")), (("web", "db"), ("api",)), legacy=True),
    "legacy-to-new-session": Scenario((("web", "db"),), (("web",), ("db",)), legacy=True),
    "legacy-to-existing": Scenario(
        (("web", "db"), ("api",)), (("web",), ("api", "db")), legacy=True
    ),
}


def _document(monitors: Layout) -> CpsmDocument:
    connections = [
        LocalShellConnection(id=i, launch_profile="local-shell", project_folder="work")
        for i in _IDS
    ]
    layout = ScreenLayout(
        id="lay",
        name="lay",
        monitors=[
            Monitor(
                viewports=[
                    Viewport(
                        id=f"v{index}",
                        geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
                        panes=[Pane(connection_id=i) for i in ids],
                    )
                ]
            )
            for index, ids in enumerate(monitors)
        ],
    )
    group = Group(id="grp", name="grp", members=list(_IDS), default_layout_id="lay")
    return CpsmDocument(connections=connections, groups=[group], screen_layouts=[layout])


class World:
    def __init__(self, root: Path, scenario: Scenario) -> None:
        self.scenario = scenario
        self.directory = root / "launchers"
        self.directory.mkdir()
        self.sockets = [root / "s"] + ([root / "old"] if scenario.legacy else [])
        self.faults = Faults()
        self.own_name = ""  # set by dedicate()
        self.env = pytest.MonkeyPatch()
        self.templates = MagicMock()
        self.templates.render.return_value = _RUNS
        self.templates.render_placeholder.return_value = _RUNS

    def dedicate(self) -> None:
        """Make CPSM's own server the app's: dedicated, named with ``-L``, in
        a socket directory of this test's own.  The user's is never in reach.

        On Windows CPSM has no dedicated server, so the plain one stays.
        """
        if sys.platform == "win32":
            return
        root = self.directory.parent
        self.env.setenv("TMUX_TMPDIR", str(root))
        self.own_name = f"d{uuid.uuid4().hex[:6]}"
        self.sockets[0] = socket_file(self.own_name)
        self.sockets[0].parent.mkdir(mode=0o700, exist_ok=True)
        assert self.sockets[0].is_relative_to(root.resolve())

    def backend(self, socket: Path) -> TmuxBackend:
        if not self.own_name or socket != self.sockets[0]:
            return TmuxBackend(socket_path=socket, runner=self.faults, sleep=lambda _s: None)
        made = TmuxBackend(
            socket_name=self.own_name, dedicated=True, runner=self.faults, sleep=lambda _s: None
        )
        assert made._dedicated and not made._managed()  # no systemd unit
        assert socket_file(made._socket_name or "") == socket
        return made

    def own_command(self, argv: list[str]) -> str:
        """The tmux command *argv* gives CPSM's own server, else ""."""
        flags = ["-L", self.own_name] if self.own_name else ["-S", str(self.sockets[0])]
        if argv[1:3] != flags:
            return ""
        return argv[4] if argv[3] == "-N" else argv[3]

    def service(self, backend: TmuxBackend | RoutingTmuxBackend) -> SessionService:
        config = MagicMock()
        for kind, of in (("connection", "connections"), ("group", "groups")):
            getattr(config, f"find_{kind}").side_effect = lambda doc, key, of=of: next(
                (item for item in getattr(doc, of) if item.id == key), None
            )
        config.find_layout.side_effect = lambda doc, key: doc.screen_layouts[0]
        service = SessionService(
            config, backend, self.templates, MagicMock(), launcher_tmp_dir=self.directory
        )
        service._spawn_terminal_for_session = MagicMock()  # type: ignore[method-assign]
        return service

    def tmux(self, socket: Path, *args: str) -> str:
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        done = subprocess.run(
            native(["tmux", "-S", str(socket), *args]),
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        return done.stdout

    def panes(self) -> dict[int, tuple[str, str, str, bool]]:
        """pid -> (pane id, session, start command, on a legacy server)."""
        found = {}
        for socket in self.sockets:
            fmt = "#{pane_pid}|#{pane_dead}|#{pane_id}|#{session_name}|#{pane_start_command}"
            for row in self.tmux(socket, "list-panes", "-a", "-F", fmt).splitlines():
                pid, dead, pane, session, command = row.split("|", 4)
                if dead == "0":
                    found[int(pid)] = (pane, session, command, socket.name == "old")
        return found

    def start(self) -> None:
        """Launch what is running, on the legacy server if the scenario says."""
        first = self.backend(self.sockets[-1])
        service = self.service(first)
        if self.scenario.single:
            assert service.launch(_document((("web",),)), self.scenario.single).success
        result = service.launch_group(_document(self.scenario.running), "grp")
        assert result.success, (result.errors, result.warnings)

    def router(self) -> RoutingTmuxBackend:
        primary = self.backend(self.sockets[0])
        return RoutingTmuxBackend(primary, [self.backend(s) for s in self.sockets[1:]])

    def relaunch(self) -> GroupLaunchResult | None:
        """Launch the new layout with the fault on; None if it raised."""
        legacy = self.scenario.legacy
        service = self.service(self.router() if legacy else self.backend(self.sockets[0]))
        self.faults.calls, self.faults.legacy_calls = {}, {}
        try:
            return service.launch_group(_document(self.scenario.wanted), "grp")
        except (OSError, subprocess.SubprocessError, RuntimeError):
            return None  # the GUI and the CLI report it

    def close(self) -> None:
        for socket in self.sockets:
            self.tmux(socket, "kill-server")
        self.env.undo()


@contextlib.contextmanager
def world(scenario: Scenario) -> Iterator[World]:
    # On Windows a server that is still exiting holds its socket open.
    with tempfile.TemporaryDirectory(prefix="cpsm-t-", ignore_cleanup_errors=True) as root:
        made = World(Path(root), scenario)
        before = tempfile.tempdir
        tempfile.tempdir = str(made.directory)
        try:
            yield made
        finally:
            tempfile.tempdir = before
            made.close()


def _runs(row: tuple[str, str, str, bool], cid: str) -> bool:
    return f"cpsm-launcher-{cid}-" in row[2]


def lost_panes(scenario: Scenario, fault: Fault | None, log: list[str]) -> list[str]:
    """Run one case and return what it did wrong."""
    with world(scenario) as here:
        here.start()
        before = here.panes()
        here.faults.fault = fault
        del log[:]
        result = here.relaunch()
        after = here.panes()
    wrong = [f"lost {before[pid][:2]} {before[pid][2][-40:]}" for pid in set(before) - set(after)]
    said = " ".join(log)
    told = []
    if result is not None:
        told = result.warnings + result.errors
        said += " ".join(told)
    for cid in _IDS:
        had, has = (sum(_runs(row, cid) for row in rows.values()) for rows in (before, after))
        # A server that does not answer is warned about: copies may be doubled.
        if has > max(had, 1) and "may now be running twice" not in said:
            wrong.append(f"{cid} runs {has} times")
        index = next((i for i, ids in enumerate(scenario.wanted) if cid in ids), None)
        if index is None or result is None or not result.success or told:
            continue
        for pid, row in after.items():
            if _runs(row, cid) and pid in before and row[1] != f"cpsm-group-grp-mon-{index}":
                if not row[3]:  # a legacy server's pane stays where it is by design
                    wrong.append(f"{cid} is still in {row[1]} and nothing says so")
    for pid in set(after) - set(before):
        pane, session, command, _old = after[pid]
        # A new bare pane is named, or the command that may have made it is.
        if not command and pane not in said and "made a pane" not in said:
            if "timed out; any pane it made" not in said:
                wrong.append(f"bare pane {pane} in {session} left silently")
    return wrong


@pytest.fixture
def log(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    monkeypatch.delenv("TMUX", raising=False)
    caplog.set_level(logging.INFO, logger="cpsm")

    class _Said(list):  # type: ignore[type-arg]
        def __iter__(self):  # type: ignore[no-untyped-def]
            return iter([r.getMessage() for r in caplog.records])

        def __delitem__(self, _key):  # type: ignore[no-untyped-def]
            caplog.clear()

    yield _Said()


@pytest.mark.parametrize(
    "name",
    [pytest.param(n, marks=[posix_only] if s.legacy else []) for n, s in SCENARIOS.items()],
)
def test_no_failed_command_costs_a_running_pane(
    name: str, log: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())  # no user tmux.conf
    scenario = SCENARIOS[name]
    with world(scenario) as here:
        here.start()
        here.relaunch()
        commands = sorted(set(here.faults.calls) - {""})
    assert "list-panes" in commands  # the faults are on the relaunch itself
    wrong = {}
    for command, kind, persistent in (
        (c, k, p)
        for c in commands
        for k in ("refused", "lost", "timeout", "silent")
        for p in (False, True)
    ):
        fault = Fault(command, kind, persistent)
        found = lost_panes(scenario, fault, log)
        if found:
            wrong[str(fault)] = found
    assert not wrong


def _windows(monitor: tuple[tuple[str | None, ...], ...]) -> CpsmDocument:
    """A document whose one monitor has a viewport per tuple of slots."""
    document = _document((("web",),))
    viewports = [
        Viewport(
            id=f"v{index}",
            geometry_pct=GeometryPct(x=50 * index, y=0, w=50, h=100),
            panes=[Pane(connection_id=i) for i in ids],
        )
        for index, ids in enumerate(monitor)
    ]
    document.screen_layouts[0].monitors[0].viewports = viewports
    return document


def test_a_removed_pane_does_not_stop_the_others_being_ordered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("db", "web"),), ())) as here:
        here.start()
        here.faults.calls = {}
        here.faults.fault = Fault("respawn-pane", "refused", False)  # api's new pane

        here.service(here.backend(here.sockets[0])).launch_group(
            _document((("api", "web", "db"),)), "grp"
        )

        fmt = "#{pane_index}|#{pane_start_command}"
        rows = here.tmux(here.sockets[0], "list-panes", "-a", "-F", fmt).splitlines()
        order = [row.split("cpsm-launcher-")[1].split("-")[0] for row in sorted(rows)]
        assert order == ["web", "db"]  # the new pane is gone, the two are in layout order


@posix_only
def test_a_new_shell_on_a_legacy_server_stays_as_the_empty_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), (), legacy=True)) as here:
        here.start()
        legacy = here.sockets[-1]
        router = RoutingTmuxBackend(here.backend(here.sockets[0]), [here.backend(legacy)])

        here.service(router).launch_group(_windows((("web",), (None,))), "grp")

        found = here.tmux(legacy, "list-panes", "-a", "-F", "#{window_index}").split()
        assert found == ["0", "1"]


def _moved_db(here: World) -> tuple[GroupLaunchResult, int, dict[int, tuple[str, str, str, bool]]]:
    """Relaunch with ``db`` moved to monitor 1: the result, its old pid, the panes."""
    here.start()
    (pid,) = [pid for pid, row in here.panes().items() if _runs(row, "db")]
    result = here.relaunch()
    assert result is not None
    return result, pid, here.panes()


@pytest.mark.parametrize("persistent", [False, True], ids=["once", "always"])
def test_a_moved_pane_survives_a_destination_that_cannot_be_set_up(
    persistent: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(SCENARIOS["to-new-session"]) as here:
        here.faults.fault = None
        here.start()
        (pid,) = [pid for pid, row in here.panes().items() if _runs(row, "db")]
        here.faults.calls = {}
        here.faults.fault = Fault("set-window-option", "timeout", persistent)
        service = here.service(here.backend(here.sockets[0]))

        service.launch_group(_document(here.scenario.wanted), "grp")

        after = here.panes()
        assert after[pid][1] == "cpsm-group-grp-mon-1"
        assert sum(_runs(row, "db") for row in after.values()) == 1


@pytest.mark.parametrize("persistent", [False, True], ids=["once", "always"])
@pytest.mark.parametrize("name", ["to-new-session", "to-existing-session", "back-to-new-session"])
def test_a_pane_that_cannot_join_another_session_is_left_and_reported(
    name: str, persistent: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    scenario = SCENARIOS[name]
    with world(scenario) as here:
        here.faults.fault = None
        here.start()
        ((pid, was),) = [(p, row) for p, row in here.panes().items() if _runs(row, "db")]
        here.faults.calls = {}
        here.faults.fault = Fault("join-pane", "refused", persistent)
        service = here.service(here.backend(here.sockets[0]))

        result = service.launch_group(_document(scenario.wanted), "grp")

        after = here.panes()
        assert after[pid][:2] == was[:2]  # the same pane, where it was
        assert sum(_runs(row, "db") for row in after.values()) == 1
        assert not result.success
        said = [e for r in result.member_results if r.connection_id == "db" for e in r.errors]
        assert any("was not moved" in e and was[1] in e for e in said), result


def test_a_move_whose_reply_is_lost_is_not_reported_as_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(SCENARIOS["to-new-session"]) as here:
        here.faults.fault = None
        here.start()
        (pid,) = [pid for pid, row in here.panes().items() if _runs(row, "db")]
        here.faults.calls = {}
        here.faults.fault = Fault("join-pane", "lost", False)
        service = here.service(here.backend(here.sockets[0]))

        result = service.launch_group(_document(here.scenario.wanted), "grp")

        assert result.success, result
        assert here.panes()[pid][1] == "cpsm-group-grp-mon-1"


def test_a_source_session_listed_as_empty_is_not_killed_on_that_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(SCENARIOS["to-new-session"]) as here:
        here.start()
        before = here.panes()
        backend = here.backend(here.sockets[0])
        listing = backend.list_panes
        # What is left in the session `db` came from is not listed, just once asked for.
        empty = ["cpsm-group-grp-mon-0"]

        def _list_panes(target=None):  # type: ignore[no-untyped-def]
            if target in empty:
                empty.remove(target)
                return []
            return listing(target)

        monkeypatch.setattr(backend, "list_panes", _list_panes)

        here.service(backend).launch_group(_document(here.scenario.wanted), "grp")

        assert not empty
        assert set(before) <= set(here.panes())


def _empty_once(backend: TmuxBackend, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Make the first call of ``backend.<name>`` find nothing."""
    real = getattr(backend, name)
    left = [True]

    def _call(*args):  # type: ignore[no-untyped-def]
        if left and not any(args):
            left.clear()
            return []
        return real(*args)

    monkeypatch.setattr(backend, name, _call)


def test_a_session_missing_from_the_session_listing_is_still_reconciled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web", "db"),), (("web", "db"),))) as here:
        here.start()
        before = here.panes()
        backend = here.backend(here.sockets[0])
        _empty_once(backend, monkeypatch, "list_sessions")

        result = here.service(backend).launch_group(_document(here.scenario.wanted), "grp")

        assert result.success, result
        assert set(before) == set(here.panes())


def test_a_session_that_no_listing_had_is_not_filled_as_new(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web", "db"),), (("web", "db"),))) as here:
        here.start()
        before = here.panes()
        backend = here.backend(here.sockets[0])
        _empty_once(backend, monkeypatch, "list_sessions")
        service = here.service(backend)
        # The launch's own listing of the panes finds nothing either.
        monkeypatch.setattr(service, "_list_group_panes", lambda _sessions: ([], set(), ""))

        result = service.launch_group(_document(here.scenario.wanted), "grp")

        assert set(before) == set(here.panes())  # nothing respawned over them
        assert not result.success
        assert any("was there after all" in w for w in result.warnings), result


def test_a_session_whose_panes_were_not_listed_is_not_killed_as_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web", "db"),), (("web", "db"),))) as here:
        here.start()
        before = here.panes()
        service = here.service(here.backend(here.sockets[0]))
        monkeypatch.setattr(service, "_list_group_panes", lambda _sessions: ([], set(), ""))

        result = service.launch_group(_document(here.scenario.wanted), "grp")

        assert set(before) == set(here.panes())
        assert not result.success


def test_a_move_between_windows_whose_reply_is_lost_is_not_reported_as_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), ())) as here:
        backend = here.backend(here.sockets[0])
        assert here.service(backend).launch_group(_windows((("web",), ("db",))), "grp").success
        before = here.panes()
        here.faults.calls = {}
        here.faults.fault = Fault("join-pane", "lost", False)

        result = here.service(backend).launch_group(_windows((("web", "db"),)), "grp")

        assert here.faults.calls["join-pane"] == 1
        assert result.warnings == []
        assert set(before) == set(here.panes())


# ---------------------------------------------------------------------------
# remain-on-exit on a session made to move a pane into
# ---------------------------------------------------------------------------


def _keeps(here: World, session: str) -> str:
    return here.tmux(
        here.sockets[0], "show-options", "-w", "-v", "-t", f"{session}:0", "remain-on-exit"
    ).strip()


@pytest.mark.parametrize("nth", [0, 1], ids=["when-made", "on-the-retry"])
def test_one_refused_call_still_leaves_remain_on_exit_set(
    nth: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(SCENARIOS["to-new-session"]) as here:
        here.start()
        here.faults.calls = {}
        here.faults.fault = Fault("set-window-option", "refused", False, nth)

        result = here.relaunch()

        assert here.faults.calls["set-window-option"] > nth
        assert result is not None and result.success, result
        if nth == 0:
            assert result.warnings == []
        assert _keeps(here, "cpsm-group-grp-mon-1") == "on"


def test_remain_on_exit_that_cannot_be_set_is_said_and_set_by_a_later_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(SCENARIOS["to-new-session"]) as here:
        here.start()
        here.faults.calls = {}
        here.faults.fault = Fault("set-window-option", "refused", True)

        result = here.relaunch()

        assert result is not None
        assert any("remain-on-exit on 'cpsm-group-grp-mon-1'" in w for w in result.warnings)
        assert any("when its process exits; launch again to retry." in w for w in result.warnings)
        assert _keeps(here, "cpsm-group-grp-mon-1") != "on"

        here.faults.fault = None
        result = here.relaunch()

        assert result is not None and result.warnings == [], result
        assert _keeps(here, "cpsm-group-grp-mon-1") == "on"


# ---------------------------------------------------------------------------
# A copy that cannot be moved to the other server
# ---------------------------------------------------------------------------


@posix_only
def test_a_copy_that_cannot_reach_its_slot_on_the_other_server_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), (), legacy=True)) as here:
        legacy = here.backend(here.sockets[-1])
        primary = here.backend(here.sockets[0])
        # Monitor 1 runs on the old server; two copies of db on monitor 0 of CPSM's own.
        assert here.service(legacy).launch_group(_document(((), ("api",))), "grp").success
        two = _windows((("db",), ("db",)))
        assert here.service(primary).launch_group(two, "grp").success
        before = here.panes()
        router = RoutingTmuxBackend(primary, [legacy])

        here.service(router).launch_group(_document((("db",), ("api", "db"))), "grp")

        assert set(before) <= set(here.panes())


# ---------------------------------------------------------------------------
# A legacy server that stops answering partway through a launch
# ---------------------------------------------------------------------------

_LATER = Scenario((("web", "db"),), (("web", "db"), ("api",)), legacy=True)


@posix_only
@pytest.mark.parametrize("persistent", [False, True], ids=["once", "from-then-on"])
@pytest.mark.parametrize("command", ["list-sessions", "list-panes"])
@pytest.mark.parametrize("kind", ["refused", "lost", "timeout", "silent"])
def test_a_later_failed_legacy_query_never_doubles_a_connection_silently(
    kind: str, command: str, persistent: bool, log: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    names = ("legacy-back", "legacy-to-existing", "legacy-to-new-session")
    for name in names:
        with world(SCENARIOS[name]) as here:
            here.start()
            here.relaunch()
            total = here.faults.legacy_calls[command]
        # Every call after the first, so after the server has answered once.
        for nth in range(1, total):
            fault = Fault(command, kind, persistent, nth, legacy=True)
            assert not lost_panes(SCENARIOS[name], fault, log), (name, str(fault))


@posix_only
def test_what_ran_on_a_server_that_went_quiet_is_reported_not_copied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(_LATER) as here:
        here.start()
        here.faults.fault = Fault("list-sessions", "refused", True, 1, legacy=True)

        result = here.relaunch()

        runs = [cid for row in here.panes().values() for cid in _IDS if _runs(row, cid)]
        assert sorted(runs) == ["api", "db", "web"]  # api, known not to run there, started
        assert result is not None and not result.success
        failed = {r.connection_id: r.errors for r in result.member_results if not r.success}
        assert set(failed) == {"web", "db"}, result
        assert all("was not launched" in e[-1] for e in failed.values())
        assert not any("running twice" in w for w in result.warnings), result.warnings


@posix_only
@pytest.mark.parametrize(
    ("failure", "wanted", "found"),
    [
        ("list_panes", "web", True),
        ("list_panes", "api", False),
        ("list_sessions", "web", False),
        ("error", "web", False),
    ],
)
def test_a_silent_own_server_refuses_what_is_not_found_elsewhere(
    failure: str, wanted: str, found: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """web runs on a legacy server; api runs nowhere."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), (), legacy=True)) as here:
        here.dedicate()
        here.start()
        router = here.router()
        service = here.service(router)
        before = {cid for row in here.panes().values() for cid in _IDS if _runs(row, cid)}

        if failure == "error":
            monkeypatch.setattr(router.primary, "own_server_problem", lambda: "protocol mismatch")
        else:
            # It answers again after the two times the check for a copy asks.
            answer = getattr(router.primary, failure)
            silent = [subprocess.TimeoutExpired(["tmux"], 5)] * 2

            def slow(*args: object, **kwargs: object) -> object:
                if silent:
                    raise silent.pop()
                return answer(*args, **kwargs)

            monkeypatch.setattr(router.primary, failure, slow)

        result = service.launch(_document((("web",),)), wanted)

        assert (result.success, result.already_running) == (found, found), result
        assert bool(result.errors) is not found
        monkeypatch.undo()
        after = {cid for row in here.panes().values() for cid in _IDS if _runs(row, cid)}
        assert before == after == {"web"}


def _blind_own_server(
    here: World,
    monkeypatch: pytest.MonkeyPatch,
    router: RoutingTmuxBackend,
    failure: str,
    asked: str = "",
    recovers: bool = False,
) -> None:
    """Fail CPSM's own server's pane listings: *asked* is ``-a`` for the one of
    all panes, ``-t`` for a session's, "" for both.  One that *recovers* answers
    everything once it has failed to list a session.
    """
    run = here.faults.run
    down = [True]

    def faulty(argv, **kwargs):  # type: ignore[no-untyped-def]
        argv = list(argv)
        which = argv[argv.index("list-panes") + 1] if "list-panes" in argv else ""
        if here.own_command(argv) != "list-panes" or (asked and which != asked) or not down[0]:
            return run(argv, **kwargs)
        down[0] = not (recovers and which == "-t")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 5)
        error = "" if failure == "silent" else "refused by the test"
        if kwargs.get("check", True):
            raise subprocess.CalledProcessError(1, argv, "", error)
        return subprocess.CompletedProcess(argv, 1, "", error)

    monkeypatch.setattr(here.faults, "run", faulty)


def _grouped(how: str) -> CpsmDocument:
    """web and api in one group, as *how* launches it."""
    document = _document((("web", "api"),))
    if how == "no-layout":
        group = document.groups[0].model_copy(
            update={"default_layout_id": None, "members": ["web", "api"]}
        )
        document.groups[0] = group
    document.scenes.append(Scene(id="sc", groups=["grp"]))
    return document


def _running(here: World) -> list[str]:
    return sorted(cid for row in here.panes().values() for cid in _IDS if _runs(row, cid))


@posix_only
@pytest.mark.parametrize("how", ["layout", "no-layout", "scene"])
@pytest.mark.parametrize("failure", ["timeout", "refused", "silent"])
@pytest.mark.parametrize("api_runs", [True, False], ids=["api-runs", "api-does-not"])
def test_a_group_starts_nothing_it_cannot_see_is_not_running(
    api_runs: bool, failure: str, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """web runs on a legacy server; CPSM's own lists sessions but no panes."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), (), legacy=True)) as here:
        here.dedicate()
        here.start()
        router = here.router()
        service = here.service(router)
        service._config.find_scene.side_effect = lambda doc, _key: doc.scenes[0]
        document = _grouped(how)
        own = "api" if api_runs else "db"  # a session of CPSM's own either way
        assert service.launch(document, own).success
        before = here.panes()
        _blind_own_server(here, monkeypatch, router, failure)

        if how == "scene":
            scene = service.launch_scene(document, "sc")
            (result,) = scene.group_results
            assert not scene.success
        else:
            result = service.launch_group(document, "grp")

        monkeypatch.undo()
        assert not result.success, result
        assert here.panes() == before
        if how == "no-layout":
            members = {r.connection_id: r for r in result.member_results}
            assert members["web"].success and members["web"].already_running
            assert "Could not tell whether 'api' is running" in members["api"].errors[0]
        else:
            (error,) = result.errors
            assert f"'cpsm-{own}'" in error and "was not launched" in error
            assert not result.member_results


@posix_only
@pytest.mark.parametrize("how", ["layout", "scene"])
def test_a_group_starts_nothing_when_its_own_server_answers_no_listing(
    how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a word: neither which sessions there are nor what they run."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), (), legacy=True)) as here:
        here.dedicate()
        here.start()
        router = here.router()
        service = here.service(router)
        service._config.find_scene.side_effect = lambda doc, _key: doc.scenes[0]
        document = _grouped("layout")
        assert service.launch(document, "api").success
        before = here.panes()
        run = here.faults.run

        def mute(argv, **kwargs):  # type: ignore[no-untyped-def]
            argv = list(argv)
            if not here.own_command(argv).startswith("list-"):
                return run(argv, **kwargs)
            if kwargs.get("check", True):
                raise subprocess.CalledProcessError(1, argv, "", "")
            return subprocess.CompletedProcess(argv, 1, "", "")

        monkeypatch.setattr(here.faults, "run", mute)

        if how == "scene":
            (result,) = service.launch_scene(document, "sc").group_results
        else:
            result = service.launch_group(document, "grp")

        monkeypatch.undo()
        assert not result.success and "panes of any session" in result.errors[0], result
        assert here.panes() == before


@posix_only
@pytest.mark.parametrize("failure", ["timeout", "refused", "silent"])
def test_a_layout_launch_goes_on_from_what_every_session_answered(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing of all panes fails; each session's own is answered."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), (), legacy=True)) as here:
        here.dedicate()
        here.start()
        router = here.router()
        service = here.service(router)
        assert service.launch(_grouped("layout"), "api").success
        before = here.panes()
        _blind_own_server(here, monkeypatch, router, failure, "-a")

        result = service.launch_group(_grouped("layout"), "grp")

        monkeypatch.undo()
        assert result.success, result
        assert _running(here) == ["api", "web"]
        after = {pid: row[0] for pid, row in here.panes().items()}
        assert {pid: row[0] for pid, row in before.items()}.items() <= after.items()


@posix_only
def test_a_legacy_session_left_unlisted_does_not_refuse_the_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every session of CPSM's own server answers; no legacy one does."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), (), legacy=True)) as here:
        here.dedicate()
        here.start()
        router = here.router()
        service = here.service(router)
        assert service.launch(_grouped("layout"), "api").success
        before = here.panes()
        _blind_own_server(here, monkeypatch, router, "timeout", "-a")
        here.faults.fault = Fault("list-panes", "refused", True, legacy=True)

        result = service.launch_group(_grouped("layout"), "grp")

        monkeypatch.undo()
        members = {r.connection_id: r for r in result.member_results}
        assert members["api"].already_running, result
        assert not members["web"].success, result  # left alone, as SPEC 7.2 has it
        assert here.panes().keys() >= before.keys()
        assert _running(here) == ["api", "web"]


@posix_only
@pytest.mark.parametrize("failure", ["timeout", "refused"])
def test_a_server_that_answers_again_is_not_taken_at_its_failed_answer(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every listing of panes fails until one of a session has; later ones do not."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), (), legacy=True)) as here:
        here.dedicate()
        here.start()
        router = here.router()
        service = here.service(router)
        document = _grouped("layout")
        assert service.launch(document, "api").success
        before = here.panes()
        _blind_own_server(here, monkeypatch, router, failure, recovers=True)

        refused = service.launch_group(document, "grp")
        assert not refused.success and "'cpsm-api'" in refused.errors[0], refused
        assert here.panes() == before

        again = service.launch_group(document, "grp")

        assert again.success, again
        assert _running(here) == ["api", "web"]


@posix_only
@pytest.mark.parametrize("failure", ["timeout", "refused", "silent"])
def test_nothing_is_restarted_or_attached_by_a_listing_of_no_panes(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Launch, reconnect, resume and attach, with CPSM's own panes unseen."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), (), legacy=True)) as here:
        here.dedicate()
        here.start()
        router = here.router()
        service = here.service(router)
        document = _grouped("layout")
        assert service.launch(document, "api").success
        before = here.panes()
        ((pane_id, command),) = [
            (row[0], row[2]) for row in before.values() if _runs(row, "api") and not row[3]
        ]
        _blind_own_server(here, monkeypatch, router, failure)

        for ask in (service.is_running, service.reconnects_in_place):
            with pytest.raises(RuntimeError, match="Could not tell"):
                ask(document, "api")
        for act in (service.launch, service.resume, service.reconnect_in_place):
            result = act(document, "api")
            assert not result.success and result.errors, result
        with pytest.raises((RuntimeError, OSError, subprocess.SubprocessError)):
            service.attach_pane(pane_id, command, "api")

        monkeypatch.undo()
        assert here.panes() == before


@posix_only
def test_a_server_that_never_answers_does_not_block_a_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(_LATER) as here:
        here.start()
        here.faults.fault = Fault("list-sessions", "refused", True, legacy=True)

        result = here.relaunch()

        assert result is not None and result.success, result
        assert any("may now be running twice" in w for w in result.warnings), result.warnings


@posix_only
def test_what_a_launch_learnt_of_a_server_ends_with_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), (), legacy=True)) as here:
        here.start()
        router = RoutingTmuxBackend(here.backend(here.sockets[0]), [here.backend(here.sockets[-1])])
        seen_elsewhere: list[int] = []

        def _look() -> None:
            seen_elsewhere.append(len(router.list_panes_available()))

        with router.launching():
            assert len(router.list_panes_available()) == 1
            here.faults.fault = Fault("list-sessions", "refused", True, legacy=True)
            assert len(router.list_panes_available()) == 1  # as last seen
            assert len(router.unconfirmed_panes()) == 1
            other = threading.Thread(target=_look)  # not part of this launch
            other.start()
            other.join()

        assert seen_elsewhere == [0]
        assert router.unconfirmed_panes() == []
        with router.launching():
            assert router.list_panes_available() == []


def test_the_launches_of_a_parallel_group_share_what_the_group_learnt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        backend = RoutingTmuxBackend(here.backend(here.sockets[0]), [])
        service = here.service(backend)
        document = _document(())
        document.groups[0].default_layout_id = None
        document.groups[0].launch_order = "parallel"
        views = [backend._view.get]
        seen: list[object] = []
        launch = service.launch

        def _launch(doc, cid, **kwargs):  # type: ignore[no-untyped-def]
            seen.append(views[0]())
            return launch(doc, cid, **kwargs)

        monkeypatch.setattr(service, "launch", _launch)

        assert service.launch_group(document, "grp").success
        assert len(seen) == 3 and seen[0] is not None
        assert all(view is seen[0] for view in seen)


def test_only_a_launch_goes_by_an_earlier_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), ())) as here:
        here.start()
        backend = RoutingTmuxBackend(here.backend(here.sockets[0]), [])
        service = here.service(backend)
        document = _document((("web",),))
        entered: list[str] = []
        launching = backend.launching

        def _launching():  # type: ignore[no-untyped-def]
            entered.append("launching")
            return launching()

        monkeypatch.setattr(backend, "launching", _launching)

        service.reconnect_in_place(document, "web")
        assert entered == []  # a reconnect stops panes
        service.resume(document, "web")  # as does a resume of what runs
        assert entered == []
        service.launch_group(document, "grp")
        assert entered


@posix_only
def test_one_failed_first_query_of_a_server_is_asked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(_LATER) as here:
        here.start()
        here.faults.fault = Fault("list-sessions", "refused", False, legacy=True)

        result = here.relaunch()

        assert result is not None and result.success and result.warnings == [], result


@posix_only
def test_a_server_that_answers_late_is_still_warned_about(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(_LATER) as here:
        here.start()
        legacy = here.backend(here.sockets[-1])
        query = legacy.query_sessions
        # Fails long enough for the launch to have taken stock without it.
        failures = [True] * 6

        def _query():  # type: ignore[no-untyped-def]
            if failures:
                failures.pop()
                raise subprocess.CalledProcessError(1, ["tmux"], "", "refused by the test")
            return query()

        monkeypatch.setattr(legacy, "query_sessions", _query)
        router = RoutingTmuxBackend(here.backend(here.sockets[0]), [legacy])

        result = here.service(router).launch_group(_document(here.scenario.wanted), "grp")

        assert not failures
        runs = [cid for row in here.panes().values() for cid in _IDS if _runs(row, cid)]
        assert len(runs) > len(set(runs))  # it did start copies
        assert any("may now be running twice" in w for w in result.warnings), result.warnings


@posix_only
def test_a_move_made_on_a_server_that_then_goes_quiet_is_remembered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(SCENARIOS["legacy-back"]) as here:
        here.start()
        legacy = here.backend(here.sockets[-1])
        router = RoutingTmuxBackend(here.backend(here.sockets[0]), [legacy])
        join, run = legacy.join_pane, here.faults.run
        quiet: list[int] = []  # legacy calls still to fail

        def _join(*args, **kwargs):  # type: ignore[no-untyped-def]
            moved = join(*args, **kwargs)
            quiet.extend(range(10))  # long enough to be listed without it, then back
            return moved

        def _run(argv, **kwargs):  # type: ignore[no-untyped-def]
            if quiet and list(argv)[1:3] == ["-S", str(here.sockets[-1])]:
                quiet.pop()
                raise subprocess.CalledProcessError(1, argv, "", "refused by the test")
            return run(argv, **kwargs)

        monkeypatch.setattr(legacy, "join_pane", _join)
        monkeypatch.setattr(here.faults, "run", _run)

        here.service(router).launch_group(_document(here.scenario.wanted), "grp")

        runs = [cid for row in here.panes().values() for cid in _IDS if _runs(row, cid)]
        assert not quiet  # the move was made, and the server went quiet after it
        assert sorted(runs) == ["api", "db", "web"]


# ---------------------------------------------------------------------------
# The rule for a legacy server (SPEC 7.2), one row at a time
# ---------------------------------------------------------------------------

_FAILURES = ("refused", "lost", "timeout", "silent")
_QUERIES = ("list-sessions", "list-panes")

#: On the legacy server: web in a group session, whose name names no connection,
#: and db in a session of its own.  api runs nowhere.
_HELD = Scenario((("web",),), (("web",), ("db",), ("api",)), legacy=True, single="db")


def _copies(here: World) -> list[str]:
    return sorted(cid for row in here.panes().values() for cid in _IDS if _runs(row, cid))


def _twice(result) -> str:  # type: ignore[no-untyped-def]
    """The "running twice" warnings of *result*, as the names they give."""
    said = [w for w in result.warnings if "may now be running twice" in w]
    return " ".join(w.rsplit("so ", 1)[1] for w in said)


def _not_launched(result) -> set[str]:  # type: ignore[no-untyped-def]
    failed = [r for r in result.member_results if not r.success]
    assert all(r.errors for r in failed), result
    return {r.connection_id for r in failed}


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(_HELD) as here:
        here.start()
        yield here


@posix_only
@pytest.mark.parametrize("kind", _FAILURES)
@pytest.mark.parametrize("command", _QUERIES)
def test_what_a_server_listed_before_failing_is_not_launched(
    command: str, kind: str, held: World
) -> None:
    held.faults.fault = Fault(command, kind, True, 1, legacy=True)

    result = held.relaunch()

    assert _copies(held) == ["api", "db", "web"]
    assert result is not None and _not_launched(result) == {"web", "db"}, result
    assert all(
        "stopped answering, and it was last seen running there, in session '" in r.errors[0]
        and r.errors[0].endswith("'. Launch again to check.")
        for r in result.member_results
        if not r.success
    ), result
    assert _twice(result) == ""
    assert held.faults.timeouts == (kind == "timeout")


@posix_only
@pytest.mark.parametrize("kind", _FAILURES)
def test_a_server_that_never_lists_its_panes_holds_back_what_its_names_show(
    kind: str, held: World
) -> None:
    held.faults.fault = Fault("list-panes", kind, True, legacy=True)

    result = held.relaunch()

    assert _copies(held) == ["api", "db", "web"]
    assert result is not None and _not_launched(result) == {"web", "db"}, result
    errors = {r.connection_id: r.errors[0] for r in result.member_results if not r.success}
    assert "session 'cpsm-db' but did not list its panes" in errors["db"]
    assert errors["db"].endswith(", so it may be running there. Launch again to check.")
    assert "Panes of 'cpsm-group-grp-mon-0' could not be listed" in errors["web"]
    assert _twice(result) == "api may now be running twice."
    assert held.faults.timeouts == (kind == "timeout")


@posix_only
@pytest.mark.parametrize("kind", _FAILURES)
def test_a_server_down_from_the_first_call_stops_no_launch(kind: str, held: World) -> None:
    held.faults.fault = Fault("list-sessions", kind, True, legacy=True)

    result = held.relaunch()

    assert _copies(held) == ["api", "db", "db", "web", "web"]  # nothing lost
    assert result is not None and result.success, result
    assert sorted(_twice(result).split(" may")[0].split(", ")) == ["api", "db", "web"]
    if kind == "timeout":
        assert any("old: no answer in time)" in w for w in result.warnings), result.warnings
    assert held.faults.timeouts == (kind == "timeout")


@posix_only
def test_a_server_that_is_gone_is_neither_held_to_nor_warned_about(held: World) -> None:
    router = held.router()
    held.faults.fault = Fault("list-sessions", "refused", True, legacy=True)
    router.list_sessions_available()  # an earlier poll found it erroring
    held.faults.fault = None
    held.tmux(held.sockets[-1], "kill-server")

    result = held.service(router).launch_group(_document(held.scenario.wanted), "grp")

    assert result is not None and result.success and result.warnings == [], result
    assert _copies(held) == ["api", "db", "web"]


@posix_only
@pytest.mark.parametrize(("command", "nth"), [(c, n) for c in _QUERIES for n in (0, 1)], ids=str)
@pytest.mark.parametrize("kind", _FAILURES)
@pytest.mark.parametrize("cid", ["db", "api"])
def test_a_single_launch_follows_the_same_rule(
    cid: str, kind: str, command: str, nth: int, held: World
) -> None:
    """db is in ``cpsm-db`` on the legacy server; api is nowhere."""
    held.faults.fault = Fault(command, kind, True, nth, legacy=True)
    held.faults.legacy_calls = {}

    result = held.service(held.router()).launch(_document((("web",),)), cid)

    assert held.faults.timeouts <= 1
    listed_first = nth == 1  # both listings had answered once
    unlisted = command == "list-panes" and not listed_first  # sessions only
    started = cid == "api" or (command == "list-sessions" and not listed_first)
    assert _copies(held).count(cid) == (cid == "db") + started
    warned = started and not listed_first
    assert _twice(result) == (f"{cid} may now be running twice." if warned else "")
    if cid == "db" and unlisted:
        assert not result.success and "did not list its panes" in result.errors[0], result


@posix_only
@pytest.mark.parametrize("nth", [0, 1], ids=["from-the-start", "once-under-way"])
@pytest.mark.parametrize("command", _QUERIES)
def test_parallel_launches_wait_out_one_timeout_between_them(
    command: str, nth: int, held: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    held.faults.fault = Fault(command, "timeout", True, nth, legacy=True)
    held.faults.legacy_calls = {}
    run = held.faults.run

    def _slowly(argv, **kwargs):  # type: ignore[no-untyped-def]
        try:
            return run(argv, **kwargs)
        except subprocess.TimeoutExpired:
            time.sleep(0.2)  # long enough for the other launches to be asking too
            raise

    monkeypatch.setattr(held.faults, "run", _slowly)
    document = _document(())
    document.groups[0].default_layout_id = None
    document.groups[0].launch_order = "parallel"

    result = held.service(held.router()).launch_group(document, "grp")

    assert held.faults.timeouts == 1, result


@posix_only
@pytest.mark.parametrize("command", _QUERIES)
def test_the_groups_of_a_scene_wait_out_one_timeout_between_them(
    command: str, held: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    held.faults.fault = Fault(command, "timeout", True, legacy=True)
    service = held.service(held.router())
    scene = Scene(id="day", groups=["grp", "grp"], on_conflict="last-wins")
    monkeypatch.setattr(service._config, "find_scene", lambda _doc, _key: scene)

    service.launch_scene(_document(held.scenario.wanted), "day")

    assert held.faults.timeouts == 1


@posix_only
def test_a_server_not_asked_again_stops_every_kill_that_depends_on_it(held: World) -> None:
    held.faults.fault = Fault("list-panes", "timeout", True, legacy=True)
    router = held.router()
    with router.launching():
        router.list_sessions()
        asked = held.faults.legacy_calls["list-panes"]
        with pytest.raises(PaneListingError):
            router.list_panes_complete()
        assert held.faults.legacy_calls["list-panes"] == asked
        assert held.faults.timeouts == 1


@posix_only
def test_a_kill_check_that_times_out_is_not_repeated(held: World) -> None:
    held.faults.fault = Fault("list-panes", "timeout", True, legacy=True)
    router = held.router()
    with router.launching():
        for _ in range(2):
            with pytest.raises(PaneListingError):
                router.list_panes_complete()
        assert held.faults.timeouts == 1


@posix_only
def test_a_timed_out_listing_is_not_asked_for_by_target_either(held: World) -> None:
    held.faults.fault = Fault("list-panes", "timeout", True, legacy=True)
    router = held.router()
    with router.launching():
        router.list_sessions()
        with pytest.raises(subprocess.TimeoutExpired):
            router.list_panes("cpsm-db:0")
        assert held.faults.timeouts == 1


@posix_only
def test_a_server_that_has_failed_is_asked_once_more_each_time(held: World) -> None:
    held.faults.fault = Fault("list-sessions", "refused", True, legacy=True)
    held.faults.legacy_calls = {}
    router = held.router()
    with router.launching():
        router.list_sessions()
        assert held.faults.legacy_calls["list-sessions"] == 3
        router.list_sessions()
        assert held.faults.legacy_calls["list-sessions"] == 4


def test_without_a_legacy_server_a_launch_asks_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    calls: list[dict[str, int]] = []
    for remembering in (False, True):
        with world(Scenario((("web",),), (("web",), ("db",)))) as here:
            here.start()
            router = here.router()
            if not remembering:
                monkeypatch.setattr(router, "launching", contextlib.nullcontext)
            waited: list[float] = []
            monkeypatch.setattr(router.primary, "_sleep", waited.append)
            here.faults.calls = {}
            document = _document(here.scenario.wanted)
            assert here.service(router).launch_group(document, "grp").success
            assert waited == []
            calls.append(here.faults.calls)
    assert calls[0] == calls[1]


@posix_only
def test_a_legacy_server_that_is_not_running_is_asked_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), ())) as here:
        legacy = here.backend(here.sockets[0].with_name("old"))
        waited: list[float] = []
        monkeypatch.setattr(legacy, "_sleep", waited.append)
        router = RoutingTmuxBackend(here.backend(here.sockets[0]), [legacy])
        here.faults.legacy_calls = {}

        assert here.service(router).launch(_document((("web",),)), "web").success

        assert here.faults.legacy_calls == {"list-sessions": 1} and waited == []


# ---------------------------------------------------------------------------
# A command tmux will not take: a window name of its own hand-edited length
# ---------------------------------------------------------------------------

_LONG = "n" * 20000


def _with_a_long_window(second: str) -> CpsmDocument:
    """One monitor: web in the first window, *second* in one named ``_LONG``."""
    document = _document((("web",),))
    (monitor,) = document.screen_layouts[0].monitors
    monitor.viewports.append(
        Viewport(
            id="v9",
            tmux_window_name=_LONG,
            geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
            panes=[Pane(connection_id=second)],
        )
    )
    return document


@pytest.mark.parametrize("running", [(), (("web",),)], ids=["new-session", "relaunch"])
def test_a_window_name_too_long_for_tmux_is_said_and_costs_nothing(
    running: Layout, log: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario(running, ())) as here:
        if running:
            here.start()
        before = here.panes()

        result = here.service(here.backend(here.sockets[0])).launch_group(
            _with_a_long_window("db"), "grp"
        )

        after = here.panes()
        assert before.items() <= after.items()
        assert len(after) == 1 and _runs(next(iter(after.values())), "web"), after
        assert not result.success
        (failed,) = [r for r in result.member_results if not r.success]
        assert failed.connection_id == "db"
        assert "too long for tmux" in failed.errors[0]
        assert "viewport 'v9'" in failed.errors[0]
        assert "nnnn" not in " ".join([*result.warnings, *failed.errors, *log])


@pytest.mark.parametrize("length", [16370, 20000], ids=["failed-to-send", "too-long"])
def test_tmux_itself_takes_nothing_of_an_over_long_command(
    length: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), ())) as here:
        here.start()
        before = here.panes()
        ((pane, *_),) = before.values()

        with pytest.raises(TmuxCommandTooLongError):
            here.backend(here.sockets[0]).respawn_pane(pane, "true " + "a" * length)

        assert here.panes() == before


def _needing_nothing(second: str | None, name: str) -> CpsmDocument:
    """Window 0 keeps web; a second viewport, *name*, has *second* or an empty slot."""
    document = _document((("web",),))
    document.screen_layouts[0].monitors[0].viewports.append(
        Viewport(
            id="v9",
            tmux_window_name=name,
            geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
            panes=[Pane(connection_id=second)],
        )
    )
    return document


@pytest.mark.parametrize("second", ["db", None], ids=["moved-pane", "empty-slot"])
@pytest.mark.parametrize("failure", ["long-name", "refused"])
def test_a_window_not_made_is_an_error_when_nothing_had_to_start(
    second: str | None, failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    running = (("web", "db"),) if second else (("web",),)
    with world(Scenario(running, ())) as here:
        here.start()
        before = here.panes()
        name = _LONG
        if failure == "refused":
            name = "side"
            here.faults.fault = Fault("new-window", "refused", True)

        result = here.service(here.backend(here.sockets[0])).launch_group(
            _needing_nothing(second, name), "grp"
        )

        assert here.panes() == before
        assert not result.success
        (error,) = result.errors
        assert "viewport 'v9'" in error
        assert ("too long for tmux" if failure == "long-name" else "refused by the test") in error
        assert "nnnn" not in error
        advised = "Shorten its tmux_window_name." in error
        assert advised == (failure == "long-name"), error
        # db is running where it was; it is not reported as not launched.
        assert all(r.success for r in result.member_results), result.member_results


@pytest.mark.parametrize("command", ["new-session", "new-window"])
def test_a_first_launch_fails_the_connections_of_what_it_could_not_create(
    command: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        here.faults.fault = Fault(command, "refused", True)

        result = here.service(here.backend(here.sockets[0])).launch_group(
            _with_a_long_window("db") if command == "new-session" else _needing_nothing("db", "s"),
            "grp",
        )

        assert not result.success
        failed = {r.connection_id: r.errors[0] for r in result.member_results if not r.success}
        assert set(failed) == ({"web", "db"} if command == "new-session" else {"db"}), failed
        what = "tmux session " if command == "new-session" else "the window of viewport "
        assert all(e.startswith(f"Could not create {what}") for e in failed.values())
        assert all("refused by the test" in e for e in failed.values())


def test_a_first_launch_says_a_window_of_empty_slots_was_not_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        result = here.service(here.backend(here.sockets[0])).launch_group(
            _needing_nothing(None, _LONG), "grp"
        )

        assert not result.success
        (error,) = result.errors
        assert "viewport 'v9'" in error and "nnnn" not in error


def test_the_gui_says_a_window_was_not_made_when_nothing_had_to_start(
    qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QMessageBox

    from cpsm.ui.main_window import MainWindow

    monkeypatch.setenv("HOME", tempfile.gettempdir())
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _w, _title, text: shown.append(text))
    with world(Scenario((("web", "db"),), ())) as here:
        here.start()
        before = here.panes()
        window = MainWindow()
        window._services = MagicMock(session=here.service(here.backend(here.sockets[0])))
        window._document = _needing_nothing("db", _LONG)
        monkeypatch.setattr(window, "_ensure_auth_for_connection", lambda conn: True)
        monkeypatch.setattr(window, "_resolve_launch_conflicts", lambda ids: {})
        monkeypatch.setattr(window, "_query_live_monitors", lambda: None)

        window._launch_group(window._document.groups[0])

        (said,) = shown
        assert "viewport 'v9'" in said and "too long for tmux" in said
        assert "Launched" not in window.statusBar().currentMessage()
        assert here.panes() == before
        window.close()


# ---------------------------------------------------------------------------
# What a layout launch could not do is said
# ---------------------------------------------------------------------------

_MON0 = "cpsm-group-grp-mon-0"


def _failed(result: GroupLaunchResult) -> set[str]:
    return {r.connection_id for r in result.member_results if not r.success}


def _sessions_run(here: World) -> list[str]:
    return sorted(cid for row in here.panes().values() for cid in _IDS if _runs(row, cid))


def test_a_failed_split_on_first_launch_fails_the_connections_left_unstarted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        here.faults.fault = Fault("split-window", "refused", True)

        result = here.service(here.backend(here.sockets[0])).launch_group(
            _document((("web", "db", "api"),)), "grp"
        )

        assert not result.success
        assert _failed(result) == {"db", "api"}
        (error,) = {e for r in result.member_results for e in r.errors}
        assert "a pane of viewport 'v0'" in error and "refused by the test" in error
        assert result.errors == []
        assert len(here.panes()) == 1 and _sessions_run(here) == ["web"]


@pytest.mark.parametrize("running", [(), (("web",),)], ids=["first", "relaunch"])
def test_a_failed_split_for_an_empty_slot_is_an_error_on_the_group(
    running: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario(running, ())) as here:
        if running:
            here.start()
        here.faults.fault = Fault("split-window", "refused", True)

        result = here.service(here.backend(here.sockets[0])).launch_group(
            _document((("web", None, None),)), "grp"
        )

        assert not result.success and _failed(result) == set()
        (error,) = result.errors  # said once, though two slots went unmade
        assert "a pane of viewport 'v0'" in error
        assert len(here.panes()) == 1 and _sessions_run(here) == ["web"]


def test_a_failed_split_on_relaunch_fails_only_what_needed_starting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web", "db"),), ())) as here:
        here.start()
        before = here.panes()
        here.faults.fault = Fault("split-window", "refused", True)

        result = here.service(here.backend(here.sockets[0])).launch_group(
            # db comes after the slot that fails, and is running.
            _document((("web", "api", "db"),)),
            "grp",
        )

        assert not result.success
        assert _failed(result) == {"api"}
        assert here.panes() == before


def test_a_window_that_lists_no_pane_fails_what_was_to_go_in_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), ())) as here:
        here.start()
        backend = here.backend(here.sockets[0])
        real = backend.list_panes
        backend.list_panes = lambda t=None: [] if t == f"{_MON0}:1" else real(t)  # type: ignore[method-assign]

        result = here.service(backend).launch_group(_needing_nothing("db", "side"), "grp")

        assert not result.success
        assert _failed(result) == {"db"}
        assert _sessions_run(here) == ["web"] and len(here.panes()) == 1


@pytest.mark.parametrize("cid", ["db", "api"], ids=["to-move", "to-start"])
def test_a_relaunched_window_that_lists_no_pane_says_why(
    cid: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web", "db"),), ())) as here:
        here.start()
        backend = here.backend(here.sockets[0])
        real = backend.list_panes
        backend.list_panes = lambda t=None: [] if t == f"{_MON0}:1" else real(t)  # type: ignore[method-assign]

        result = here.service(backend).launch_group(_needing_nothing(cid, "side"), "grp")

        said = " ".join(result.warnings)
        if cid == "db":
            assert f"no pane to join on {_MON0}:1, so the layout was not applied" in said
        else:
            (error,) = [e for r in result.member_results for e in r.errors]
            assert "there is no pane to split" in error


def test_a_first_window_that_lists_no_pane_fails_its_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        backend = here.backend(here.sockets[0])
        real = backend.list_panes
        backend.list_panes = lambda t=None: [] if t == f"{_MON0}:0" else real(t)  # type: ignore[method-assign]

        result = here.service(backend).launch_group(_document((("web", "db"),)), "grp")

        assert not result.success
        assert _failed(result) == {"web", "db"}
        assert f"tmux listed no pane on {_MON0}:0" in str(result.member_results)
        assert here.panes() == {}


@pytest.mark.parametrize("found", ["there-after-all", "unlisted"])
def test_a_monitor_of_empty_slots_left_alone_is_an_error(
    found: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        here.tmux(here.sockets[0], "new-session", "-d", "-s", _MON0, "sleep 600")
        before = here.panes()
        backend = here.backend(here.sockets[0])
        sessions, panes = backend.list_sessions, backend.list_panes
        if found == "unlisted":

            def refuse(*_args: object) -> list[object]:
                raise subprocess.CalledProcessError(1, "tmux", "", "refused by the test")

            backend.list_panes = backend.list_windows = refuse  # type: ignore[method-assign]
        else:
            # The first look, before the session is there; the next sees it.
            seen: list[int] = []

            def late() -> list[object]:
                seen.append(1)
                return [] if len(seen) == 1 else sessions()

            backend.list_sessions = late  # type: ignore[method-assign]
            backend.list_panes = lambda t=None: [] if t is None else panes(t)  # type: ignore[method-assign]

        result = here.service(backend).launch_group(_document(((None,),)), "grp")

        assert not result.success and result.member_results == []
        # With no listing at all the launch is refused before any monitor is looked at.
        assert result.errors == [
            f"Group 'grp' was not launched: CPSM's tmux server did not list the panes of "
            f"'{_MON0}', so a connection may already be running there. Launch again."
            if found == "unlisted"
            else f"Session '{_MON0}' was there after all and was left as it is; launch again."
        ]
        assert here.panes() == before


def _left_alone(session: str) -> str:
    return f"Could not list the panes of session '{session}'; it was left alone."


@posix_only
def test_a_legacy_monitor_of_empty_slots_left_alone_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), (), legacy=True)) as here:
        here.tmux(here.sockets[1], "new-session", "-d", "-s", _MON0, "sleep 600")
        before = here.panes()
        here.faults.fault = Fault("list-panes", "refused", True, legacy=True)

        result = here.service(here.router()).launch_group(_document(((None,),)), "grp")

        assert not result.success and result.member_results == []
        assert result.errors == [_left_alone(_MON0)]
        assert here.panes() == before


def test_a_monitor_unlisted_only_after_the_moves_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """db moves to a second monitor; the first then lists no pane."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web", "db"),), ())) as here:
        here.start()
        before = here.panes()
        run = here.faults.run
        moved = [False]

        def after_the_move(argv, **kwargs):  # type: ignore[no-untyped-def]
            argv = list(argv)
            command = here.own_command(argv)
            first = "-a" in argv or any(a.startswith(f"={_MON0}:") for a in argv)
            if command == "list-panes" and moved[0] and first:
                raise subprocess.CalledProcessError(1, argv, "", "refused by the test")
            done = run(argv, **kwargs)
            moved[0] = moved[0] or command == "join-pane"
            return done

        monkeypatch.setattr(here.faults, "run", after_the_move)
        service = here.service(here.backend(here.sockets[0]))

        result = service.launch_group(_document(((None,), ("db",))), "grp")

        monkeypatch.undo()
        assert moved[0]
        assert not result.success and result.errors == [_left_alone(_MON0)], result
        after = here.panes()
        assert after.keys() >= before.keys()
        runs = sorted(cid for row in after.values() for cid in _IDS if _runs(row, cid))
        assert runs == ["db", "web"]  # neither twice


@pytest.mark.parametrize(
    ("command", "running", "wanted"),
    [
        ("kill-pane", (("web", "db"),), (("web",),)),
        ("kill-session", (("web",), ("db",)), (("web",), ())),
    ],
)
def test_a_removal_that_fails_is_said(
    command: str, running: Layout, wanted: Layout, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario(running, ())) as here:
        here.start()
        before = here.panes()
        here.faults.fault = Fault(command, "refused", True)

        result = here.service(here.backend(here.sockets[0])).launch_group(_document(wanted), "grp")

        assert result.success, result
        (note,) = [w for w in result.warnings if w.endswith(LEFT_RUNNING)]
        assert "Could not remove" in note and "refused by the test" in note
        assert here.panes() == before


def _three(slots: tuple[str | None, ...]) -> CpsmDocument:
    return _document((slots,))


@pytest.mark.parametrize(
    ("command", "running", "document", "nth"),
    [
        ("select-layout", (), _three(("web", "db")), 0),
        ("select-layout", (("web", "db"),), _three(("web", "db")), 0),
        ("swap-pane", (("web", "db"),), _three(("db", "web")), 0),
        ("join-pane", (("web", "db"),), _needing_nothing("db", "side"), 0),
        ("respawn-pane", (), _three(("web", None)), 1),  # the placeholder
        ("respawn-pane", (("web",),), _three(("web", None)), 0),  # the only one
    ],
    ids=["layout", "layout-again", "order", "move", "placeholder", "placeholder-again"],
)
def test_a_layout_not_applied_as_drawn_is_said(
    command: str,
    running: Layout,
    document: CpsmDocument,
    nth: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    said = {
        "select-layout": "tmux refused the arrangement of ",
        "swap-pane": "Reconcile: swap-panes failed on ",
        "join-pane": "Reconcile: could not move pane ",
        "respawn-pane": "Placeholder failed for pane ",
    }[command]
    with world(Scenario(running, ())) as here:
        if running:
            here.start()
        before = here.panes()
        here.faults.fault = Fault(command, "refused", True, nth)

        result = here.service(here.backend(here.sockets[0])).launch_group(document, "grp")

        assert result.success, result  # nothing asked for is left unstarted
        notes = [w for w in result.warnings if w.endswith(NOT_ARRANGED)]
        assert notes and all(w.startswith(said) for w in notes), result.warnings
        if command == "join-pane":
            assert "It is still running, " in notes[0]
        assert before.items() <= here.panes().items()


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy-left", "kill-refused"])
def test_the_gui_says_a_pane_was_left_running(
    legacy: bool, qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QMessageBox

    from cpsm.ui.main_window import MainWindow

    monkeypatch.setenv("HOME", tempfile.gettempdir())
    shown: list[str] = []
    boxes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        QMessageBox,
        "exec",
        lambda box: (
            boxes.append((box.objectName(), box.accessibleName())) or shown.append(box.text()) or 0
        ),
    )
    with world(Scenario((("web", "db"),), (), legacy=legacy)) as here:
        here.start()
        before = here.panes()
        if not legacy:
            here.faults.fault = Fault("kill-pane", "refused", True)
        backend = here.router() if legacy else here.backend(here.sockets[0])
        window = MainWindow()
        window._services = MagicMock(session=here.service(backend))
        window._document = _document((("web",),))
        monkeypatch.setattr(window, "_ensure_auth_for_connection", lambda conn: True)
        monkeypatch.setattr(window, "_resolve_launch_conflicts", lambda ids: {})
        monkeypatch.setattr(window, "_query_live_monitors", lambda: None)

        window._launch_group(window._document.groups[0])

        (said,) = shown
        assert LEFT_RUNNING in said and said.endswith("to remove it.")
        assert boxes == [("message_layout_warning", "Layout Warning")]
        if legacy:
            kill = f"'db' was left running in '{_MON0}'; kill that pane to remove it."
            assert said == kill
        else:
            assert said.startswith("Could not remove pane %")
            assert f" of session '{_MON0}': " in said and "; kill that pane to" in said
        assert "Launched group" in window.statusBar().currentMessage()
        assert here.panes() == before
        window.close()


@pytest.mark.parametrize("started", [True, False], ids=["partial", "nothing-to-start"])
def test_the_cli_prints_an_error_no_connection_carries(
    started: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from cpsm.cli import EXIT_LAUNCH_FAILED, EXIT_OK, dispatch

    monkeypatch.setenv("HOME", tempfile.gettempdir())
    # Web is started by this launch, or was running before it.
    running: Layout = () if started else (("web",),)
    with world(Scenario(running, ())) as here:
        if running:
            here.start()
        here.faults.fault = Fault("new-window", "refused", True)
        result = here.service(here.backend(here.sockets[0])).launch_group(
            _needing_nothing(None, "side"), "grp"
        )
    config = Path(__file__).parents[1] / "data" / "fixtures" / "valid-cpsm.yaml"
    monkeypatch.setattr("cpsm.platform.tmux_backend.TmuxBackend", MagicMock())
    monkeypatch.setattr(SessionService, "launch_group", lambda *_a, **_kw: result)

    code = dispatch(["launch-group", "project-1", "--config", str(config)])

    assert "ERROR: Could not create the window of viewport 'v9'" in capsys.readouterr().err
    # Partial success stays 0; with no connection attempted the launch failed.
    assert code == (EXIT_OK if started else EXIT_LAUNCH_FAILED)


# ---------------------------------------------------------------------------
# Adopt: what was closed outside CPSM runs again whatever else fails
# ---------------------------------------------------------------------------


def _adopting_window(
    here: World, document: CpsmDocument, adopt: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> tuple[object, list[str]]:
    """A main window about to adopt *adopt*, and what its dialogs say."""
    from PySide6.QtWidgets import QMessageBox

    from cpsm.ui.main_window import MainWindow

    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _w, _title, text: shown.append(text))
    monkeypatch.setattr(QMessageBox, "exec", lambda box: shown.append(box.text()) or 0)
    window = MainWindow()
    window._services = MagicMock(session=here.service(here.backend(here.sockets[0])))
    window._document = document
    monkeypatch.setattr(window, "_ensure_auth_for_connection", lambda conn: True)
    monkeypatch.setattr(
        window, "_resolve_launch_conflicts", lambda ids: {cid: "adopt" for cid in adopt}
    )
    monkeypatch.setattr(window, "_adopt_pid_via_dialog", lambda *_a, **_kw: True)
    monkeypatch.setattr(window, "_query_live_monitors", lambda: None)
    return window, shown


# ---------------------------------------------------------------------------
# The states CPSM's own server and a legacy one can be in at a launch
# ---------------------------------------------------------------------------

_HOWS = ("single", "layout", "no-layout", "scene")


def _only_web(how: str) -> CpsmDocument:
    """web alone in the group, as *how* launches it."""
    document = _document((("web",),))
    group = document.groups[0].model_copy(update={"members": ["web"]})
    if how == "no-layout":
        group = group.model_copy(update={"default_layout_id": None})
    document.groups[0] = group
    document.scenes.append(Scene(id="sc", groups=["grp"]))
    return document


class _Stated:
    """CPSM's own server, as the app addresses it, and one legacy server."""

    def __init__(self, here: World, own: str, legacy: str) -> None:
        self.here = here
        self.own, self.old = here.sockets
        older = here.service(here.backend(self.old))
        if legacy == "non-cpsm":
            here.tmux(self.old, "new-session", "-d", "-s", "mine", "sleep 600")
        elif legacy != "none":
            cid = "web" if legacy == "wanted" else "api"
            assert older.launch(_document((("web",),)), cid).success
        mine = here.service(here.backend(self.own))
        if own == "empty":
            # As tmux_server starts it, before any session.
            here.tmux(self.own, "start-server", ";", "set-option", "-s", "exit-empty", "off")
        elif own in ("non-cpsm", "session-ends"):
            here.tmux(self.own, "new-session", "-d", "-s", "mine", "sleep 600")
        if own in ("cpsm", "exits", "session-ends"):
            assert mine.launch(_document((("web",),)), "db").success
        if own == "web":
            assert mine.launch(_document((("web",),)), "web").success
        self.router = RoutingTmuxBackend(
            here.backend(self.own),
            [
                TmuxBackend(
                    socket_path=self.old,
                    start_server=False,
                    runner=here.faults,
                    sleep=lambda _s: None,
                )
            ],
        )
        self.service = here.service(self.router)
        self.service._config.find_scene.side_effect = lambda doc, _key: doc.scenes[0]

    def launch(self, how: str) -> tuple[bool, bool, list[str]]:
        """Return success, whether web was already running, and what else was said."""
        document = _only_web(how)
        said: list[str] = []
        if how == "single":
            member = self.service.launch(document, "web")
            results, members = [member], [member]
        else:
            if how == "scene":
                scene = self.service.launch_scene(document, "sc")
                results = [scene, *scene.group_results]
            else:
                results = [self.service.launch_group(document, "grp")]
            members = [m for r in results for m in getattr(r, "member_results", [])]
        for result in [*results, *members]:
            said += getattr(result, "errors", []) + getattr(result, "warnings", [])
        running = any(m.already_running for m in members)
        # That it is running is what the user is to be told, not a fault.
        said = [s for s in said if "is already running" not in s]
        return all(r.success for r in [*results, *members]), running, said


@posix_only
@pytest.mark.parametrize("how", _HOWS)
@pytest.mark.parametrize("legacy", ["none", "non-cpsm", "other", "wanted"])
@pytest.mark.parametrize(
    "own", ["not-running", "empty", "non-cpsm", "cpsm", "exits", "session-ends"]
)
def test_a_healthy_server_state_launches_once_with_no_warning(
    own: str, legacy: str, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), (), legacy=True)) as here:
        here.dedicate()
        state = _Stated(here, own, legacy)
        before = here.panes()
        if own in ("exits", "session-ends"):
            listing, sessions = state.router.list_panes, state.router.list_sessions
            listed, gone = [False], [False]
            end = ("kill-server",) if own == "exits" else ("kill-session", "-t", "=cpsm-db")

            def ending(target: str | None = None):  # type: ignore[no-untyped-def]
                # After the launch has listed the sessions, before it lists panes.
                if target is None and listed[0] and not gone[0]:
                    gone[0] = True
                    here.tmux(state.own, *end)
                return listing(target)

            def seen():  # type: ignore[no-untyped-def]
                listed[0] = True
                return sessions()

            monkeypatch.setattr(state.router, "list_panes", ending)
            monkeypatch.setattr(state.router, "list_sessions", seen)
            before = {
                pid: row
                for pid, row in before.items()
                if row[3] or (own == "session-ends" and row[1] != "cpsm-db")
            }

        success, running, said = state.launch(how)

        if own in ("exits", "session-ends"):
            assert gone[0] or (own, legacy) == ("exits", "none"), "nothing was ended"
        # The one state refused, once: everything listed is gone with the server
        # and no other server answers to say so.  Nothing is started.
        if own == "exits" and legacy == "none":
            why = "did not list the panes" if how in ("layout", "scene") else "Could not tell"
            assert not success and why in said[0], said
            assert not here.panes()
            success, running, said = state.launch(how)
        assert success and not said, said
        assert running == (legacy == "wanted")
        assert _running(here).count("web") == 1
        assert here.panes().items() >= before.items()


@posix_only
@pytest.mark.parametrize("how", _HOWS)
@pytest.mark.parametrize("command", ["list-sessions", "list-panes", "list-"])
@pytest.mark.parametrize("failure", ["timeout", "refused", "silent"])
@pytest.mark.parametrize(("own", "legacy"), [("web", "non-cpsm"), ("cpsm", "wanted")])
def test_no_failing_state_of_our_own_server_starts_a_second_copy(
    own: str,
    legacy: str,
    failure: str,
    command: str,
    how: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*command* fails on CPSM's own server for as long as the launch lasts."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), (), legacy=True)) as here:
        here.dedicate()
        state = _Stated(here, own, legacy)
        before = here.panes()
        run = here.faults.run

        def faulty(argv, **kwargs):  # type: ignore[no-untyped-def]
            argv = list(argv)
            if not here.own_command(argv).startswith(command):
                return run(argv, **kwargs)
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, 5)
            error = "" if failure == "silent" else "refused by the test"
            if kwargs.get("check", True):
                raise subprocess.CalledProcessError(1, argv, "", error)
            return subprocess.CompletedProcess(argv, 1, "", error)

        monkeypatch.setattr(here.faults, "run", faulty)

        state.launch(how)

        monkeypatch.undo()
        assert _running(here).count("web") == 1
        assert here.panes().keys() >= before.keys()  # a pane may move


@posix_only
@pytest.mark.parametrize("how", ["layout", "no-layout", "scene", "single"])
def test_a_server_gone_between_the_listings_refuses_only_what_was_being_checked(
    how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CPSM's own server exits; no legacy one answers for it."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), (), legacy=True)) as here:
        here.dedicate()
        state = _Stated(here, "cpsm", "none")  # db, in a session of our own
        document = _only_web(how)
        if how == "no-layout":
            group = document.groups[0].model_copy(
                update={"members": ["web", "api"], "launch_order": "sequential"}
            )
            document.groups[0] = group
        listing, sessions = state.router.list_panes, state.router.list_sessions
        listed, gone = [False], [False]

        def ending(target: str | None = None):  # type: ignore[no-untyped-def]
            if target is None and listed[0] and not gone[0]:
                gone[0] = True
                here.tmux(state.own, "kill-server")
            return listing(target)

        def seen():  # type: ignore[no-untyped-def]
            listed[0] = True
            return sessions()

        monkeypatch.setattr(state.router, "list_panes", ending)
        monkeypatch.setattr(state.router, "list_sessions", seen)

        def launch():  # type: ignore[no-untyped-def]
            if how == "single":
                return state.service.launch(document, "web")
            if how == "scene":
                return state.service.launch_scene(document, "sc").group_results[0]
            return state.service.launch_group(document, "grp")

        result = launch()

        assert gone[0] and not result.success, result
        assert _running(here) == (["api"] if how == "no-layout" else [])
        if how == "no-layout":
            members = {r.connection_id: r.success for r in result.member_results}
            assert members == {"web": False, "api": True}

        assert launch().success
        assert _running(here) == (["api", "web"] if how == "no-layout" else ["web"])


@posix_only
@pytest.mark.parametrize("again", ["answers", "fails"])
@pytest.mark.parametrize("asked", ["list_panes", "list_panes_complete"])
def test_a_session_made_after_the_listing_found_none_is_listed(
    asked: str, again: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between ``list-panes -a`` on an empty server and the check of it."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        here.dedicate()
        own = here.sockets[0]
        here.tmux(own, "start-server", ";", "set-option", "-s", "exit-empty", "off")
        backend = here.backend(own)
        run = here.faults.run
        listings = [0]

        def made_meanwhile(argv, **kwargs):  # type: ignore[no-untyped-def]
            argv = list(argv)
            command = here.own_command(argv)
            if command == "list-panes":
                listings[0] += 1
                if listings[0] == 2 and again == "fails":
                    raise subprocess.CalledProcessError(1, argv, "", "refused by the test")
            elif command == "list-sessions" and listings[0] == 1:
                here.tmux(own, "new-session", "-d", "-s", "mine", "sleep 600")
            return run(argv, **kwargs)

        monkeypatch.setattr(here.faults, "run", made_meanwhile)

        if again == "answers":
            (pane,) = getattr(backend, asked)()
            assert pane.session == "mine"
        else:
            failure = PaneListingError if asked == "list_panes_complete" else ServerQueryError
            with pytest.raises(failure, match="refused by the test"):
                getattr(backend, asked)()
        assert listings[0] == 2  # one more try, no more


@posix_only
def test_a_session_made_meanwhile_does_not_refuse_a_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Our own server is empty, a legacy one holds another connection."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), (), legacy=True)) as here:
        here.dedicate()
        state = _Stated(here, "empty", "other")
        run, sessions = here.faults.run, state.router.list_sessions
        # Not the listing a launch makes first, whose failure costs nothing.
        listed, failed = [False], [False]

        def seen():  # type: ignore[no-untyped-def]
            listed[0] = True
            return sessions()

        monkeypatch.setattr(state.router, "list_sessions", seen)

        def made_meanwhile(argv, **kwargs):  # type: ignore[no-untyped-def]
            argv = list(argv)
            command = here.own_command(argv)
            done = run(argv, **{**kwargs, "check": False}) if command == "list-panes" else None
            if done is not None:
                if listed[0] and "no current target" in done.stderr and not failed[0]:
                    failed[0] = True
                    here.tmux(state.own, "new-session", "-d", "-s", "mine", "sleep 600")
                if done.returncode and kwargs.get("check", True):
                    raise subprocess.CalledProcessError(
                        done.returncode, argv, done.stdout, done.stderr
                    )
                return done
            return run(argv, **kwargs)

        monkeypatch.setattr(here.faults, "run", made_meanwhile)

        success, running, said = state.launch("single")

        assert failed[0]
        assert success and not running and not said, said
        assert _running(here) == ["api", "web"]


@pytest.mark.parametrize("lasts", [False, True], ids=["passes", "goes-on"])
def test_an_adopted_connection_outlives_a_group_launch_refused_up_front(
    lasts: bool, qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its outside copy is closed, and only then does the server stop answering."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        here.dedicate()
        assert (
            here.service(here.backend(here.sockets[0])).launch(_document((("web",),)), "db").success
        )
        window, shown = _adopting_window(here, _document((("web",),)), ("web",), monkeypatch)
        session = window._services.session
        run, launch_group = here.faults.run, session.launch_group
        down = [False]

        def faulty(argv, **kwargs):  # type: ignore[no-untyped-def]
            argv = list(argv)
            if down[0] and here.own_command(argv) == "list-panes":
                raise subprocess.TimeoutExpired(argv, 5)
            return run(argv, **kwargs)

        def close_outside_copy(*_args: object, **_kwargs: object) -> bool:
            down[0] = True
            return True

        def refused(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
            result = launch_group(*args, **kwargs)
            assert not result.success and "was not launched" in result.errors[0], result
            down[0] = lasts
            return result

        monkeypatch.setattr(here.faults, "run", faulty)
        monkeypatch.setattr(window, "_adopt_pid_via_dialog", close_outside_copy)
        monkeypatch.setattr(session, "launch_group", refused)

        window._launch_group(window._document.groups[0])

        resumed = _running(here).count("web") == 1
        named = any("'web' (web) was closed outside CPSM and was not resumed" in s for s in shown)
        assert (resumed, named) == (not lasts, lasts), shown


@pytest.mark.parametrize(
    "layout",
    [("web", "db"), ("web", "api")],
    ids=["outside-the-layout", "in-the-slot-that-failed"],
)
def test_an_adopted_connection_is_resumed_when_a_member_fails(
    layout: tuple[str, ...], qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        here.faults.fault = Fault("split-window", "refused", True)
        window, shown = _adopting_window(here, _document((layout,)), ("api",), monkeypatch)

        window._launch_group(window._document.groups[0])

        assert _sessions_run(here) == ["api", "web"]
        assert "a pane of viewport" in " ".join(shown)
        assert "Launched group" not in window.statusBar().currentMessage()
        window.close()


def test_an_adopted_connection_the_layout_started_is_not_started_twice(
    qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        window, shown = _adopting_window(here, _document((("web", "api"),)), ("api",), monkeypatch)

        resume = MagicMock()  # resuming it again would restart it
        monkeypatch.setattr(window._services.session, "resume", resume)

        window._launch_group(window._document.groups[0])
        resume.assert_not_called()

        assert _sessions_run(here) == ["api", "web"] and shown == []
        assert "Launched group" in window.statusBar().currentMessage()
        window.close()


def test_an_adopted_connection_is_resumed_when_the_group_launch_raises(
    qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        window, shown = _adopting_window(here, _document((("web",),)), ("api",), monkeypatch)

        def broken(*_a: object, **_kw: object) -> None:
            raise RuntimeError("the layout broke")

        monkeypatch.setattr(window._services.session, "launch_group", broken)

        window._launch_group(window._document.groups[0])

        assert _sessions_run(here) == ["api"]
        assert shown == ["the layout broke"]
        window.close()


@pytest.mark.parametrize("answer", ["none", "raises"])
def test_an_adopted_connection_that_cannot_be_checked_is_named_and_not_started(
    answer: str, qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        window, shown = _adopting_window(here, _document((("web",),)), ("api",), monkeypatch)
        service = window._services.session
        asked: list[int] = []

        def unsure(*_a: object, **_kw: object) -> bool | None:
            asked.append(1)
            if len(asked) == 1:  # before the outside copy is closed
                return False
            if answer == "raises":
                raise RuntimeError("the server does not answer")
            return None

        monkeypatch.setattr(service, "is_running", unsure)

        window._launch_group(window._document.groups[0])

        assert _sessions_run(here) == ["web"]
        (said,) = shown
        assert "(api) was closed outside CPSM and was not resumed" in said
        why = "the server does not answer" if answer == "raises" else "Could not tell whether it is"
        assert why in said
        window.close()


@pytest.mark.parametrize("how", ["raises", "fails"])
def test_one_resume_that_fails_does_not_stop_the_next(
    how: str, qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        window, shown = _adopting_window(here, _document((("web",),)), ("api", "db"), monkeypatch)
        service = window._services.session
        resume = service.resume

        def flaky(doc: CpsmDocument, cid: str, **kwargs: object) -> object:
            if cid != "api":
                return resume(doc, cid, **kwargs)
            if how == "raises":
                raise RuntimeError("no launcher")
            return LaunchResult(False, "", cid, errors=["no launcher"])

        monkeypatch.setattr(service, "resume", flaky)

        window._launch_group(window._document.groups[0])

        assert _sessions_run(here) == ["db", "web"]
        (said,) = shown
        assert "api" in said and "no launcher" in said
        window.close()


@pytest.mark.parametrize("stop", ["cancelled", "server"])
def test_what_was_adopted_before_the_launch_stopped_is_resumed(
    stop: str, qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        window, _shown = _adopting_window(here, _document((("web",),)), ("api", "db"), monkeypatch)
        service = window._services.session
        if stop == "cancelled":
            monkeypatch.setattr(
                window, "_adopt_pid_via_dialog", lambda _d, name, **_kw: name != "db"
            )
        else:
            is_running = service.is_running

            def refuse_db(doc: CpsmDocument, cid: str, **kwargs: object) -> bool:
                if cid == "db":
                    raise RuntimeError("the server does not answer")
                return is_running(doc, cid, **kwargs)

            monkeypatch.setattr(service, "is_running", refuse_db)

        window._launch_group(window._document.groups[0])

        assert _sessions_run(here) == ["api"]
        window.close()


# ---------------------------------------------------------------------------
# A pane the layout wants is never in what the user is told to stop
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("extra", [False, True], ids=["wanted-only", "with-a-removed-one"])
def test_a_refused_move_off_a_removed_monitor_is_said_once(
    extra: bool, qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    second = ("db", "api") if extra else ("db",)
    with world(Scenario((("web",), second), ())) as here:
        here.start()
        before = here.panes()
        here.faults.fault = Fault("join-pane", "refused", True)
        window, shown = _adopting_window(here, _document((("web", "db"),)), (), monkeypatch)

        window._launch_group(window._document.groups[0])

        said = "\n".join(shown)
        assert said.count("'db' was not moved") == 1
        assert "Session '" not in said.replace("in session '", "") and "stop it" not in said
        if extra:
            # Only the pane the layout no longer has is named.
            assert "'api' was left running" in said and "kill that pane" in said
            assert "'db' was left running" not in said
        else:
            assert len(shown) == 1, shown
        assert before.items() <= here.panes().items()  # db is still running
        window.close()


def test_a_session_holding_the_users_own_pane_is_not_to_be_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",), ("db",)), ())) as here:
        here.start()
        mon1 = "cpsm-group-grp-mon-1"
        here.tmux(here.sockets[0], "split-window", "-d", "-t", mon1, "sleep 600")

        result = here.service(here.backend(here.sockets[0])).launch_group(
            _document((("web",), ())), "grp"
        )

        (note,) = [w for w in result.warnings if w.endswith(LEFT_RUNNING)]
        assert "kill any pane in it that you no longer want" in note and "stop" not in note


# ---------------------------------------------------------------------------
# After a refused split, and with a connection that could not be moved
# ---------------------------------------------------------------------------


def _arranged(*monitors: tuple[tuple[str | None, ...], ...]) -> CpsmDocument:
    """Per monitor, the connections of each of its viewports."""
    document = _document(())
    document.screen_layouts[0].monitors.extend(
        Monitor(
            viewports=[
                Viewport(
                    id=f"v{number}-{index}",
                    geometry_pct=GeometryPct(x=50 * index, y=0, w=50, h=100),
                    panes=[Pane(connection_id=i) for i in ids],
                )
                for index, ids in enumerate(viewports)
            ]
        )
        for number, viewports in enumerate(monitors)
    )
    return document


def test_a_refused_split_does_not_stop_the_later_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), ())) as here:
        socket = here.sockets[0]
        service = here.service(here.backend(socket))
        assert service.launch_group(_arranged((("web", "api"), ("db",))), "grp").success
        (api,) = (row[0] for row in here.panes().values() if _runs(row, "api"))
        here.tmux(socket, "send-keys", "-t", api, "C-c", "")
        deadline = time.monotonic() + 10
        while here.tmux(socket, "display-message", "-p", "-t", api, "#{pane_dead}").strip() != "1":
            assert time.monotonic() < deadline, "api did not exit"
            time.sleep(0.05)
        here.faults.fault = Fault("split-window", "refused", True)

        # After the empty slot that needs a split: db to move, api to restart.
        service.launch_group(_arranged((("web", None, "db", "api"),)), "grp")

        fmt = "#{window_index}|#{pane_dead}|#{pane_start_command}"
        rows = here.tmux(socket, "list-panes", "-s", "-t", f"={_MON0}:", "-F", fmt).splitlines()
        live = {
            cid: window
            for window, dead, command in (row.split("|", 2) for row in rows)
            for cid in _IDS
            if dead == "0" and f"cpsm-launcher-{cid}-" in command
        }
        assert live == {"web": "0", "db": "0", "api": "0"}


@pytest.mark.parametrize("refused", ["once", "always"])
def test_what_could_not_be_moved_is_not_started_in_its_new_session(
    refused: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web", "db"),), ())) as here:
        here.start()
        # Refused once, the session is made after the move has failed.
        here.faults.calls = {}
        here.faults.fault = Fault("new-session", "refused", refused == "always")

        result = here.service(here.backend(here.sockets[0])).launch_group(
            _document((("web",), ("db",))), "grp"
        )

        assert not result.success
        assert _sessions_run(here) == ["db", "web"]
        (db,) = [r for r in result.member_results if r.connection_id == "db"]
        assert "'db' was not moved" in db.errors[0]
        assert len(here.panes()) == (3 if refused == "once" else 2)  # db's slot is empty


@pytest.mark.parametrize("made", ["new-window", "split-pane", "new-window-on-relaunch"])
def test_what_could_not_be_moved_is_not_also_reported_as_not_created(
    made: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    relaunch = made == "new-window-on-relaunch"
    running: Layout = (("web", "db"), ("api",)) if relaunch else (("web", "db"),)
    with world(Scenario(running, ())) as here:
        here.start()
        backend = here.backend(here.sockets[0])
        refuse = MagicMock(side_effect=RuntimeError("refused by the test"))
        if not relaunch:
            # The move fails for want of its session, which is then made.
            here.faults.calls = {}
            here.faults.fault = Fault("new-session", "refused", False)
        else:
            monkeypatch.setattr(backend, "join_pane", refuse)
        method = "split_pane" if made == "split-pane" else "new_window"
        monkeypatch.setattr(backend, method, refuse)
        last = (("api", "db"),) if made == "split-pane" else (("api",), ("db",))

        result = here.service(backend).launch_group(_arranged((("web",),), last), "grp")

        (db,) = [r for r in result.member_results if r.connection_id == "db"]
        assert "'db' was not moved" in db.errors[0]
        assert any("refused by the test" in e for e in result.errors), result.errors


@pytest.mark.parametrize("refused", ["the-tree-only", "every-layout"])
def test_the_gui_says_a_layout_was_not_applied_as_drawn(
    refused: str, qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QMessageBox

    from cpsm.ui.main_window import MainWindow

    monkeypatch.setenv("HOME", tempfile.gettempdir())
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "exec", lambda box: shown.append(box.text()) or 0)
    with world(Scenario((), ())) as here:
        # The first layout asked for is the split tree; a preset follows it.
        here.faults.fault = Fault("select-layout", "refused", refused == "every-layout")
        window = MainWindow()
        window._services = MagicMock(session=here.service(here.backend(here.sockets[0])))
        window._document = _document((("web", "db"),))
        monkeypatch.setattr(window, "_ensure_auth_for_connection", lambda conn: True)
        monkeypatch.setattr(window, "_resolve_launch_conflicts", lambda ids: {})
        monkeypatch.setattr(window, "_query_live_monitors", lambda: None)

        window._launch_group(window._document.groups[0])

        (said,) = shown
        assert said.startswith("tmux refused the arrangement of ")
        assert said.endswith("so the layout was not applied as drawn.")
        assert here.faults.calls["select-layout"] == 2
        assert "Launched group" in window.statusBar().currentMessage()
        window.close()


@posix_only
def test_what_was_already_running_is_not_said_to_be_doubled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((), (), legacy=True)) as here:
        primary = here.service(here.backend(here.sockets[0]))
        assert primary.launch(_document((("web",),)), "web").success
        here.tmux(here.sockets[-1], "new-session", "-d", "-s", "theirs", "sleep 600")
        here.faults.fault = Fault("list-sessions", "refused", True, legacy=True)
        service = here.service(here.router())

        # web runs already; api, beside it, shows the server does go unanswered.
        again = service.launch(_document((("web",),)), "web")
        started = service.launch(_document((("web",),)), "api")

        assert again.success and again.already_running and _twice(again) == "", again
        assert _twice(started) == "api may now be running twice."


# ---------------------------------------------------------------------------
# Known limits of adopt, as SPEC 5.4 and 5.7 state them.  A fix changes both.
# ---------------------------------------------------------------------------


def _marking_adopted(here: World, window: object, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What each launcher rendered was made from, "adopted" standing for --continue."""
    used: list[str] = []

    def _mutate(doc: CpsmDocument, cid: str) -> CpsmDocument:
        connections = [
            c.model_copy(update={"project_folder": "adopted"}) if c.id == cid else c
            for c in doc.connections
        ]
        return doc.model_copy(update={"connections": connections})

    here.templates.render.side_effect = lambda _p, conn, **_kw: (
        used.append(conn.project_folder) or _RUNS
    )
    monkeypatch.setattr(window, "_mutate_doc_with_continue", _mutate)
    return used


@pytest.mark.parametrize(
    ("running", "kind", "used_for", "copies"),
    [
        ((), "refused", ["adopted", "work"], 1),
        ((("web",),), "lost", ["adopted", "adopted"], 2),
        ((("web",),), None, ["adopted", "work"], 2),
    ],
    ids=["first-start-fails", "restart-reply-lost", "restarted-in-place"],
)
def test_one_resumed_instance_and_the_stated_exceptions(
    running: Layout,
    kind: str | None,
    used_for: list[str],
    copies: int,
    qapp: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario(running, ())) as here:
        if running:
            here.start()
        window, _ = _adopting_window(here, _document((("web",), ("web",))), ("web",), monkeypatch)
        used = _marking_adopted(here, window, monkeypatch)
        here.faults.calls = {}
        here.faults.fault = None if kind is None else Fault("respawn-pane", kind, False)

        window._launch_group(window._document.groups[0])

        assert used == used_for
        assert _sessions_run(here) == ["web"] * copies
        window.close()


def test_a_failed_in_place_resume_is_named_and_not_tried_again(
    qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), ())) as here:
        here.start()
        before = here.panes()
        window, shown = _adopting_window(here, _document((("web",),)), ("web",), monkeypatch)
        used = _marking_adopted(here, window, monkeypatch)
        here.faults.calls = {}
        here.faults.fault = Fault("respawn-pane", "refused", False)

        window._launch_group(window._document.groups[0])

        (said,) = shown
        assert said.startswith("web: ") and "respawn-pane" in said
        assert used == ["adopted"] and here.panes() == before
        window.close()


def test_a_cancel_after_sigterm_resumes_nothing(
    qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QPushButton

    from cpsm.ui.dialogs import adopt_session
    from cpsm.ui.main_window import MainWindow

    monkeypatch.setenv("HOME", tempfile.gettempdir())
    signalled: list[int] = []
    monkeypatch.setattr(adopt_session, "send_sigterm", lambda pid: signalled.append(pid) or True)
    monkeypatch.setattr(adopt_session, "is_pid_alive", lambda _pid: True)  # not gone yet

    def _sigterm_then_cancel(dialog: adopt_session.AdoptSessionDialog) -> int:
        for name in ("btn_adopt_sigterm", "btn_adopt_cancel"):
            # The last: a replaced row's buttons linger until deleted.
            dialog.findChildren(QPushButton, name)[-1].click()
        return 0

    monkeypatch.setattr(adopt_session.AdoptSessionDialog, "exec", _sigterm_then_cancel)
    with world(Scenario((), ())) as here:
        window, _ = _adopting_window(here, _document((("web",),)), ("web",), monkeypatch)
        monkeypatch.setattr(
            window, "_adopt_pid_via_dialog", MainWindow._adopt_pid_via_dialog.__get__(window)
        )
        outside = MagicMock(pid=4242, kind="claude", cwd="", host="", tty="", cmdline="")
        window._services.discovery.find_for_connection.return_value = outside

        window._launch_group(window._document.groups[0])

        assert signalled == [4242]
        assert here.panes() == {}
        window.close()


def test_a_cancel_after_sigterm_leaves_a_reconnect_undone(
    qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QPushButton

    from cpsm.ui.dialogs import adopt_session
    from cpsm.ui.main_window import MainWindow

    monkeypatch.setenv("HOME", tempfile.gettempdir())
    signalled: list[int] = []
    monkeypatch.setattr(adopt_session, "send_sigterm", lambda pid: signalled.append(pid) or True)
    monkeypatch.setattr(adopt_session, "is_pid_alive", lambda _pid: True)  # not gone yet

    def _sigterm_then_cancel(dialog: adopt_session.AdoptSessionDialog) -> int:
        for name in ("btn_adopt_sigterm", "btn_adopt_cancel"):
            dialog.findChildren(QPushButton, name)[-1].click()
        return 0

    monkeypatch.setattr(adopt_session.AdoptSessionDialog, "exec", _sigterm_then_cancel)
    with world(Scenario((("web",),), ())) as here:
        here.start()
        before = here.panes()
        window, shown = _adopting_window(here, _document((("web",),)), ("web",), monkeypatch)
        monkeypatch.setattr(
            window, "_adopt_pid_via_dialog", MainWindow._adopt_pid_via_dialog.__get__(window)
        )
        outside = MagicMock(pid=4242, kind="claude", cwd="", host="", tty="", cmdline="")
        window._services.discovery.find_for_connection.return_value = outside
        here.faults.calls = {}

        window._reconnect_connection(window._document.connections[0])

        assert signalled == [4242] and shown == []
        assert here.panes() == before
        assert "respawn-pane" not in here.faults.calls
        window.close()


#: tmux commands that change an option, a hook or an environment.
_SETTINGS = {"set-option", "set-window-option", "set-environment", "set-hook", "source-file"}


def _remain_on_exit(here: World, socket: Path, *value: str) -> str:
    """Set the option on window 0 of the monitor session, if given; return it."""
    target = ("-t", f"={_MON0}:0")
    if value:
        here.tmux(socket, "set-window-option", *target, "remain-on-exit", *value)
    return here.tmux(socket, "show-options", "-w", "-v", *target, "remain-on-exit").strip()


@pytest.mark.parametrize(
    "legacy", [pytest.param(True, marks=posix_only), False], ids=["legacy", "own"]
)
def test_a_relaunch_sets_remain_on_exit_again_only_on_cpsms_own_server(
    legacy: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web", "db"),), (), legacy=legacy)) as here:
        here.start()
        socket = here.sockets[-1]
        assert _remain_on_exit(here, socket, "off") == "off"
        service = here.service(here.router())
        here.faults.calls, here.faults.legacy_calls = {}, {}

        assert service.launch_group(_document((("web", "db"),)), "grp").success

        sent = here.faults.legacy_calls if legacy else here.faults.calls
        assert "list-panes" in sent  # it was the server relaunched on
        assert _SETTINGS & set(sent) == (set() if legacy else {"set-window-option"})
        assert _remain_on_exit(here, socket) == ("off" if legacy else "on")


@posix_only
@pytest.mark.parametrize("action", ["new-pane", "reconnect", "resume", "attach"])
def test_no_setting_of_a_legacy_server_is_changed(
    action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without scope isolation, which borrows a pane's remain-on-exit for a
    respawn; and with no new window, which is given that option."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), (), legacy=True)) as here:
        here.start()
        document = _document((("web",),))
        router = here.router()
        service = here.service(router)
        (pane,) = [p for p in router.list_panes(None) if p.session == _MON0]
        here.faults.legacy_calls = {}

        if action == "new-pane":
            assert service.launch_group(_document((("web", "db"),)), "grp").success
        elif action == "reconnect":
            assert service.reconnect_in_place(document, "web").success
        elif action == "resume":
            assert service.resume(document, "web", group_id="grp").success
        else:
            assert service.attach_pane(pane.id, pane.start_command, "web") is not None

        sent = set(here.faults.legacy_calls)
        assert ("list-sessions" if action == "attach" else "respawn-pane") in sent
        assert not sent & _SETTINGS


@posix_only
@pytest.mark.parametrize("runs", ["", "sleep 600"], ids=["a-shell", "a-default-command"])
def test_a_window_added_on_a_legacy_server_costs_only_its_unused_shell(
    runs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web", "api"),), (), legacy=True)) as here:
        here.start()
        socket = here.sockets[-1]
        # The user's own pane beside CPSM's; api is about to leave the layout.
        here.tmux(socket, "split-window", "-d", "-t", f"={_MON0}:0", "sleep 600")
        # With one, the window's first pane is not bare: only the launch,
        # which knows it has just made it, can tell that nothing is lost.
        here.tmux(socket, "set-option", "-g", "default-command", runs)
        ids = "#{pane_id}|#{pane_pid}"
        before = set(here.tmux(socket, "list-panes", "-a", "-F", ids).splitlines())
        sent: list[list[str]] = []
        run = here.faults.run

        def _record(argv, **kwargs):  # type: ignore[no-untyped-def]
            if list(argv)[1:3] == ["-S", str(socket)]:
                sent.append(list(argv)[3:])
            return run(argv, **kwargs)

        monkeypatch.setattr(here.faults, "run", _record)

        result = here.service(here.router()).launch_group(_arranged((("web",), ("db",))), "grp")

        assert result.success, result
        assert before <= set(here.tmux(socket, "list-panes", "-a", "-F", ids).splitlines())
        ((command, _t, killed),) = [argv for argv in sent if argv[0].startswith("kill-")]
        assert command == "kill-pane"
        assert killed not in {row.split("|")[0] for row in before}
        added = here.tmux(
            socket, "list-panes", "-t", f"={_MON0}:1", "-F", "#{pane_id}|#{pane_start_command}"
        ).splitlines()
        # The new window holds db and no spare shell.
        (row,) = added
        assert "cpsm-launcher-db-" in row and not row.startswith(f"{killed}|")


def test_a_cancel_after_a_force_kill_does_not_adopt(
    qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QPushButton

    from cpsm.ui.dialogs import adopt_session

    killed: list[int] = []
    monkeypatch.setattr(adopt_session, "send_sigkill", killed.append)
    monkeypatch.setattr(adopt_session, "is_pid_alive", lambda _pid: True)  # not gone yet
    outside = MagicMock(pid=4242, kind="claude", cwd="", host="", tty="", cmdline="")
    dialog = adopt_session.AdoptSessionDialog(outside, "web", timeout_ms=0)

    # The last: a replaced row's buttons linger until deleted.
    for name in ("btn_adopt_close_self", "btn_adopt_sigkill", "btn_adopt_cancel"):
        dialog.findChildren(QPushButton, name)[-1].click()

    assert killed == [4242] and not dialog.adopted


@posix_only
def test_a_server_that_went_unanswered_is_not_asked_again_before_a_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), (), legacy=True)) as here:
        here.start()
        router = here.router()
        here.faults.fault = Fault("list-sessions", "timeout", True, legacy=True)
        with router.launching():
            router.list_sessions()
            with pytest.raises(PaneListingError, match="did not answer earlier in this launch"):
                router.list_panes_complete()


@pytest.mark.parametrize("command", ["new-window", None], ids=["a-group-failed", "all-launched"])
def test_a_scene_succeeds_only_when_every_group_did(
    command: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    document = _needing_nothing("db", "side")
    scene = Scene(id="day", groups=["grp"], on_conflict="error")
    with world(Scenario((), ())) as here:
        here.faults.fault = None if command is None else Fault(command, "refused", True)
        service = here.service(here.backend(here.sockets[0]))
        monkeypatch.setattr(service._config, "find_scene", lambda _doc, _key: scene)

        result = service.launch_scene(document, "day")

        assert result.success == (command is None), result


def test_a_session_of_a_removed_monitor_that_will_not_die_says_to_stop_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",), ("db",)), ())) as here:
        here.start()
        here.faults.fault = Fault("kill-session", "refused", True)

        result = here.service(here.backend(here.sockets[0])).launch_group(
            _document((("web",),)), "grp"
        )

        (said,) = [w for w in result.warnings if w.endswith(LEFT_RUNNING)]
        assert said.startswith("Could not remove session 'cpsm-group-grp-mon-1': ")
        assert said.endswith("; stop it to remove it.")


def test_the_gui_does_not_show_that_remain_on_exit_could_not_be_set(
    qapp: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QMessageBox

    from cpsm.ui.main_window import MainWindow

    monkeypatch.setenv("HOME", tempfile.gettempdir())
    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _w, _title, text: shown.append(text))
    monkeypatch.setattr(QMessageBox, "exec", lambda box: shown.append(box.text()) or 0)
    with world(Scenario((("web",),), ())) as here:
        here.start()
        here.faults.fault = Fault("set-window-option", "refused", True)
        service = here.service(here.backend(here.sockets[0]))
        results: list[object] = []
        launch = service.launch_group
        monkeypatch.setattr(
            service,
            "launch_group",
            lambda *a, **kw: results.append(launch(*a, **kw)) or results[-1],
        )
        window = MainWindow()
        window._services = MagicMock(session=service)
        window._document = _document((("web",),))
        monkeypatch.setattr(window, "_ensure_auth_for_connection", lambda conn: True)
        monkeypatch.setattr(window, "_resolve_launch_conflicts", lambda ids: {})
        monkeypatch.setattr(window, "_query_live_monitors", lambda: None)

        window._launch_group(window._document.groups[0])

        (result,) = results
        assert any("remain-on-exit" in w for w in result.warnings)  # type: ignore[attr-defined]
        assert shown == [] and "Launched group" in window.statusBar().currentMessage()
        window.close()


def test_a_relaunch_without_window_0_sets_remain_on_exit_on_no_other_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """tmux takes "0" for the start of a window name when no window 0 is there."""
    monkeypatch.setenv("HOME", tempfile.gettempdir())
    with world(Scenario((("web",),), ())) as here:
        here.start()
        socket = here.sockets[0]
        here.tmux(socket, "move-window", "-s", f"{_MON0}:0", "-t", f"{_MON0}:1")
        here.tmux(socket, "rename-window", "-t", f"{_MON0}:1", "0-mine")
        here.tmux(socket, "set-window-option", "-u", "-t", f"{_MON0}:1", "remain-on-exit")
        before = here.panes()
        document = _needing_nothing("web", "0-mine")
        document.screen_layouts[0].monitors[0].viewports[0].panes = []

        result = here.service(here.backend(socket)).launch_group(document, "grp")

        assert result.success, result
        assert here.panes() == before
        listed = here.tmux(socket, "list-windows", "-a", "-F", "#{window_index} #{window_name}")
        assert listed.split() == ["1", "0-mine"]
        shown = here.tmux(socket, "show-window-options", "-t", f"{_MON0}:1")
        assert "remain-on-exit" not in shown
