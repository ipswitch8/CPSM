# -*- coding: utf-8 -*-
"""Output captured from a program that leaves a process holding its streams.

That is what a tmux client does on Windows when it starts the server.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time

import pytest

from cpsm.platform.process_runner import (
    ProcessRunner,
    _run_through_files,
    _run_through_pipes,
)

# Starts a process that inherits stdout and stderr, says which, and ends.
_LEAVES_A_HOLDER = """
import subprocess, sys
holder = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"], stdout=sys.stdout, stderr=sys.stderr
)
print(holder.pid, flush=True)
print("caf\\u00e9", file=sys.stderr, flush=True)
sys.exit(int(sys.argv[1]))
"""


def _run(code: str, *args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
    options: dict[str, object] = {
        "env": dict(os.environ, PYTHONIOENCODING="utf-8"),
        "timeout": 30,
        "check": True,
        "text": True,
        "encoding": "utf-8",
    }
    options.update(kwargs)
    return _run_through_files([sys.executable, "-c", code, *args], **options)


def _stop(pid: str) -> None:
    with contextlib.suppress(OSError):
        os.kill(int(pid), signal.SIGTERM)


@pytest.mark.parametrize("status", [0, 3])
def test_a_process_left_holding_the_streams_does_not_delay_the_result(status: int) -> None:
    started = time.monotonic()
    result = _run(_LEAVES_A_HOLDER, str(status), check=False)
    elapsed = time.monotonic() - started
    _stop(result.stdout)

    assert elapsed < 20, elapsed  # the holder lives for 60 s
    assert result.returncode == status
    assert result.stdout.strip().isdigit()
    assert result.stderr == "caf\u00e9\n"


def test_a_failure_carries_both_streams() -> None:
    code = "import sys; print('out'); print('why', file=sys.stderr); sys.exit(2)"

    with pytest.raises(subprocess.CalledProcessError) as caught:
        _run(code)

    assert (caught.value.stdout, caught.value.stderr) == ("out\n", "why\n")


def test_a_timeout_carries_what_was_written() -> None:
    code = "import time; print('partial', flush=True); time.sleep(60)"

    with pytest.raises(subprocess.TimeoutExpired) as caught:
        _run(code, timeout=5)

    assert caught.value.stdout == "partial\n"


def test_input_reaches_the_program() -> None:
    result = _run("import sys; sys.stdout.write(sys.stdin.read())", input="one\ntwo\n")

    assert result.stdout == "one\ntwo\n"


@pytest.mark.parametrize(
    ("platform", "program", "through"),
    [
        ("win32", "tmux", "files"),
        ("win32", "C:\\msys64\\usr\\bin\\tmux.EXE", "files"),
        ("win32", "itmux", "files"),
        ("win32", "C:\\Program Files\\itmux\\itmux.exe", "files"),
        ("win32", "ssh", "pipes"),
        ("win32", "powershell.exe", "pipes"),
        ("linux", "tmux", "pipes"),
        ("linux", "itmux", "pipes"),
    ],
)
def test_the_runner_captures_a_multiplexer_on_windows_through_files(
    monkeypatch: pytest.MonkeyPatch, platform: str, program: str, through: str
) -> None:
    seen: list[dict[str, object]] = []

    def _record(command: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append(kwargs)
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(subprocess, "run", _record)
    monkeypatch.setattr(sys, "platform", platform)

    ProcessRunner().run([program, "-V"])

    (kwargs,) = seen
    if through == "pipes":
        assert kwargs.get("capture_output") is True
        assert "stdout" not in kwargs and "stderr" not in kwargs
    else:
        assert "capture_output" not in kwargs
        for stream in ("stdout", "stderr"):
            assert hasattr(kwargs.get(stream), "fileno"), stream


def test_output_through_files_reads_as_it_does_through_pipes() -> None:
    code = (
        "import sys\n"
        "for stream in (sys.stdout, sys.stderr):\n"
        "    stream.buffer.write(b'crlf\\r\\ncr\\rbad\\xff\\n')\n"
    )
    options: dict[str, object] = {"text": True, "encoding": "utf-8", "errors": "replace"}
    command = [sys.executable, "-c", code]

    files = _run_through_files(command, timeout=30, **options)
    pipes = _run_through_pipes(command, timeout=30, **options)

    assert (files.stdout, files.stderr) == (pipes.stdout, pipes.stderr)
    assert files.stdout == "crlf\ncr\nbad\ufffd\n"
