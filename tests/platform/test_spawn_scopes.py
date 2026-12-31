# -*- coding: utf-8 -*-
"""Which ``tmux-spawn`` scope CPSM stops after replacing a pane process."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from typing import Any

import pytest

from cpsm.platform.process_runner import ProcessRunner
from cpsm.platform.spawn_scopes import stop_if_left_empty
from cpsm.platform.tmux_backend import TmuxBackend

_PANE, _SERVER = 4321, 1234


def _line(unit: str, pane: int = _PANE, server: int = _SERVER) -> str:
    return f"{unit} loaded active running tmux child pane {pane} launched by process {server}\n"


class _Systemctl(ProcessRunner):
    def __init__(self, listings: Sequence[str], tasks: Sequence[str] = ()) -> None:
        self.listings, self.tasks = list(listings), list(tasks)
        self.stopped: list[list[str]] = []

    def run(self, argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert list(argv[:2]) == ["systemctl", "--user"]
        verb = argv[2]
        out = ""
        if verb == "list-units":
            out = self.listings.pop(0) if len(self.listings) > 1 else self.listings[0]
        elif verb == "show":
            out = self.tasks.pop(0) if len(self.tasks) > 1 else self.tasks[0]
        else:
            self.stopped.append(list(argv[2:]))
        return subprocess.CompletedProcess(list(argv), 0, out, "")


def _reap(runner: ProcessRunner) -> None:
    now = [0.0]

    def _sleep(seconds: float) -> None:
        now[0] += seconds

    stop_if_left_empty(_PANE, _SERVER, runner=runner, clock=lambda: now[0], sleep=_sleep)


def test_the_empty_scope_of_the_replaced_process_is_stopped() -> None:
    other = _line("tmux-spawn-a.scope", pane=_PANE + 1) + _line("tmux-spawn-b.scope", server=99)
    runner = _Systemctl([other + _line("tmux-spawn-c.scope")], ["0\n"])
    _reap(runner)
    assert runner.stopped == [["stop", "--no-block", "tmux-spawn-c.scope"]]


def test_a_scope_is_stopped_once_its_process_has_gone() -> None:
    runner = _Systemctl([_line("tmux-spawn-c.scope")], ["1\n", "1\n", "0\n"])
    _reap(runner)
    assert runner.stopped == [["stop", "--no-block", "tmux-spawn-c.scope"]]


@pytest.mark.parametrize("tasks", ["1\n", "[not set]\n", ""])
def test_a_scope_that_is_not_known_to_be_empty_is_left_alone(tasks: str) -> None:
    runner = _Systemctl([_line("tmux-spawn-c.scope")], [tasks])
    _reap(runner)
    assert runner.stopped == []


@pytest.mark.parametrize("listing", ["", _line("tmux-spawn-a.scope", pane=_PANE * 10 + 1)])
def test_nothing_is_done_without_a_matching_scope(listing: str) -> None:
    runner = _Systemctl([listing])
    _reap(runner)
    assert runner.stopped == []


@pytest.mark.parametrize("error", [OSError("no systemctl"), subprocess.TimeoutExpired("x", 5)])
def test_a_systemctl_failure_does_not_fail_the_launch(error: Exception) -> None:
    class _Broken(ProcessRunner):
        def run(self, argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            raise error

    _reap(_Broken())


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="systemd user scopes")
@pytest.mark.parametrize(
    "cgroup, looked",
    [
        ("0::/app.slice/tmux-spawn-a.scope\n", True),
        ("0::/cpsm.slice/cpsm-session-web-0a1b.scope\n", False),
        ("", False),
    ],
)
def test_a_respawn_looks_only_where_a_tmux_scope_can_be_left(cgroup: str, looked: bool) -> None:
    calls: list[list[str]] = []

    class _Tmux(ProcessRunner):
        def run(self, argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(list(argv))
            out = "tmux 3.4" if argv[-1] == "-V" else ""
            if argv[-1] == "#{pane_pid}|#{pane_dead}|#{pid}":
                out = f"{_PANE}|0|{_SERVER}\n"
            return subprocess.CompletedProcess(list(argv), 0, out, "")

    backend = TmuxBackend(runner=_Tmux(), cgroup_reader=lambda pid: cgroup)
    backend.respawn_pane("%0", "true")

    assert any(call[0] == "systemctl" for call in calls) is looked
