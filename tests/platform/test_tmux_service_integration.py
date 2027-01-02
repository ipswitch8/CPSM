# -*- coding: utf-8 -*-
"""The dedicated server as a systemd service, next to a legacy server.

Every socket here is private to one test: the dedicated server has a unique
``-L`` name (so a unique unit) inside the suite's private ``TMUX_TMPDIR``, and
the stand-in for the legacy default server is ``-S <tmp>/legacy``.  Each unit
is checked to be gone at the end.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from cpsm.controllers.layout_controller import LayoutController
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
from cpsm.platform import scope_isolation
from cpsm.platform.legacy_scope import start_scope
from cpsm.platform.process_runner import ProcessRunner
from cpsm.platform.routing_backend import CrossServerError, RoutingTmuxBackend, socket_file
from cpsm.platform.scope_isolation import ScopeIsolation, SessionCaps
from cpsm.platform.tmux_backend import OWN_SERVER_PROBLEM, ServerQueryError, TmuxBackend
from cpsm.platform.tmux_server import PANE_ENV_VARS, ServerStartError, server_unit_name
from cpsm.services.pane_command import build_pane_command
from cpsm.services.session_service import (
    UNANSWERED_SERVER,
    SessionService,
    _extract_cpsm_conn_id,
)
from cpsm.workers.reconnect_worker import ReconnectWorker
from cpsm.workers.status_poller import PaneState, StatusPoller

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("user_systemd"),
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="systemd user scopes"),
]

_CAPS = SessionCaps(memory_max=96 * 1024**2, memory_swap_max=0)
_SCRIPT = "#!/bin/bash\nexec sleep 120\n"


def _run(*argv: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=30, check=check)


def _require_user_scopes() -> None:
    if shutil.which("tmux") is None or shutil.which("systemd-run") is None:
        pytest.skip("tmux or systemd-run not installed")
    unit = f"cpsm-probe-it-{uuid.uuid4().hex}"
    probe = _run(*ScopeIsolation(_CAPS).argv(unit, "probe"), "true")
    if probe.returncode != 0:
        pytest.skip(f"no usable systemd user manager: {probe.stderr.strip()}")


def _unit_properties(unit: str, *names: str) -> dict[str, str]:
    args = [arg for name in names for arg in ("-p", name)]
    out = _run("systemctl", "--user", "show", unit, *args, check=True).stdout
    return dict(line.split("=", 1) for line in out.splitlines())


def _cgroup(pid: int) -> str:
    return _run("ps", "-ww", "-o", "cgroup:500=", "-p", str(pid)).stdout.strip()


def _ppid(pid: int) -> int:
    return int(_run("ps", "-o", "ppid=", "-p", str(pid)).stdout)


def _wait(condition: Callable[[], bool], message: str, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, message
        time.sleep(0.05)


class _Recorder(ProcessRunner):
    """A real runner that remembers every argv."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def run(self, argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        return super().run(argv, **kwargs)


@dataclass
class Servers:
    socket: str
    unit: str
    legacy_socket: Path
    tmp: Path
    legacy_runner: _Recorder

    def dedicated(self) -> TmuxBackend:
        return TmuxBackend(socket_name=self.socket, dedicated=True)

    def router(self) -> RoutingTmuxBackend:
        legacy = TmuxBackend(
            socket_path=self.legacy_socket, start_server=False, runner=self.legacy_runner
        )
        return RoutingTmuxBackend(self.dedicated(), [legacy])

    def legacy_tmux(self, *args: str) -> str:
        return _run("tmux", "-S", str(self.legacy_socket), *args, check=True).stdout

    def unit_loaded(self) -> bool:
        return _unit_properties(f"{self.unit}.service", "LoadState")["LoadState"] != "not-found"


@pytest.fixture
def servers(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Servers]:
    _require_user_scopes()
    home = tmp_path_factory.mktemp("t")
    monkeypatch.setenv("HOME", str(home))  # no user tmux.conf
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    socket = f"cpsm-it-{uuid.uuid4().hex[:8]}"
    found = Servers(socket, server_unit_name(socket), home / "legacy", home, _Recorder())
    scope_isolation.set_active(ScopeIsolation(_CAPS))
    try:
        yield found
    finally:
        scope_isolation.deactivate()
        _run("tmux", "-L", socket, "-N", "kill-server")
        _run("tmux", "-S", str(found.legacy_socket), "-N", "kill-server")
        _run("systemctl", "--user", "stop", f"{found.unit}.service")
        _wait(lambda: not found.unit_loaded(), "test server unit left behind")


# What these tests may see of the environment they run in.
_ENV_KEPT = (
    "HOME",
    "XDG_CONFIG_HOME",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "TMUX_TMPDIR",
)
_SYSTEM_PATH = "/usr/bin:/bin"


@pytest.fixture
def clean_env(servers: Servers, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the runner's real variables (API keys among them) out of the panes."""
    for name in list(os.environ):
        if name not in _ENV_KEPT:
            monkeypatch.delenv(name)
    monkeypatch.setenv("PATH", _SYSTEM_PATH)


def _env_script(out: Path, names: Sequence[str]) -> str:
    """Record the variables called *names*, and no others, in *out*."""
    wanted = "|".join(names)
    return (
        f"#!/bin/bash\nenv -0 | grep -zE '^({wanted})=' > {out}.part\n"
        f"mv {out}.part {out}\nexec sleep 120\n"
    )


def _pane_env(
    backend: TmuxBackend, pane_id: str, tmp: Path, label: str, names: Sequence[str]
) -> dict[str, str]:
    out = tmp / f"env-{label}"
    backend.respawn_pane(pane_id, build_pane_command(_env_script(out, names), label, tmp))
    _wait(out.exists, f"pane {label} wrote no environment")
    entries = out.read_text(encoding="utf-8").split("\0")
    seen = dict(e.split("=", 1) for e in entries if "=" in e)
    # Names only: pytest prints what an assertion is made of.
    extra = sorted(set(seen).difference(names))
    assert not extra, "variables that were not asked for were written"
    return seen


# ---------------------------------------------------------------------------
# R1: where the server lives
# ---------------------------------------------------------------------------


def test_server_is_a_capped_service_that_outlives_its_starter(servers: Servers) -> None:
    script = textwrap.dedent(
        f"""
        from cpsm.platform import scope_isolation
        from cpsm.platform.scope_isolation import ScopeIsolation, SessionCaps
        from cpsm.platform.tmux_backend import TmuxBackend

        scope_isolation.set_active(ScopeIsolation(SessionCaps({_CAPS.memory_max}, 0)))
        TmuxBackend(socket_name={servers.socket!r}, dedicated=True).new_session("it", 200, 50)
        """
    )
    starter = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60, check=False
    )
    assert starter.returncode == 0, starter.stderr

    backend = servers.dedicated()
    pid = backend.server_pid()
    assert pid is not None
    assert _cgroup(pid).endswith(f"/cpsm.slice/{servers.unit}.service"), _cgroup(pid)
    assert _ppid(pid) != os.getpid()
    shown = _unit_properties(
        f"{servers.unit}.service",
        "ActiveState",
        "MainPID",
        "Type",
        "KillMode",
        "OOMPolicy",
        "MemoryMax",
        "MemorySwapMax",
        "CollectMode",
        "Slice",
    )
    assert shown == {
        "ActiveState": "active",
        "MainPID": str(pid),
        "Type": "forking",
        "KillMode": "process",
        "OOMPolicy": "continue",
        "MemoryMax": str(512 * 1024**2),
        "MemorySwapMax": "0",
        "CollectMode": "inactive-or-failed",
        "Slice": "cpsm.slice",
    }
    # No bootstrap session: only what was asked for.
    assert [s.name for s in backend.list_sessions()] == ["it"]


@pytest.mark.parametrize("workers", ["threads", "processes"])
def test_concurrent_launches_share_one_server(servers: Servers, workers: str) -> None:
    names = [f"it-{i}" for i in range(6)]
    if workers == "threads":
        barrier = threading.Barrier(len(names))
        errors: list[BaseException] = []

        def _launch(name: str) -> None:
            try:
                backend = servers.dedicated()
                barrier.wait()
                backend.new_session(name, width=200, height=50)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_launch, args=(name,)) for name in names]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert errors == []
    else:
        script = textwrap.dedent(
            f"""
            import sys
            from cpsm.platform import scope_isolation
            from cpsm.platform.scope_isolation import ScopeIsolation, SessionCaps
            from cpsm.platform.tmux_backend import TmuxBackend

            scope_isolation.set_active(ScopeIsolation(SessionCaps({_CAPS.memory_max}, 0)))
            backend = TmuxBackend(socket_name={servers.socket!r}, dedicated=True)
            backend.new_session(sys.argv[1], 200, 50)
            """
        )
        children = [
            subprocess.Popen(
                [sys.executable, "-c", script, name], stderr=subprocess.PIPE, text=True
            )
            for name in names
        ]
        for child in children:
            _out, err = child.communicate(timeout=60)
            assert child.returncode == 0, err

    backend = servers.dedicated()
    assert sorted(s.name for s in backend.list_sessions()) == names
    listing = _run("ps", "-ww", "-e", "-o", "args=").stdout.splitlines()
    started = [a for a in listing if f"-L {servers.socket} start-server" in a]
    assert len(started) == 1, started

    first = backend.server_pid()
    backend.new_session("reuse", width=200, height=50)
    assert backend.server_pid() == first

    for name in [*names, "reuse"]:
        backend.kill_session(name)
    _wait(lambda: not servers.unit_loaded(), "server outlived its last session")
    backend.new_session("again", width=200, height=50)
    assert backend.server_pid() not in (None, first)
    assert _cgroup(backend.server_pid() or 0).endswith(f"/{servers.unit}.service")


def test_an_isolated_client_never_starts_the_server_itself(
    servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = servers.dedicated()
    # As if the server went away just after the check.
    monkeypatch.setattr(backend, "_ensure_server", lambda: None)

    with pytest.raises(subprocess.CalledProcessError):
        backend.new_session("it", width=200, height=50)

    assert backend.server_pid() is None
    assert backend.query_sessions() is None


def test_failed_probe_starts_the_server_the_plain_way(
    servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scope_isolation, "_platform", lambda: "linux")
    status = scope_isolation.activate(
        runner=lambda argv: subprocess.CompletedProcess(argv, 1, "", "no user bus")
    )
    assert status.warning == scope_isolation.ISOLATION_WARNING
    backend = servers.dedicated()

    backend.new_session("it", width=200, height=50)

    pid = backend.server_pid()
    assert pid is not None
    assert servers.unit not in _cgroup(pid)
    assert not servers.unit_loaded()


# Stands in for the GUI: it starts the server and a session, then just waits.
_GUI_STAND_IN = """
import time
from cpsm.platform import scope_isolation
from cpsm.platform.scope_isolation import ScopeIsolation, SessionCaps
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.pane_command import build_pane_command

scope_isolation.set_active(ScopeIsolation(SessionCaps({memory}, 0)))
backend = TmuxBackend(socket_name={socket!r}, dedicated=True)
backend.new_session("cpsm-it", 200, 50)
pane = backend.list_panes("cpsm-it")[0].id
backend.respawn_pane(pane, build_pane_command({script!r}, {label!r}, None))
open({ready!r}, "w").close()
time.sleep(600)
"""


def test_killing_the_whole_scope_of_the_starter_leaves_sessions_running(
    servers: Servers,
) -> None:
    """What systemd-oomd did to CPSM: SIGKILL to every process in its scope."""
    ready = servers.tmp / "ready"
    script = _GUI_STAND_IN.format(
        memory=_CAPS.memory_max,
        socket=servers.socket,
        script=_SCRIPT,
        label=f"{servers.socket}-s",
        ready=str(ready),
    )
    scope = f"cpsm-probe-gui-{uuid.uuid4().hex[:8]}"
    starter = subprocess.Popen(
        [*ScopeIsolation(_CAPS).argv(scope, "GUI stand-in"), sys.executable, "-c", script]
    )
    try:
        _wait(ready.exists, "the stand-in started no session")
        backend = servers.dedicated()
        server = backend.server_pid()
        (before,) = backend.list_panes("cpsm-it")

        _run("systemctl", "--user", "kill", "--signal=KILL", f"{scope}.scope", check=True)
        assert starter.wait(timeout=15) == -signal.SIGKILL

        restarted = servers.dedicated()  # a new CPSM reattaches
        assert restarted.server_pid() == server
        (after,) = restarted.list_panes("cpsm-it")
        assert (after.pid, after.dead) == (before.pid, False)
        assert before.pid is not None
        assert "/cpsm-session-" in _cgroup(before.pid)
    finally:
        if starter.poll() is None:
            starter.kill()
            starter.wait(timeout=15)


# ---------------------------------------------------------------------------
# Environment
# ---------------------------------------------------------------------------


_SECRET = "CPSM_TEST_API_KEY"
# What a tmux command file could mangle.
_AWKWARD = "a 'b' \"c\" $HOME ~ #{pane_id} ; \\\n#x\n%if\nend\\"
# Excluded names that tmux does not set itself.
_FOREIGN = ("STY", "WINDOWID", "COLUMNS", "KITTY_WINDOW_ID", "INVOCATION_ID", "CLAUDECODE")


@pytest.mark.usefixtures("clean_env")
def test_panes_see_the_current_environment_even_after_a_restart(
    servers: Servers, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    path = _SYSTEM_PATH
    for name in (*_FOREIGN, "TMUX", "TMUX_PANE"):
        monkeypatch.setenv(name, "from-the-outer-terminal")

    def _set(tag: str) -> dict[str, str]:
        values = {
            "DISPLAY": f":{tag}",
            "WAYLAND_DISPLAY": f"wayland-{tag}",
            "XAUTHORITY": f"/nowhere/xauth {tag}",
            "SSH_AUTH_SOCK": f"/nowhere/agent-{tag};",
            "PATH": f"/nowhere/{tag}:{path}",
            "LANG": "C.UTF-8",
            "LC_TIME": "C",
            "LC_MESSAGES": "POSIX" if tag == "1" else "C",
            _SECRET: f"sk-fake-{tag}",
            "CPSM_TEST_AWKWARD": f"{tag} {_AWKWARD} \u00e9",
            "CPSM_TEST_DASH": "-u",
            "CPSM_TEST_EMPTY": "",
            "CPSM_TEST_GONE": tag,
        }
        for name in PANE_ENV_VARS:
            if name not in values:
                monkeypatch.delenv(name, raising=False)
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        return values

    def _check(seen: dict[str, str], expected: dict[str, str], label: str) -> None:
        assert {name: seen.get(name) for name in expected} == expected, label
        for name in _FOREIGN:
            assert seen.get(name) != "from-the-outer-terminal", (label, name)
        # tmux's own, naming this server and pane.
        assert servers.socket in seen["TMUX"], label
        assert seen["TMUX_PANE"].startswith("%"), label

    runner = _Recorder()
    expected = _set("1")
    names = [*expected, *_FOREIGN, "TMUX", "TMUX_PANE"]
    first = TmuxBackend(socket_name=servers.socket, dedicated=True, runner=runner)
    first.new_session("it", width=200, height=50)
    pane = first.list_panes("it")[0].id
    _check(_pane_env(first, pane, servers.tmp, "one", names), expected, "first")

    # CPSM restarts from a session with other values and variables gone.
    expected = _set("2")
    for name in ("WAYLAND_DISPLAY", "CPSM_TEST_GONE"):
        monkeypatch.delenv(name)
        del expected[name]
    restarted = TmuxBackend(socket_name=servers.socket, dedicated=True, runner=runner)
    split = restarted.split_pane(pane, "h").id
    window = restarted.new_window("it").index
    restarted.new_session("later", width=200, height=50)
    targets = {
        "respawn": pane,
        "split": split,
        "window": restarted.list_panes(f"it:{window}")[0].id,
        "session": restarted.list_panes("later")[0].id,
    }
    for label, target in targets.items():
        seen = _pane_env(restarted, target, servers.tmp, label, names)
        _check(seen, expected, label)
        assert "WAYLAND_DISPLAY" not in seen and "CPSM_TEST_GONE" not in seen, label

    # Values travel on stdin only: not on a command line, not into the log.
    assert not any("sk-fake" in word for call in runner.calls for word in call)
    assert "sk-fake" not in caplog.text


@pytest.mark.usefixtures("clean_env")
def test_removing_a_variable_spares_what_the_server_got_from_elsewhere(
    servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = servers.dedicated()
    monkeypatch.setenv("CPSM_TEST_GONE", "1")
    backend.new_session("it", width=200, height=50)
    backend._run(["set-environment", "-g", "CPSM_TEST_FROM_TMUX_CONF", "kept"])
    monkeypatch.delenv("CPSM_TEST_GONE")

    pane = backend.list_panes("it")[0].id
    names = ["CPSM_TEST_FROM_TMUX_CONF", "CPSM_TEST_GONE"]
    seen = _pane_env(backend, pane, servers.tmp, "kept", names)

    assert seen.get("CPSM_TEST_FROM_TMUX_CONF") == "kept"
    assert "CPSM_TEST_GONE" not in seen


@pytest.mark.usefixtures("clean_env")
def test_plain_started_server_forgets_removed_variables_too(
    servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope_isolation.deactivate()
    backend = servers.dedicated()
    monkeypatch.setenv("CPSM_TEST_GONE", "1")
    backend.new_session("it", width=200, height=50)  # the server inherits it
    monkeypatch.delenv("CPSM_TEST_GONE")

    pane = backend.list_panes("it")[0].id

    # PATH shows that the pane did record its environment.
    seen = _pane_env(backend, pane, servers.tmp, "plain", ["CPSM_TEST_GONE", "PATH"])
    assert list(seen) == ["PATH"]


# ---------------------------------------------------------------------------
# join-pane
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("by_id", [True, False])
def test_join_pane_moves_the_live_pane(servers: Servers, by_id: bool) -> None:
    backend = servers.dedicated()
    backend.new_session("src", width=200, height=50)
    backend.new_session("dst", width=200, height=50)
    moving = backend.list_panes("src")[0]

    moved = backend.join_pane(moving.id if by_id else "src:0.0", "dst:0.0", "h")

    assert (moved.id, moved.pid, moved.session) == (moving.id, moving.pid, "dst")
    assert len(backend.list_panes("dst")) == 2
    assert [s.name for s in backend.list_sessions()] == ["dst"]


# ---------------------------------------------------------------------------
# A legacy server next to the dedicated one
# ---------------------------------------------------------------------------


def _document() -> CpsmDocument:
    connections = [
        LocalShellConnection(id=i, launch_profile="local-shell", project_folder="work")
        for i in ("old", "new", "other")
    ]
    viewport = Viewport(
        id="vp",
        geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
        panes=[Pane(connection_id="old"), Pane(connection_id="other")],
    )
    return CpsmDocument(
        connections=connections,
        screen_layouts=[
            ScreenLayout(id="layout", name="L", monitors=[Monitor(viewports=[viewport])])
        ],
        groups=[Group(id="grp", name="G", members=["old", "other"], default_layout_id="layout")],
    )


def _service(backend: RoutingTmuxBackend, doc: CpsmDocument, tmp: Path) -> SessionService:
    config = MagicMock()
    for kind, items in (
        ("connection", doc.connections),
        ("group", doc.groups),
        ("layout", doc.screen_layouts),
        ("scene", doc.scenes),
    ):
        lookup = {item.id: item for item in items}
        getattr(config, f"find_{kind}").side_effect = lambda d, key, found=lookup: found.get(key)
    templates = MagicMock()
    templates.render.return_value = _SCRIPT
    templates.render_placeholder.return_value = "#!/bin/bash\nexec sleep infinity\n"
    service = SessionService(config, backend, templates, MagicMock(), launcher_tmp_dir=tmp)
    service._spawn_terminal_for_session = MagicMock()  # type: ignore[method-assign]
    return service


def _start_legacy(servers: Servers) -> tuple[str, str]:
    """A server as an earlier CPSM left it; returns its pid and unrelated pane."""
    servers.legacy_tmux("new-session", "-d", "-s", "mine", "sleep 120")
    launcher = build_pane_command(_SCRIPT, "old", servers.tmp, isolate=False)
    servers.legacy_tmux("new-session", "-d", "-s", "cpsm-old", launcher)
    pid = servers.legacy_tmux("display-message", "-p", "#{pid}")
    return pid, _unrelated(servers)


def _unrelated(servers: Servers) -> str:
    return servers.legacy_tmux(
        "list-panes", "-t", "=mine:", "-F", "#{pane_id} #{pane_pid} #{window_layout}"
    )


def _copies_of(backend: RoutingTmuxBackend, connection_id: str) -> list[str]:
    return [
        p.session
        for p in backend.list_panes(None)
        if _extract_cpsm_conn_id(p.start_command) == connection_id
    ]


def _poll_once(backend: RoutingTmuxBackend) -> list[Any]:
    poller = StatusPoller(backend, interval_ms=100)
    poller.poll_complete.connect(lambda _statuses: poller.stop())
    poller.run()
    return list(poller.last_snapshot)


@pytest.mark.parametrize("status", [0, 3], ids=["clean-exit", "failed"])
def test_a_legacy_pane_respawned_in_its_scope_is_dropped_only_if_tmux_would_close_it(
    status: int, servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    _start_legacy(servers)
    backend = servers.router()
    servers.legacy_tmux("set-window-option", "-t", "=cpsm-old:0", "remain-on-exit", "failed")
    servers.legacy_tmux("split-window", "-d", "-t", "=cpsm-old:0", "sleep 600")
    target = backend.list_panes("cpsm-old")[0].id
    (older,) = [legacy for _index, legacy in backend.live_legacy()]
    read_state = older._pane_state

    def _reaped_state(pane_id: str) -> tuple[int | None, bool, int | None] | None:
        # tmux 3.4 may leave the exited child unreaped until another one exits.
        state = read_state(pane_id)
        deadline = time.monotonic() + 10
        while state and state[1] and state[2] is None and time.monotonic() < deadline:
            older._run(["run-shell", "true"])
            state = read_state(pane_id)
        return state

    # Verification then returns only once the pane is dead.
    monkeypatch.setattr(older, "_read_cgroup", lambda pid: "")
    monkeypatch.setattr(older, "_pane_state", _reaped_state)

    backend.respawn_pane(target, build_pane_command(f"exit {status}\n", "old", servers.tmp))

    left = [p for p in backend.list_panes("cpsm-old") if p.id == target]
    assert [(p.dead, p.dead_status) for p in left] == ([] if status == 0 else [(True, status)])


def test_legacy_sessions_are_managed_in_place(servers: Servers) -> None:
    legacy_pid, unrelated = _start_legacy(servers)
    backend = servers.router()
    doc = _document()
    service = _service(backend, doc, servers.tmp)
    primary_argv = ["tmux", "-L", servers.socket, "attach", "-t", "=cpsm-new:"]
    legacy_argv = ["tmux", "-S", str(servers.legacy_socket), "attach", "-t", "=cpsm-old:"]

    # Discovered, attached and polled.
    assert sorted(s.name for s in backend.list_sessions()) == ["cpsm-old", "mine"]
    (old_pane,) = backend.list_panes("cpsm-old")
    assert backend.is_legacy(old_pane.id)
    assert backend.attach_argv("cpsm-old") == legacy_argv
    states = {s.session: s.state for s in _poll_once(backend)}
    assert states == {"cpsm-old": PaneState.CONNECTED, "mine": PaneState.CONNECTED}

    # Launching what already runs there makes no second copy and no new server.
    result = service.launch(doc, "old")
    assert result.success and result.already_running
    assert _copies_of(backend, "old") == ["cpsm-old"]
    assert not servers.unit_loaded()

    # New sessions go to the dedicated socket, where pane ids start at %0 too.
    assert service.launch(doc, "new").success
    assert [s.name for s in backend.primary.list_sessions()] == ["cpsm-new"]
    assert backend.attach_argv("cpsm-new") == primary_argv
    (new_pane,) = backend.list_panes("cpsm-new")
    assert new_pane.id == "%0" and not backend.is_legacy(new_pane.id)
    assert len({p.id for p in backend.list_panes(None)}) == 3
    assert {s.session for s in _poll_once(backend)} == {"cpsm-new", "cpsm-old", "mine"}

    # A group launch leaves the legacy pane where it is and does not copy it.
    group = service.launch_group(doc, "grp")
    assert group.success, group.member_results
    assert any("another tmux server" in w for w in group.warnings), group.warnings
    assert _copies_of(backend, "old") == ["cpsm-old"]
    assert _copies_of(backend, "other") == ["cpsm-group-grp-mon-0"]
    again = service.launch_group(doc, "grp")  # reconcile of the now existing session
    assert again.success
    assert _copies_of(backend, "old") == ["cpsm-old"]
    assert len(backend.list_panes("cpsm-group-grp-mon-0")) == 2
    with pytest.raises(CrossServerError):
        backend.join_pane(old_pane.id, "cpsm-new:0.0", "h")

    # Reconnected in place after its command exits.
    servers.legacy_tmux("set-window-option", "-t", "=cpsm-old:0", "remain-on-exit", "on")
    command = build_pane_command("exit 0\n", "old", servers.tmp)
    backend.respawn_pane(old_pane.id, command)
    _wait(lambda: backend.list_panes("cpsm-old")[0].dead, "legacy pane did not exit")
    command = build_pane_command(_SCRIPT, "old", servers.tmp)
    succeeded: list[str] = []
    worker = ReconnectWorker(
        backend,
        connection_id="old",
        pane_id=old_pane.id,
        launcher_command=command,
        backoff_ms=[100],
        max_attempts=3,
    )
    worker.succeeded.connect(succeeded.append)
    worker.run()
    assert succeeded == [old_pane.id]
    assert _copies_of(backend, "old") == ["cpsm-old"]
    assert not backend.list_panes("cpsm-old")[0].dead

    # Stopped on its own server; everything else there is untouched.
    assert service.kill_session("cpsm-old")
    assert sorted(s.name for s in backend.list_sessions()) == [
        "cpsm-group-grp-mon-0",
        "cpsm-new",
        "mine",
    ]
    assert servers.legacy_tmux("display-message", "-p", "#{pid}") == legacy_pid
    assert _unrelated(servers) == unrelated

    # Once that server has exited it is not asked again.
    servers.legacy_tmux("kill-server")
    assert sorted(s.name for s in backend.list_sessions()) == ["cpsm-group-grp-mon-0", "cpsm-new"]
    asked = len(servers.legacy_runner.calls)
    _poll_once(backend)
    backend.list_sessions()
    backend.list_panes(None)
    backend.displaced_panes()
    assert len(servers.legacy_runner.calls) == asked

    # Nothing CPSM sent to the legacy server could end or start a server.
    sent = [call[3:] for call in servers.legacy_runner.calls if call[1] == "-S"]
    assert sent
    for call in servers.legacy_runner.calls:
        if call[0] == "systemctl":
            # Looking for, and stopping, the empty scope a respawn leaves (R7).
            assert call[2] in ("list-units", "show", "stop"), call
            assert call[2] != "stop" or call[-1].startswith("tmux-spawn-"), call
            continue
        assert "kill-server" not in call and "start-server" not in call, call
        assert "new-session" not in call, call
        assert call[-1] == "-V" or call[3] == "-N", call


def test_dedicated_server_gone_still_reports_legacy_panes(servers: Servers) -> None:
    _start_legacy(servers)
    backend = servers.router()

    assert {p.session for p in backend.list_panes(None)} == {"cpsm-old", "mine"}
    assert not servers.unit_loaded()


def test_connection_in_a_legacy_group_session_is_not_launched_again(servers: Servers) -> None:
    """The session name differs from the one a single launch would use."""
    launcher = build_pane_command(_SCRIPT, "old", servers.tmp, isolate=False)
    servers.legacy_tmux("new-session", "-d", "-s", "cpsm-group-was-mon-0", launcher)
    backend = servers.router()

    result = _service(backend, _document(), servers.tmp).launch(_document(), "old")

    assert result.success and result.already_running
    assert result.session_name == "cpsm-group-was-mon-0"
    assert _copies_of(backend, "old") == ["cpsm-group-was-mon-0"]
    assert not servers.unit_loaded()


def test_reaper_leaves_legacy_panes_and_reaps_dedicated_ones(servers: Servers) -> None:
    """Both servers have a pane ``%0``, both dead; only the dedicated one may go."""
    servers.legacy_tmux("new-session", "-d", "-s", "cpsm-dead", "sleep 1")
    servers.legacy_tmux("set-window-option", "-t", "=cpsm-dead:0", "remain-on-exit", "on")
    backend = servers.router()
    backend.new_session("cpsm-gone", width=200, height=50)
    backend.new_session("cpsm-live", width=200, height=50)
    backend.set_window_option("cpsm-gone:0", "remain-on-exit", "on")
    (gone,) = backend.list_panes("cpsm-gone")
    backend.respawn_pane(gone.id, build_pane_command("exit 0\n", "x", servers.tmp, isolate=False))
    _wait(
        lambda: all(backend.list_panes(n)[0].dead for n in ("cpsm-dead", "cpsm-gone")),
        "panes did not exit",
    )
    service = _service(backend, _document(), servers.tmp)

    assert service.cleanup_dead_panes(_poll_once(backend)) == 1

    assert sorted(s.name for s in backend.list_sessions()) == ["cpsm-dead", "cpsm-live"]


# ---------------------------------------------------------------------------
# Nothing CPSM does on its own may end a process on a legacy server
# ---------------------------------------------------------------------------


def _monitors(*monitors: Sequence[str | None]) -> CpsmDocument:
    """The test document with one full-screen viewport per monitor."""
    doc = _document()
    layout = ScreenLayout(
        id="layout",
        name="L",
        monitors=[
            Monitor(
                viewports=[
                    Viewport(
                        id=f"vp{index}",
                        geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
                        panes=[Pane(connection_id=cid) for cid in cids],
                    )
                ]
                if cids
                else []
            )
            for index, cids in enumerate(monitors)
        ],
    )
    return doc.model_copy(update={"screen_layouts": [layout]})


def _launcher(servers: Servers, cid: str) -> str:
    return build_pane_command(_SCRIPT, cid, servers.tmp, isolate=False)


def _running(backend: RoutingTmuxBackend) -> dict[int, str]:
    """``{pane pid: session}`` of every live pane on every server."""
    return {p.pid: p.session for p in backend.list_panes(None) if not p.dead}


def _pid_of(backend: RoutingTmuxBackend, cid: str) -> int:
    (pid,) = [
        p.pid for p in backend.list_panes(None) if _extract_cpsm_conn_id(p.start_command) == cid
    ]
    return pid


def _legacy_group(servers: Servers, monitor: int, *cids: str) -> str:
    name = f"cpsm-group-grp-mon-{monitor}"
    servers.legacy_tmux("new-session", "-d", "-s", name, _launcher(servers, cids[0]))
    for cid in cids[1:]:
        servers.legacy_tmux("split-window", "-t", f"={name}:0", _launcher(servers, cid))
    return name


@pytest.mark.parametrize(
    ("monitor", "cids", "wanted", "moved"),
    [
        (0, ("old", "other"), (["old"], ["other"]), "other"),
        (1, ("old",), (["old"], []), "old"),
    ],
    ids=["to-a-later-monitor", "emptying-its-monitor"],
)
def test_group_launch_never_kills_a_legacy_pane_that_changes_monitor(
    servers: Servers,
    monitor: int,
    cids: tuple[str, ...],
    wanted: tuple[list[str], list[str]],
    moved: str,
) -> None:
    name = _legacy_group(servers, monitor, *cids)
    backend = servers.router()
    before = {cid: _pid_of(backend, cid) for cid in cids}
    doc = _monitors(*wanted)

    result = _service(backend, doc, servers.tmp).launch_group(doc, "grp")

    assert result.success, result.member_results
    for cid, pid in before.items():
        assert _running(backend).get(pid) == name, f"{cid} was killed or moved"
        assert _copies_of(backend, cid) == [name]
    assert any(f"'{moved}' is already running in session '{name}'" in w for w in result.warnings)


@pytest.mark.parametrize("remaining", [[], ["new"]], ids=["monitor-emptied", "monitor-reused"])
def test_group_launch_keeps_a_dedicated_pane_bound_for_a_legacy_session(
    servers: Servers, remaining: list[str]
) -> None:
    destination = _legacy_group(servers, 1, "other")
    backend = servers.router()
    source = "cpsm-group-grp-mon-0"
    backend.new_session(source, width=200, height=50)
    (pane,) = backend.list_panes(source)
    backend.respawn_pane(pane.id, _launcher(servers, "old"))
    before = _pid_of(backend, "old")
    doc = _monitors(remaining, ["old", "other"])

    result = _service(backend, doc, servers.tmp).launch_group(doc, "grp")

    assert result.success, result.member_results
    assert _running(backend).get(before) == source
    assert _copies_of(backend, "old") == [source]
    assert _copies_of(backend, "other") == [destination]
    assert any(f"'old' is already running in session '{source}'" in w for w in result.warnings)


def test_relaunch_leaves_removed_connections_and_user_shells_on_a_legacy_server(
    servers: Servers,
) -> None:
    name = _legacy_group(servers, 0, "old", "other")
    servers.legacy_tmux("split-window", "-t", f"={name}:0", "sleep 120")  # the user's own
    backend = servers.router()
    before = _running(backend)
    doc = _monitors(["old", None])

    result = _service(backend, doc, servers.tmp).launch_group(doc, "grp")

    assert result.success, result.member_results
    assert before.items() <= _running(backend).items()
    assert any("'other' was left running" in w for w in result.warnings), result.warnings


class _Errors(_Recorder):
    """The legacy server answers with an error: every command, or one of them."""

    def __init__(self, command: str | None) -> None:
        super().__init__()
        self._command = command
        self.broken = True

    def run(self, argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if (
            not self.broken
            or "-S" not in argv
            or (self._command is not None and self._command not in argv)
        ):
            return super().run(argv, **kwargs)
        self.calls.append(list(argv))
        error = "protocol version mismatch (client 8, server 7)"
        if kwargs.get("check", True):
            raise subprocess.CalledProcessError(1, list(argv), "", error)
        return subprocess.CompletedProcess(list(argv), 1, "", error)


def _erroring(servers: Servers, command: str | None) -> RoutingTmuxBackend:
    runner = _Errors(command)
    legacy = TmuxBackend(socket_path=servers.legacy_socket, start_server=False, runner=runner)
    backend = RoutingTmuxBackend(servers.dedicated(), [legacy])
    backend.runner = runner  # type: ignore[attr-defined]
    return backend


_FAILING = pytest.mark.parametrize(
    "command", [None, "list-sessions"], ids=["every-query", "only-list-sessions"]
)


_READS = {"list-sessions", "list-panes", "list-windows", "display-message"}


def _assert_only_read(runner: _Recorder) -> None:
    """Nothing but queries was sent to the legacy socket."""
    sent = [argv[argv.index("-S") + 2 :] for argv in runner.calls if "-S" in argv]
    assert sent, "the legacy server was never asked"
    sent = [command[1:] if command[0] == "-N" else command for command in sent]
    # -V only prints the client version; it never reaches a server.
    assert [c for c in sent if c[0] not in _READS and c != ["-V"]] == []


def _assert_warned(result: Any, servers: Servers, who: str) -> None:
    warning = next(w for w in result.warnings if w.startswith(UNANSWERED_SERVER))
    assert str(servers.legacy_socket) in warning
    assert "protocol version mismatch" in warning
    assert f"so {who} may now be running twice" in warning


@_FAILING
def test_group_launch_goes_ahead_with_a_warning_when_legacy_answers_with_an_error(
    servers: Servers, command: str | None
) -> None:
    name = _legacy_group(servers, 0, "old")
    before = _running(servers.router())
    backend = _erroring(servers, command)
    doc = _monitors(["old"])

    result = _service(backend, doc, servers.tmp).launch_group(doc, "grp")

    assert result.success, result
    _assert_warned(result, servers, "old")
    assert [p.session for p in backend.primary.list_panes(None)] == [name]
    assert before.items() <= _running(servers.router()).items()
    _assert_only_read(backend.runner)  # type: ignore[attr-defined]


@_FAILING
def test_single_and_scene_launches_warn_when_legacy_answers_with_an_error(
    servers: Servers, command: str | None
) -> None:
    servers.legacy_tmux("new-session", "-d", "-s", "cpsm-old", _launcher(servers, "old"))
    before = _running(servers.router())
    backend = _erroring(servers, command)
    doc = _document()
    doc = doc.model_copy(update={"scenes": [Scene(id="sc", groups=["grp"])]})
    service = _service(backend, doc, servers.tmp)

    result = service.launch(doc, "old")

    assert result.success and not result.already_running, result
    _assert_warned(result, servers, "old")
    assert [p.session for p in backend.primary.list_panes(None)] == ["cpsm-old"]
    scene = service.launch_scene(doc, "sc")
    assert scene.success, scene
    _assert_warned(scene, servers, "other")  # "old" was already running
    assert before.items() <= _running(servers.router()).items()
    _assert_only_read(backend.runner)  # type: ignore[attr-defined]


@pytest.mark.parametrize("failure", ["errors", "times-out"])
def test_a_broken_legacy_server_does_not_hide_the_dedicated_one(
    servers: Servers, failure: str
) -> None:
    servers.legacy_tmux("new-session", "-d", "-s", "cpsm-old", _launcher(servers, "old"))
    healthy = servers.router()
    healthy.new_session("cpsm-new", width=200, height=50)
    (pane,) = healthy.list_panes("cpsm-new")
    healthy.respawn_pane(pane.id, _launcher(servers, "new"))
    runner = _Errors(None) if failure == "errors" else _ListFails(None)
    legacy = TmuxBackend(socket_path=servers.legacy_socket, start_server=False, runner=runner)
    backend = RoutingTmuxBackend(servers.dedicated(), [legacy])

    states = {s.session: (s.state, s.attached) for s in _poll_once(backend)}
    assert states == {"cpsm-new": (PaneState.CONNECTED, False)}
    assert [s.name for s in backend.list_sessions_available()] == ["cpsm-new"]

    # What already runs on the dedicated server is still found, not restarted.
    result = _service(backend, _document(), servers.tmp).launch(_document(), "new")
    assert result.success and result.already_running, result


def test_ids_listed_before_the_server_broke_are_not_written_to(servers: Servers) -> None:
    servers.legacy_tmux("new-session", "-d", "-s", "cpsm-old", _launcher(servers, "old"))
    runner = _Errors(None)
    runner.broken = False
    legacy = TmuxBackend(socket_path=servers.legacy_socket, start_server=False, runner=runner)
    backend = RoutingTmuxBackend(servers.dedicated(), [legacy])
    (pane,) = backend.list_panes("cpsm-old")
    assert not backend.server_problems()

    runner.broken = True
    assert backend.list_sessions() == []

    assert backend.is_legacy(pane.id)
    for write in (backend.kill_pane, backend.select_pane):
        with pytest.raises(subprocess.CalledProcessError):
            write(pane.id)
    _assert_only_read(runner)
    runner.broken = False
    assert [s.name for s in backend.list_sessions()] == ["cpsm-old"]
    assert not backend.server_problems()


def test_equal_session_names_on_two_servers_are_two_sessions(servers: Servers) -> None:
    name = _legacy_group(servers, 0, "old")
    servers.legacy_tmux("split-window", "-t", f"={name}:0", "sleep 120")
    backend = servers.router()
    backend.primary.new_session(name, width=200, height=50)
    # What CPSM leaves in an empty slot.  A bare shell would count as the user's.
    (empty,) = backend.primary.list_panes(None)
    placeholder = build_pane_command(
        "#!/bin/bash\nexec sleep infinity\n", "placeholder-vp-0", servers.tmp, isolate=False
    )
    backend.primary.respawn_pane(empty.id, placeholder)
    before = _running(backend)
    doc = _monitors(["old", None])

    result = _service(backend, doc, servers.tmp).launch_group(doc, "grp")

    assert result.success, result.member_results
    assert _copies_of(backend, "old") == [name]
    assert any("another tmux server" in w for w in result.warnings), result.warnings
    # Both slots of the dedicated session are its own; no legacy pane fills one.
    assert len(backend.primary.list_panes(None)) == 2
    assert {p for p in before if before[p] == name} & _running(backend).keys()


def _controller(backend: RoutingTmuxBackend, *pane_ids: str) -> LayoutController:
    """A real controller whose *pane_ids* all sit in one viewport."""
    viewport = Viewport(id="vp-drag", geometry_pct=GeometryPct(x=0, y=0, w=100, h=100), panes=[])
    templates = MagicMock()
    templates.render.return_value = _SCRIPT
    templates.render_placeholder.return_value = "#!/bin/bash\nexec sleep infinity\n"
    controller = LayoutController(MagicMock(), MagicMock(), MagicMock(), backend, templates)
    controller.set_document(_document())
    controller.set_screen_layout(_document().screen_layouts[0])
    controller._find_viewport_for_pane = (  # type: ignore[method-assign]
        lambda pane_id: viewport if pane_id in pane_ids else None
    )
    return controller


@pytest.mark.parametrize("server", ["legacy", "dedicated"])
def test_dragging_to_an_edge_of_the_same_window_kills_nothing(
    servers: Servers, server: str
) -> None:
    backend = servers.router()
    if server == "legacy":
        _legacy_group(servers, 0, "old", "other")
    else:
        backend.new_session("cpsm-group-grp-mon-0", width=200, height=50)
        backend.split_pane(backend.list_panes("cpsm-group-grp-mon-0")[0].id, "h")
    first, second = backend.list_panes("cpsm-group-grp-mon-0")
    before = _running(backend)

    _controller(backend, first.id, second.id).on_drop_pane(first.id, second.id, "left", 0)

    assert _running(backend) == before
    assert [p.pid for p in backend.list_panes("cpsm-group-grp-mon-0")] == [second.pid, first.pid]


def test_only_a_placeholder_or_an_exited_pane_is_taken_over_without_asking(
    servers: Servers,
) -> None:
    name = _legacy_group(servers, 0, "old")
    placeholder = build_pane_command(_SCRIPT, "placeholder-vp", servers.tmp, isolate=False)
    servers.legacy_tmux("split-window", "-t", f"={name}:0", placeholder)
    backend = servers.router()
    running, empty = backend.list_panes(name)
    controller = _controller(backend, running.id, empty.id)
    viewport = controller._find_viewport_for_pane(running.id)
    assert viewport is not None

    assert not controller._pane_is_empty(running.id, viewport)
    assert controller._pane_is_empty(empty.id, viewport)
    assert not controller._pane_is_empty("%999~0", viewport)

    controller._ask_disambiguation = MagicMock(return_value="cancel")  # type: ignore[method-assign]
    before = _running(backend)
    controller.on_drop_connection("new", running.id, "center", 0)
    controller._ask_disambiguation.assert_called_once()
    assert _running(backend) == before


def test_emptying_a_monitor_leaves_its_legacy_session(servers: Servers) -> None:
    """The connection was removed from the layout, not moved elsewhere in it."""
    name = _legacy_group(servers, 1, "old")
    backend = servers.router()
    before = _running(backend)
    doc = _monitors(["new"], [])

    result = _service(backend, doc, servers.tmp).launch_group(doc, "grp")

    assert result.success, result.member_results
    assert before.items() <= _running(backend).items()
    assert any(f"'{name}' was left running" in w for w in result.warnings), result.warnings


def test_a_group_launch_goes_ahead_when_legacy_never_lists_its_sessions(
    servers: Servers,
) -> None:
    _legacy_group(servers, 0, "old")
    before = _running(servers.router())
    legacy = TmuxBackend(
        socket_path=servers.legacy_socket,
        start_server=False,
        runner=_ListFails("list-sessions"),
    )
    backend = RoutingTmuxBackend(servers.dedicated(), [legacy])
    doc = _monitors(["old"])

    result = _service(backend, doc, servers.tmp).launch_group(doc, "grp")

    assert result.success, result
    assert any("old may now be running twice" in w for w in result.warnings), result.warnings
    assert before.items() <= _running(servers.router()).items()


def test_a_legacy_connection_moved_to_another_window_is_moved_not_copied(
    servers: Servers,
) -> None:
    name = _legacy_group(servers, 0, "old", "other")
    backend = servers.router()
    before = _pid_of(backend, "other")
    doc = _document()
    (monitor,) = doc.screen_layouts[0].monitors
    first = monitor.viewports[0].model_copy(
        update={
            "panes": [Pane(connection_id="old")],
            "geometry_pct": GeometryPct(x=0, y=0, w=50, h=100),
        }
    )
    second = first.model_copy(
        update={
            "id": "vp2",
            "panes": [Pane(connection_id="other")],
            "geometry_pct": GeometryPct(x=50, y=0, w=50, h=100),
        }
    )
    layout = doc.screen_layouts[0].model_copy(
        update={"monitors": [Monitor(viewports=[first, second])]}
    )
    doc = doc.model_copy(update={"screen_layouts": [layout]})

    result = _service(backend, doc, servers.tmp).launch_group(doc, "grp")

    assert result.success, result.member_results
    assert _copies_of(backend, "other") == [name]
    assert _pid_of(backend, "other") == before
    assert {p.window_index for p in backend.list_panes(None) if p.pid == before} == {1}


def test_launch_leaves_a_live_pane_in_a_legacy_session_alone(servers: Servers) -> None:
    """The connection has exited; something else of the user's still runs there."""
    servers.legacy_tmux("new-session", "-d", "-s", "cpsm-old", "sleep 120")
    backend = servers.router()
    before = _running(backend)

    assert _service(backend, _document(), servers.tmp).launch(_document(), "old").success

    assert before.items() <= _running(backend).items()
    assert _copies_of(backend, "old") == ["cpsm-old"]


class _ListFails(_Recorder):
    """The legacy server answers everything except one command."""

    def __init__(self, command: str | None = "list-panes") -> None:
        super().__init__()
        self._command = command

    def run(self, argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if self._command in argv or (self._command is None and "-S" in argv and "-V" not in argv):
            raise subprocess.TimeoutExpired(list(argv), 5.0)
        return super().run(argv, **kwargs)


def test_a_server_that_cannot_list_panes_loses_nothing(servers: Servers) -> None:
    silent = _legacy_group(servers, 0, "old")
    healthy = servers.router()
    healthy.new_session("cpsm-group-grp-mon-1", width=200, height=50)
    (pane,) = healthy.list_panes("cpsm-group-grp-mon-1")
    healthy.respawn_pane(pane.id, _launcher(servers, "new"))
    before = _running(healthy)
    legacy = TmuxBackend(socket_path=servers.legacy_socket, start_server=False, runner=_ListFails())
    backend = RoutingTmuxBackend(servers.dedicated(), [legacy])
    doc = _monitors(["old"], ["new"])
    service = _service(backend, doc, servers.tmp)

    result = service.launch_group(doc, "grp")

    assert not result.success
    assert any(f"'{silent}'; it was left alone" in w for w in result.warnings), result.warnings
    assert _running(healthy) == before
    assert _copies_of(healthy, "old") == [silent]
    assert _copies_of(healthy, "new") == ["cpsm-group-grp-mon-1"]
    # "cpsm-old" names no session of the silent server: a copy, and said so.
    single = service.launch(doc, "old")
    assert single.success, single
    assert any("old may now be running twice" in w for w in single.warnings), single.warnings
    assert before.items() <= _running(healthy).items()
    assert sorted(_copies_of(healthy, "old")) == sorted([silent, "cpsm-old"])


@pytest.mark.parametrize(
    ("session", "copies"),
    [("cpsm-group-was-mon-0", 1), ("cpsm-old", 1), ("cpsm-second-old", 2)],
    ids=["group-session", "single-session", "another-groups-own-copy"],
)
def test_per_group_launch_sees_what_already_runs_on_legacy(
    servers: Servers, session: str, copies: int
) -> None:
    servers.legacy_tmux("new-session", "-d", "-s", session, _launcher(servers, "old"))
    backend = servers.router()
    doc = _document()
    first = doc.groups[0].model_copy(update={"isolation": "per-group"})
    second = first.model_copy(update={"id": "second"})
    doc = doc.model_copy(update={"groups": [first, second]})

    result = _service(backend, doc, servers.tmp).launch(doc, "old", group_id="grp")

    assert result.success
    assert len(_copies_of(backend, "old")) == copies, result


@pytest.mark.parametrize("sibling", [False, True], ids=["alone", "with-a-sibling"])
def test_a_legacy_pane_can_be_dragged_to_another_legacy_window(
    servers: Servers, sibling: bool
) -> None:
    """No group session is running, so the viewports only have bare window names."""
    servers.legacy_tmux("new-session", "-d", "-s", "cpsm-old", _launcher(servers, "old"))
    servers.legacy_tmux("new-session", "-d", "-s", "cpsm-other", _launcher(servers, "other"))
    backend = servers.router()
    source, destination = backend.list_panes("cpsm-old")[0], backend.list_panes("cpsm-other")[0]
    viewports = {
        pane.id: Viewport(
            id=f"vp-{pane.session}",
            geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
            panes=[],
        )
        for pane in (source, destination)
    }
    controller = LayoutController(MagicMock(), MagicMock(), MagicMock(), backend, MagicMock())
    controller.set_document(_document())
    controller.set_screen_layout(_document().screen_layouts[0])
    controller._find_viewport_for_pane = viewports.get  # type: ignore[method-assign]

    expected = {source.pid: "cpsm-other", destination.pid: "cpsm-other"}
    if sibling:
        servers.legacy_tmux("split-window", "-t", "=cpsm-old:0", "sleep 120")
        expected |= {pid: s for pid, s in _running(backend).items() if pid not in expected}

    controller.on_drop_pane(source.id, destination.id, "center", 0)

    assert _running(backend) == expected


# ---------------------------------------------------------------------------
# Moving a legacy server out of a GUI scope
# ---------------------------------------------------------------------------


@dataclass
class _Scoped:
    unit: str
    server: int
    pane: int
    child: int
    bystander: int


@pytest.fixture
def scoped_legacy(servers: Servers) -> Iterator[Callable[[str], _Scoped]]:
    """Start a throwaway legacy server inside a throwaway scope named *kind*.

    tmux is cut off from the user bus, so its pane stays in that scope too, as
    in the incident.  A bystander that tmux does not own shares the scope.
    """
    started: list[_Scoped] = []

    def _start(kind: str) -> _Scoped:
        unit = f"{kind}-{uuid.uuid4().hex[:8]}"
        empty = servers.tmp / "no-bus"
        empty.mkdir()
        pids = servers.tmp / "pids"
        script = (
            'sleep 120 >/dev/null 2>&1 & echo $! > "$1"; '
            'exec env -u DBUS_SESSION_BUS_ADDRESS XDG_RUNTIME_DIR="$2" '
            'tmux -S "$3" new-session -d -s cpsm-old "$4"'
        )
        pane_command = 'sh -c "sleep 120 & while read l; do echo got:\\$l; done"'
        _run(
            "systemd-run", "--user", "--scope", "--quiet", "--collect", "--slice=app.slice",
            f"--unit={unit}", "--", "sh", "-c", script, "sh",
            str(pids), str(empty), str(servers.legacy_socket), pane_command,
            check=True,
        )  # fmt: skip
        server = int(servers.legacy_tmux("display-message", "-p", "#{pid}"))
        pane = int(servers.legacy_tmux("list-panes", "-a", "-F", "#{pane_pid}"))

        def _children() -> list[int]:
            return [int(p) for p in _run("pgrep", "-P", str(pane)).stdout.split()]

        _wait(lambda: bool(_children()), "pane has no child process")
        scoped = _Scoped(f"{unit}.scope", server, pane, _children()[0], int(pids.read_text()))
        started.append(scoped)
        return scoped

    yield _start
    for scoped in started:
        _run("tmux", "-S", str(servers.legacy_socket), "-N", "kill-server")
        _run("systemctl", "--user", "stop", scoped.unit)


def _units_like(*patterns: str) -> str:
    return _run("systemctl", "--user", "list-units", "--all", *patterns, "--no-legend").stdout


def test_legacy_server_and_pane_move_out_of_the_gui_scope(
    servers: Servers, scoped_legacy: Callable[[str], _Scoped]
) -> None:
    old = scoped_legacy("app-cpsmitest-cpsm")
    for pid in (old.server, old.pane, old.child, old.bystander):
        assert _cgroup(pid).endswith(f"/{old.unit}"), _cgroup(pid)
    servers.legacy_tmux("new-session", "-d", "-s", "mine", "sleep 120")
    other = int(servers.legacy_tmux("list-panes", "-t", "=mine:", "-F", "#{pane_pid}"))
    assert _cgroup(other).endswith(f"/{old.unit}"), _cgroup(other)
    backend = servers.router()

    units = backend.relocate_legacy_servers()

    server_unit, pane_unit = units
    assert server_unit.startswith(f"cpsm-tmux-legacy-{old.server}-")
    assert pane_unit.startswith(f"cpsm-session-legacy-{old.pane}-")
    assert _cgroup(old.server).endswith(f"/cpsm.slice/{server_unit}")
    for pid in (old.pane, old.child):
        assert _cgroup(pid).endswith(f"/cpsm.slice/{pane_unit}"), _cgroup(pid)
    assert _cgroup(old.bystander).endswith(f"/{old.unit}")
    assert _cgroup(other).endswith(f"/{old.unit}"), _cgroup(other)
    for unit in units:
        shown = _unit_properties(unit, "OOMPolicy", "Slice", "MemoryMax")
        assert shown == {"OOMPolicy": "continue", "Slice": "cpsm.slice", "MemoryMax": "infinity"}

    # Same processes, still answering.
    assert servers.legacy_tmux("display-message", "-p", "#{pid}").strip() == str(old.server)
    panes = servers.legacy_tmux("list-panes", "-a", "-F", "#{pane_pid}").split()
    assert sorted(map(int, panes)) == sorted([old.pane, other])
    servers.legacy_tmux("send-keys", "-t", "=cpsm-old:", "hello", "Enter")
    _wait(
        lambda: "got:hello" in servers.legacy_tmux("capture-pane", "-p", "-t", "=cpsm-old:"),
        "moved pane does not answer",
    )
    assert backend.relocate_legacy_servers() == []  # nothing left to move

    servers.legacy_tmux("kill-server")
    _run("systemctl", "--user", "stop", old.unit)  # the bystander
    _wait(lambda: not _units_like(old.unit, *units), "units left behind")


def test_legacy_server_outside_a_gui_scope_is_left_alone(
    servers: Servers, scoped_legacy: Callable[[str], _Scoped]
) -> None:
    old = scoped_legacy("cpsmitest-terminal")

    assert servers.router().relocate_legacy_servers() == []

    for pid in (old.server, old.pane, old.child):
        assert _cgroup(pid).endswith(f"/{old.unit}"), _cgroup(pid)


def test_moving_an_exited_process_creates_nothing(servers: Servers) -> None:
    gone = subprocess.Popen(["true"])
    gone.wait()

    assert start_scope(f"cpsm-tmux-legacy-{gone.pid}", [gone.pid], ProcessRunner()) is None

    assert _units_like(f"cpsm-tmux-legacy-{gone.pid}-*") == ""


def test_drag_targets_on_the_dedicated_server_survive_a_broken_legacy_one(
    servers: Servers,
) -> None:
    servers.legacy_tmux("new-session", "-d", "-s", "mine", "sleep 120")
    servers.router().new_session("cpsm-group-grp-mon-0", width=200, height=50)
    legacy = TmuxBackend(
        socket_path=servers.legacy_socket, start_server=False, runner=_ListFails(None)
    )
    controller = _controller(RoutingTmuxBackend(servers.dedicated(), [legacy]))
    (monitor,) = _document().screen_layouts[0].monitors

    assert controller._window_target(monitor.viewports[0]) == "cpsm-group-grp-mon-0:0"


@pytest.mark.parametrize("command", ["list-sessions", "list-panes"])
def test_single_launch_when_the_legacy_server_times_out(servers: Servers, command: str) -> None:
    """A session named for the connection holds it back; silence does not."""
    servers.legacy_tmux("new-session", "-d", "-s", "cpsm-old", _launcher(servers, "old"))
    legacy = TmuxBackend(
        socket_path=servers.legacy_socket, start_server=False, runner=_ListFails(command)
    )
    backend = RoutingTmuxBackend(servers.dedicated(), [legacy])

    result = _service(backend, _document(), servers.tmp).launch(_document(), "old")

    if command == "list-panes":
        assert not result.success and "did not list its panes" in result.errors[0], result
        assert result.warnings == []  # nothing was started
        assert backend.primary.list_sessions() == []
    else:
        assert result.success, result
        assert any("old may now be running twice" in w for w in result.warnings), result
        assert [s.name for s in backend.primary.list_sessions()] == ["cpsm-old"]
    assert _copies_of(servers.router(), "old")[0] == "cpsm-old"


# ---------------------------------------------------------------------------
# The environment goes to the dedicated server only
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("clean_env")
def test_a_legacy_server_keeps_its_own_environment(
    servers: Servers, monkeypatch: pytest.MonkeyPatch
) -> None:
    _start_legacy(servers)

    def _legacy_env() -> tuple[str, str]:
        return (
            servers.legacy_tmux("show-environment", "-g"),
            servers.legacy_tmux("show-environment", "-t", "=cpsm-old:"),
        )

    before = _legacy_env()
    monkeypatch.setenv("CPSM_TEST_MARK", "from-cpsm")
    backend = servers.router()
    (pane,) = backend.list_panes("cpsm-old")

    backend.split_pane(pane.id, "h")
    backend.new_window("cpsm-old")
    backend.respawn_pane(pane.id, "sleep 120")
    backend.new_session("it", width=200, height=50)

    assert _legacy_env() == before
    assert servers.legacy_runner.calls
    sent = {word for argv in servers.legacy_runner.calls for word in argv}
    assert not sent & {"set-environment", "source-file"}


@pytest.mark.usefixtures("clean_env")
def test_a_display_variable_cpsm_does_not_have_is_unset_on_the_server(servers: Servers) -> None:
    backend = servers.dedicated()
    backend.new_session("it", width=200, height=50)
    # As if the server had been started with them; CPSM never copied any.
    named = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "SSH_AUTH_SOCK", "LANG", "LC_ALL")
    names = sorted({*named, *PANE_ENV_VARS} - {"PATH"})
    # Names only: a failure must not print the environment.
    inherited = [name for name in names if name in os.environ]
    assert inherited == []
    for name in names:
        backend._run(["set-environment", "-g", name, "C"])
        # tmux marks DISPLAY and the like as removed in a session whose creator
        # lacked them, which would hide the server's value whatever CPSM did.
        backend._run(["set-environment", "-t", "=it:", "-u", name])

    pane = backend.list_panes("it")[0].id

    assert sorted(_pane_env(backend, pane, servers.tmp, "gone", names)) == []


# ---------------------------------------------------------------------------
# Group launch after pane moves, and a dead legacy pane
# ---------------------------------------------------------------------------


class _ListingDiesAfterJoin(_Recorder):
    """Sessions can no longer be listed once a pane has been joined."""

    joined = False

    def run(self, argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if self.joined and "list-sessions" in argv:
            raise subprocess.TimeoutExpired(list(argv), 5.0)
        self.joined = self.joined or "join-pane" in argv
        return super().run(argv, **kwargs)


def test_group_launch_stops_when_sessions_cannot_be_listed_after_the_moves(
    servers: Servers,
) -> None:
    healthy = servers.router()
    doc = _monitors(["old", "new"])
    assert _service(healthy, doc, servers.tmp).launch(doc, "old").success
    pid = _pid_of(healthy, "old")
    runner = _ListingDiesAfterJoin()
    primary = TmuxBackend(socket_name=servers.socket, dedicated=True, runner=runner)
    legacy = TmuxBackend(socket_path=servers.legacy_socket, start_server=False)
    backend = RoutingTmuxBackend(primary, [legacy])

    result = _service(backend, doc, servers.tmp).launch_group(doc, "grp")

    assert runner.joined
    assert not result.success and "Could not list tmux sessions" in result.errors[0], result
    assert _copies_of(healthy, "new") == []
    assert _pid_of(healthy, "old") == pid


def test_a_dead_legacy_pane_is_reused(servers: Servers) -> None:
    servers.legacy_tmux("new-session", "-d", "-s", "cpsm-old", "sleep 120")
    servers.legacy_tmux("set-option", "-g", "remain-on-exit", "on")
    servers.legacy_tmux("respawn-pane", "-k", "-t", "=cpsm-old:", "true")
    backend = servers.router()
    _wait(lambda: backend.list_panes("cpsm-old")[0].dead, "the pane did not exit")

    assert _service(backend, _document(), servers.tmp).launch(_document(), "old").success

    (pane,) = backend.list_panes("cpsm-old")
    assert not pane.dead and _extract_cpsm_conn_id(pane.start_command) == "old"


@pytest.mark.usefixtures("clean_env")
def test_bootloader_variables_left_in_the_server_are_unset(servers: Servers) -> None:
    """A frozen CPSM plain-started the server; this one is not frozen."""
    backend = servers.dedicated()
    backend.new_session("it", width=200, height=50)
    backend._run(["set-environment", "-g", "_PYI_APPLICATION_HOME_DIR", "/nowhere"])
    backend._run(["set-environment", "-g", "CPSM_TEST_FROM_TMUX_CONF", "kept"])

    pane = backend.list_panes("it")[0].id
    names = ["_PYI_APPLICATION_HOME_DIR", "CPSM_TEST_FROM_TMUX_CONF"]
    seen = _pane_env(backend, pane, servers.tmp, "pyi", names)

    assert seen == {"CPSM_TEST_FROM_TMUX_CONF": "kept"}


# ---------------------------------------------------------------------------
# CPSM's own server answering with an error
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores socket permissions"
)
def test_an_own_server_that_refuses_is_not_replaced_or_emptied(servers: Servers) -> None:
    healthy = servers.router()
    healthy.new_session("cpsm-old", width=200, height=50)
    (pane,) = healthy.list_panes("cpsm-old")
    healthy.respawn_pane(pane.id, _launcher(servers, "old"))
    server = servers.dedicated().server_pid()
    before = _running(healthy)
    socket = socket_file(servers.socket)
    mode = socket.stat().st_mode
    socket.chmod(0)
    try:
        backend = servers.router()
        with pytest.raises(ServerQueryError):
            backend.list_sessions()
        assert backend.list_sessions_available() == []
        (problem,) = backend.server_problems()
        assert problem.startswith(OWN_SERVER_PROBLEM) and "Permission denied" in problem
        result = _service(backend, _document(), servers.tmp).launch(_document(), "new")
        assert not result.success and result.errors == [problem]
        with pytest.raises(ServerStartError):
            backend.new_session("cpsm-new", width=200, height=50)
    finally:
        socket.chmod(mode)

    assert servers.dedicated().server_pid() == server
    assert _running(healthy) == before
    assert [s.name for s in healthy.list_sessions()] == ["cpsm-old"]


def test_later_windows_of_a_group_keep_a_failed_launcher_pane(servers: Servers) -> None:
    """Window 0 keeps dead panes; without this a 137 elsewhere is never seen."""
    doc = _document()
    (monitor,) = doc.screen_layouts[0].monitors
    first = monitor.viewports[0].model_copy(
        update={
            "panes": [Pane(connection_id="old")],
            "geometry_pct": GeometryPct(x=0, y=0, w=50, h=100),
        }
    )
    second = first.model_copy(
        update={
            "id": "vp2",
            "panes": [Pane(connection_id="other")],
            "geometry_pct": GeometryPct(x=50, y=0, w=50, h=100),
        }
    )
    layout = doc.screen_layouts[0].model_copy(
        update={"monitors": [Monitor(viewports=[first, second])]}
    )
    doc = doc.model_copy(update={"screen_layouts": [layout]})
    backend = servers.router()
    service = _service(backend, doc, servers.tmp)

    def _kept(session: str) -> str:
        argv = ["tmux", "-L", servers.socket, "show-options", "-wv", "-t", f"={session}:1"]
        return _run(*argv, "remain-on-exit").stdout.strip()

    assert service.launch_group(doc, "grp").success
    (session,) = [s.name for s in backend.list_sessions()]
    assert _kept(session) == "failed"  # a window made by a first launch

    backend.kill_window(f"{session}:1")
    assert service.launch_group(doc, "grp").success
    assert _kept(session) == "failed"  # and one added back by a reconcile


def test_swapping_legacy_viewports_moves_the_panes_and_leaves_no_shell(
    servers: Servers,
) -> None:
    name = _legacy_group(servers, 0, "old")
    servers.legacy_tmux("new-window", "-t", f"={name}:1", _launcher(servers, "other"))
    backend = servers.router()
    before = {cid: _pid_of(backend, cid) for cid in ("old", "other")}
    doc = _document()
    viewports = [
        Viewport(
            id=f"vp-{index}",
            geometry_pct=GeometryPct(x=index * 50, y=0, w=50, h=100),
            panes=[Pane(connection_id=cid)],
        )
        for index, cid in enumerate(("other", "old"))
    ]
    layout = doc.screen_layouts[0].model_copy(update={"monitors": [Monitor(viewports=viewports)]})
    doc = doc.model_copy(update={"screen_layouts": [layout]})

    result = _service(backend, doc, servers.tmp).launch_group(doc, "grp")

    assert result.success, result.member_results
    panes = [p for p in backend.list_panes(None) if p.session == name]
    assert {p.window_index: p.pid for p in panes} == {0: before["other"], 1: before["old"]}
    assert len(panes) == 2


def _spread(doc: CpsmDocument, *monitors: list[list[str]]) -> CpsmDocument:
    """*doc* with a layout of monitors of viewports of connection ids."""
    layout = doc.screen_layouts[0].model_copy(
        update={
            "monitors": [
                Monitor(
                    viewports=[
                        Viewport(
                            id=f"vp-{m}-{v}",
                            geometry_pct=GeometryPct(
                                x=v * 100 / len(viewports), y=0, w=100 / len(viewports), h=100
                            ),
                            panes=[Pane(connection_id=cid) for cid in ids],
                        )
                        for v, ids in enumerate(viewports)
                    ]
                )
                for m, viewports in enumerate(monitors)
            ]
        }
    )
    return doc.model_copy(update={"screen_layouts": [layout]})


@pytest.mark.parametrize(
    "monitors",
    [([["old"], ["old"]],), ([["old"]], [["old"]])],
    ids=["two-viewports", "two-monitors"],
)
def test_a_legacy_connection_listed_twice_is_never_copied(
    servers: Servers, monitors: tuple[list[list[str]], ...]
) -> None:
    _legacy_group(servers, 0, "old")
    backend = servers.router()
    before = _pid_of(backend, "old")
    doc = _spread(_document(), *monitors)

    for _ in range(3):
        result = _service(backend, doc, servers.tmp).launch_group(doc, "grp")

        assert result.success, result.member_results
        assert _pid_of(backend, "old") == before  # one copy, the same process
