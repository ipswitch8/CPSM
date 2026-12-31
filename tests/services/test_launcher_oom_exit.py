# -*- coding: utf-8 -*-
"""When the claude launchers reconnect, and when an OOM kill makes them exit.

The rendered launchers run under real bash with a fake claude, sudo, su, ssh
and scp.  Only the paths the OOM counter is read from, and where the remote
helper is uploaded to, are redirected.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cpsm.services.template_service import TemplateService

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell scripts")

_PROMPT = "[r]econnect, [s]hell, [q]uit: "
_SHELL_PROMPT = "Press Enter for shell..."

# Exits as told; "kill" dies by SIGKILL; "oom" bumps the counter first.
_CLAUDE = """#!/bin/bash
read -r how < "$FAKE_PLAN"
echo run >> "$FAKE_RUNS"
case "$how" in
    oom) printf 'oom 1\\noom_kill 1\\n' > "$FAKE_EVENTS"; kill -9 $$ ;;
    kill) kill -9 $$ ;;
    *) exit "$how" ;;
esac
"""
# sudo -u <user> -i <command...>: the real one relays the child's status.
_SUDO = """#!/bin/bash
echo "$2" >> "$FAKE_SUDO_LOG"
shift 3
"$@"
"""
# su - <user> -c <command>
_SU = """#!/bin/bash
bash -c "$4"
"""
# Runs the launch command as sshd would (joined, through a shell); any other
# command (pre-create, chmod, rm) just succeeds.
_SSH = """#!/bin/bash
while [ $# -gt 0 ]; do
    case "$1" in
        -o|-i) shift 2 ;;
        -*) shift ;;
        *) break ;;
    esac
done
shift
command="$*"
case "$command" in
    *"bash -il"*)
        [ -n "$FAKE_SSH_KILL" ] && kill -9 $$
        bash -c "${command//$FAKE_LOCAL/$FAKE_UPLOADED}" ;;
    *) exit 0 ;;
esac
"""
_SCP = """#!/bin/bash
cp "${@: -2:1}" "$FAKE_UPLOADED"
"""
# No user manager: the remote helper's probe fails and claude runs unwrapped, and
# the real systemd-run is never reached from here.
_SYSTEMD_RUN = """#!/bin/bash
exit 1
"""


class _Run:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name, text in {
            "claude": _CLAUDE,
            "sudo": _SUDO,
            "su": _SU,
            "ssh": _SSH,
            "scp": _SCP,
            "systemd-run": _SYSTEMD_RUN,
        }.items():
            (self.bin / name).write_text(text, encoding="utf-8")
            (self.bin / name).chmod(0o755)
        # The remote helper is a login shell, which rebuilds PATH and then reads
        # this: the fake claude goes back in front, or nothing runs.
        (tmp / ".profile").write_text(
            f'export PATH="{self.bin}:$PATH"\n'
            f'[ "$(command -v claude)" = "{self.bin}/claude" ] || exit 99\n'
        )
        self.cgroup_file = tmp / "self-cgroup"
        self.cgroup_file.write_text("0::/unit.scope\n")
        self.events = tmp / "cgroups" / "unit.scope" / "memory.events"
        self.events.parent.mkdir(parents=True)
        self.plan = tmp / "plan"
        self.runs = tmp / "runs"
        self.sudo_log = tmp / "sudo.log"
        self.kill_ssh = False

    def counter(self, value: int | None) -> None:
        """Set the OOM counter, or make it unreadable."""
        if value is None:
            self.cgroup_file.unlink()
        else:
            self.events.write_text(f"oom {value}\noom_kill {value}\n")

    def render(self, profile: str, sudo_user: str = "") -> str:
        connection = SimpleNamespace(
            id="c1",
            launcher_profile=profile,
            host="host.invalid",
            user="someone",
            sudo_user=sudo_user,
            project_folder=str(self.tmp),
            claude_options="",
            identity_file=None,
            custom_template_id=None,
        )
        settings = SimpleNamespace(default_ssh_options="", default_claude_options="")
        rendered = TemplateService().render(profile, connection, settings=settings)
        rendered, found = re.subn(
            r"^(\s*)_PROC_CGROUP=.*$",
            rf"\1_PROC_CGROUP={self.cgroup_file}",
            rendered,
            flags=re.M,
        )
        assert found == 1
        rendered = re.sub(
            r"^(\s*)_CGROUP_ROOT=.*$",
            rf"\1_CGROUP_ROOT={self.tmp / 'cgroups'}",
            rendered,
            flags=re.M,
        )
        return rendered.replace(
            '_REMOTE_SCRIPT="/tmp/cpsm-remote-${_CONN_ID}.sh"',
            f'_REMOTE_SCRIPT="{self.tmp}/cpsm-remote-${{_CONN_ID}}.sh"',
        )

    def __call__(
        self, profile: str, how: str, *, typed: str = "q", sudo_user: str = ""
    ) -> subprocess.CompletedProcess[str]:
        self.plan.write_text(f"{how}\n")
        script = self.tmp / "launcher.sh"
        script.write_text(self.render(profile, sudo_user), encoding="utf-8")
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.tmp),
            "TERM": "dumb",
            "FAKE_PLAN": str(self.plan),
            "FAKE_RUNS": str(self.runs),
            "FAKE_EVENTS": str(self.events),
            "FAKE_SUDO_LOG": str(self.sudo_log),
            "FAKE_LOCAL": str(self.tmp / "cpsm-remote-c1.sh"),
            "FAKE_UPLOADED": str(self.tmp / "uploaded.sh"),
            "FAKE_SSH_KILL": "1" if self.kill_ssh else "",
        }
        assert shutil.which("claude", path=env["PATH"]) == str(self.bin / "claude")
        return subprocess.run(
            ["bash", str(script)],
            input=typed,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            start_new_session=True,
        )


@pytest.fixture
def run(tmp_path: Path) -> _Run:
    return _Run(tmp_path)


_LOCAL = [("claude-local", ""), ("claude-local", "other"), ("claude-remote", "")]
_LOCAL_IDS = ["local", "sudo", "remote"]
_ALL = [*_LOCAL, ("claude-remote", "other")]
_ALL_IDS = [*_LOCAL_IDS, "remote-su"]


@pytest.mark.parametrize(("profile", "sudo_user"), _ALL, ids=_ALL_IDS)
def test_an_oom_kill_with_evidence_exits_137_without_asking(
    run: _Run, profile: str, sudo_user: str
) -> None:
    run.counter(0)

    result = run(profile, "oom", sudo_user=sudo_user)

    assert result.returncode == 137, result.stdout + result.stderr
    assert _PROMPT not in result.stdout and _SHELL_PROMPT not in result.stdout
    assert "out-of-memory" in result.stdout
    assert run.runs.read_text().split() == ["run"]
    if sudo_user and profile == "claude-local":
        assert run.sudo_log.read_text().split() == ["other"]


@pytest.mark.parametrize(("profile", "sudo_user"), _ALL, ids=_ALL_IDS)
def test_137_without_a_readable_counter_counts_as_oom(
    run: _Run, profile: str, sudo_user: str
) -> None:
    run.counter(None)

    result = run(profile, "kill", sudo_user=sudo_user)

    assert result.returncode == 137, result.stdout + result.stderr
    assert _PROMPT not in result.stdout and _SHELL_PROMPT not in result.stdout


@pytest.mark.parametrize(("profile", "sudo_user"), _LOCAL[:2], ids=_LOCAL_IDS[:2])
@pytest.mark.parametrize("before", [0, 3])
def test_137_that_was_not_an_oom_kill_keeps_the_prompt(
    run: _Run, profile: str, sudo_user: str, before: int
) -> None:
    """``kill -9``: the counter is readable and did not move."""
    run.counter(before)

    result = run(profile, "kill", sudo_user=sudo_user)

    assert result.returncode == 0
    assert _PROMPT in result.stdout and "exit: 137" in result.stdout


@pytest.mark.parametrize("sudo_user", ["", "other"], ids=["direct", "su"])
def test_a_remote_137_that_was_not_an_oom_kill_keeps_shell_and_prompt(
    run: _Run, sudo_user: str
) -> None:
    run.counter(0)  # the fake remote host shares it

    result = run("claude-remote", "kill", typed="\nexit 0\nq", sudo_user=sudo_user)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _SHELL_PROMPT in result.stdout and _PROMPT in result.stdout


@pytest.mark.parametrize(("profile", "sudo_user"), _ALL, ids=_ALL_IDS)
@pytest.mark.parametrize("status", ["0", "1", "143"])
def test_every_other_exit_keeps_the_prompt(
    run: _Run, profile: str, sudo_user: str, status: str
) -> None:
    run.counter(0)
    typed = "q" if status == "0" or profile == "claude-local" else "\nexit 0\nq"

    result = run(profile, status, typed=typed, sudo_user=sudo_user)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _PROMPT in result.stdout and "out-of-memory" not in result.stdout


def test_reconnect_runs_again_and_an_earlier_kill_is_not_counted_twice(run: _Run) -> None:
    """A kill during an earlier run does not excuse a later ``kill -9``."""
    run.counter(0)
    (run.bin / "claude").write_text(
        "#!/bin/bash\n"
        'echo run >> "$FAKE_RUNS"\n'
        'if [ "$(wc -l < "$FAKE_RUNS")" -eq 1 ]; then\n'
        "    printf 'oom_kill 1\\n' > \"$FAKE_EVENTS\"; exit 1\n"
        "fi\n"
        "kill -9 $$\n",
        encoding="utf-8",
    )

    result = run("claude-local", "ignored", typed="rq")

    assert result.returncode == 0
    assert run.runs.read_text().split() == ["run", "run"]
    assert result.stdout.count(_PROMPT) == 2


def test_a_killed_ssh_is_not_a_remote_oom_kill(run: _Run) -> None:
    run.counter(0)
    run.kill_ssh = True

    result = run("claude-remote", "0")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _PROMPT in result.stdout and "exit: 137" in result.stdout
    assert "out-of-memory" not in result.stdout


@pytest.mark.parametrize("sudo_user", ["", "other"], ids=["direct", "su"])
@pytest.mark.parametrize("status", ["137", "86"])
def test_leaving_the_remote_shell_is_never_an_oom_kill(
    run: _Run, sudo_user: str, status: str
) -> None:
    run.counter(0)

    result = run("claude-remote", "1", typed=f"\nexit {status}\nq", sudo_user=sudo_user)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _SHELL_PROMPT in result.stdout and _PROMPT in result.stdout
    assert "out-of-memory" not in result.stdout


def test_claude_exiting_86_is_not_an_oom_kill(run: _Run) -> None:
    run.counter(0)

    result = run("claude-remote", "86", typed="\nexit 0\nq")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _PROMPT in result.stdout and "out-of-memory" not in result.stdout
