# -*- coding: utf-8 -*-
"""The guard that keeps launcher tests off the network and away from claude."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tests.bash_utils import BASH
from tests.fake_net import path_preamble, write_fake_net


@pytest.mark.parametrize("missing", [None, "ssh", "scp", "claude"])
def test_the_preamble_stops_unless_all_three_fakes_resolve(
    tmp_path: Path, missing: str | None
) -> None:
    write_fake_net(tmp_path, tmp_path / "calls.log")
    if missing:
        (tmp_path / missing).unlink()
    script = tmp_path / "script.sh"
    # Nothing but echo runs, so a broken guard reaches nothing either.
    script.write_text(path_preamble(tmp_path) + "echo went-on\n", encoding="utf-8", newline="\n")

    result = subprocess.run([BASH, script.as_posix()], capture_output=True, text=True, timeout=30)

    assert result.returncode == (99 if missing else 0)
    assert ("went-on" in result.stdout) is (missing is None)
