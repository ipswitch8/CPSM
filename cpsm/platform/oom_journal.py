# -*- coding: utf-8 -*-
"""
OOM kills as the user journal records them.

A session scope is collected as soon as it is empty, taking its
``memory.events`` with it, and under ``OOMPolicy=continue`` systemd never sets
``Result=oom-kill`` (docs/SESSION-SCOPE-PROBE.md).  The journal line naming the
unit is what remains.  One query covers every unit, so the cost does not grow
with the number of sessions.
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass

from cpsm.platform.child_env import child_env

__all__ = ["OomEvent", "read_oom_events"]

logger = logging.getLogger(__name__)

# systemd's MESSAGE_IDs for "a process of this unit was killed by the OOM
# killer" and for "systemd-oomd killed processes in this unit".
_MESSAGE_IDS = ("fe6faa94e7774663a0da52717891d8ef", "d989611b15e44c9dbf31e3c81256e4ed")
# Fields journald sets itself, which a sender cannot choose: only the user
# manager's own lines count.  (They come over the journal socket, not from the
# kernel.)  Without this any process of the user could claim an OOM kill.
_FROM_THE_USER_MANAGER = ("_TRANSPORT=journal", "_SYSTEMD_USER_UNIT=init.scope", "_COMM=systemd")


@dataclass(frozen=True)
class OomEvent:
    """An OOM kill in scope *unit* (without ``.scope``) at epoch *time*."""

    unit: str
    time: float


def _parse(line: str) -> OomEvent | None:
    try:
        entry = json.loads(line)
        unit = entry["USER_UNIT"]
        when = int(entry["__REALTIME_TIMESTAMP"]) / 1_000_000
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(unit, str) or not unit.endswith(".scope"):
        return None
    return OomEvent(unit.removesuffix(".scope"), when)


def read_oom_events(since: float) -> list[OomEvent]:
    """Return the OOM kills in user scopes recorded since epoch *since*.

    Empty when the journal cannot be read.
    """
    argv = [
        "journalctl",
        "--user",
        "--quiet",
        "--output=json",
        f"--since=@{since:.6f}",
        *[f"MESSAGE_ID={message_id}" for message_id in _MESSAGE_IDS],
        *_FROM_THE_USER_MANAGER,
    ]
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            check=False,
            env=child_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Could not read the journal: %s", exc)
        return []
    if result.returncode != 0:
        logger.debug("journalctl exited %s", result.returncode)
        return []
    return [event for event in map(_parse, result.stdout.splitlines()) if event is not None]
