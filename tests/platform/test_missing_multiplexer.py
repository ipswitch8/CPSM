# -*- coding: utf-8 -*-
"""A host without a tmux to run (Windows by default) still builds the services."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from cpsm.cli import EXIT_OK, dispatch
from cpsm.platform.process_runner import ProcessRunner
from cpsm.platform.tmux_backend import TmuxBackend

_VALID_CPSM = Path(__file__).parents[1] / "data" / "fixtures" / "valid-cpsm.yaml"


def _no_such_program(
    _self: ProcessRunner, argv: Sequence[str], **_kwargs: object
) -> subprocess.CompletedProcess[str]:
    raise FileNotFoundError(2, "The system cannot find the file specified", argv[0])


def test_every_feature_reads_as_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ProcessRunner, "run", _no_such_program)

    capabilities = TmuxBackend().capabilities

    assert capabilities.version == ""
    assert not capabilities.supports_split_before
    assert not capabilities.supports_remain_on_exit
    assert not capabilities.supports_capture_pane
    assert not capabilities.supports_format_pane_dead


def test_validate_needs_no_multiplexer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(ProcessRunner, "run", _no_such_program)

    code = dispatch(["validate", "--config", str(_VALID_CPSM)])

    assert code == EXIT_OK, capsys.readouterr()
