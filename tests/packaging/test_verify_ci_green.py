# -*- coding: utf-8 -*-
"""
tests/packaging/test_verify_ci_green.py -- behaviour of scripts/verify_ci_green.sh.

release.yml runs that script before building anything, so a tag pushed on a
commit whose CI is red (or never ran) cannot publish a release. The script's
whole value is that it FAILS CLOSED, which is exactly the property a quick
manual run does not protect. These tests drive it with a fake ``gh`` on PATH
that serves canned API responses (one per call; the last repeats), so the
in-progress -> timeout, in-progress -> success, no-run, failure and API-error
paths all run in CI rather than only on a developer's machine.

The fake ``gh`` pipes the canned JSON through the real ``jq`` using the ``-q``
filter the script passes, so the script's selection logic (newest push run
first) is exercised too, not bypassed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO_ROOT / "scripts" / "verify_ci_green.sh"
SHA = "58504f8181fceb6ac67f4e5bcf7672fa3aceb30f"

_BASH = shutil.which("bash")
_JQ = shutil.which("jq")

if sys.platform == "win32" and not (_BASH and _JQ):
    pytest.skip("needs bash and jq (not available on this Windows runner)", allow_module_level=True)

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="fake gh is a POSIX shell script"),
]

_FAKE_GH = """#!/usr/bin/env bash
state="$FAKE_GH_DIR"
n=$(cat "$state/n" 2>/dev/null || echo 0)
n=$((n + 1))
echo "$n" > "$state/n"
echo "$*" >> "$state/calls.log"
filter=""
while [ $# -gt 0 ]; do
  if [ "$1" = "-q" ]; then filter="$2"; shift; fi
  shift
done
total=$(ls "$state"/resp.* | wc -l)
i=$n
[ "$i" -gt "$total" ] && i=$total
f="$state/resp.$i"
if [ "$(cat "$f")" = "ERROR" ]; then
  echo "gh: Not Found (HTTP 404)" >&2
  exit 1
fi
jq -r "$filter" < "$f"
"""


def _run_obj(run_id: int, status: str, conclusion: str | None, created: str) -> dict:
    return {"id": run_id, "status": status, "conclusion": conclusion, "created_at": created}


def _resp(*runs: dict) -> str:
    return json.dumps({"total_count": len(runs), "workflow_runs": list(runs)})


IN_PROGRESS = _resp(_run_obj(1, "in_progress", None, "2026-01-01T00:00:00Z"))
SUCCESS = _resp(_run_obj(1, "completed", "success", "2026-01-01T00:00:00Z"))
FAILURE = _resp(_run_obj(1, "completed", "failure", "2026-01-01T00:00:00Z"))
NO_RUNS = _resp()


class _Result:
    def __init__(self, proc: subprocess.CompletedProcess[str], state: Path) -> None:
        self.rc = proc.returncode
        self.out = proc.stdout + proc.stderr
        n = state / "n"
        self.calls = int(n.read_text()) if n.exists() else 0
        log = state / "calls.log"
        self.call_log = log.read_text().splitlines() if log.exists() else []


@pytest.fixture
def run_script(tmp_path: Path):
    assert _BASH and _JQ, "bash and jq are required to run this test on Linux"
    bindir = tmp_path / "bin"
    state = tmp_path / "state"
    bindir.mkdir()
    state.mkdir()
    gh = bindir / "gh"
    gh.write_text(_FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)

    def _run(*responses: str, sha: str = SHA, **env: str) -> _Result:
        for old in state.glob("resp.*"):
            old.unlink()
        for i, body in enumerate(responses, start=1):
            (state / f"resp.{i}").write_text(body, encoding="utf-8")
        full_env = {
            **os.environ,
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_DIR": str(state),
            "GH_REPO": "example/repo",
            "CPSM_CI_POLL": "0",
            "CPSM_CI_TIMEOUT": "60",
            "CPSM_CI_NO_RUN_GRACE": "60",
            **env,
        }
        proc = subprocess.run(
            [_BASH, str(SCRIPT), sha],
            env=full_env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return _Result(proc, state)

    return _run


def test_script_is_executable_and_has_valid_syntax() -> None:
    assert SCRIPT.is_file()
    if sys.platform != "win32":
        assert os.access(SCRIPT, os.X_OK), "scripts/verify_ci_green.sh must be chmod +x"
    assert _BASH
    subprocess.run([_BASH, "-n", str(SCRIPT)], check=True)


def test_success_exits_zero(run_script) -> None:
    r = run_script(SUCCESS)
    assert r.rc == 0, r.out
    assert r.calls == 1
    assert "succeeded" in r.out


def test_queries_ci_workflow_push_runs_for_the_exact_sha(run_script) -> None:
    r = run_script(SUCCESS)
    q = r.call_log[0]
    assert "repos/example/repo/actions/workflows/ci.yml/runs" in q
    assert f"head_sha={SHA}" in q
    assert "event=push" in q


def test_failure_exits_nonzero(run_script) -> None:
    r = run_script(FAILURE)
    assert r.rc == 1, r.out
    assert "failure" in r.out


@pytest.mark.parametrize(
    "conclusion", ["cancelled", "skipped", "timed_out", "neutral", "action_required"]
)
def test_any_non_success_conclusion_fails_closed(run_script, conclusion: str) -> None:
    r = run_script(_resp(_run_obj(1, "completed", conclusion, "2026-01-01T00:00:00Z")))
    assert r.rc == 1, r.out
    assert conclusion in r.out


def test_in_progress_then_success_waits_then_passes(run_script) -> None:
    r = run_script(IN_PROGRESS, IN_PROGRESS, SUCCESS)
    assert r.rc == 0, r.out
    assert r.calls == 3, "should have polled until the run finished"
    assert "waiting" in r.out


def test_in_progress_then_failure_fails(run_script) -> None:
    r = run_script(IN_PROGRESS, FAILURE)
    assert r.rc == 1, r.out
    assert r.calls == 2


def test_in_progress_forever_times_out_nonzero(run_script) -> None:
    r = run_script(IN_PROGRESS, CPSM_CI_TIMEOUT="1")
    assert r.rc == 1, r.out
    assert r.calls >= 2, "must have waited (polled) before giving up"
    assert "still" in r.out


def test_no_run_found_fails_after_grace(run_script) -> None:
    r = run_script(NO_RUNS, CPSM_CI_NO_RUN_GRACE="1")
    assert r.rc == 1, r.out
    assert r.calls >= 2, "must have waited for a run to appear before giving up"
    assert "no ci.yml push run found" in r.out


def test_no_run_with_zero_grace_fails_immediately(run_script) -> None:
    r = run_script(NO_RUNS, CPSM_CI_NO_RUN_GRACE="0")
    assert r.rc == 1, r.out
    assert r.calls == 1


def test_run_that_appears_during_grace_is_accepted(run_script) -> None:
    r = run_script(NO_RUNS, NO_RUNS, SUCCESS)
    assert r.rc == 0, r.out
    assert r.calls == 3


def test_api_error_fails_closed(run_script) -> None:
    r = run_script("ERROR")
    assert r.rc == 1, r.out
    assert "API query failed" in r.out


def test_api_error_after_in_progress_fails_closed(run_script) -> None:
    r = run_script(IN_PROGRESS, "ERROR")
    assert r.rc == 1, r.out


def test_newest_run_wins_over_older_failure(run_script) -> None:
    """A re-run that went green supersedes the earlier red run."""
    old_fail = _run_obj(1, "completed", "failure", "2026-01-01T00:00:00Z")
    new_ok = _run_obj(2, "completed", "success", "2026-01-02T00:00:00Z")
    assert run_script(_resp(old_fail, new_ok)).rc == 0
    assert run_script(_resp(new_ok, old_fail)).rc == 0


def test_newest_run_wins_over_older_success(run_script) -> None:
    """...and an older green run must not mask a newer red one."""
    old_ok = _run_obj(1, "completed", "success", "2026-01-01T00:00:00Z")
    new_fail = _run_obj(2, "completed", "failure", "2026-01-02T00:00:00Z")
    assert run_script(_resp(old_ok, new_fail)).rc == 1
    assert run_script(_resp(new_fail, old_ok)).rc == 1


@pytest.mark.parametrize(
    "bad", ["", "58504f8", "58504F8181FCEB6AC67F4E5BCF7672FA3ACEB30F", "main", SHA + "0"]
)
def test_malformed_sha_is_rejected_without_calling_gh(run_script, bad: str) -> None:
    r = run_script(SUCCESS, sha=bad)
    assert r.rc == 2, r.out
    assert r.calls == 0
