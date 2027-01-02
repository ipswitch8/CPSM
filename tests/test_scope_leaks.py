# -*- coding: utf-8 -*-
"""The leak guard: what counts as left behind, what it does about it, its wiring.

The guard's unit bodies are driven against a pretend user manager, and the
integration tests' slice fixture against a pretend ``subprocess``, so nothing
here creates, lists or stops a real unit.
"""

from __future__ import annotations

import fnmatch
import inspect
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest

from cpsm.services.pane_command import write_launcher_tmpfile
from tests import scope_leaks
from tests.platform import test_oom_integration as oom
from tests.scope_leaks import Unit, is_leak

_DEAD, _LIVE = 100, 200
_OWN_SLICE = scope_leaks.slice_name_for("itest-0a1b2c3d")
# The same test id under another pytest process's token.
_OTHER_SLICE = "cpsmitest" + "f" * 8 + "0a1b2c3d.slice"


def _spawn(active: str, tasks: str, server: int, name: str = "tmux-spawn-x.scope") -> Unit:
    return Unit(name, active, tasks, f"tmux child pane 5 launched by process {server}")


@pytest.mark.parametrize(
    "unit, leak",
    [
        (_spawn("active", "0", _DEAD), True),
        (_spawn("active", "0", _LIVE), False),
        (_spawn("active", "1", _DEAD), False),
        (_spawn("inactive", "[not set]", _DEAD), False),
        (Unit("cpsm-session-itest-1-new-a.scope", "active", "1", ""), True),
        (Unit("cpsm-tmux-cpsm-it-0a1b.service", "failed", "[not set]", ""), True),
        (Unit("cpsm-probe-it-0a1b.scope", "failed", "[not set]", ""), True),
        (Unit("cpsm-session-cpsm-probe-0a1b.scope", "active", "1", ""), True),
        (Unit("cpsm-session-web-0a1b.scope", "active", "3", ""), False),
        (Unit("cpsm-session-web-0a1b.scope", "active", "0", ""), True),
        (Unit("cpsm-tmux-cpsm.service", "active", "1", ""), False),
        (Unit(_OWN_SLICE, "active", "[not set]", ""), True),
        (Unit(_OWN_SLICE, "inactive", "[not set]", ""), True),
        (Unit(_OWN_SLICE, "failed", "[not set]", ""), True),
        (Unit("cpsm.slice", "active", "0", ""), False),
        (Unit("cpsm.slice", "failed", "[not set]", ""), False),
        (Unit("app.slice", "active", "0", ""), False),
        (Unit("user.slice", "active", "0", ""), False),
        (Unit("user-1000.slice", "active", "0", ""), False),
        (Unit("session.slice", "inactive", "[not set]", ""), False),
        (Unit("cpsm-web.slice", "active", "0", ""), False),
        (Unit("cpsmitest.slice", "active", "0", ""), False),
        (Unit("cpsmitestbed.service.slice", "active", "0", ""), False),
    ],
)
def test_is_leak(unit: Unit, leak: bool) -> None:
    assert is_leak(unit, alive=lambda pid: pid == _LIVE) is leak


def test_two_pytest_processes_name_their_slices_differently() -> None:
    code = (
        "from tests.scope_leaks import slice_name_for; "
        "print(slice_name_for('itest-0a1b2c3d'), slice_name_for('itest-0a1b2c3d'))"
    )
    root = Path(__file__).resolve().parent.parent

    def _names() -> list[str]:
        done = subprocess.run(
            [sys.executable, "-c", code],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return done.stdout.split()

    first, second = _names(), _names()

    assert first[0] == first[1] and second[0] == second[1]
    assert first[0] != second[0]


# ---------------------------------------------------------------------------
# The guard against a pretend user manager
# ---------------------------------------------------------------------------


class _Manager:
    """Stands in for ``systemctl --user``, the process table and the clock."""

    def __init__(self) -> None:
        self.units: dict[str, Unit] = {}
        self.live = {_LIVE}
        self.stopped: list[str] = []
        self.reset: list[str] = []
        self.envs: list[dict[str, str]] = []
        self.now = 0.0
        self.on_sleep: Callable[[], None] = lambda: None

    def add(self, *units: Unit) -> None:
        self.units.update({unit.name: unit for unit in units})

    def systemctl(self, env: Mapping[str, str], *args: str) -> str:
        self.envs.append(dict(env))
        verb, *rest = args
        if verb == "list-units":
            # As systemctl does: the patterns filter, and inactive units are
            # listed only when asked for with --all.
            patterns = [arg for arg in rest if not arg.startswith("-")]
            return "".join(
                f"{u.name} loaded {u.active}\n"
                for u in self.units.values()
                if ("--all" in rest or u.active != "inactive")
                and (not patterns or any(fnmatch.fnmatchcase(u.name, p) for p in patterns))
            )
        if verb == "show":
            # As systemctl does: only the properties asked for with -p.
            asked = [value for flag, value in itertools.pairwise(rest) if flag == "-p"]
            blocks = []
            for u in (self.units[name] for name in rest if name in self.units):
                known = {
                    "Id": u.name,
                    "ActiveState": u.active,
                    "TasksCurrent": u.tasks,
                    "Description": u.description,
                    "Slice": u.slice,
                }
                blocks.append("".join(f"{name}={known[name]}\n" for name in asked))
            return "\n".join(blocks)
        if verb == "reset-failed":
            self.reset.extend(rest)
            return ""
        assert verb == "stop", args
        for name in (arg for arg in rest if arg != "--no-block"):
            self.stopped.append(name)
            del self.units[name]
        return ""

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.on_sleep()

    def kill(self, pid: int, signal: int) -> None:
        assert signal == 0
        if pid not in self.live:
            raise ProcessLookupError


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> _Manager:
    fake = _Manager()
    environ = {"DBUS_SESSION_BUS_ADDRESS": "the-real-bus"}
    monkeypatch.setattr(scope_leaks, "_systemctl", fake.systemctl)
    monkeypatch.setattr(scope_leaks, "os", SimpleNamespace(kill=fake.kill, environ=environ))
    monkeypatch.setattr(scope_leaks, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(scope_leaks, "shutil", SimpleNamespace(which=lambda name: name))
    monkeypatch.setattr(
        scope_leaks, "time", SimpleNamespace(monotonic=lambda: fake.now, sleep=fake.sleep)
    )
    return fake


def _start(guard: Iterator[None]) -> Iterator[None]:
    next(guard)
    return guard


def _finish(guard: Iterator[None]) -> None:
    with pytest.raises(StopIteration):
        next(guard)


_LEFT = _spawn("active", "0", _DEAD, "tmux-spawn-left.scope")


@pytest.mark.parametrize(
    "unit",
    [
        _LEFT,
        Unit("cpsm-session-web-0a1b.scope", "active", "0", ""),
        Unit("cpsm-tmux-cpsm-it-0a1b.service", "active", "1", ""),
        Unit("cpsm-tmux-cpsm-test-0a1b.service", "inactive", "[not set]", ""),
    ],
    ids=["tmux-scope", "cpsm-scope", "cpsm-service", "inactive-unit"],
)
def test_a_run_looks_for_every_kind_of_unit(manager: _Manager, unit: Unit) -> None:
    run = _start(scope_leaks.watch_for_leaks())
    manager.add(unit)

    with pytest.raises(pytest.fail.Exception, match="left 1 systemd"):
        next(run)

    assert manager.stopped == [unit.name]


def test_a_run_that_leaves_a_unit_fails_names_it_and_stops_it(manager: _Manager) -> None:
    run = _start(scope_leaks.watch_for_leaks())
    manager.add(_LEFT)
    scope_leaks.os.environ["DBUS_SESSION_BUS_ADDRESS"] = "the-suite's-dead-one"

    with pytest.raises(pytest.fail.Exception) as failed:
        next(run)

    assert "1 systemd unit(s)" in str(failed.value)
    assert _LEFT.name in str(failed.value)
    # pytest blames its last test, so the message has to say it is the run's.
    assert "reported against the last test" in str(failed.value)
    assert "something else on this machine" in str(failed.value)
    assert manager.stopped == [_LEFT.name]
    # systemctl is run with the bus address from before the suite changed it.
    assert {env["DBUS_SESSION_BUS_ADDRESS"] for env in manager.envs} == {"the-real-bus"}


def test_every_unit_a_run_leaves_is_stopped(manager: _Manager) -> None:
    run = _start(scope_leaks.watch_for_leaks())
    names = [f"cpsm-probe-it-{n:04}.scope" for n in range(450)]
    manager.add(*(Unit(name, "failed", "[not set]", "") for name in names))

    with pytest.raises(pytest.fail.Exception, match="left 450 systemd"):
        next(run)

    assert sorted(manager.stopped) == names


def test_a_run_ignores_what_was_there_before_it(manager: _Manager) -> None:
    manager.add(_LEFT, Unit("cpsm-probe-it-old.scope", "failed", "[not set]", ""))
    run = _start(scope_leaks.watch_for_leaks())
    _finish(run)
    assert manager.stopped == []


def test_a_run_leaves_alone_what_is_not_a_leak(manager: _Manager) -> None:
    run = _start(scope_leaks.watch_for_leaks())
    manager.add(_spawn("active", "0", _LIVE), Unit("cpsm-tmux-cpsm.service", "active", "1", ""))
    _finish(run)
    assert manager.stopped == []


def test_a_unit_that_goes_by_itself_does_not_fail_the_run(manager: _Manager) -> None:
    run = _start(scope_leaks.watch_for_leaks())
    manager.add(_LEFT)
    manager.on_sleep = manager.units.clear
    _finish(run)
    assert manager.stopped == []


def test_a_run_without_a_user_manager_passes(
    manager: _Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_manager(env: Mapping[str, str], *args: str) -> str:
        raise subprocess.CalledProcessError(1, ["systemctl"])

    monkeypatch.setattr(scope_leaks, "_systemctl", _no_manager)
    _finish(_start(scope_leaks.watch_for_leaks()))
    _finish(_start(scope_leaks.stop_scopes_left_by_a_test({})))


def test_a_test_teardown_stops_what_the_test_left_and_nothing_else(manager: _Manager) -> None:
    before = _spawn("active", "0", _DEAD, "tmux-spawn-before.scope")
    manager.add(before)
    test = _start(scope_leaks.stop_scopes_left_by_a_test({}))
    others = [
        _spawn("active", "0", _LIVE, "tmux-spawn-live-server.scope"),
        _spawn("active", "1", _DEAD, "tmux-spawn-busy.scope"),
        _spawn("inactive", "[not set]", _DEAD, "tmux-spawn-gone.scope"),
        Unit("cpsm-session-itest-1.scope", "active", "0", ""),
        Unit("cpsm-tmux-cpsm-it-1.service", "failed", "[not set]", ""),
    ]
    manager.add(_LEFT, *others)

    _finish(test)

    assert manager.stopped == [_LEFT.name]


def test_a_scope_that_goes_by_itself_does_not_fail_the_teardown(
    manager: _Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    def _gone(env: Mapping[str, str], *args: str) -> str:
        if args[0] != "stop":
            return manager.systemctl(env, *args)
        asked.extend(args[1:])
        raise subprocess.CalledProcessError(5, ["systemctl"])

    monkeypatch.setattr(scope_leaks, "_systemctl", _gone)
    test = _start(scope_leaks.stop_scopes_left_by_a_test({}))
    manager.add(_LEFT)

    _finish(test)

    assert asked == [_LEFT.name]


def test_a_test_teardown_waits_for_the_server_to_exit(manager: _Manager) -> None:
    test = _start(scope_leaks.stop_scopes_left_by_a_test({}))
    manager.add(_spawn("active", "0", _LIVE, "tmux-spawn-exiting.scope"))

    def _exit_later() -> None:
        if manager.now > 1:
            manager.live.clear()

    manager.on_sleep = _exit_later
    _finish(test)

    assert manager.stopped == ["tmux-spawn-exiting.scope"]


@pytest.mark.parametrize("active", ["active", "inactive", "failed"])
def test_a_run_that_leaks_a_test_slice_fails_names_it_and_stops_it(
    manager: _Manager, active: str
) -> None:
    others = [
        Unit(name, active, "[not set]", "")
        for name in ("cpsm.slice", "app.slice", "user.slice", "user-1000.slice")
    ]
    run = _start(scope_leaks.watch_for_leaks())
    name = scope_leaks.slice_name_for("itest-0a1b2c3d")
    manager.add(Unit(name, active, "[not set]", ""), *others)

    with pytest.raises(pytest.fail.Exception) as failed:
        next(run)

    assert "left 1 systemd unit(s)" in str(failed.value)
    assert name in str(failed.value)
    assert manager.stopped == [name]
    assert manager.reset == ([name] if active == "failed" else [])


def test_another_runs_slice_and_the_units_in_it_are_left_alone(manager: _Manager) -> None:
    """One slice was there before the run, one appears while it is going."""
    old = Unit("cpsmitest" + "e" * 16 + ".slice", "active", "[not set]", "")
    manager.add(old)
    run = _start(scope_leaks.watch_for_leaks())
    theirs = [
        Unit(_OTHER_SLICE, "active", "[not set]", ""),
        Unit("cpsm-session-itest-0a1b-1.scope", "active", "1", "", _OTHER_SLICE),
        Unit("cpsm-probe-itest-0a1b.scope", "failed", "[not set]", "", _OTHER_SLICE),
        Unit("cpsm-session-web-1.scope", "active", "0", "", _OTHER_SLICE),
    ]
    manager.add(*theirs)
    _finish(run)
    assert manager.stopped == []


@pytest.mark.parametrize("in_slice", [_OWN_SLICE, "cpsm.slice", ""])
def test_a_test_unit_of_this_run_is_stopped_wherever_it_is(
    manager: _Manager, in_slice: str
) -> None:
    run = _start(scope_leaks.watch_for_leaks())
    name = "cpsm-session-itest-0a1b-1.scope"
    manager.add(Unit(name, "active", "1", "", in_slice))

    with pytest.raises(pytest.fail.Exception):
        next(run)

    assert manager.stopped == [name]


# ---------------------------------------------------------------------------
# The integration tests' slice is stopped however the test goes
# ---------------------------------------------------------------------------

_RUN_ID = "itest-0a1b2c3d"
_SLICE = _OWN_SLICE


class _Commands:
    """Stands in for the integration module's ``subprocess``."""

    CompletedProcess = subprocess.CompletedProcess

    def __init__(self) -> None:
        self.ran: list[list[str]] = []
        self.probe_status = 0
        self.scopes = ""
        self.errors: dict[str, Exception] = {}

    def run(self, argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.ran.append(argv)
        step = argv[2] if argv[0] == "systemctl" else argv[0]
        if step in self.errors:
            raise self.errors[step]
        status = self.probe_status if step == "systemd-run" else 0
        return subprocess.CompletedProcess(argv, status, self.scopes, "No space left on device")

    def stops(self) -> list[list[str]]:
        return [argv for argv in self.ran if argv[:3] == ["systemctl", "--user", "stop"]]


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> _Commands:
    fake = _Commands()
    clock = [0.0]

    def _sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(oom, "subprocess", fake)
    monkeypatch.setattr(oom, "shutil", SimpleNamespace(which=lambda name: name))
    monkeypatch.setattr(oom, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=_sleep))
    return fake


def _capped() -> Iterator[str]:
    backend = SimpleNamespace(_socket_path="unused")
    return inspect.unwrap(oom.capped)(backend, _RUN_ID)


def _assert_stopped(commands: _Commands) -> None:
    assert commands.stops() == [["systemctl", "--user", "stop", _SLICE]]
    assert commands.ran[-1] == commands.stops()[0]


def test_the_slice_the_fixture_makes_is_one_the_guard_knows(commands: _Commands) -> None:
    fixture = _capped()
    assert next(fixture) == _SLICE
    assert f"--slice={_SLICE}" in commands.ran[0]
    assert is_leak(Unit(_SLICE, "active", "[not set]", ""))
    assert commands.stops() == []
    _finish(fixture)
    _assert_stopped(commands)


def test_a_failed_probe_stops_the_slice(commands: _Commands) -> None:
    commands.probe_status = 1
    with pytest.raises(pytest.skip.Exception, match="No space left"):
        next(_capped())
    _assert_stopped(commands)


def test_a_probe_that_times_out_stops_the_slice(commands: _Commands) -> None:
    commands.errors["systemd-run"] = subprocess.TimeoutExpired("systemd-run", 30)
    with pytest.raises(subprocess.TimeoutExpired):
        next(_capped())
    _assert_stopped(commands)


def test_a_failing_test_body_stops_the_slice(commands: _Commands) -> None:
    fixture = _capped()
    next(fixture)
    with pytest.raises(RuntimeError, match="body"):
        fixture.throw(RuntimeError("body"))
    _assert_stopped(commands)


def test_scopes_that_never_go_still_stop_the_slice(commands: _Commands) -> None:
    fixture = _capped()
    next(fixture)
    commands.scopes = "cpsm-session-itest-0a1b2c3d-a.scope loaded active\n"
    with pytest.raises(AssertionError, match="timed out"):
        next(fixture)
    _assert_stopped(commands)


@pytest.mark.parametrize("step", ["list-units", "tmux"])
def test_an_error_while_tearing_down_stops_the_slice(commands: _Commands, step: str) -> None:
    fixture = _capped()
    next(fixture)
    commands.errors[step] = subprocess.TimeoutExpired(step, 30)
    with pytest.raises(subprocess.TimeoutExpired):
        next(fixture)
    _assert_stopped(commands)


# ---------------------------------------------------------------------------
# Launcher files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_the_launcher_check_looks_in_the_temp_directory_and_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(scope_leaks, "sys", SimpleNamespace(platform=platform))

    expected = [tmp_path] if platform == "win32" else [tmp_path, Path("/tmp")]

    assert scope_leaks.temp_directories() == expected


def test_a_launcher_file_left_behind_fails_the_run(tmp_path: Path) -> None:
    before = Path(write_launcher_tmpfile("true\n", "old", tmp_path))
    run = _start(scope_leaks.watch_for_launcher_files([tmp_path]))
    left = Path(write_launcher_tmpfile("true\n", "left", tmp_path))

    with pytest.raises(pytest.fail.Exception) as failed:
        next(run)

    assert "left 1 launcher file(s)" in str(failed.value)
    assert left.name in str(failed.value) and before.name not in str(failed.value)
    assert left.exists() and before.exists()  # never deleted


def test_a_run_that_removes_its_launcher_files_passes(tmp_path: Path) -> None:
    run = _start(scope_leaks.watch_for_launcher_files([tmp_path]))
    Path(write_launcher_tmpfile("true\n", "web", tmp_path)).unlink()
    write_launcher_tmpfile("true\n", "web", tmp_path / "elsewhere")
    _finish(run)


def test_a_launcher_file_someone_else_made_is_not_blamed_on_the_run(tmp_path: Path) -> None:
    """A CPSM in use beside the run, under a connection name the tests use too."""
    run = _start(scope_leaks.watch_for_launcher_files([tmp_path]))
    theirs = tmp_path / "cpsm-launcher-web01-aaaaaaaa.sh"
    theirs.write_text("", encoding="utf-8")
    _finish(run)
    assert theirs.exists()


def test_the_suite_writes_launchers_outside_the_system_temp_directory() -> None:
    path = Path(write_launcher_tmpfile("true\n", "web"))
    try:
        assert path.parent == Path(tempfile.gettempdir())
        assert path.parent.name.startswith("cpsm-r-")
        assert os.environ["TMPDIR"] == str(path.parent)
    finally:
        path.unlink()


# ---------------------------------------------------------------------------
# The suite's fixtures
# ---------------------------------------------------------------------------


def test_the_suite_has_no_user_bus_by_default() -> None:
    assert os.environ["DBUS_SESSION_BUS_ADDRESS"].endswith("/no-bus")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="tmux scopes are Linux")
@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
def test_a_pane_of_the_suites_tmux_server_gets_no_scope(tmp_path: Path) -> None:
    tmux = ["tmux", "-S", str(tmp_path / "s")]

    def _run(*argv: str) -> str:
        return subprocess.run(
            list(argv), capture_output=True, text=True, timeout=30, check=True
        ).stdout.strip()

    _run(*tmux, "-f", os.devnull, "new-session", "-d", "sleep 60")
    try:
        pid = _run(*tmux, "display-message", "-p", "#{pane_pid}")
        time.sleep(1)  # tmux's move, if it asked for one, is asynchronous
        cgroup = _run("ps", "-ww", "-o", "cgroup:500=", "-p", pid)
    finally:
        _run(*tmux, "kill-server")
    assert cgroup
    assert "tmux-spawn-" not in cgroup


_FAKE_SYSTEMCTL = """\
import fnmatch, json, sys
from pathlib import Path

state = Path({state!r})
data = json.loads(state.read_text(encoding="utf-8"))
verb, *rest = sys.argv[2:]
if verb == "list-units":
    patterns = [arg for arg in rest if not arg.startswith("-")]
    for name, (active, _tasks, _description) in data["units"].items():
        if "--all" not in rest and active == "inactive":
            continue
        if not patterns or any(fnmatch.fnmatchcase(name, p) for p in patterns):
            print(name, "loaded", active)
elif verb == "show":
    asked = [value for flag, value in zip(rest, rest[1:]) if flag == "-p"]
    for name in rest:
        if name in data["units"]:
            active, tasks, description = data["units"][name]
            known = {{"Id": name, "ActiveState": active, "TasksCurrent": tasks,
                      "Description": description, "Slice": ""}}
            print("".join(f"{{prop}}={{known[prop]}}\\n" for prop in asked))
elif verb == "stop":
    for name in rest:
        if data["units"].pop(name, None):
            data["stopped"].append(name)
    state.write_text(json.dumps(data), encoding="utf-8")
"""


def _require_the_fake(fake: Path, env: Mapping[str, str]) -> None:
    """Fail unless the nested run's ``systemctl`` is *fake*, and *fake* runs.

    The nested run leaves a unit on purpose and stops it, which must never be
    asked of the real user manager.  A temporary directory mounted ``noexec``
    ends here.
    """
    found = shutil.which("systemctl", path=env["PATH"])
    if found != str(fake):
        pytest.fail(
            f"The nested run would use systemctl {found!r}, not the fake {str(fake)!r}: "
            "is the temporary directory mounted noexec? Set TMPDIR elsewhere."
        )
    try:
        subprocess.run(
            [found, "--user", "list-units"], env=dict(env), check=True,
            capture_output=True, timeout=30,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.fail(f"The fake systemctl {found!r} does not run: {exc}")


# What a measuring parent hands down to its children.  A nested run that picks
# them up records coverage of its own into the parent's data, which pytest-cov
# before 7 then cannot combine.
_COVERAGE_PREFIXES = ("COV_CORE_", "COVERAGE_")


def _nested_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, probe_source: str, **extra: str
) -> subprocess.CompletedProcess[str]:
    """Run *probe_source* as a test under the suite's conftest, with a fake systemctl."""
    state = tmp_path / "units.json"
    state.write_text(json.dumps({"units": {}, "stopped": []}), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "systemctl"
    fake.write_text(
        f"#!{sys.executable}\n" + _FAKE_SYSTEMCTL.format(state=str(state)), encoding="utf-8"
    )
    fake.chmod(0o755)
    probe = tmp_path / "test_probe.py"
    probe.write_text(textwrap.dedent(probe_source), encoding="utf-8")
    root = Path(__file__).resolve().parent.parent
    # As if this run were being measured, whether or not it is.
    for name in ("COV_CORE_SOURCE", "COV_CORE_CONFIG", "COV_CORE_DATAFILE", "COVERAGE_FILE"):
        monkeypatch.setenv(name, str(tmp_path / name))
    # Nothing else on PATH, so there is no other systemctl to fall through to.
    env = {k: v for k, v in os.environ.items() if not k.startswith(_COVERAGE_PREFIXES)}
    env.update(PATH=str(bin_dir), PYTHONPATH=str(root), **extra)
    env.pop("PYTEST_ADDOPTS", None)
    _require_the_fake(fake, env)

    return subprocess.run(
        [
            sys.executable, "-m", "pytest", "-c", os.devnull, "--rootdir", str(tmp_path),
            "-p", "tests.conftest", "-p", "no:cacheprovider", "-q", str(probe),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )  # fmt: skip


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the guard is Linux only")
@pytest.mark.parametrize(
    "fixtures, failures", [("", 1), ("user_systemd", 0)], ids=["run-guard", "per-test"]
)
def test_the_suites_fixtures_apply_the_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixtures: str, failures: int
) -> None:
    """A pytest run with the suite's conftest, and a test that leaves a scope.

    Without ``user_systemd`` the run fails; with it the test's own teardown has
    stopped the scope before the run is checked.
    """
    state = tmp_path / "units.json"
    gone = subprocess.Popen(["true"])
    gone.wait()
    unit = ["active", "0", f"tmux child pane 5 launched by process {gone.pid}"]
    result = _nested_run(
        tmp_path,
        monkeypatch,
        f"""\
        import json
        import os
        from pathlib import Path

        def test_leaves_a_scope({fixtures}):
            handed_down = [n for n in os.environ if n.startswith({_COVERAGE_PREFIXES!r})]
            assert handed_down == []
            state = Path({str(state)!r})
            data = json.loads(state.read_text(encoding="utf-8"))
            data["units"]["tmux-spawn-probe.scope"] = {unit!r}
            state.write_text(json.dumps(data), encoding="utf-8")
        """,
    )

    report = result.stdout + result.stderr
    assert "1 passed" in report, report
    assert result.returncode == failures, report
    assert ("left 1 systemd unit(s) behind" in report) is bool(failures), report
    assert json.loads(state.read_text(encoding="utf-8"))["stopped"] == ["tmux-spawn-probe.scope"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the guard is Linux only")
@pytest.mark.parametrize("how", ["product-gets-round-it", "product", "someone-else"])
def test_the_suites_fixtures_check_for_launcher_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Only the run's own file in the system temp directory fails the run."""
    system = tmp_path / "system-temp"
    system.mkdir()
    name = "cpsm-launcher-web01-aaaaaaaa.sh"
    act = {
        "product-gets-round-it": f"tempfile.tempdir = {str(system)!r}; "
        "write_launcher_tmpfile('true', 'web')",
        "product": "write_launcher_tmpfile('true', 'web')",
        "someone-else": f"Path({str(system / name)!r}).write_text('')",
    }[how]
    result = _nested_run(
        tmp_path,
        monkeypatch,
        f"""\
        import tempfile
        from pathlib import Path

        from cpsm.services.pane_command import write_launcher_tmpfile

        def test_launches():
            assert Path(tempfile.gettempdir()).name.startswith("cpsm-r-")
            {act}
        """,
        TMPDIR=str(system),
    )

    fails = how == "product-gets-round-it"
    report = result.stdout + result.stderr
    assert "1 passed" in report, report
    assert result.returncode == int(fails), report
    assert ("launcher file(s) in the temp directory" in report) is fails, report
    assert len(list(system.glob("cpsm-launcher-*"))) == (0 if how == "product" else 1)
    # The run's private directory went with the run, launcher files and all.
    assert list(system.glob("cpsm-r-*")) == []
