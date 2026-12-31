# -*- coding: utf-8 -*-
"""The leak guard: what counts as left behind, what it does about it, its wiring.

The guard's two bodies are driven against a pretend user manager, so nothing
here creates, lists or stops a real unit.
"""

from __future__ import annotations

import fnmatch
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import scope_leaks
from tests.scope_leaks import Unit, is_leak

_DEAD, _LIVE = 100, 200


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
        (Unit("cpsm-session-web-0a1b.scope", "active", "3", ""), False),
        (Unit("cpsm-session-web-0a1b.scope", "active", "0", ""), True),
        (Unit("cpsm-tmux-cpsm.service", "active", "1", ""), False),
    ],
)
def test_is_leak(unit: Unit, leak: bool) -> None:
    assert is_leak(unit, alive=lambda pid: pid == _LIVE) is leak


# ---------------------------------------------------------------------------
# The guard against a pretend user manager
# ---------------------------------------------------------------------------


class _Manager:
    """Stands in for ``systemctl --user``, the process table and the clock."""

    def __init__(self) -> None:
        self.units: dict[str, Unit] = {}
        self.live = {_LIVE}
        self.stopped: list[str] = []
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
            return "\n".join(
                f"Id={u.name}\nActiveState={u.active}\nTasksCurrent={u.tasks}\n"
                f"Description={u.description}\n"
                for u in (self.units[name] for name in rest if name in self.units)
            )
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


def test_a_test_teardown_waits_for_the_server_to_exit(manager: _Manager) -> None:
    test = _start(scope_leaks.stop_scopes_left_by_a_test({}))
    manager.add(_spawn("active", "0", _LIVE, "tmux-spawn-exiting.scope"))

    def _exit_later() -> None:
        if manager.now > 1:
            manager.live.clear()

    manager.on_sleep = _exit_later
    _finish(test)

    assert manager.stopped == ["tmux-spawn-exiting.scope"]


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
    for name in rest:
        if name in data["units"]:
            active, tasks, description = data["units"][name]
            print(f"Id={{name}}\\nActiveState={{active}}\\nTasksCurrent={{tasks}}")
            print(f"Description={{description}}\\n")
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
    state.write_text(json.dumps({"units": {}, "stopped": []}), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "systemctl"
    fake.write_text(
        f"#!{sys.executable}\n" + _FAKE_SYSTEMCTL.format(state=str(state)), encoding="utf-8"
    )
    fake.chmod(0o755)
    gone = subprocess.Popen(["true"])
    gone.wait()
    unit = ["active", "0", f"tmux child pane 5 launched by process {gone.pid}"]
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        textwrap.dedent(f"""\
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
        """),
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parent.parent
    # As if this run were being measured, whether or not it is.
    for name in ("COV_CORE_SOURCE", "COV_CORE_CONFIG", "COV_CORE_DATAFILE", "COVERAGE_FILE"):
        monkeypatch.setenv(name, str(tmp_path / name))
    # Nothing else on PATH, so there is no other systemctl to fall through to.
    env = {k: v for k, v in os.environ.items() if not k.startswith(_COVERAGE_PREFIXES)}
    env.update(PATH=str(bin_dir), PYTHONPATH=str(root))
    env.pop("PYTEST_ADDOPTS", None)
    _require_the_fake(fake, env)

    result = subprocess.run(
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

    report = result.stdout + result.stderr
    assert "1 passed" in report, report
    assert result.returncode == failures, report
    assert ("left 1 systemd unit(s) behind" in report) is bool(failures), report
    assert json.loads(state.read_text(encoding="utf-8"))["stopped"] == ["tmux-spawn-probe.scope"]
