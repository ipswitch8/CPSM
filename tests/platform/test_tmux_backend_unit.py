# -*- coding: utf-8 -*-
"""
Unit tests for TmuxBackend — all ProcessRunner calls are mocked.

Tests assert the exact argv shape and that output is parsed into the correct
typed dataclass values.
"""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from cpsm.platform.base import PaneListingError
from cpsm.platform.tmux_backend import (
    _MARKER,
    TmuxBackend,
    _parse_bool,
    _parse_format,
    _parse_int,
    _version_at_least,
    exact_target,
    pane_list_target,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_result(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    """Return a fake CompletedProcess."""
    return subprocess.CompletedProcess(
        args=[],
        returncode=returncode,
        stdout=stdout,
        stderr="",
    )


def _make_backend(
    version_stdout: str = "tmux 3.4",
    *,
    socket_path: Any = None,
) -> tuple[TmuxBackend, MagicMock]:
    """Create a TmuxBackend with a mocked ProcessRunner.

    Returns the backend and the runner mock so tests can assert calls and set
    return values.
    """
    runner = MagicMock()
    # Probe call during __init__
    runner.run.return_value = _make_result(version_stdout)
    backend = TmuxBackend(runner=runner, socket_path=socket_path)
    # Reset so tests start with a clean call list.
    runner.run.reset_mock()
    return backend, runner


# ---------------------------------------------------------------------------
# _parse_int / _parse_bool helpers
# ---------------------------------------------------------------------------


class TestParseInt:
    @pytest.mark.parametrize(
        "value, expected",
        [
            ("42", 42),
            (" 7 ", 7),
            ("0", 0),
            ("", None),
            ("   ", None),
            ("abc", None),
        ],
    )
    def test_parse_int(self, value: str, expected: int | None) -> None:
        assert _parse_int(value) == expected


class TestParseBool:
    @pytest.mark.parametrize(
        "value, expected",
        [
            ("0", False),
            ("", False),
            ("   ", False),
            ("1", True),
            ("2", True),
            ("yes", True),
        ],
    )
    def test_parse_bool(self, value: str, expected: bool) -> None:
        assert _parse_bool(value) == expected


# ---------------------------------------------------------------------------
# _version_at_least
# ---------------------------------------------------------------------------


class TestVersionAtLeast:
    @pytest.mark.parametrize(
        "version_string, min_version, expected",
        [
            ("tmux 3.4", "1.8", True),
            ("tmux 1.8", "1.8", True),
            ("tmux 1.7", "1.8", False),
            ("tmux 2.0", "1.8", True),
            ("tmux 3.5a", "3.5", True),
            ("tmux 1.5", "1.6", False),
            ("tmux 1.6", "1.6", True),
            ("no version info", "1.0", False),
        ],
    )
    def test_version_at_least(self, version_string: str, min_version: str, expected: bool) -> None:
        assert _version_at_least(version_string, min_version) == expected


# ---------------------------------------------------------------------------
# _parse_format
# ---------------------------------------------------------------------------


class TestParseFormat:
    def test_basic_parsing(self) -> None:
        output = "name1|value1\nname2|value2\n"
        fields = ["key_a", "key_b"]
        result = _parse_format(output, fields)
        assert len(result) == 2
        assert result[0] == {"key_a": "name1", "key_b": "value1"}
        assert result[1] == {"key_a": "name2", "key_b": "value2"}

    def test_numeric_fields_coerced(self) -> None:
        output = "12|34|56|1|0"
        fields = ["pane_pid", "pane_width", "pane_height", "window_index", "pane_index"]
        result = _parse_format(output, fields)
        assert result[0] == {
            "pane_pid": 12,
            "pane_width": 34,
            "pane_height": 56,
            "window_index": 1,
            "pane_index": 0,
        }

    def test_bool_fields_coerced(self) -> None:
        output = "0|1\n1|0"
        fields = ["pane_dead", "session_attached"]
        result = _parse_format(output, fields)
        assert result[0] == {"pane_dead": False, "session_attached": True}
        assert result[1] == {"pane_dead": True, "session_attached": False}

    def test_empty_numeric_field_gives_none(self) -> None:
        output = "|80|24|0|0"
        fields = ["pane_pid", "pane_width", "pane_height", "window_index", "pane_index"]
        result = _parse_format(output, fields)
        assert result[0]["pane_pid"] is None
        assert result[0]["pane_width"] == 80

    def test_skips_empty_lines(self) -> None:
        output = "a|b\n\n\nc|d\n"
        result = _parse_format(output, ["x", "y"])
        assert len(result) == 2

    def test_short_line_padded(self) -> None:
        output = "only_one"
        result = _parse_format(output, ["f1", "f2", "f3"])
        assert result[0]["f1"] == "only_one"
        assert result[0]["f2"] == ""
        assert result[0]["f3"] == ""

    @pytest.mark.parametrize(
        "dead_val, expected_dead",
        [("0", False), ("", False), ("1", True), ("2", True)],
    )
    def test_pane_dead_variants(self, dead_val: str, expected_dead: bool) -> None:
        output = f"s1|0|0|%0|1234|{dead_val}|bash|80|24"
        fields = [
            "session_name",
            "window_index",
            "pane_index",
            "pane_id",
            "pane_pid",
            "pane_dead",
            "pane_current_command",
            "pane_width",
            "pane_height",
        ]
        result = _parse_format(output, fields)
        assert result[0]["pane_dead"] == expected_dead


# ---------------------------------------------------------------------------
# Construction / capability probing
# ---------------------------------------------------------------------------


class TestCapabilityProbing:
    def test_probe_called_with_version_flag(self) -> None:
        runner = MagicMock()
        runner.run.return_value = _make_result("tmux 3.4")
        TmuxBackend(runner=runner)
        # The first run call must be for '-V'
        first_call_args = runner.run.call_args_list[0]
        argv = first_call_args[0][0]
        assert argv[-1] == "-V"

    def test_capabilities_populated(self) -> None:
        backend, _ = _make_backend("tmux 3.4")
        caps = backend.capabilities
        assert caps.name == "tmux"
        assert caps.version == "tmux 3.4"
        assert caps.supports_split_before is True
        assert caps.supports_remain_on_exit is True
        assert caps.supports_capture_pane is True
        assert caps.supports_format_pane_dead is True

    def test_old_version_disables_features(self) -> None:
        backend, _ = _make_backend("tmux 1.4")
        caps = backend.capabilities
        assert caps.supports_split_before is False
        assert caps.supports_remain_on_exit is False
        assert caps.supports_capture_pane is False
        assert caps.supports_format_pane_dead is False

    def test_socket_path_included_in_version_probe(self) -> None:
        runner = MagicMock()
        runner.run.return_value = _make_result("tmux 3.4")
        sock = Path("/tmp/test.sock")
        TmuxBackend(runner=runner, socket_path=sock)
        first_argv = runner.run.call_args_list[0][0][0]
        assert first_argv[1] == "-S"
        assert first_argv[2] == str(sock)

    def test_version_1_4_capture_pane_false(self) -> None:
        """tmux 1.4 is below the 1.5 threshold for capture-pane."""
        backend, _ = _make_backend("tmux 1.4")
        assert backend.capabilities.supports_capture_pane is False


# ---------------------------------------------------------------------------
# list_sessions
# ---------------------------------------------------------------------------

_SESSION_OUTPUT = f"$0|mysession|1|1700000000|{_MARKER}\n$1|other|0|1700001000|{_MARKER}\n"


class TestListSessions:
    def test_argv_shape(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_SESSION_OUTPUT)
        backend.list_sessions()
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "list-sessions", "-F", backend._SESSION_FMT]

    def test_parses_sessions(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_SESSION_OUTPUT)
        sessions = backend.list_sessions()
        assert len(sessions) == 2
        assert sessions[0].id == "$0"
        assert sessions[0].name == "mysession"
        assert sessions[0].attached is True
        assert sessions[1].attached is False

    def test_returns_empty_on_nonzero(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result("", returncode=1)
        assert backend.list_sessions() == []

    def test_socket_prefix_injected(self) -> None:
        backend, runner = _make_backend(socket_path=Path("/run/tmux.sock"))
        runner.run.return_value = _make_result(_SESSION_OUTPUT)
        backend.list_sessions()
        argv = runner.run.call_args[0][0]
        assert argv[:3] == ["tmux", "-S", str(Path("/run/tmux.sock"))]


# ---------------------------------------------------------------------------
# list_windows
# ---------------------------------------------------------------------------

_WINDOW_OUTPUT = f"@0|0|main|even-horizontal|{_MARKER}\n@1|1|logs|tiled|{_MARKER}\n"


class TestListWindows:
    def test_argv_shape(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_WINDOW_OUTPUT)
        backend.list_windows("mysession")
        argv = runner.run.call_args[0][0]
        assert argv == [
            "tmux",
            "list-windows",
            "-t",
            "=mysession:",
            "-F",
            backend._WINDOW_FMT,
        ]

    def test_parses_windows(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_WINDOW_OUTPUT)
        windows = backend.list_windows("mysession")
        assert len(windows) == 2
        assert windows[0].id == "@0"
        assert windows[0].index == 0
        assert windows[0].name == "main"
        assert windows[0].layout == "even-horizontal"
        assert windows[0].session == "mysession"
        assert windows[1].name == "logs"


# ---------------------------------------------------------------------------
# list_panes
# ---------------------------------------------------------------------------

_PANE_OUTPUT = f"s1|0|0|%0|1234|0|80|24||||||{_MARKER}|bash|{_MARKER}\ns1|0|1|%1||1|40|24||||||{_MARKER}|sleep|{_MARKER}\n"


class TestListPanes:
    def test_argv_all_sessions(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_PANE_OUTPUT)
        backend.list_panes()
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "list-panes", "-a", "-F", backend._PANE_FMT]

    def test_argv_with_target(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_PANE_OUTPUT)
        backend.list_panes(target="s1")
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "list-panes", "-t", "=s1:", "-F", backend._PANE_FMT]

    def test_parses_panes(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_PANE_OUTPUT)
        panes = backend.list_panes()
        assert len(panes) == 2
        assert panes[0].id == "%0"
        assert panes[0].session == "s1"
        assert panes[0].window_index == 0
        assert panes[0].pane_index == 0
        assert panes[0].pid == 1234
        assert panes[0].dead is False
        assert panes[0].current_command == "bash"
        assert panes[0].width == 80
        assert panes[0].height == 24

    def test_dead_pane_no_pid(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(
            f"s1|0|1|%1||1|40|24||||||{_MARKER}|sleep|{_MARKER}\n"
        )
        panes = backend.list_panes()
        assert panes[0].pid is None
        assert panes[0].dead is True


# ---------------------------------------------------------------------------
# new_session
# ---------------------------------------------------------------------------


class TestNewSession:
    def test_argv_detached(self) -> None:
        backend, runner = _make_backend()
        runner.run.side_effect = [
            _make_result(),  # new-session
            _make_result(f"$0|newsess|0|1700000000|{_MARKER}\n"),  # list-sessions for re-query
        ]
        backend.new_session("newsess", 120, 40)
        first_call = runner.run.call_args_list[0]
        argv = first_call[0][0]
        assert argv[:9] == ["tmux", "new-session", "-d", "-s", "newsess", "-x", "120", "-y", "40"]
        assert argv[9:] == ["-P", "-F", "#{pane_id}"]

    def test_argv_attached(self) -> None:
        backend, runner = _make_backend()
        runner.run.side_effect = [
            _make_result(),
            _make_result(f"$0|newsess|1|1700000000|{_MARKER}\n"),
        ]
        backend.new_session("newsess", 80, 24, detached=False)
        first_argv = runner.run.call_args_list[0][0][0]
        assert "-d" not in first_argv

    def test_returns_session(self) -> None:
        backend, runner = _make_backend()
        runner.run.side_effect = [
            _make_result(),
            _make_result(f"$0|newsess|0|1700000000|{_MARKER}\n"),
        ]
        sess = backend.new_session("newsess", 80, 24)
        assert sess.name == "newsess"


# ---------------------------------------------------------------------------
# attach_session / kill_session
# ---------------------------------------------------------------------------


class TestAttachKillSession:
    def test_attach_argv(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.attach_session("mysess")
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "attach-session", "-t", "=mysess:"]

    def test_kill_argv(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.kill_session("mysess")
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "kill-session", "-t", "=mysess:"]


# ---------------------------------------------------------------------------
# new_window
# ---------------------------------------------------------------------------


class TestNewWindow:
    def test_argv_no_name(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(f"@2|2|bash|even-horizontal|{_MARKER}\n")
        backend.new_window("mysess")
        argv = runner.run.call_args[0][0]
        assert argv == [
            "tmux",
            "new-window",
            "-t",
            "=mysess:",
            "-P",
            "-F",
            backend._NEW_WINDOW_FMT,
        ]

    def test_argv_with_name(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(f"@2|2|editor|even-horizontal|{_MARKER}\n")
        backend.new_window("mysess", name="editor")
        argv = runner.run.call_args[0][0]
        assert "-n" in argv
        assert "editor" in argv

    def test_returns_window(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(f"@2|2|editor|tiled|{_MARKER}\n")
        win = backend.new_window("mysess", name="editor")
        assert win.index == 2
        assert win.name == "editor"
        assert win.layout == "tiled"


# ---------------------------------------------------------------------------
# kill_window
# ---------------------------------------------------------------------------


class TestKillWindow:
    def test_argv(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.kill_window("mysess:1")
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "kill-window", "-t", "=mysess:1"]


# ---------------------------------------------------------------------------
# select_layout / capture_layout
# ---------------------------------------------------------------------------


class TestLayoutMethods:
    def test_select_layout_argv(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.select_layout("mysess:1", "tiled")
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "select-layout", "-t", "=mysess:1", "tiled"]

    def test_capture_layout_argv(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result("tiled,80x24,0,0{}\n")
        layout = backend.capture_layout("mysess:1")
        argv = runner.run.call_args[0][0]
        assert argv == [
            "tmux",
            "display-message",
            "-p",
            "-t",
            "=mysess:1",
            "#{window_layout}",
        ]
        assert layout == "tiled,80x24,0,0{}"

    def test_set_window_option_argv(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.set_window_option("mysess:1", "remain-on-exit", "on")
        argv = runner.run.call_args[0][0]
        assert argv == [
            "tmux",
            "set-window-option",
            "-t",
            "=mysess:1",
            "remain-on-exit",
            "on",
        ]


# ---------------------------------------------------------------------------
# split_pane
# ---------------------------------------------------------------------------

_SPLIT_PANE_OUTPUT = f"%3|s1|0|2|5678|0|40|24||||||{_MARKER}|bash|{_MARKER}\n"


class TestSplitPane:
    def test_argv_horizontal(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_SPLIT_PANE_OUTPUT)
        backend.split_pane("%0", "h")
        argv = runner.run.call_args[0][0]
        assert argv == [
            "tmux",
            "split-window",
            "-h",
            "-t",
            "%0",
            "-P",
            "-F",
            backend._SPLIT_PANE_FMT,
        ]

    def test_argv_vertical(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_SPLIT_PANE_OUTPUT)
        backend.split_pane("%0", "v")
        argv = runner.run.call_args[0][0]
        assert "-v" in argv
        assert "-h" not in argv

    def test_argv_before_flag(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_SPLIT_PANE_OUTPUT)
        backend.split_pane("%0", "h", before=True)
        argv = runner.run.call_args[0][0]
        assert "-b" in argv

    def test_argv_no_before_flag_by_default(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_SPLIT_PANE_OUTPUT)
        backend.split_pane("%0", "h")
        argv = runner.run.call_args[0][0]
        assert "-b" not in argv

    def test_returns_pane(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_SPLIT_PANE_OUTPUT)
        pane = backend.split_pane("%0", "h")
        assert pane.id == "%3"
        assert pane.pid == 5678
        assert pane.dead is False
        assert pane.width == 40
        assert pane.height == 24


# ---------------------------------------------------------------------------
# select_pane / swap_panes / resize_pane
# ---------------------------------------------------------------------------


class TestPaneMiscMethods:
    def test_select_pane_argv(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.select_pane("%2")
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "select-pane", "-t", "%2"]

    def test_swap_panes_argv(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.swap_panes("%1", "%2")
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "swap-pane", "-s", "%1", "-t", "%2"]

    def test_resize_pane_argv(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.resize_pane("%0", 100, 50)
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "resize-pane", "-t", "%0", "-x", "100", "-y", "50"]


# ---------------------------------------------------------------------------
# break_pane / move_pane
# ---------------------------------------------------------------------------


class TestBreakMovePane:
    def test_break_pane_argv_detached(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(f"@3|2|bash|even-horizontal|{_MARKER}\n")
        backend.break_pane("%1")
        argv = runner.run.call_args[0][0]
        assert argv == [
            "tmux",
            "break-pane",
            "-s",
            "%1",
            "-d",
            "-P",
            "-F",
            backend._NEW_WINDOW_FMT,
        ]

    def test_break_pane_argv_attached(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(f"@3|2|bash|even-horizontal|{_MARKER}\n")
        backend.break_pane("%1", detached=False)
        argv = runner.run.call_args[0][0]
        assert "-d" not in argv

    def test_break_pane_returns_window(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(f"@3|2|bash|even-horizontal|{_MARKER}\n")
        win = backend.break_pane("%1")
        assert win.id == "@3"
        assert win.index == 2

    def test_move_pane_argv(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.move_pane("%2", "mysess:1")
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "move-pane", "-s", "%2", "-t", "=mysess:1"]


# ---------------------------------------------------------------------------
# send_keys
# ---------------------------------------------------------------------------


class TestSendKeys:
    def test_argv_with_enter(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.send_keys("%0", "echo hello")
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "send-keys", "-t", "%0", "echo hello", "Enter"]

    def test_argv_without_enter(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.send_keys("%0", "echo hello", enter=False)
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "send-keys", "-t", "%0", "echo hello"]

    def test_keys_passed_as_single_arg(self) -> None:
        """Keys with spaces must be a single positional arg, not split."""
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.send_keys("%0", "ls -la /tmp")
        argv = runner.run.call_args[0][0]
        # The keys "ls -la /tmp" must appear as one element in argv.
        assert "ls -la /tmp" in argv


# ---------------------------------------------------------------------------
# kill_pane / respawn_pane
# ---------------------------------------------------------------------------


class TestKillRespawnPane:
    def test_kill_pane_argv(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.kill_pane("%3")
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "kill-pane", "-t", "%3"]

    def test_respawn_pane_kill_existing(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.respawn_pane("%0", "bash script.sh")
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "respawn-pane", "-k", "-t", "%0", "bash script.sh"]

    def test_respawn_pane_no_kill(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.respawn_pane("%0", "bash script.sh", kill_existing=False)
        argv = runner.run.call_args[0][0]
        assert "-k" not in argv
        assert "bash script.sh" in argv


# ---------------------------------------------------------------------------
# capture_pane
# ---------------------------------------------------------------------------


class TestCapturePane:
    def test_argv_default_lines(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result("some output\n")
        backend.capture_pane("%0")
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "capture-pane", "-p", "-t", "%0", "-S", "-200"]

    def test_argv_custom_lines(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result("some output\n")
        backend.capture_pane("%0", lines=50)
        argv = runner.run.call_args[0][0]
        assert argv == ["tmux", "capture-pane", "-p", "-t", "%0", "-S", "-50"]

    def test_returns_stdout(self) -> None:
        backend, runner = _make_backend()
        expected = "line1\nline2\n"
        runner.run.return_value = _make_result(expected)
        assert backend.capture_pane("%0") == expected


# ---------------------------------------------------------------------------
# Default timeout is 5 seconds per §7.2
# ---------------------------------------------------------------------------


class TestTimeout:
    def test_default_timeout_5s(self) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result()
        backend.kill_pane("%0")
        call_kwargs = runner.run.call_args[1]
        assert call_kwargs.get("timeout", 5.0) == 5.0


# ---------------------------------------------------------------------------
# Exact session targets
# ---------------------------------------------------------------------------


class TestExactSessionTargets:
    @pytest.mark.parametrize(
        ("target", "expected"),
        [
            ("cpsm-web:0", "=cpsm-web:0"),
            ("cpsm-web:0.1", "=cpsm-web:0.1"),
            ("=cpsm-web:0", "=cpsm-web:0"),
            ("%3", "%3"),
            ("@2", "@2"),
            ("$1", "$1"),
            ("main", "main"),
            (":0", ":0"),
        ],
    )
    def test_exact_target(self, target: str, expected: str) -> None:
        assert exact_target(target) == expected

    @pytest.mark.parametrize(
        ("target", "expected"),
        [("cpsm-web", "=cpsm-web:"), ("cpsm-web:1", "=cpsm-web:1"), ("%3", "%3")],
    )
    def test_pane_list_target(self, target: str, expected: str) -> None:
        assert pane_list_target(target) == expected

    @pytest.mark.parametrize(
        ("method", "args"),
        [
            ("split_pane", ("s:0", "h")),
            ("select_pane", ("s:0",)),
            ("set_pane_title", ("s:0", "title")),
            ("join_pane", ("%1", "s:0", "h")),
            ("swap_panes", ("%1", "s:0")),
            ("resize_pane", ("s:0", 80, 24)),
            ("send_keys", ("s:0", "x")),
            ("kill_pane", ("s:0",)),
            ("respawn_pane", ("s:0", "true")),
            ("capture_pane", ("s:0",)),
        ],
    )
    def test_pane_commands_use_exact_session(self, method: str, args: tuple[object, ...]) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(_SPLIT_PANE_OUTPUT)
        getattr(backend, method)(*args)
        argv = runner.run.call_args[0][0]
        assert argv[argv.index("-t") + 1] == "=s:0"


def _dead_row(pane: int, status: str = "", signal: str = "") -> str:
    return f"s1|0|{pane}|%{pane}|1234|1|80|24|{status}|{signal}||||{_MARKER}|bash|{_MARKER}\n"


class TestListPanesNudgesAnUnreapedPane:
    def _backend(self, *listings: str) -> tuple[Any, list[str]]:
        backend, runner = _make_backend()
        replies = list(listings)
        commands: list[str] = []

        def _run(argv: list[str], **_kwargs: object) -> Any:
            commands.append(argv[1])
            if argv[1] != "list-panes":
                return _make_result("")
            return _make_result(replies.pop(0))

        runner.run.side_effect = _run
        return backend, commands

    def test_it_nudges_once_and_lists_again(self) -> None:
        backend, commands = self._backend(
            _dead_row(0) + _dead_row(1), _dead_row(0, "137") + _dead_row(1, signal="9")
        )

        panes = backend.list_panes()

        assert commands == ["list-panes", "run-shell", "list-panes"]
        assert [(p.dead_status, p.dead_signal) for p in panes] == [(137, None), (None, 9)]

    def test_it_asks_only_once_when_the_status_stays_unknown(self) -> None:
        backend, commands = self._backend(_dead_row(0), _dead_row(0))

        (pane,) = backend.list_panes()

        assert commands == ["list-panes", "run-shell", "list-panes"]
        assert pane.dead and pane.dead_status is None

    @pytest.mark.parametrize(
        "row",
        [
            _dead_row(0, "0"),
            _dead_row(0, signal="15"),
            f"s1|0|0|%0|1234|0|80|24||||||{_MARKER}|bash|{_MARKER}\n",
        ],
    )
    def test_nothing_extra_runs_otherwise(self, row: str) -> None:
        backend, commands = self._backend(row)

        backend.list_panes()

        assert commands == ["list-panes"]

    def test_a_failed_second_listing_keeps_the_first(self) -> None:
        backend, runner = _make_backend()
        runner.run.side_effect = [
            _make_result(_dead_row(0)),
            _make_result(""),
            subprocess.TimeoutExpired(["tmux"], 5.0),
        ]

        (pane,) = backend.list_panes()

        assert pane.id == "%0"


class TestForgedListingRows:
    """Only rows naming a real pane id reach the reaper and the UI."""

    @pytest.mark.parametrize(
        "row",
        [
            f"s|0|0|;kill-server|1|0|80|24||||||{_MARKER}|bash|{_MARKER}\n",
            f"s|0|0|cpsm-web|1|1|80|24||||||{_MARKER}|bash|{_MARKER}\n",
        ],
    )
    def test_a_row_without_a_pane_id_is_dropped(self, row: str) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(
            row + f"s|0|1|%3|2|0|80|24||||||{_MARKER}|bash|{_MARKER}\n"
        )

        assert [p.id for p in backend.list_panes()] == ["%3"]

    @pytest.mark.parametrize("junk", ["win|c25f,80x24,0,0,0", "x|1|y|z", "@x|1|y|z"])
    def test_a_row_without_a_window_id_is_dropped(self, junk: str) -> None:
        backend, runner = _make_backend()
        runner.run.return_value = _make_result(
            f"@1|0|new|{_MARKER}\n{junk}|{_MARKER}\n@2|1|w|layout|{_MARKER}\n"
        )

        assert [w.id for w in backend.list_windows("s")] == ["@1", "@2"]

    @pytest.mark.parametrize("separator", ["\u2028", "\x0b", "\x0c", "\x1e", "\x85"])
    def test_only_a_line_feed_ends_a_row(self, separator: str) -> None:
        backend, runner = _make_backend()
        title = f"a{separator}s|0|0|%9|1|0|bash|80|24"
        runner.run.return_value = _make_result(
            f"s|0|0|%3|2|0|80|24|||{title.replace('|', '%7C')}|||{_MARKER}|bash|{_MARKER}\n"
        )

        (pane,) = backend.list_panes()

        assert pane.id == "%3" and pane.title == title


class TestReapNudge:
    """The nudge must neither stall listings nor repeat for ever."""

    def _backend(
        self, version: str, listings: list[str], *, hang: bool = False
    ) -> tuple[Any, list[tuple[str, float]], list[float]]:
        """*listings* holds the reply to list-panes; a test may replace it."""
        now = [1000.0]
        runner = MagicMock()
        runner.run.return_value = _make_result(version)
        backend = TmuxBackend(runner=runner, clock=lambda: now[0])
        calls: list[tuple[str, float]] = []

        def _run(argv: list[str], **kwargs: Any) -> Any:
            calls.append((argv[1], kwargs["timeout"]))
            if argv[1] == "run-shell" and hang:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return _make_result(listings[0] if argv[1] == "list-panes" else "")

        runner.run.side_effect = _run
        return backend, calls, now

    def _nudges(self, calls: list[tuple[str, float]]) -> list[float]:
        return [timeout for command, timeout in calls if command == "run-shell"]

    def test_a_hanging_nudge_is_short_and_not_retried_at_once(self) -> None:
        backend, calls, now = self._backend("tmux 3.4", [_dead_row(0)], hang=True)

        for _ in range(5):
            assert [p.id for p in backend.list_panes()] == ["%0"]
            now[0] += 3

        (timeout,) = self._nudges(calls)
        assert timeout == 1.0
        now[0] = 1059.9
        backend.list_panes()
        assert len(self._nudges(calls)) == 1
        now[0] = 1060.0
        backend.list_panes()
        assert len(self._nudges(calls)) == 2

    def test_old_tmux_is_nudged_once_for_each_pane(self) -> None:
        backend, calls, _now = self._backend("tmux 3.2a", [_dead_row(0) + _dead_row(1)])

        for _ in range(5):
            assert len(backend.list_panes()) == 2

        assert len(self._nudges(calls)) == 1
        assert [command for command, _timeout in calls].count("list-panes") == 6

    def test_old_tmux_is_nudged_again_for_a_new_dead_pane(self) -> None:
        listings = [_dead_row(0)]
        backend, calls, _now = self._backend("tmux 3.2a", listings)

        backend.list_panes()
        listings[0] = _dead_row(0) + _dead_row(1)
        backend.list_panes()
        backend.list_panes()

        assert len(self._nudges(calls)) == 2


# What tmux 3.8 printed on MSYS2 when reading the command took too long: the row
# as far as that, and nothing after it.
_CUT_ROW = "s1|0|1|%1|1901|0|80|24|\n"
_NO_MARKER = "s1|0|1|%1|1901|0|80|24||||bash x.sh||\n"
_BEFORE_COMMAND = f"s1|0|1|%1|1901|0|80|24||||bash x.sh||{_MARKER}|\n"
_IN_COMMAND = f"s1|0|1|%1|1901|0|80|24||||bash x.sh||{_MARKER}|ba\n"
# tmux ran out of time while it read the command: all of it, but no last marker.
_SLOW_COMMAND = f"s1|0|1|%1|1901|0|80|24||||bash x.sh||{_MARKER}|bash|\n"
_FULL_ROW = f"s1|0|1|%1|1901|0|80|24||||bash x.sh||{_MARKER}|bash|{_MARKER}\n"


# Every "|" is there; only the command, the last and slowest field, is not.
_SPLIT_BEFORE_COMMAND = f"%3|s1|0|2|5678|0|40|24||||||{_MARKER}|\n"
_SPLIT_IN_COMMAND = f"%3|s1|0|2|5678|0|40|24||||||{_MARKER}|ba\n"
_SPLIT_SLOW_COMMAND = f"%3|s1|0|2|5678|0|40|24||||||{_MARKER}|bash|\n"
_SECRET_TITLE = "title --password=hunter2"
_SECRET_COMMAND = "mysql -phunter2"
_NEW_ROW = f"%3|s1|0|2|5678|0|40|24||||||{_MARKER}|bash|{_MARKER}\n"


class TestASplitOrJoinReplyCutShort:
    def _backend(self, *replies: str) -> tuple[TmuxBackend, MagicMock]:
        backend, runner = _make_backend()
        runner.run.side_effect = [_make_result(reply) for reply in replies]
        backend._sleep = lambda _seconds: None
        backend._sync_environment = lambda _target: None  # type: ignore[method-assign]
        # The listing made before a pane is; tested in test_new_panes.py.
        backend._existing_pane_ids = lambda: None  # type: ignore[method-assign]
        return backend, runner

    @staticmethod
    def _commands(runner: MagicMock) -> list[list[str]]:
        return [call.args[0][1:] for call in runner.run.call_args_list]

    def _asks_for(self, pane_id: str) -> list[str]:
        return ["display-message", "-p", "-t", pane_id, TmuxBackend._SPLIT_PANE_FMT]

    def test_a_split_asks_for_the_new_pane_by_id(self) -> None:
        backend, runner = self._backend("%3|s1|0|2|5678|0|\n", "%3|\n", _NEW_ROW)

        pane = backend.split_pane("%0", "h")

        assert (pane.id, pane.width, pane.height) == ("%3", 40, 24)
        split, *asked = self._commands(runner)
        assert split[0] == "split-window"
        assert asked == [self._asks_for("%3")] * 2

    @pytest.mark.parametrize("cut", [_SPLIT_BEFORE_COMMAND, _SPLIT_IN_COMMAND])
    def test_a_split_without_its_whole_command_is_asked_for_again(self, cut: str) -> None:
        backend, runner = self._backend(cut, _NEW_ROW)

        pane = backend.split_pane("%0", "h")

        assert (pane.id, pane.current_command) == ("%3", "bash")
        split, asked = self._commands(runner)
        assert split[0] == "split-window"
        assert asked == self._asks_for("%3")

    @pytest.mark.parametrize(
        "cut",
        ["%3|s1|0|2|5678|0|\n", "\n", _SPLIT_BEFORE_COMMAND, _SPLIT_IN_COMMAND],
        ids=["part", "whole", "before-command", "in-command"],
    )
    def test_a_join_asks_for_the_moved_pane_by_id(self, cut: str) -> None:
        backend, runner = self._backend(cut, _NEW_ROW)

        pane = backend.join_pane("%3", "%0", "h")

        assert (pane.id, pane.width) == ("%3", 40)
        join, asked = self._commands(runner)
        assert join[0] == "join-pane"
        assert asked == self._asks_for("%3")

    @pytest.mark.parametrize("method", ["split_pane", "join_pane"])
    def test_one_that_stays_cut_is_a_failure_not_a_pane(self, method: str) -> None:
        backend, runner = self._backend(*["%3|s1|\n"] * 4)
        arguments = ("%0", "h") if method == "split_pane" else ("%3", "%0", "h")

        with pytest.raises(RuntimeError, match="format time limit"):
            getattr(backend, method)(*arguments)

        assert len(self._commands(runner)) == 4
        assert self._commands(runner)[1:] == [self._asks_for("%3")] * 3

    @pytest.mark.parametrize("method", ["split_pane", "join_pane"])
    def test_a_slow_command_is_taken_at_once(self, method: str) -> None:
        backend, runner = self._backend(_SPLIT_SLOW_COMMAND)
        arguments = ("%0", "h") if method == "split_pane" else ("%3", "%0", "h")

        pane = getattr(backend, method)(*arguments)

        assert (pane.id, pane.current_command) == ("%3", "bash")
        assert len(self._commands(runner)) == 1

    def test_a_split_with_no_id_is_not_repeated(self) -> None:
        backend, runner = self._backend("\n")

        with pytest.raises(RuntimeError, match="format time limit"):
            backend.split_pane("%0", "h")

        assert len(self._commands(runner)) == 1

    def test_another_panes_row_is_not_taken_for_the_one_asked_for(self) -> None:
        backend, _runner = self._backend("\n", _NEW_ROW)

        with pytest.raises(RuntimeError):
            backend.join_pane("%9", "%0", "h")


class TestAListingRowCutShort:
    def _backend(self, *replies: str) -> tuple[TmuxBackend, MagicMock]:
        backend, runner = _make_backend()
        runner.run.side_effect = [_make_result(reply) for reply in replies]
        runner.run.reset_mock()
        backend._sleep = lambda _seconds: None
        backend._existing_pane_ids = lambda: None  # type: ignore[method-assign]
        return backend, runner

    @pytest.mark.parametrize("cut", [_CUT_ROW, _NO_MARKER, _BEFORE_COMMAND, _IN_COMMAND])
    def test_the_listing_is_asked_for_again(self, cut: str) -> None:
        backend, runner = self._backend(cut, _FULL_ROW)

        (pane,) = backend.list_panes()

        assert (pane.width, pane.start_command) == (80, "bash x.sh")
        assert pane.current_command == "bash"
        assert runner.run.call_count == 2

    @pytest.mark.parametrize(
        "cut",
        [
            _CUT_ROW,
            "s1|\n",
            "s1|0|1|%1|1901|0|80|24|\r\n",
            _NO_MARKER,
            _BEFORE_COMMAND,
            _IN_COMMAND,
            # Cut before the first marker, after fields that look like one.
            "s1|0|1|%1|1901|0|80|24|||.|.|.|\n",
            # The command read as nothing, and no marker after it.
            f"s1|0|1|%1|1901|0|80|24||||bash x.sh||{_MARKER}||\n",
        ],
    )
    def test_one_that_stays_cut_is_a_failure_not_a_pane(self, cut: str) -> None:
        backend, runner = self._backend(cut, cut, cut)

        with pytest.raises(PaneListingError, match="format time limit"):
            backend.list_panes_complete()

        assert runner.run.call_count == 3

    @pytest.mark.parametrize("listing", ["list_panes", "list_sessions"])
    def test_every_listing_is_checked(self, listing: str) -> None:
        backend, _runner = self._backend(*["s1|\n"] * 3)

        with pytest.raises(subprocess.CalledProcessError) as caught:
            getattr(backend, listing)()

        assert "format time limit" in str(caught.value.stderr)

    @pytest.mark.parametrize(
        "cut",
        ["\n", _FULL_ROW + "\n", "\n" + _FULL_ROW, _FULL_ROW + "\n" + _FULL_ROW],
        ids=["only-row", "last-row", "first-row", "middle-row"],
    )
    def test_an_empty_line_is_a_row_cut_before_its_first_field(self, cut: str) -> None:
        backend, runner = self._backend(cut, cut, cut)

        with pytest.raises(PaneListingError, match="format time limit"):
            backend.list_panes_complete()

        assert runner.run.call_count == 3

    @pytest.mark.parametrize("output, panes", [("", 0), (_FULL_ROW, 1), (_FULL_ROW * 2, 2)])
    def test_whole_output_is_taken_as_it_is(self, output: str, panes: int) -> None:
        backend, runner = self._backend(output)

        assert len(backend.list_panes_complete()) == panes
        assert runner.run.call_count == 1

    @pytest.mark.parametrize("listing", ["list_panes", "list_panes_complete"])
    def test_a_slow_command_is_taken_at_once(self, listing: str) -> None:
        backend, runner = self._backend(_SLOW_COMMAND + _FULL_ROW.replace("%1", "%2"))

        panes = getattr(backend, listing)()

        assert [(p.id, p.current_command, p.start_command) for p in panes] == [
            ("%1", "bash", "bash x.sh"),
            ("%2", "bash", "bash x.sh"),
        ]
        assert runner.run.call_count == 1

    def test_a_slow_command_is_read_as_the_system_gave_it(self) -> None:
        # Not escaped either, once the time is up.
        backend, _runner = self._backend(_SLOW_COMMAND.replace("|bash|", "|a%7C|b.|"))

        (pane,) = backend.list_panes()

        assert pane.current_command == "a%7C|b."

    @pytest.mark.parametrize("listing", ["list_panes", "list_panes_complete"])
    @pytest.mark.parametrize(
        "cut, where",
        [
            ("\n", "0 of 16 fields printed, stopped at session_name; row of 0 characters"),
            (_CUT_ROW, "8 of 16 fields printed, stopped at pane_dead_status; row of 23"),
            (_BEFORE_COMMAND, "14 of 16 fields printed, stopped at pane_current_command;"),
            (_IN_COMMAND, "14 of 16 fields printed, stopped at pane_current_command;"),
            (_NO_MARKER, "13 of 16 fields printed, stopped at marker;"),
        ],
        ids=["empty", "early", "before-command", "in-command", "first-marker"],
    )
    def test_the_error_shows_where_the_row_was_cut(
        self, listing: str, cut: str, where: str
    ) -> None:
        backend, _runner = self._backend(*[cut] * 3)

        with pytest.raises((PaneListingError, subprocess.CalledProcessError)) as caught:
            getattr(backend, listing)()

        assert where in str(caught.value)

    def test_a_cut_row_is_not_taken_for_a_message_from_tmux(self) -> None:
        row = "s1|0|1|%1|1901|0|80|24|||no server running on /s|\n"
        backend, _runner = self._backend(*[row] * 3)

        with pytest.raises(PaneListingError):
            backend.list_panes_complete()

    @pytest.mark.parametrize(
        "listing, cut",
        [
            (("list_sessions",), "$0|mysession|1|\n"),
            (("list_sessions",), "$0|mysession|1|17000\n"),
            (("list_windows", "s"), "@0|0|main|\n"),
            (("list_windows", "s"), "@0|0|main|even-\n"),
        ],
    )
    def test_sessions_and_windows_need_their_last_field_too(
        self, listing: tuple[str, ...], cut: str
    ) -> None:
        backend, _runner = self._backend(cut, cut, cut)

        with pytest.raises(subprocess.CalledProcessError) as caught:
            getattr(backend, listing[0])(*listing[1:])

        assert "format time limit" in str(caught.value.stderr)

    def test_a_value_ending_like_the_marker_does_not_end_a_row(self) -> None:
        # The title ends as a row does, escaped as tmux sends it; the row stops after it.
        cut = f"s1|0|1|%1|1901|0|80|24|||x%7C{_MARKER}|\n"
        full = _FULL_ROW.replace("80|24|||", f"80|24|||x%7C{_MARKER}")
        backend, runner = self._backend(cut, full)

        (pane,) = backend.list_panes()

        assert pane.title == f"x|{_MARKER}"
        assert runner.run.call_count == 2

    def test_the_marker_is_no_part_of_the_last_field(self) -> None:
        backend, _runner = self._backend(f"@2|2|bash|even-horizontal|{_MARKER}\n")

        assert backend.new_window("s").layout == "even-horizontal"

    def test_the_marker_is_new_in_every_process(self) -> None:
        # Nothing but letters and digits: no meaning to tmux or to a command line.
        assert re.fullmatch(r"[a-z0-9]{20}", _MARKER)
        code = "from cpsm.platform.tmux_backend import _MARKER; print(_MARKER)"
        other = subprocess.run(
            [sys.executable, "-c", code], check=True, capture_output=True, text=True, timeout=60
        ).stdout.strip()

        assert other != _MARKER

    # The time ran out while tmux read the title, which it then printed
    # unescaped: a remote host chose it to look like the rest of a row.
    @pytest.mark.parametrize("guess", [".", "cpsm0000000000000000"])
    def test_a_forged_title_does_not_pass_for_a_row(self, guess: str) -> None:
        forged = f"s1|0|1|%1|1901|0|80|24|||x|FAKE-START|me|{guess}|ssh||\n"
        backend, _runner = self._backend(*[forged] * 3)

        with pytest.raises(PaneListingError):
            backend.list_panes_complete()

    @pytest.mark.parametrize("guess", [".", "cpsm0000000000000000"])
    def test_a_forged_title_does_not_pass_for_a_split_reply(self, guess: str) -> None:
        forged = f"%3|s1|0|2|5678|0|40|24|||x|FAKE-START|me|{guess}|ssh||\n"
        backend, _runner = self._backend(*[forged] * 4)
        backend._sync_environment = lambda _target: None  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="format time limit"):
            backend.split_pane("%0", "h")

    def test_nothing_a_cut_row_holds_is_shown_or_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The listing takes in panes CPSM did not start.
        row = f"s1|0|1|%1|1901|0|80|24|||{_SECRET_TITLE}|{_SECRET_COMMAND}|\n"
        split = f"%3|s1|0|2|5678|0|40|24|||{_SECRET_TITLE}|{_SECRET_COMMAND}|\n"
        shown: list[str] = []
        with caplog.at_level(logging.DEBUG):
            for call, replies in (
                (("list_panes",), [row] * 3),
                (("list_panes_complete",), [row] * 3),
                (("list_sessions",), [f"$0|{_SECRET_TITLE}|\n"] * 3),
                (("split_pane", "%0", "h"), [split] * 4),
                (("join_pane", "%3", "%0", "h"), [split] * 4),
                (("split_pane", "%0", "h"), [_SECRET_COMMAND]),
            ):
                backend, _runner = self._backend(*replies)
                backend._sync_environment = lambda _target: None  # type: ignore[method-assign]
                with pytest.raises((RuntimeError, subprocess.CalledProcessError)) as caught:
                    getattr(backend, call[0])(*call[1:])
                error = caught.value
                kept = [getattr(error, name, None) for name in ("output", "stdout", "stderr")]
                shown += [str(error), repr(error), *map(str, kept)]

        assert "hunter2" not in "".join(shown) + caplog.text
        assert "format time limit" in caplog.text

    def test_every_row_format_ends_with_the_marker(self) -> None:
        for fmt in (
            TmuxBackend._SESSION_FMT,
            TmuxBackend._WINDOW_FMT,
            TmuxBackend._PANE_FMT,
            TmuxBackend._SPLIT_PANE_FMT,
        ):
            assert fmt.endswith(f"|#{{l:{_MARKER}}}")

    def test_the_command_is_the_last_field_asked_for(self) -> None:
        for fields, fmt in (
            (TmuxBackend._PANE_FIELDS, TmuxBackend._PANE_FMT),
            (TmuxBackend._SPLIT_PANE_FIELDS, TmuxBackend._SPLIT_PANE_FMT),
        ):
            assert fields[-1] == "pane_current_command"
            assert fmt.endswith(f":pane_current_command}}|#{{l:{_MARKER}}}")
            assert f":@cpsm_run_as}}|#{{l:{_MARKER}}}|#{{s/" in fmt


class TestAServerWithNoSession:
    """``list-panes -a`` then fails for want of a current target."""

    @staticmethod
    def _backend(
        sessions: subprocess.CompletedProcess[str] | Exception, *, dedicated: bool
    ) -> TmuxBackend:
        def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if "list-sessions" in argv:
                if isinstance(sessions, Exception):
                    raise sessions
                return sessions
            if kwargs.get("check", True):
                raise subprocess.CalledProcessError(1, argv, "", "no current target")
            return subprocess.CompletedProcess(argv, 1, "", "no current target")

        runner = MagicMock()
        runner.run.side_effect = run
        return TmuxBackend(socket_name="x", dedicated=dedicated, runner=runner)

    @pytest.mark.parametrize("dedicated", [True, False])
    def test_it_has_no_panes(self, dedicated: bool) -> None:
        backend = self._backend(_make_result(""), dedicated=dedicated)

        assert backend.list_panes() == []
        assert backend.list_panes_complete() == []

    @pytest.mark.parametrize("dedicated", [True, False])
    @pytest.mark.parametrize(
        "sessions",
        [
            _make_result("$0\n"),
            _make_result("", returncode=1),
            subprocess.TimeoutExpired("tmux", 5),
        ],
        ids=["lists-a-session", "fails", "times-out"],
    )
    def test_the_message_alone_is_not_believed(
        self, sessions: subprocess.CompletedProcess[str] | Exception, dedicated: bool
    ) -> None:
        backend = self._backend(sessions, dedicated=dedicated)

        with pytest.raises(subprocess.CalledProcessError):
            backend.list_panes()
        with pytest.raises(PaneListingError):
            backend.list_panes_complete()

    def test_a_listing_of_a_named_target_still_fails(self) -> None:
        backend = self._backend(_make_result(""), dedicated=True)

        with pytest.raises(subprocess.CalledProcessError):
            backend.list_panes("cpsm-web:0")


@pytest.mark.parametrize(
    ("keep", "status", "dropped"),
    [
        ("on", 0, False),
        ("on", 1, False),
        ("off", 0, True),
        ("off", 1, True),
        ("failed", 0, True),
        ("failed", 1, False),
        ("failed", None, False),  # ended by a signal
    ],
)
def test_a_dead_pane_is_dropped_after_a_respawn_only_if_tmux_would_close_it(
    keep: str, status: int | None, dropped: bool
) -> None:
    runner = MagicMock()
    runner.run.return_value = _make_result()
    backend = TmuxBackend(runner=runner)
    backend._pane_state = lambda _pane: (42, True, status)  # type: ignore[method-assign]
    backend._display = lambda *_args: keep  # type: ignore[method-assign]
    runner.run.reset_mock()

    assert backend._restore_remain_on_exit("%1", "", True) is dropped

    killed = [call.args[0] for call in runner.run.call_args_list if "kill-pane" in call.args[0]]
    assert len(killed) == int(dropped)
