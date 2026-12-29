# -*- coding: utf-8 -*-
"""The inotify watch report, against a fake process tree."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from cpsm.platform.inotify_diag import inotify_usage, report_inotify_usage

_WATCH = "inotify wd:{0} ino:1 sdev:1 mask:fce ignored_mask:0\n"


def _tree(tmp: Path, limit: int, watches: dict[int, list[int]]) -> Path:
    """*watches* maps a pid to the number of watches on each of its descriptors."""
    (tmp / "sys" / "fs" / "inotify").mkdir(parents=True)
    (tmp / "sys" / "fs" / "inotify" / "max_user_watches").write_text(f"{limit}\n")
    for pid, counts in watches.items():
        fdinfo = tmp / str(pid) / "fdinfo"
        fdinfo.mkdir(parents=True)
        for fd, count in enumerate(counts):
            body = "pos:\t0\nflags:\t02\n" + "".join(_WATCH.format(n) for n in range(count))
            (fdinfo / str(fd)).write_text(body)
    return tmp


@pytest.fixture(autouse=True)
def _uid_of_the_fake_tree(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Make "this user" the owner of the fake tree, also where os has no getuid."""
    owner = tmp_path.stat().st_uid
    monkeypatch.setattr(os, "getuid", lambda: owner, raising=False)


def test_watches_of_this_users_processes_are_counted(tmp_path: Path) -> None:
    root = _tree(tmp_path, 1000, {10: [3, 0], 11: [4]})

    usage = inotify_usage(root, uid=os.getuid())

    assert usage is not None and (usage.limit, usage.used) == (1000, 7)


def test_other_users_processes_are_not_counted(tmp_path: Path) -> None:
    root = _tree(tmp_path, 1000, {10: [3]})

    usage = inotify_usage(root, uid=os.getuid() + 1)

    assert usage is not None and usage.used == 0


def test_an_unreadable_process_is_skipped(tmp_path: Path) -> None:
    root = _tree(tmp_path, 1000, {10: [3]})
    (root / "12").mkdir()  # exited: no fdinfo

    usage = inotify_usage(root, uid=os.getuid())

    assert usage is not None and usage.used == 3


def test_without_a_limit_there_is_no_report(tmp_path: Path) -> None:
    assert inotify_usage(tmp_path, uid=os.getuid()) is None


@pytest.mark.parametrize(("used", "level"), [(10, logging.INFO), (85, logging.WARNING)])
def test_the_report_is_logged_and_warns_near_the_limit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, used: int, level: int
) -> None:
    root = _tree(tmp_path, 100, {10: [used]})
    caplog.set_level(logging.INFO)

    report_inotify_usage(root)

    (record,) = caplog.records
    assert record.levelno == level
    assert f"{used} of 100" in record.getMessage()
    assert "max_user_watches" in record.getMessage()


def test_gui_startup_reports_it_off_the_gui_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from cpsm import app
    from cpsm.platform import inotify_diag

    threads: list[str] = []
    monkeypatch.setattr(
        inotify_diag,
        "report_inotify_usage",
        lambda: threads.append(threading.current_thread().name),
    )

    app._report_inotify_in_background().join(5)

    assert threads and threads[0] != "MainThread"


@pytest.mark.parametrize(("used", "level"), [(79, logging.INFO), (80, logging.WARNING)])
def test_the_warning_starts_at_80_percent(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, used: int, level: int
) -> None:
    root = _tree(tmp_path, 100, {10: [used]})
    caplog.set_level(logging.INFO)

    report_inotify_usage(root)

    assert [r.levelno for r in caplog.records] == [level]
