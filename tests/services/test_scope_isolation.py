# -*- coding: utf-8 -*-
"""Per-session scope wrapping: command form, launch paths, probe and names."""

from __future__ import annotations

import ast
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cpsm.data.schema import (
    ClaudeLocalConnection,
    ClaudeRemoteConnection,
    CpsmDocument,
    CustomConnection,
    Group,
    LaunchTemplate,
    LocalShellConnection,
    Pane,
    SshShellConnection,
)
from cpsm.platform import scope_isolation
from cpsm.platform.scope_isolation import (
    ISOLATION_WARNING,
    TMUX_SETTLE,
    ScopeIsolation,
    ScopeLaunchError,
    SessionCaps,
    safe_description,
    session_unit_name,
)
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.layout_service import LayoutService
from cpsm.services.pane_command import build_pane_command, build_shell_command
from cpsm.services.session_service import (
    GroupLaunchResult,
    LaunchResult,
    SceneLaunchResult,
    SessionService,
    _extract_cpsm_conn_id,
)
from cpsm.services.template_service import TemplateService
from cpsm.workers.reconnect_worker import ReconnectWorker
from tests.services.test_pane_command import _backend, _controller, _screen_layout, _viewport

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell quoting")

_CAPS = SessionCaps(memory_max=123456789, memory_swap_max=4567)
_FOLDER = "/srv/my project"
_PACKAGE = Path(__file__).resolve().parents[2] / "cpsm"


@pytest.fixture
def isolated() -> Iterator[ScopeIsolation]:
    isolation = ScopeIsolation(_CAPS)
    scope_isolation.set_active(isolation)
    yield isolation
    scope_isolation.deactivate()


def scoped_argv(command: str) -> list[str]:
    """Return the words of *command* after the wait for the tmux pane move."""
    assert command.startswith(TMUX_SETTLE), command
    return shlex.split(command.removeprefix(TMUX_SETTLE))


def assert_scoped(command: str, label: str, detail: str | None = _FOLDER) -> str:
    """Assert the exact wrapped form; return the unit name."""
    argv = scoped_argv(command)
    unit = argv[7].removeprefix("--unit=")
    assert unit.startswith(f"cpsm-session-{label}-"), unit
    description = f"CPSM session {label}" + (f": {detail}" if detail else "")
    assert argv[:-1] == [
        "exec",
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "--slice=cpsm.slice",
        f"--unit={unit}",
        "-p",
        "MemoryMax=123456789",
        "-p",
        "MemorySwapMax=4567",
        "-p",
        "OOMPolicy=continue",
        f"--description={description}",
        "--",
        "bash",
    ]
    assert command.endswith(f" -- bash {shlex.quote(argv[-1])}")
    assert "MemoryHigh" not in command
    assert Path(argv[-1]).name.startswith(f"cpsm-launcher-{label}-")
    assert _extract_cpsm_conn_id(command) == label
    return unit


# ---------------------------------------------------------------------------
# Every session kind on every launch path
# ---------------------------------------------------------------------------

_CONNECTIONS = {
    "claude-local": ClaudeLocalConnection(
        id="c1", launch_profile="claude-local", project_folder=_FOLDER
    ),
    "claude-remote": ClaudeRemoteConnection(
        id="c1", launch_profile="claude-remote", host="h", user="u", project_folder=_FOLDER
    ),
    "local-shell": LocalShellConnection(
        id="c1", launch_profile="local-shell", project_folder=_FOLDER
    ),
    "ssh-shell": SshShellConnection(
        id="c1", launch_profile="ssh-shell", host="h", user="u", project_folder=_FOLDER
    ),
    "custom": CustomConnection(
        id="c1", launch_profile="custom", custom_template_id="tpl", project_folder=_FOLDER
    ),
}


def _document(kind: str, layout_conn: str | None = "c1") -> CpsmDocument:
    group = Group(id="grp", name="G", members=["c1"], default_layout_id="ly-1")
    return CpsmDocument(
        connections=[_CONNECTIONS[kind]],
        groups=[group],
        screen_layouts=[_screen_layout(_viewport(layout_conn))],
        launch_templates=[LaunchTemplate(id="tpl", bash="echo custom")],
    )


def _service(doc: CpsmDocument, backend: MagicMock) -> SessionService:
    config = MagicMock()
    config.find_connection.side_effect = lambda d, cid: next(
        (c for c in d.connections if c.id == cid), None
    )
    config.find_group.side_effect = lambda d, gid: next(g for g in d.groups if g.id == gid)
    config.find_layout.side_effect = lambda d, lid: next(
        (ly for ly in d.screen_layouts if ly.id == lid), None
    )
    service = SessionService(config, backend, TemplateService(), MagicMock())
    service._spawn_terminal_for_session = MagicMock()  # type: ignore[method-assign]
    return service


def _commands(backend: MagicMock) -> list[str]:
    backend.send_keys.assert_not_called()
    return [
        c.kwargs["command"] if "command" in c.kwargs else c.args[1]
        for c in backend.respawn_pane.call_args_list
    ]


def _launch(kind: str) -> list[str]:
    backend = _backend()
    doc = _document(kind)
    assert _service(doc, backend).launch(doc, "c1").success
    return _commands(backend)


def _relaunch_in_pane(kind: str) -> list[str]:
    backend = _backend()
    doc = _document(kind)
    assert _service(doc, backend).launch(doc, "c1", existing_pane="%1").success
    return _commands(backend)


def _group_without_layout(kind: str) -> list[str]:
    backend = _backend()
    doc = _document(kind)
    doc = doc.model_copy(
        update={"groups": [doc.groups[0].model_copy(update={"default_layout_id": None})]}
    )
    assert _service(doc, backend).launch_group(doc, "grp").success
    return _commands(backend)


def _group_fresh_layout(kind: str) -> list[str]:
    backend = _backend()
    backend.list_panes.return_value = [MagicMock(pane_index=0, start_command="", session="")]
    doc = _document(kind)
    assert _service(doc, backend).launch_group(doc, "grp").success
    return _commands(backend)


def _group_reconcile(kind: str) -> list[str]:
    backend = _backend()
    doc = _document(kind)
    session = "cpsm-group-grp-mon-0"
    existing = MagicMock(
        id="%1", session=session, window_index=0, pane_index=0, dead=True, start_command=""
    )
    listed = MagicMock()
    listed.name = session
    backend.list_sessions.return_value = [listed]
    backend.list_panes.return_value = [existing]
    assert _service(doc, backend).launch_group(doc, "grp").success
    return _commands(backend)


def _reconnect_in_place(kind: str) -> list[str]:
    backend = _backend()
    session = "cpsm-group-grp-mon-0"
    listed = MagicMock(attached=True)
    listed.name = session
    backend.list_sessions.return_value = [listed]
    backend.list_panes.return_value = [
        MagicMock(
            id="%1",
            session=session,
            dead=False,
            start_command="bash launchers/cpsm-launcher-c1-abcdef12.sh",
        )
    ]
    doc = _document(kind)
    assert _service(doc, backend).reconnect_in_place(doc, "c1").success
    return _commands(backend)


def _drop(kind: str, *, zone: str, empty: bool, choice: str | None = None) -> list[str]:
    backend = _backend()
    ctrl = _controller(
        backend,
        vp=_viewport("other"),
        empty=empty,
        templates=TemplateService(),
        doc=_document(kind),
        conn=_CONNECTIONS[kind],
    )
    ctrl._ask_disambiguation = lambda c, p: choice  # type: ignore[method-assign]
    ctrl.on_drop_connection("c1", "%1", zone, 0)
    return _commands(backend)


def _reconnect(kind: str) -> list[str]:
    command = _relaunch_in_pane(kind)[0]
    backend = _backend()
    backend.list_panes.side_effect = [[], [MagicMock(id="%1", dead=False)]]
    ReconnectWorker(
        backend,
        connection_id="c1",
        pane_id="%1",
        launcher_command=command,
        backoff_ms=[1],
        max_attempts=2,
    ).run()
    attempts = _commands(backend)
    units = [scoped_argv(c)[7] for c in [command, *attempts]]
    assert len(set(units)) == 3, "every attempt needs its own unit name"
    return attempts


def _drag_across_viewports(kind: str, zone: str = "right") -> list[str]:
    """Drag a pane into another viewport: the split's bare shell is scoped."""
    backend = _backend()
    source, destination = _viewport("aaa"), _viewport("bbb")
    destination = destination.model_copy(update={"id": "vp-2"})
    ctrl = _controller(backend, vp=destination, empty=False)
    ctrl._find_viewport_for_pane = (  # type: ignore[method-assign]
        lambda pane: source if pane == "%1" else destination
    )
    ctrl.on_drop_pane("%1", "%2", zone, 0)
    if backend.respawn_pane.called:
        assert backend.respawn_pane.call_args.args[0] == "%9"
    return _commands(backend)


# The one path that starts a bare shell rather than a connection's launcher.
_SHELL_PATH = "drag-across-viewports"

# name -> (driver, the function in cpsm/ holding the respawn_pane call it reaches)
_PATHS: dict[str, tuple[Callable[[str], list[str]], str]] = {
    "launch": (_launch, "SessionService.launch"),
    "relaunch-in-pane": (_relaunch_in_pane, "SessionService.launch"),
    "group-members": (_group_without_layout, "SessionService.launch"),
    "group-fresh-layout": (_group_fresh_layout, "SessionService._launch_group_with_layout"),
    "group-reconcile": (_group_reconcile, "SessionService._respawn_layout_pane"),
    "drop-empty": (
        lambda k: _drop(k, zone="center", empty=True),
        "LayoutController._drop_connection",
    ),
    "drop-replace": (
        lambda k: _drop(k, zone="center", empty=False, choice="replace"),
        "LayoutController._drop_connection",
    ),
    "drop-split-right": (
        lambda k: _drop(k, zone="center", empty=False, choice="split-right"),
        "LayoutController._drop_connection",
    ),
    "drop-split-below": (
        lambda k: _drop(k, zone="center", empty=False, choice="split-below"),
        "LayoutController._drop_connection",
    ),
    "drop-edge": (
        lambda k: _drop(k, zone="left", empty=False),
        "LayoutController._drop_connection",
    ),
    "reconnect": (_reconnect, "ReconnectWorker.run"),
    "reconnect-in-place": (_reconnect_in_place, "SessionService._restart"),
    _SHELL_PATH: (_drag_across_viewports, "LayoutController.on_drop_pane"),
}

# respawn_pane callers that start no session: the pane command
# handed through by LayoutService (checked in test_fallback_shell_is_scoped).
_NON_SESSION_SITES = {"LayoutService.remove_pane"}


@pytest.mark.parametrize("path", sorted(_PATHS))
@pytest.mark.parametrize("kind", sorted(_CONNECTIONS))
def test_every_kind_on_every_path_is_scoped(isolated: ScopeIsolation, kind: str, path: str) -> None:
    commands = _PATHS[path][0](kind)

    assert commands
    for command in commands:
        if path == _SHELL_PATH:
            argv = scoped_argv(command)
            assert argv[:2] == ["exec", "systemd-run"] and argv[-2:] == ["--", "bash"]
            assert argv[7].startswith("--unit=cpsm-session-shell-vp-2-")
        else:
            assert_scoped(command, "c1")


def test_path_table_covers_every_respawn_site() -> None:
    sites: set[str] = set()
    for source in _PACKAGE.rglob("*.py"):
        if source.relative_to(_PACKAGE).parts[0] == "platform":
            continue
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            for function in (n for n in cls.body if isinstance(n, ast.FunctionDef)):
                if any(
                    isinstance(n, ast.Attribute) and n.attr == "respawn_pane"
                    for n in ast.walk(function)
                ):
                    sites.add(f"{cls.name}.{function.name}")

    assert sites == {site for _driver, site in _PATHS.values()} | _NON_SESSION_SITES


def test_drag_across_viewports_without_isolation_keeps_the_default_shell() -> None:
    assert _drag_across_viewports("local-shell") == []


def test_drag_across_viewports_to_the_centre_splits_nothing(isolated: ScopeIsolation) -> None:
    assert _drag_across_viewports("local-shell", zone="center") == []


def test_unwrapped_when_isolation_is_off() -> None:
    for command in _launch("local-shell"):
        assert shlex.split(command)[0] == "bash"


def test_placeholders_are_not_wrapped(isolated: ScopeIsolation) -> None:
    backend = _backend()
    doc = _document("local-shell", layout_conn=None)
    service = _service(doc, backend)
    service._respawn_layout_pane(doc, "s", _viewport(None), Pane(connection_id=None), "%1", [], [])
    ctrl = _controller(backend, vp=_viewport("aaa", "bbb"), empty=False)
    backend.list_panes_available.return_value = [MagicMock(id="%1", dead=True)]
    ctrl.on_drop_pane("%1", "%2", "right", 0)
    backend.list_panes.return_value = [MagicMock(pane_index=0, start_command="", session="")]
    service.launch_group(doc, "grp")

    commands = _commands(backend)
    assert len(commands) == 3
    assert all(c.startswith("bash ") and "cpsm-launcher-placeholder-" in c for c in commands)


def test_fallback_shell_is_scoped(
    isolated: ScopeIsolation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "missing"))
    backend = _backend()
    ctrl = _controller(
        backend, vp=_viewport("aaa"), empty=False, layout_service=LayoutService(backend)
    )

    ctrl.on_remove_pane("%1")

    (command,) = _commands(backend)
    argv = scoped_argv(command)
    assert argv[:2] == ["exec", "systemd-run"]
    assert argv[-2:] == ["--", "bash"]
    assert argv[7].startswith("--unit=cpsm-session-shell-vp-1-")


def test_custom_template_text_is_unchanged(isolated: ScopeIsolation, tmp_path: Path) -> None:
    script = "echo '$x' %h \"q\"\n"
    command = build_pane_command(script, "mine", tmp_path)

    assert Path(shlex.split(command)[-1]).read_text(encoding="utf-8") == script


def test_shell_command_is_bare_without_isolation() -> None:
    assert build_shell_command("shell-vp") == "bash"


def test_drop_launch_failure_is_reported(isolated: ScopeIsolation) -> None:
    backend = _backend()
    backend.respawn_pane.side_effect = ScopeLaunchError("Failed to start transient scope unit")
    ctrl = _controller(backend, vp=_viewport("other"), empty=False)
    messages: list[str] = []
    ctrl.launch_failed.connect(messages.append)

    ctrl.on_drop_connection("web01", "%1", "right", 0)

    assert messages == ["web01: Failed to start transient scope unit"]
    assert not ctrl.is_dirty


def test_drag_across_viewports_launch_failure_is_reported(isolated: ScopeIsolation) -> None:
    backend = _backend()
    backend.respawn_pane.side_effect = ScopeLaunchError("no scope")
    source, destination = _viewport("aaa"), _viewport("bbb")
    destination = destination.model_copy(update={"id": "vp-2"})
    ctrl = _controller(backend, vp=destination, empty=False)
    ctrl._find_viewport_for_pane = (  # type: ignore[method-assign]
        lambda pane: source if pane == "%1" else destination
    )
    messages: list[str] = []
    ctrl.launch_failed.connect(messages.append)

    ctrl.on_drop_pane("%1", "%2", "right", 0)

    assert messages == ["%9: no scope"]


def test_remove_pane_fallback_shell_launch_failure_is_reported(
    isolated: ScopeIsolation, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "missing"))
    backend = _backend()
    backend.respawn_pane.side_effect = ScopeLaunchError("no scope")
    ctrl = _controller(
        backend, vp=_viewport("aaa"), empty=False, layout_service=LayoutService(backend)
    )
    messages: list[str] = []
    ctrl.launch_failed.connect(messages.append)

    ctrl.on_remove_pane("%1")

    assert messages == ["%1: no scope"]
    assert not ctrl.is_dirty


def test_service_launch_failure_is_reported(isolated: ScopeIsolation) -> None:
    backend = _backend()
    backend.respawn_pane.side_effect = ScopeLaunchError("no scope")
    doc = _document("local-shell")
    service = _service(doc, backend)

    result = service.launch(doc, "c1")

    assert not result.success
    assert result.errors == ["no scope"]
    service._spawn_terminal_for_session.assert_not_called()  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Names and descriptions
# ---------------------------------------------------------------------------


def test_unit_name_form_and_sanitising(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scope_isolation.time, "time", lambda: 1700000000.9)
    name = session_unit_name("a b/c@d:e\\f'g$h%i\néj")

    stem, epoch, _pid, _n = name.rsplit("-", 3)
    assert stem == "cpsm-session-a_b_c_d_e_f_g_h_i__j"
    assert epoch == "1700000000"
    assert len(session_unit_name("x" * 500)) < 248  # leaves room for ".scope"
    assert session_unit_name("").startswith("cpsm-session-unnamed-")


def test_unit_names_are_unique_within_one_second_and_across_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scope_isolation.time, "time", lambda: 1700000000.0)
    names: list[str] = []

    def _make() -> None:
        names.extend(session_unit_name("same") for _ in range(500))

    threads = [threading.Thread(target=_make) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(names) == 4000
    assert len(set(names)) == 4000


@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        ("/a b/c", "/a b/c"),
        ("/q \"d\" 's'", "/q \"d\" 's'"),
        ("/100%/%h", "/100%%/%%h"),
        ("/$HOME/${X}/$(id)", "/$HOME/${X}/$(id)"),
        ("/line\nbreak\r\t\x1b\u2028end", "/line break    end"),
        ("/pipe|name", "/pipe/name"),
        ("/back\\slash\\'; id; echo '", "/back/slash/'; id; echo '"),
    ],
)
def test_description_is_safe(tmp_path: Path, folder: str, expected: str) -> None:
    command = ScopeIsolation(_CAPS).wrap_command("true", "c1", folder)

    description = next(a for a in scoped_argv(command) if a.startswith("--description="))
    assert description == f"--description=CPSM session c1: {expected}"
    assert "\n" not in command
    # What /bin/sh hands to systemd-run is that same single argument.
    shown = subprocess.run(
        ["sh", "-c", "printf '%s\\0' " + command.removeprefix(TMUX_SETTLE + "exec ")],
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
    ).stdout.split("\0")
    assert description in shown


def test_description_is_bounded_without_splitting_the_percent_escape() -> None:
    assert safe_description("%" * 500) == "%%" * 200


def test_folder_text_cannot_spoof_pane_ownership() -> None:
    command = ScopeIsolation(_CAPS).wrap_command(
        "bash /tmp/cpsm-launcher-real-abcdef12.sh", "real", "/x/cpsm-launcher-fake-123456"
    )
    assert _extract_cpsm_conn_id(command) == "real"


# ---------------------------------------------------------------------------
# Caps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("total_kib", "memory_max", "swap"),
    [
        (16 * 1024**2, int(16 * 1024**3 * 0.40), 2 * 1024**3),
        (4 * 1024**2, int(4 * 1024**3 * 0.40), int(4 * 1024**3 * 0.40) // 3),
    ],
)
def test_default_caps_come_from_ram(total_kib: int, memory_max: int, swap: int) -> None:
    caps = SessionCaps.from_meminfo(lambda: f"MemFree: 1 kB\nMemTotal:    {total_kib} kB\n")

    assert caps == SessionCaps(memory_max, swap)


def test_default_caps_when_ram_is_unreadable() -> None:
    def _fail() -> str:
        raise OSError("unreadable")

    assert SessionCaps.from_meminfo(_fail).memory_max == 4 * 1024**3
    assert SessionCaps.from_meminfo(lambda: "garbage").memory_max == 4 * 1024**3


# ---------------------------------------------------------------------------
# Startup probe
# ---------------------------------------------------------------------------


@pytest.fixture
def linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scope_isolation, "_platform", lambda: "linux")


def _meminfo() -> str:
    return "MemTotal: 1048576 kB\n"


def test_successful_probe_uses_launch_properties_and_activates(linux: None) -> None:
    calls: list[list[str]] = []

    def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    status = scope_isolation.activate(runner=_run, meminfo=_meminfo)

    assert status.available and status.warning is None
    isolation = scope_isolation.active_isolation()
    assert isolation is not None
    (argv,) = calls
    launch = isolation.argv("UNIT", "D")

    def _properties(values: list[str]) -> list[str]:
        return [v for v in values if not v.startswith(("--unit=", "--description="))]

    assert argv[-1] == "true"
    assert _properties(argv[:-1]) == _properties(launch)


def _completed(code: int, stderr: str) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
    return lambda argv: subprocess.CompletedProcess(argv, code, "", stderr)


def _raising(exc: Exception) -> Callable[[list[str]], subprocess.CompletedProcess[str]]:
    def _run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        raise exc

    return _run


@pytest.mark.parametrize(
    ("runner", "reason"),
    [
        (_raising(FileNotFoundError("systemd-run")), "systemd-run"),
        (_completed(1, "Failed to connect to bus: No such file or directory"), "bus"),
        (_completed(1, "Unknown assignment: OOMPolicy=continue"), "Unknown assignment"),
        (_completed(1, ""), "exited 1"),
        (_raising(subprocess.TimeoutExpired("systemd-run", 10)), "timed out"),
    ],
)
def test_failed_probe_leaves_launches_unwrapped(
    linux: None, runner: Callable[[list[str]], subprocess.CompletedProcess[str]], reason: str
) -> None:
    scope_isolation.set_active(ScopeIsolation(_CAPS))

    status = scope_isolation.activate(runner=runner, meminfo=_meminfo)

    assert not status.available
    assert status.warning == ISOLATION_WARNING
    assert ISOLATION_WARNING == (
        "Sessions are not isolated: one runaway session can take down all of them."
    )
    assert reason in status.reason
    assert scope_isolation.active_isolation() is None


@pytest.mark.parametrize("platform", ["win32", "darwin"])
def test_non_linux_is_neither_wrapped_nor_warned(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    monkeypatch.setattr(scope_isolation, "_platform", lambda: platform)

    status = scope_isolation.activate(runner=_raising(AssertionError("must not probe")))

    assert not status.supported and status.warning is None
    assert scope_isolation.active_isolation() is None


# ---------------------------------------------------------------------------
# Launch verification
# ---------------------------------------------------------------------------


def _verify(
    states: list[tuple[int | None, bool, int | None] | None],
    *,
    cgroup: str = "",
    output: str = "",
    started: bool = False,
) -> int | None:
    ticks = iter(range(100))
    remaining = list(states)
    return scope_isolation.verify_launch(
        "cpsm-session-x-1-2-3",
        pane_state=lambda: remaining.pop(0) if len(remaining) > 1 else remaining[0],
        capture=lambda: output,
        read_cgroup=lambda pid: cgroup,
        unit_started=lambda unit: started,
        sleep=lambda s: None,
        clock=lambda: float(next(ticks)),
    )


_IN_SCOPE = "0::/a/cpsm.slice/cpsm-session-x-1-2-3.scope\n"


def test_verify_accepts_a_pane_in_its_scope() -> None:
    assert _verify([(7, False, None)], cgroup=_IN_SCOPE) == 7


@pytest.mark.parametrize(
    ("status", "output", "reason"),
    [
        (1, "Failed to start transient scope unit: Unit x exists", "Failed to start transient"),
        (1, "Unknown assignment: Bogus=1", "Unknown assignment"),
        (127, "sh: 1: exec: systemd-run: not found", "systemd-run: not found"),
        # No recognised text: the structure alone decides.
        (1, "", "exit status 1"),
        (1, "something nobody has seen before", "exit status 1"),
        (None, "", "killed"),
    ],
)
def test_verify_raises_when_the_scope_was_never_started(
    status: int | None, output: str, reason: str
) -> None:
    with pytest.raises(ScopeLaunchError, match=reason):
        _verify([(1, True, status)], output=output)


@pytest.mark.parametrize(
    ("status", "output"),
    [
        (1, "Failed to parse the config"),
        (1, "Failed to connect to bus: said the user's own script"),
        (127, "bash: claud: command not found"),
        (3, ""),
    ],
)
def test_verify_accepts_a_quick_exit_from_a_scope_that_started(status: int, output: str) -> None:
    assert _verify([(1, True, status)], output=output, started=True) is None


def test_verify_accepts_exit_status_zero_without_asking() -> None:
    assert _verify([(1, True, 0)], output="Failed to parse") is None


def test_verify_raises_when_the_pane_vanished() -> None:
    with pytest.raises(ScopeLaunchError, match="never started"):
        _verify([None])
    assert _verify([None], started=True) is None


def test_verify_only_logs_on_timeout(caplog: pytest.LogCaptureFixture) -> None:
    assert _verify([(5, False, None)], cgroup="0::elsewhere.scope\n") == 5
    assert "Could not confirm" in caplog.text


def test_journal_lookup_asks_for_the_unit_started_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    answers = ["", "Started cpsm-session-x.scope\n"]

    def _run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, answers.pop(0), "")

    monkeypatch.setattr(scope_isolation.subprocess, "run", _run)

    assert scope_isolation.journal_unit_started("cpsm-session-x", sleep=lambda s: None)
    assert len(calls) == 2
    assert "USER_UNIT=cpsm-session-x.scope" in calls[0]
    assert "MESSAGE_ID=39f53479d3a045ac8e11786248231fbf" in calls[0]


@pytest.mark.parametrize("error", [None, FileNotFoundError("journalctl")])
def test_journal_lookup_is_false_when_nothing_is_recorded(
    monkeypatch: pytest.MonkeyPatch, error: Exception | None
) -> None:
    def _run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if error:
            raise error
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(scope_isolation.subprocess, "run", _run)

    assert not scope_isolation.journal_unit_started("u", attempts=3, sleep=lambda s: None)


# ---------------------------------------------------------------------------
# Second placement check
# ---------------------------------------------------------------------------


def _fake_tmux(cgroups: list[str], now: list[float], slept: list[float]) -> object:
    """A TmuxBackend over a fake tmux whose one pane stays alive."""
    from cpsm.platform.tmux_backend import TmuxBackend

    def _run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        out = ""
        if "display-message" in argv:
            out = "%1|42|0|\n" if "pane_pid" in argv[-1] else "%1\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    def _sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    runner = MagicMock()
    runner.run.side_effect = _run
    return TmuxBackend(
        runner=runner,
        cgroup_reader=lambda pid: cgroups.pop(0) if len(cgroups) > 1 else cgroups[0],
        clock=lambda: now[0],
        sleep=_sleep,
    )


@pytest.mark.parametrize("wait", [False, True])
def test_pane_pulled_out_after_verification_is_reported(wait: bool) -> None:
    command = ScopeIsolation(_CAPS).wrap_command("true", "c1")
    unit = scope_isolation.scope_unit_of(command)
    cgroups = [f"0::/cpsm.slice/{unit}.scope\n", "0::app.slice/tmux-spawn-abc.scope\n"]
    now: list[float] = [100.0]
    slept: list[float] = []
    backend = _fake_tmux(cgroups, now, slept)
    backend.respawn_pane("%1", command)  # type: ignore[attr-defined]

    if wait:
        problems = backend.displaced_panes(wait=True)  # type: ignore[attr-defined]
        assert slept == [scope_isolation.PLACEMENT_RECHECK_S]
    else:
        assert backend.displaced_panes() == []  # type: ignore[attr-defined]  # not due yet
        now[0] += scope_isolation.PLACEMENT_RECHECK_S
        problems = backend.displaced_panes()  # type: ignore[attr-defined]

    assert problems == [
        f"Session is not in {unit}.scope and is not capped by it (it is in tmux-spawn-abc.scope)"
    ]
    assert backend.displaced_panes(wait=True) == []  # type: ignore[attr-defined]  # once only


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the wait reads procfs")
def test_recheck_waits_longer_than_the_settle_loop_can_run(tmp_path: Path) -> None:
    """Time the real script when the pane never leaves tmux's cgroup."""
    true = shutil.which("true")
    assert true is not None
    (tmp_path / "cmp").symlink_to(true)  # "same cgroup", every time
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}

    started = time.monotonic()
    # Its own process group, so that a loop with no bound can be killed whole.
    shell = subprocess.Popen(["sh", "-c", f"{TMUX_SETTLE}true"], env=env, start_new_session=True)
    try:
        assert shell.wait(timeout=10) == 0
    finally:
        if shell.poll() is None:
            os.killpg(shell.pid, signal.SIGKILL)
            shell.wait()
    waited = time.monotonic() - started

    assert 1.5 < waited < 4.0
    assert waited < scope_isolation.PLACEMENT_RECHECK_S


@pytest.mark.parametrize(
    ("state", "cgroup"),
    [
        (None, "0::x.scope"),
        ((42, True, 0), "0::x.scope"),
        ((43, False, None), "0::x.scope"),  # respawned since
        ((42, False, None), ""),  # unreadable
        ((42, False, None), "0::/cpsm.slice/u.scope\n"),
    ],
)
def test_no_placement_finding(state: tuple[int, bool, int | None] | None, cgroup: str) -> None:
    assert scope_isolation.placement_problem("u", 42, state, lambda pid: cgroup) is None


@pytest.mark.parametrize("command", ["launch", "launch-group", "launch-scene"])
def test_cli_reports_a_displaced_session(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    command: str,
) -> None:
    from cpsm import cli

    member = LaunchResult(True, "cpsm-c1", "c1", already_running=True)
    group = GroupLaunchResult(True, "grp", "cpsm-c1", [member])
    services = MagicMock()
    services.session.launch.return_value = member
    services.session.launch_group.return_value = group
    services.session.launch_scene.return_value = SceneLaunchResult(True, "sc", [group])
    services.session.placement_problems.return_value = ["Session is not in u.scope"]
    monkeypatch.setattr(cli, "_make_services", lambda: services)
    handler, target, shown = {
        "launch": (cli.cmd_launch, "c1", "already running"),
        "launch-group": (cli.cmd_launch_group, "grp", "already running"),
        "launch-scene": (cli.cmd_launch_scene, "sc", "[OK] group 'grp'"),
    }[command]
    args = cli._build_parser().parse_args([command, target, "--config", str(tmp_path / "c.yaml")])

    assert handler(args) == 0

    captured = capsys.readouterr()
    services.session.placement_problems.assert_called_once_with(wait=True)
    assert "WARNING: Session is not in u.scope" in captured.err
    assert shown in captured.out


@pytest.mark.parametrize("command", ["launch-group", "launch-scene"])
def test_cli_prints_a_failed_member_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    command: str,
) -> None:
    from cpsm import cli

    member = LaunchResult(False, "cpsm-c1", "c1", errors=["no scope"])
    group = GroupLaunchResult(False, "grp", "cpsm-c1", [member])
    services = MagicMock()
    services.session.launch_group.return_value = group
    services.session.launch_scene.return_value = SceneLaunchResult(False, "sc", [group])
    services.session.placement_problems.return_value = []
    monkeypatch.setattr(cli, "_make_services", lambda: services)
    handler, target = {
        "launch-group": (cli.cmd_launch_group, "grp"),
        "launch-scene": (cli.cmd_launch_scene, "sc"),
    }[command]
    args = cli._build_parser().parse_args([command, target, "--config", str(tmp_path / "c.yaml")])

    handler(args)

    assert "ERROR: c1: no scope" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# A connection that is already running
# ---------------------------------------------------------------------------


def _running_backend(*, dead: bool = False, attached: bool = True) -> MagicMock:
    backend = _backend()
    session = MagicMock(attached=attached)
    session.name = "cpsm-c1"
    backend.list_sessions.return_value = [session]
    backend.list_windows.return_value = [MagicMock(index=0)]
    backend.list_panes.return_value = [
        MagicMock(
            id="%1",
            session="cpsm-c1",
            dead=dead,
            start_command="bash launchers/cpsm-launcher-c1-abcdef12.sh",
        )
    ]
    return backend


@pytest.mark.parametrize("attached", [True, False])
def test_launching_a_running_connection_leaves_it_alone(attached: bool) -> None:
    backend = _running_backend(attached=attached)
    doc = _document("local-shell")
    service = _service(doc, backend)

    result = service.launch(doc, "c1")

    assert result.success and result.already_running and not result.errors
    backend.respawn_pane.assert_not_called()
    # A detached session still gets its window back.
    assert service._spawn_terminal_for_session.called is (not attached)  # type: ignore[attr-defined]


def test_dead_pane_is_launched_again() -> None:
    backend = _running_backend(dead=True)
    doc = _document("local-shell")

    result = _service(doc, backend).launch(doc, "c1")

    assert result.success and not result.already_running
    backend.respawn_pane.assert_called_once()
    assert backend.respawn_pane.call_args.args[0] == "%1"


def test_explicit_pane_is_still_respawned() -> None:
    backend = _running_backend()
    doc = _document("local-shell")

    assert _service(doc, backend).launch(doc, "c1", existing_pane="%1").success

    backend.respawn_pane.assert_called_once()


def test_group_without_layout_does_not_fail_running_members() -> None:
    backend = _running_backend()
    doc = _document("local-shell")
    doc = doc.model_copy(
        update={"groups": [doc.groups[0].model_copy(update={"default_layout_id": None})]}
    )

    result = _service(doc, backend).launch_group(doc, "grp")

    assert result.success
    assert [m.already_running for m in result.member_results] == [True]
    backend.respawn_pane.assert_not_called()


# ---------------------------------------------------------------------------
# External terminals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "attach_only"),
    [
        (["tmux", "attach", "-t", "cpsm-x"], True),
        (["tmux", "-L", "cpsm", "attach-session", "-t", "x"], True),
        (["tmux", "-S", "sock", "attach"], True),
        (["tmux", "new-session", "bash"], False),
        (["tmux", "attach", ";", "run-shell", "x"], False),
        (["ssh", "-t", "u@h", "claude auth"], False),
        (["bash", "x.sh"], False),
        ([], False),
    ],
)
def test_attach_only_classification(argv: list[str], attach_only: bool) -> None:
    assert scope_isolation.is_tmux_attach_only(argv) is attach_only


def _spawned_argv(monkeypatch: pytest.MonkeyPatch, launcher: object, argv: list[str]) -> list[str]:
    from cpsm.platform import terminal_launcher

    popen = MagicMock()
    popen.return_value.pid = 1
    monkeypatch.setattr(terminal_launcher.subprocess, "Popen", popen)
    launcher.spawn(argv, title="T")  # type: ignore[attr-defined]
    return popen.call_args.args[0]


def _launchers() -> list[type]:
    from cpsm.platform import terminal_launcher as tl

    return [cls for _binary, cls in tl._LINUX_LAUNCHERS] + [tl.LocalShellLauncher]


@pytest.mark.parametrize("launcher_cls", _launchers())
def test_terminal_workload_argv_is_wrapped_and_attach_is_not(
    isolated: ScopeIsolation, monkeypatch: pytest.MonkeyPatch, launcher_cls: type
) -> None:
    ssh = ["ssh", "-t", "u@h", "claude auth $x"]
    spawned = _spawned_argv(monkeypatch, launcher_cls(), ssh)
    start = spawned.index("systemd-run")
    assert spawned[start : start + 6] == [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "--slice=cpsm.slice",
    ]
    assert spawned[start + 6].startswith("--unit=cpsm-session-_terminal-")
    assert "MemoryMax=123456789" in spawned and "OOMPolicy=continue" in spawned
    assert spawned[-5:] == ["--", *ssh]

    attach = ["tmux", "attach", "-t", "cpsm-x"]
    spawned = _spawned_argv(monkeypatch, launcher_cls(), attach)
    assert "systemd-run" not in spawned
    assert spawned[-4:] == attach


def test_session_terminal_argv_is_attach_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from cpsm.platform import terminal_launcher

    seen: list[list[str]] = []
    launcher = MagicMock()
    launcher.spawn.side_effect = lambda argv, **kw: seen.append(argv)
    monkeypatch.setattr(terminal_launcher, "discover_launchers", lambda: [launcher])
    runner = MagicMock()
    runner.run.return_value = subprocess.CompletedProcess([], 0, "tmux 3.4", "")
    service = SessionService(MagicMock(), TmuxBackend(runner=runner), MagicMock(), MagicMock())

    service._spawn_terminal_for_session("cpsm-x", "x")

    assert seen and scope_isolation.is_tmux_attach_only(seen[0])


# ---------------------------------------------------------------------------
# CLI warning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("code", "warned"), [(1, True), (0, False)])
@pytest.mark.parametrize("command", ["launch", "launch-group", "launch-scene"])
def test_cli_warns_when_not_isolated(
    linux: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    command: str,
    code: int,
    warned: bool,
) -> None:
    from cpsm import cli

    monkeypatch.setattr(scope_isolation, "_run_probe", _completed(code, "no bus"))
    services = MagicMock()
    services.config.load.side_effect = FileNotFoundError("none")
    monkeypatch.setattr(cli, "_make_services", lambda: services)
    args = cli._build_parser().parse_args([command, "x", "--config", str(tmp_path / "c.yaml")])

    getattr(cli, "cmd_" + command.replace("-", "_"))(args)

    assert (f"WARNING: {ISOLATION_WARNING}" in capsys.readouterr().err) is warned
