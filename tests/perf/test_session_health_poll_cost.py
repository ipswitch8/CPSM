# -*- coding: utf-8 -*-
"""What the session health check adds to each poll: bounded work and no growth."""

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from cpsm.services import session_health
from cpsm.services.session_health import OomEvent, SessionHealth
from tests.perf.leak_harness import measure_leak
from tests.perf.test_poll_cycle_leaks import _statuses

pytestmark = [pytest.mark.perf]

_PANES = 6


def _health(tmp_path: Path, journal: Any, clock: list[float]) -> SessionHealth:
    """Six panes, each in its own scope with a readable counter."""
    for index in range(_PANES):
        scope = f"cpsm.slice/cpsm-session-conn-{index}-1-1-{index}.scope"
        (tmp_path / "processes" / str(100 + index)).mkdir(parents=True)
        (tmp_path / "processes" / str(100 + index) / "cgroup").write_text(f"0::/{scope}\n")
        (tmp_path / "cgroups" / scope).mkdir(parents=True)
        (tmp_path / "cgroups" / scope / "memory.events").write_text("oom 0\noom_kill 0\n")
    return SessionHealth(
        isolated=lambda: True,
        proc_root=tmp_path / "processes",
        cgroup_root=tmp_path / "cgroups",
        journal=journal,
        clock=lambda: clock[0],
    )


def _live() -> list[Any]:
    """Panes running real-format launchers: without one nothing per pane runs."""
    return [
        replace(
            status,
            pid=100 + i,
            start_command=status.start_command.replace(".sh", "-0123abcd.sh"),
        )
        for i, status in enumerate(_statuses())
    ]


def _count_cgroup_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    reads = [0]
    real = session_health.read_pid_cgroup

    def _read(pid: int, proc_root: Path) -> str:
        reads[0] += 1
        return real(pid, proc_root)

    monkeypatch.setattr(session_health, "read_pid_cgroup", _read)
    return reads


def _forbid_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("run", "Popen", "check_output"):
        monkeypatch.setattr(subprocess, name, MagicMock(side_effect=AssertionError(name)))


def test_the_health_check_does_not_grow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _count_cgroup_reads(monkeypatch)
    clock = [0.0]
    queries: list[float] = []

    def _journal(since: float) -> list[OomEvent]:
        queries.append(since)
        del queries[:-1]
        return [OomEvent("cpsm-session-conn-0-1-1-0", clock[0])]

    health = _health(tmp_path, _journal, clock)
    statuses = _live()

    def cycle(_i: int) -> None:
        clock[0] += 3.0
        health.annotate(statuses)

    report = measure_leak("SessionHealth.annotate", cycle, iterations=2000)
    print("\n" + report.format())

    assert queries, "the journal was never consulted"
    assert reads[0] >= 2000 * _PANES, "the per-pane path did not run"
    assert _PANES <= health.tracked() <= 3 * _PANES + 4
    assert not report.leaks_python and not report.leaks_qt_objects


def test_a_poll_runs_no_process_per_pane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """100 quiet polls of six panes: a journal query every 30 s and nothing else."""
    clock = [0.0]
    journal = MagicMock(return_value=[])
    health = _health(tmp_path, journal, clock)
    _forbid_processes(monkeypatch)
    reads = _count_cgroup_reads(monkeypatch)
    statuses = _live()

    for _ in range(100):
        clock[0] += 3.0
        health.annotate(statuses)

    assert reads[0] == 100 * _PANES, "the per-pane path did not run"
    assert health.tracked() == _PANES
    assert journal.call_count == 10


def test_a_process_per_pane_would_be_caught(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard above is only as good as the path it watches being run."""

    class _Spawns(SessionHealth):
        def _cgroup_of(self, pid: int) -> str:
            subprocess.run(["true"], check=False)
            return ""

    health = _health(tmp_path, MagicMock(return_value=[]), [0.0])
    health.__class__ = _Spawns
    _forbid_processes(monkeypatch)

    with pytest.raises(AssertionError, match="run"):
        health.annotate(_live())
