# -*- coding: utf-8 -*-
"""
Report inotify watches in use against ``fs.inotify.max_user_watches``
(docs/SESSION-SCOPE-ISOLATION.md R7).

systemd cannot track a scope it has no watch for: the scope then stays "active"
after it is empty.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

__all__ = ["InotifyUsage", "inotify_usage", "report_inotify_usage"]

logger = logging.getLogger(__name__)

_WARN_FRACTION = 0.80


@dataclass(frozen=True)
class InotifyUsage:
    """Watches in use by one user, against the per-user limit.

    *used* is a lower bound: processes that may not be inspected are missed.
    """

    limit: int
    used: int


def _watches_of(process: Path) -> int:
    count = 0
    try:
        descriptors = list((process / "fdinfo").iterdir())
    except OSError:
        return 0
    for descriptor in descriptors:
        try:
            with descriptor.open(encoding="ascii", errors="replace") as handle:
                count += sum(line.startswith("inotify wd:") for line in handle)
        except OSError:
            continue
    return count


def inotify_usage(proc_root: Path = Path("/proc"), uid: int | None = None) -> InotifyUsage | None:
    """Return this user's inotify watch usage, or None where there is no limit to read."""
    try:
        limit = int((proc_root / "sys/fs/inotify/max_user_watches").read_text())
        processes = [p for p in proc_root.iterdir() if p.name.isdigit()]
    except (OSError, ValueError):
        return None
    if uid is None:
        uid = os.getuid()
    used = 0
    for process in processes:
        try:
            if process.stat().st_uid != uid:
                continue
        except OSError:
            continue
        used += _watches_of(process)
    return InotifyUsage(limit, used)


def report_inotify_usage(proc_root: Path = Path("/proc")) -> None:
    """Log the usage, as a warning when it is close to the limit."""
    usage = inotify_usage(proc_root)
    if usage is None:
        return
    level = logging.WARNING if usage.used >= usage.limit * _WARN_FRACTION else logging.INFO
    logger.log(
        level,
        "inotify watches in use by this user: %d of %d (fs.inotify.max_user_watches)",
        usage.used,
        usage.limit,
    )
