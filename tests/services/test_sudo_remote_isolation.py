# -*- coding: utf-8 -*-
"""Sessions run as another user, and on a remote host (R4, R5).

The rendered launchers run under real bash against fake sudo, su, ssh, scp,
systemd-run, systemctl, loginctl, getent, id, tmux and claude.  ``PATH`` holds
those fakes and symlinks to a few coreutils only, so no real systemd tool can
be reached.  The fake ``sudo -i`` does with its command what sudo(8) says the
real one does: it joins the arguments, puts a backslash before every character
except alphanumerics, ``_``, ``-`` and ``$``, and has the target's login shell
run the result with ``-c`` from the target's home.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import cpsm
from cpsm.platform import scope_isolation
from cpsm.platform.scope_isolation import ScopeIsolation, SessionCaps
from cpsm.services.template_service import TemplateService

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell scripts")

_CAPS = SessionCaps(memory_max=123456789, memory_swap_max=4567)
_UID = "4242"
_PROMPT = "[r]econnect, [s]hell, [q]uit: "
_SHELL_PROMPT = "Press Enter for shell..."
_CHARGED = "charged to the launching user"
_OPTIONS = "--resume --verbose"

_COREUTILS = ("bash", "cat", "chmod", "cp", "date", "base64", "tr", "rm", "cut", "true", "env")

# claude-local.sh as released in 0.3.0 (build 58504f8), vendored because CI has
# a shallow checkout.  The hash is that of
# "git show 58504f8:cpsm/resources/launcher_templates/claude-local.sh".
_V030_DIR = Path(__file__).parent / "fixtures" / "v0.3.0"
_V030_SHA256 = "c8dd0ef11df221ba20b69b7699c40e57a92df6d9d9a936c49a4fd77d48b24a54"

_CLAUDE = """#!/bin/bash
printf '%s\\n' "$PWD" > "$FAKE_DIR/claude.cwd"
env > "$FAKE_DIR/claude.env"
printf '%s\\n' "$@" > "$FAKE_DIR/claude.args"
echo "${FAKE_AS:-self}" >> "$FAKE_DIR/claude.runs"
read -r how < "$FAKE_DIR/plan"
case "$how" in
    oom) printf 'oom_kill 1\\n' > "$FAKE_EVENTS"; kill -9 $$ ;;
    kill) kill -9 $$ ;;
    *) exit "$how" ;;
esac
"""
# Records each call; "-i" joins and escapes the command and hands it to the
# target's login shell in the target's home, as sudo(8) documents.  Without "-i" the caller's environment passes
# through, as under "Defaults !env_reset".  Its settings come from a file, so
# that they survive a caller which clears the environment.
_SUDO = r"""#!/bin/bash
printf 'call\n' >> "$FAKE_DIR/sudo.calls"
printf '%s\0' "$@" >> "$FAKE_DIR/sudo.argv"
env > "$FAKE_DIR/sudo.env"
login=""
home=""
while [ $# -gt 0 ]; do
    case "$1" in
        -u) shift 2 ;;
        -H) home=1; shift ;;
        -i) login=1; home=1; shift ;;
        -*) echo "fake sudo: unexpected option $1" >&2; exit 64 ;;
        *) break ;;
    esac
done
export FAKE_AS=target
[ -z "$home" ] || export HOME="${FAKE_TARGET_HOME:-$HOME}"
# A directory only the target may enter: opened once running as the target.
[ -z "$FAKE_LOCKED" ] || chmod 700 "$FAKE_LOCKED"
# A sudoers rule on arguments.  "sudo -i" always runs "<shell> -c <command>".
if [ -z "$login" ]; then
    case "$FAKE_SUDO_RULE" in
        shell-c) [ "$2" = -c ] || { echo "Sorry, not allowed" >&2; exit 1; } ;;
        login-only) echo "Sorry, not allowed" >&2; exit 1 ;;
    esac
fi
if [ -n "$login" ]; then
    line=""
    for arg in "$@"; do
        escaped=""
        for ((i = 0; i < ${#arg}; i++)); do
            c=${arg:i:1}
            case "$c" in
                [A-Za-z0-9_\$-]) escaped+="$c" ;;
                *) escaped+="\\$c" ;;
            esac
        done
        line+="${line:+ }$escaped"
    done
    cd "$HOME" && exec "$FAKE_SHELL" -c "$line"
fi
exec "$@"
"""
_SYSTEMD_RUN = """#!/bin/bash
{ printf '%s ' "as=${FAKE_AS:-self}" "xdg=$XDG_RUNTIME_DIR" "$@" | tr '\\n' ' '; echo; } \\
    >> "$FAKE_DIR/systemd-run.log"
[ -n "$FAKE_PROBE_FAILS" ] && exit 1
while [ $# -gt 0 ]; do
    case "$1" in
        --) shift; exec "$@" ;;
        -p) shift 2 ;;
        -*) shift ;;
        *) exec "$@" ;;
    esac
done
"""
_LOGINCTL = """#!/bin/bash
echo "$*" >> "$FAKE_DIR/loginctl.log"
[ "$1" = show-user ] && echo "$FAKE_LINGER"
"""
_SYSTEMCTL = """#!/bin/bash
echo "$*" >> "$FAKE_DIR/systemctl.log"
[ "$FAKE_MANAGER" = active ]
"""
_GETENT = """#!/bin/bash
echo "$2:x:4242:4242::${FAKE_TARGET_HOME:-$HOME}:$FAKE_SHELL"
"""
_ID = """#!/bin/bash
echo 4242
"""
_TMUX = """#!/bin/bash
echo "$*" >> "$FAKE_DIR/tmux.log"
"""
# A login shell named bash that keeps the fake PATH: it drops "-l".
_LOGIN_SHELL = """#!/bin/bash
echo "$1" >> "$FAKE_DIR/shell.log"
[ "$1" = -l ] && shift
exec bash "$@"
"""
_SU = """#!/bin/bash
printf '%s\\0' "$@" > "$FAKE_DIR/su.argv"
export FAKE_AS=target
bash -c "$4"
"""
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
    *"bash -il"*) bash -c "${command//$FAKE_LOCAL/$FAKE_UPLOADED}" ;;
    *) exit 0 ;;
esac
"""
_SCP = """#!/bin/bash
cp "${@: -2:1}" "$FAKE_UPLOADED"
"""
_FAKES = {
    "claude": _CLAUDE,
    "sudo": _SUDO,
    "su": _SU,
    "ssh": _SSH,
    "scp": _SCP,
    "systemd-run": _SYSTEMD_RUN,
    "systemctl": _SYSTEMCTL,
    "loginctl": _LOGINCTL,
    "getent": _GETENT,
    "id": _ID,
    "tmux": _TMUX,
}


def _render(
    connection: SimpleNamespace, *, isolated: bool = True, template_dir: Path | None = None
) -> str:
    settings = SimpleNamespace(default_ssh_options="", default_claude_options="")
    scope_isolation.set_active(ScopeIsolation(_CAPS) if isolated else None)
    try:
        return TemplateService(override_dir=template_dir).render(
            connection.launcher_profile, connection, settings=settings
        )
    finally:
        scope_isolation.deactivate()


class _Host:
    """One fake machine; ``log(name)`` reads what a fake recorded."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name in _COREUTILS:
            found = shutil.which(name)
            assert found, name
            (self.bin / name).symlink_to(found)
        for name, text in _FAKES.items():
            self._script(self.bin / name, text)
        self.login_shell = tmp / "shells" / "bash"
        self.login_shell.parent.mkdir()
        self._script(self.login_shell, _LOGIN_SHELL)
        self.sudo_settings = tmp / "sudo.settings"
        head, body = _SUDO.split("\n", 1)
        self._script(
            self.bin / "sudo",
            f"{head}\nset -a; . {shlex.quote(str(self.sudo_settings))}; set +a\n{body}",
        )
        self.launcher_env: dict[str, str] = {}
        (tmp / ".profile").write_text(f"PATH={shlex.quote(str(self.bin))}\n")
        self.cgroup_file = tmp / "self-cgroup"
        self.cgroup_file.write_text("0::/unit.scope\n")
        self.events = tmp / "cgroups" / "unit.scope" / "memory.events"
        self.events.parent.mkdir(parents=True)
        self.events.write_text("oom_kill 0\n")
        self.folder = tmp / "project"
        self.folder.mkdir()
        self.linger = "yes"
        self.manager = "active"
        self.probe_fails = False
        self.shell = str(self.login_shell)
        self.tmux_pane = "%7"
        self.target_home = tmp
        self.sudo_rule = ""
        self.locked = ""

    @staticmethod
    def _script(path: Path, text: str) -> None:
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)

    def without(self, name: str) -> None:
        (self.bin / name).unlink()

    def connection(
        self,
        profile: str = "claude-local",
        sudo_user: str = "other",
        folder: str | None = None,
        options: str = _OPTIONS,
    ) -> SimpleNamespace:
        return SimpleNamespace(
            id="c1",
            launcher_profile=profile,
            host="host.invalid",
            user="someone",
            sudo_user=sudo_user,
            project_folder=str(self.folder) if folder is None else folder,
            claude_options=options,
            identity_file=None,
            custom_template_id=None,
        )

    def run(
        self,
        connection: SimpleNamespace,
        how: str = "0",
        *,
        typed: str = "q",
        isolated: bool = True,
        template_dir: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        (self.tmp / "plan").write_text(f"{how}\n")
        rendered = _render(connection, isolated=isolated, template_dir=template_dir)
        rendered, found = re.subn(
            r"^(\s*)_PROC_CGROUP=.*$",
            rf"\1_PROC_CGROUP={self.cgroup_file}",
            rendered,
            flags=re.M,
        )
        # The released template predates the OOM counter.
        assert found == (0 if template_dir else 1)
        rendered = re.sub(
            r"^(\s*)_CGROUP_ROOT=.*$",
            rf"\1_CGROUP_ROOT={self.tmp / 'cgroups'}",
            rendered,
            flags=re.M,
        ).replace(
            '_REMOTE_SCRIPT="/tmp/cpsm-remote-${_CONN_ID}.sh"',
            f'_REMOTE_SCRIPT="{self.tmp}/cpsm-remote-${{_CONN_ID}}.sh"',
        )
        script = self.tmp / "launcher.sh"
        script.write_text(rendered, encoding="utf-8")
        env = {
            "PATH": str(self.bin),
            "HOME": str(self.tmp),
            "TERM": "dumb",
            "TMUX_PANE": self.tmux_pane,
            "FAKE_DIR": str(self.tmp),
            "FAKE_TARGET_HOME": str(self.target_home),
            "FAKE_SUDO_RULE": self.sudo_rule,
            "FAKE_LOCKED": self.locked,
            "FAKE_EVENTS": str(self.events),
            "FAKE_LINGER": self.linger,
            "FAKE_MANAGER": self.manager,
            "FAKE_PROBE_FAILS": "1" if self.probe_fails else "",
            "FAKE_SHELL": self.shell,
            "FAKE_LOCAL": str(self.tmp / "cpsm-remote-c1.sh"),
            "FAKE_UPLOADED": str(self.tmp / "uploaded.sh"),
        }
        self.sudo_settings.write_text(
            "".join(
                f"{name}={shlex.quote(value)}\n"
                for name, value in env.items()
                if name.startswith("FAKE_")
            ),
            encoding="utf-8",
        )
        env.update(self.launcher_env)
        # Never the real claude: the fake, or none where a test removed it.
        claude = shutil.which("claude", path=env["PATH"])
        assert claude in (None, str(self.bin / "claude")), claude
        return subprocess.run(
            [str(self.bin / "bash"), str(script)],
            input=typed,
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            cwd=self.tmp,
            start_new_session=True,
        )

    def log(self, name: str) -> list[str]:
        path = self.tmp / name
        return path.read_text().splitlines() if path.exists() else []

    def scopes(self) -> list[str]:
        """The systemd-run calls that carry a workload (not the ``true`` probes)."""
        return [line for line in self.log("systemd-run.log") if " -- " in line]


@pytest.fixture
def host(tmp_path: Path) -> _Host:
    return _Host(tmp_path)


def _claude_ran_in(host: _Host, folder: Path, options: str = _OPTIONS) -> None:
    assert host.log("claude.cwd") == [str(folder)]
    assert host.log("claude.args") == options.split()


def _assert_never_enables_linger(host: _Host) -> None:
    assert not any("enable-linger" in line for line in host.log("loginctl.log"))


# ---------------------------------------------------------------------------
# R4: claude-local as another user
# ---------------------------------------------------------------------------


def test_a_lingered_user_gets_a_scope_in_their_own_manager(host: _Host) -> None:
    result = host.run(host.connection())

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, host.folder)
    (scope,) = host.scopes()
    words = scope.split()
    assert words[:2] == ["as=target", f"xdg=/run/user/{_UID}"]
    for expected in (
        "--user",
        "--scope",
        "--collect",
        "--slice=cpsm.slice",
        f"MemoryMax={_CAPS.memory_max}",
        f"MemorySwapMax={_CAPS.memory_swap_max}",
        "OOMPolicy=continue",
    ):
        assert expected in words, expected
    assert re.search(r"--unit=cpsm-session-c1-\d+-\d+-\d+ ", scope), scope
    assert "MemoryHigh" not in scope
    # One sudo, so no more password prompts than the plain path asks.
    assert len(host.log("sudo.calls")) == 1
    assert _CHARGED not in result.stdout
    _assert_never_enables_linger(host)


def test_the_target_scope_is_published_to_the_pane(host: _Host) -> None:
    host.run(host.connection())

    (published,) = host.log("tmux.log")
    assert re.fullmatch(
        rf"set-option -p -t %7 @cpsm_run_as \d+:{_UID}:cpsm-session-c1-\d+-\d+-\d+", published
    ), published


@pytest.mark.parametrize("why", ["not-lingered", "manager-stopped", "probe", "no-systemd-run"])
def test_otherwise_the_plain_sudo_path_runs_and_says_who_is_charged(host: _Host, why: str) -> None:
    refused = "the service manager of other did not accept a scope"
    # A refused scope is only found out as the target, so sudo runs twice.
    reason, sudo_calls = {
        "not-lingered": ("linger is not enabled for other", 1),
        "manager-stopped": ("the service manager of other is not running", 1),
        "probe": (refused, 2),
        "no-systemd-run": (refused, 2),
    }[why]
    if why == "not-lingered":
        host.linger = "no"
    elif why == "manager-stopped":
        host.manager = "inactive"
    elif why == "probe":
        host.probe_fails = True
    else:
        host.without("systemd-run")

    result = host.run(host.connection())

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, host.folder)
    assert host.scopes() == []
    assert f"{_CHARGED}: {reason}." in result.stdout
    assert len(host.log("sudo.calls")) == sudo_calls
    assert re.fullmatch(
        r"set-option -p -t %7 @cpsm_run_as \d+:launching", host.log("tmux.log")[-1]
    ), host.log("tmux.log")
    argv = (host.tmp / "sudo.argv").read_text().split("\0")
    last = len(argv) - 1 - argv[::-1].index("-u")
    assert argv[last : last + 4] == ["-u", "other", "-i", "bash"]
    _assert_never_enables_linger(host)


def test_without_linger_no_command_is_tried_as_the_target(host: _Host) -> None:
    """Only the launch itself runs sudo, so nothing new can prompt."""
    host.linger = "no"

    host.run(host.connection())

    assert len(host.log("sudo.calls")) == 1
    assert host.log("systemd-run.log") == []


def test_a_login_shell_that_is_not_posix_is_not_used(host: _Host) -> None:
    # A stand-in: "sudo -i" runs whatever the target's login shell is.
    shell = host.tmp / "shells" / "nologin"
    host._script(shell, "#!/bin/bash\nexit 1\n")
    host.shell = str(shell)

    result = host.run(host.connection())

    assert result.returncode == 0, result.stdout + result.stderr
    assert host.log("systemd-run.log") == []
    assert f"{_CHARGED}: the login shell of other is not a POSIX shell." in result.stdout
    assert host.log("claude.runs") == []


def test_an_unknown_user_is_named_as_the_reason(host: _Host) -> None:
    host._script(host.bin / "id", "#!/bin/bash\nexit 1\n")

    result = host.run(host.connection())

    assert f"{_CHARGED}: no such user." in result.stdout


# F1: the name of the login shell is what is checked.
@pytest.mark.parametrize("name", ["bash", "sh", "dash", "zsh", "ksh"])
def test_each_posix_login_shell_gets_the_target_manager(host: _Host, name: str) -> None:
    shell = host.tmp / "shells" / name
    host._script(shell, _LOGIN_SHELL)
    host.shell = str(shell)

    result = host.run(host.connection())

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, host.folder)
    assert len(host.scopes()) == 1
    assert _CHARGED not in result.stdout


def test_the_target_session_gets_the_targets_home_and_shell(host: _Host) -> None:
    host.target_home = host.tmp / "home-of-other"
    host.target_home.mkdir()
    host.launcher_env = {"SHELL": "/launchers/shell"}

    result = host.run(host.connection())

    assert result.returncode == 0, result.stdout + result.stderr
    for log in ("sudo.env", "claude.env"):
        assert f"SHELL={host.shell}" in host.log(log), log
    assert f"HOME={host.target_home}" in host.log("claude.env")


def test_a_kill_of_the_whole_target_scope_is_reported(host: _Host) -> None:
    """The shell that judges the kill dies too, so only the status is left."""
    host._script(host.bin / "claude", "#!/bin/bash\nkill -9 $PPID\nkill -9 $$\n")

    result = host.run(host.connection(), typed="q")

    assert result.returncode == 137, result.stdout + result.stderr
    assert "out-of-memory" in result.stdout
    assert _PROMPT not in result.stdout


def test_without_isolation_nothing_extra_runs(host: _Host) -> None:
    result = host.run(host.connection(), isolated=False)

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, host.folder)
    assert host.log("loginctl.log") == host.log("tmux.log") == host.log("systemd-run.log") == []
    assert _CHARGED not in result.stdout


_HOSTILE = [
    "a b",
    "it's; touch PWNED #",
    "$(touch PWNED)",
    "`touch PWNED`",
    "x$HOME y",
    'q"uote\\back',
    "${IFS}pipe|amp&",
]


@pytest.mark.parametrize("linger", ["yes", "no"], ids=["own-manager", "plain-sudo"])
@pytest.mark.parametrize("name", _HOSTILE)
def test_a_hostile_project_folder_is_only_ever_data(host: _Host, linger: str, name: str) -> None:
    host.linger = linger
    folder = host.tmp / name
    folder.mkdir()

    result = host.run(host.connection(folder=str(folder)))

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, folder)
    assert not list(host.tmp.rglob("PWNED"))


@pytest.mark.parametrize("linger", ["yes", "no"], ids=["own-manager", "plain-sudo"])
def test_hostile_options_are_only_ever_words(host: _Host, linger: str) -> None:
    host.linger = linger
    options = "--x $(touch PWNED) ;touch PWNED `id` $HOME"

    result = host.run(host.connection(options=options))

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, host.folder, options)
    assert not list(host.tmp.rglob("PWNED"))


@pytest.mark.parametrize(
    ("how", "expected"), [("oom", 137), ("kill", 0), ("1", 0), ("85", 0), ("86", 0), ("87", 0)]
)
def test_exits_of_a_session_in_the_target_scope(host: _Host, how: str, expected: int) -> None:
    result = host.run(host.connection(), how)

    assert result.returncode == expected, result.stdout + result.stderr
    assert ("out-of-memory" in result.stdout) is (how == "oom")
    assert (_PROMPT in result.stdout) is (how != "oom")
    # A status of 85 from claude must not start a second claude by the other path.
    assert host.log("claude.runs") == ["target"]
    if how == "kill":
        assert "exit: 137" in result.stdout


def test_a_reconnect_uses_a_new_unit_name(host: _Host) -> None:
    host.run(host.connection(), "0", typed="rq")

    units = [re.search(r"--unit=(\S+)", line).group(1) for line in host.scopes()]  # type: ignore[union-attr]
    assert len(units) == len(set(units)) == 2


_LINGER = pytest.mark.parametrize("linger", ["yes", "no"], ids=["own-manager", "plain-sudo"])


def _target_home(host: _Host) -> Path:
    """Give the target a home of its own, and leave the launcher no "project"."""
    host.folder.rmdir()
    host.target_home = host.tmp / "target-home"
    host.target_home.mkdir()
    return host.target_home


@pytest.mark.parametrize("bashrc", ["", "cd /\n"], ids=["plain", "bashrc-changes-directory"])
@_LINGER
def test_a_relative_folder_is_found_from_the_target_users_home(
    host: _Host, linger: str, bashrc: str
) -> None:
    host.linger = linger
    theirs = _target_home(host) / "project"
    theirs.mkdir()
    (host.target_home / ".bashrc").write_text(bashrc)

    result = host.run(host.connection(folder="project"))

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, theirs)


@_LINGER
def test_a_folder_only_the_target_can_enter(host: _Host, linger: str) -> None:
    host.linger = linger
    home = _target_home(host)
    theirs = home / "project"
    theirs.mkdir()
    host.locked = str(home)
    home.chmod(0o000)
    try:
        if os.geteuid() != 0:  # Root can enter it whatever the mode says.
            assert not os.access(theirs, os.X_OK)
        result = host.run(host.connection(folder=str(theirs)))
    finally:
        home.chmod(0o700)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Cannot cd" not in result.stdout
    _claude_ran_in(host, theirs)


@pytest.mark.parametrize("relative", [True, False], ids=["relative", "absolute"])
@_LINGER
def test_a_folder_the_target_cannot_enter_starts_nothing(
    host: _Host, linger: str, relative: bool
) -> None:
    host.linger = linger
    home = _target_home(host)
    # Present where the launcher starts, which is not what counts.
    (host.tmp / "missing").mkdir()
    theirs = home / "missing"

    result = host.run(host.connection(folder="missing" if relative else str(theirs)))

    assert f"ERROR: Cannot cd to {theirs}\n" in result.stdout, result.stdout + result.stderr
    assert "Connection failed (exit: 1)" in result.stdout
    assert host.log("claude.runs") == []


def test_without_sudo_a_missing_folder_starts_nothing(host: _Host) -> None:
    missing = host.tmp / "missing"

    result = host.run(host.connection(sudo_user="", folder=str(missing)))

    assert f"ERROR: Cannot cd to {missing}\n" in result.stdout, result.stdout + result.stderr
    assert host.log("claude.runs") == []
    assert host.log("sudo.calls") == []


@pytest.mark.parametrize("name", ["Project", "my project (v2); $HOME & 'more' *"])
@pytest.mark.parametrize("slash", ["", "/"], ids=["no-slash", "trailing-slash"])
@_LINGER
def test_the_session_starts_in_the_project_folder_with_its_options(
    host: _Host, linger: str, slash: str, name: str
) -> None:
    host.linger = linger
    theirs = _target_home(host) / name
    theirs.mkdir()

    result = host.run(host.connection(folder=f"{theirs}{slash}"))

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, theirs)


# [s] at the prompt, then what that shell reads, then quit at the next prompt.
_SHELL_THEN_QUIT = 'sprintf "%s\\n" "$PWD" > "$FAKE_DIR/shell.cwd"; exit 0\nq'
_NO_CD = "Note: cannot cd to "


@pytest.mark.parametrize("relative", [True, False], ids=["relative", "absolute"])
@_LINGER
def test_the_shell_starts_in_a_folder_the_launching_user_can_enter(
    host: _Host, linger: str, relative: bool
) -> None:
    host.linger = linger
    theirs = _target_home(host) / "project"
    theirs.mkdir()

    result = host.run(
        host.connection(folder="project" if relative else str(theirs)), typed=_SHELL_THEN_QUIT
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert host.log("shell.cwd") == [str(theirs)]
    assert _NO_CD not in result.stdout


@pytest.mark.parametrize("how", ["locked", "gone"])
@_LINGER
def test_the_shell_otherwise_starts_where_the_launcher_is_and_says_so(
    host: _Host, linger: str, how: str
) -> None:
    host.linger = linger
    home = _target_home(host)
    theirs = home / "project"
    theirs.mkdir()
    # Claude, running as the target, takes the launching user's way in away.
    if how == "locked":
        host.locked = str(home)
        command = f"chmod 000 {shlex.quote(str(home))}"
    else:
        command = f"{shutil.which('rmdir')} {shlex.quote(str(theirs))}"
    host._script(host.bin / "claude", _CLAUDE.replace("\n", f"\n{command}\n", 1))
    try:
        result = host.run(host.connection(folder=str(theirs)), typed=_SHELL_THEN_QUIT)
    finally:
        home.chmod(0o700)

    assert result.returncode == 0, result.stdout + result.stderr
    # Root can enter a locked directory whatever its mode says.
    entered = how == "locked" and os.geteuid() == 0
    assert host.log("shell.cwd") == [str(theirs if entered else host.tmp)]
    note = f"{_NO_CD}{theirs}; the shell starts in {host.tmp}.\n"
    assert (note in result.stdout) is not entered


# ---------------------------------------------------------------------------
# The reported bug: 0.3.0 started a sudo_user session in the target's home
# ---------------------------------------------------------------------------


def test_the_vendored_release_template_is_the_released_one() -> None:
    data = (_V030_DIR / "claude-local.sh").read_bytes()
    assert hashlib.sha256(data).hexdigest() == _V030_SHA256


# What "cd ''" does depends on the bash the target runs: up to 5.2 it succeeds
# without moving, from 5.3 it is an error.  The fake target's ~/.bashrc fixes
# which, so that both are seen whatever bash runs the tests.
_EMPTY_CD = 'cd() { [ "$#" = 1 ] && [ -z "$1" ] && %s; builtin cd "$@"; }\n'
_TARGET_BASH_5_2 = _EMPTY_CD % "return 0"
_TARGET_BASH_5_3 = _EMPTY_CD % '{ echo "cd: null directory" >&2; return 1; }'


@pytest.mark.parametrize("slash", ["", "/"], ids=["no-slash", "trailing-slash"])
def test_the_0_3_0_launcher_starts_in_the_targets_home_without_options(
    host: _Host, slash: str
) -> None:
    """ "sudo -i" leaves "$" alone, so the login shell expands "$1" and "$2" to
    nothing: 'cd ""' stays in the home, and claude gets no options.  This is the
    reported bug, on a target whose bash is 5.2 or older."""
    theirs = _target_home(host) / "Project"
    theirs.mkdir()
    (host.target_home / ".bashrc").write_text(_TARGET_BASH_5_2)
    # The released launcher also changes into the folder as the launching user,
    # so this has to be one that both sides can enter.
    result = host.run(
        host.connection(folder=f"{theirs}{slash}"), isolated=False, template_dir=_V030_DIR
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert host.log("claude.cwd") == [str(host.target_home)]
    assert host.log("claude.args") == [""]  # No arguments at all.
    argv = (host.tmp / "sudo.argv").read_text().split("\0")
    assert f"{theirs}{slash}" in argv and _OPTIONS in argv  # sudo was given both.


def test_the_0_3_0_launcher_starts_nothing_on_a_target_with_bash_5_3(host: _Host) -> None:
    """The same lost arguments: there 'cd ""' fails, so claude is never started."""
    theirs = _target_home(host) / "Project"
    theirs.mkdir()
    (host.target_home / ".bashrc").write_text(_TARGET_BASH_5_3)

    result = host.run(host.connection(folder=str(theirs)), isolated=False, template_dir=_V030_DIR)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "cd: null directory" in result.stderr
    assert "Connection failed (exit: 1)" in result.stdout
    assert host.log("claude.runs") == []


def test_the_fake_sudo_lets_the_login_shell_expand_only_unbraced_parameters(
    host: _Host,
) -> None:
    # A login shell whose "$1" is recognisable.
    shell = host.tmp / "shells" / "marked"
    host._script(shell, '#!/bin/bash\nexec bash -c "$2" marked of-the-login-shell\n')
    host.sudo_settings.write_text(
        f"FAKE_DIR={shlex.quote(str(host.tmp))}\nFAKE_SHELL={shlex.quote(str(shell))}\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            str(host.bin / "sudo"),
            *("-u", "other", "-i", "bash", "-c"),
            'printf "%s\\n" "unbraced=$1" "braced=${1}" "$PWD"',
            "--",
            "of-the-command",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": str(host.bin), "HOME": str(host.tmp)},
        cwd="/",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "unbraced=of-the-login-shell",
        "braced=of-the-command",
        str(host.tmp),
    ]


def test_a_rule_for_shell_dash_c_still_gets_the_target_manager(host: _Host) -> None:
    host.sudo_rule = "shell-c"

    result = host.run(host.connection())

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, host.folder)
    assert len(host.scopes()) == 1
    assert len(host.log("sudo.calls")) == 1
    # The work still happens in a login shell, as under "sudo -i".
    assert "-l" in host.log("shell.log")


_SECRETS = {
    "ANTHROPIC_API_KEY": "sk-launcher-secret",
    "AWS_SECRET_ACCESS_KEY": "launcher secret two",
    "SSH_AUTH_SOCK": "/nowhere/agent.sock",
}
# What "sudo -i" passes on by default: DISPLAY, PATH and TERM, and the usual
# env_keep and env_check names.
_PASSED_ON = {
    name: f"kept {name}"
    for name in (
        "DISPLAY",
        "XAUTHORITY",
        "XAUTHORIZATION",
        "KRB5CCNAME",
        "HOSTNAME",
        "COLORS",
        "COLORTERM",
        "LS_COLORS",
        "XDG_CURRENT_DESKTOP",
        "LANGUAGE",
        "LINGUAS",
        "TZ",
    )
} | {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "LC_CTYPE": "C.UTF-8", "LC_MESSAGES": "C"}


def test_the_launchers_variables_stay_behind_even_without_env_reset(host: _Host) -> None:
    host.launcher_env = {**_SECRETS, **_PASSED_ON}

    result = host.run(host.connection())

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(host.scopes()) == 1
    given = dict(line.split("=", 1) for line in host.log("sudo.env") if "=" in line)
    # The fake's own settings and what its bash adds are not the launcher's.
    given = {
        name: value
        for name, value in given.items()
        if not name.startswith("FAKE_") and name not in ("PWD", "SHLVL", "_")
    }
    assert given == _PASSED_ON | {"PATH": str(host.bin), "TERM": "dumb", "SHELL": host.shell}
    seen = dict(line.split("=", 1) for line in host.log("claude.env") if "=" in line)
    assert not set(_SECRETS) & set(seen), sorted(seen)
    for name, value in _PASSED_ON.items():
        assert seen.get(name) == value, name
    assert seen["PATH"] == str(host.bin)
    assert seen["TERM"] == "dumb"
    assert seen["XDG_RUNTIME_DIR"] == f"/run/user/{_UID}"


def test_a_refusal_by_sudo_is_shown_and_not_retried(host: _Host) -> None:
    """A rule that only the "sudo -i" command matches: documented, no fallback."""
    host.sudo_rule = "login-only"

    result = host.run(host.connection())

    assert "not allowed" in result.stderr
    assert "Connection failed (exit: 1)" in result.stdout
    assert len(host.log("sudo.calls")) == 1
    assert host.log("claude.runs") == []


def test_nothing_in_the_package_enables_linger() -> None:
    """Neither command nor D-Bus call appears in any code or template."""
    root = Path(cpsm.__file__).parent
    files = [p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    assert any(p.name == "claude-local.sh" for p in files)
    found = [
        f"{p.relative_to(root)}: {word}"
        for p in files
        for word in ("enable-linger", "SetUserLinger")
        if word.encode() in p.read_bytes()
    ]
    assert found == []


# ---------------------------------------------------------------------------
# R5: the remote helper
# ---------------------------------------------------------------------------

_PATHS = pytest.mark.parametrize("sudo_user", ["", "other"], ids=["direct", "su"])


@_PATHS
def test_the_remote_helper_wraps_claude_when_the_probe_succeeds(
    host: _Host, sudo_user: str
) -> None:
    result = host.run(host.connection("claude-remote", sudo_user))

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, host.folder)
    (scope,) = host.scopes()
    for expected in ("--user", "--scope", "--collect", "--slice=cpsm.slice", "OOMPolicy=continue"):
        assert expected in scope.split(), expected
    assert re.search(r"--unit=cpsm-session-c1-\d+-\d+ ", scope), scope
    assert "Memory" not in scope.split(" -- ")[0]


@pytest.mark.parametrize("why", ["probe", "no-systemd-run", "claude-is-a-function"])
@_PATHS
def test_the_remote_helper_otherwise_runs_claude_unwrapped(
    host: _Host, sudo_user: str, why: str
) -> None:
    if why == "probe":
        host.probe_fails = True
    elif why == "no-systemd-run":
        host.without("systemd-run")
    else:
        # A shell function would be lost in the scope's new shell.
        real = host.bin / "claude"
        real.rename(host.tmp / "claude-real")
        (host.tmp / ".bashrc").write_text(f'claude() {{ "{host.tmp}/claude-real" "$@"; }}\n')

    result = host.run(host.connection("claude-remote", sudo_user))

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, host.folder)
    assert host.scopes() == []


@pytest.mark.parametrize("name", _HOSTILE)
@_PATHS
def test_hostile_remote_values_stay_data_inside_the_scope(
    host: _Host, sudo_user: str, name: str
) -> None:
    folder = host.tmp / name
    folder.mkdir()
    options = "--x $(touch PWNED) ;touch PWNED `id` $HOME"

    result = host.run(host.connection("claude-remote", sudo_user, str(folder), options))

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, folder, options)
    assert len(host.scopes()) == 1
    assert not list(host.tmp.rglob("PWNED"))


@pytest.mark.parametrize(
    ("how", "code", "oom"),
    [("oom", 137, True), ("kill", 0, False), ("86", 0, False), ("87", 0, False), ("1", 0, False)],
)
@_PATHS
def test_the_oom_protocol_holds_for_a_wrapped_claude(
    host: _Host, sudo_user: str, how: str, code: int, oom: bool
) -> None:
    result = host.run(host.connection("claude-remote", sudo_user), how, typed="\nexit 0\nq")

    assert result.returncode == code, result.stdout + result.stderr
    assert ("out-of-memory" in result.stdout) is oom
    assert (_SHELL_PROMPT in result.stdout) is not oom
    assert (_PROMPT in result.stdout) is not oom
    assert len(host.scopes()) == 1


@_PATHS
def test_a_wrapped_shell_killed_together_with_claude_is_reported(
    host: _Host, sudo_user: str
) -> None:
    """The helper itself is outside the scope, so it can still tell the local side."""
    host._script(host.bin / "claude", "#!/bin/bash\nkill -9 $PPID\nkill -9 $$\n")

    result = host.run(host.connection("claude-remote", sudo_user), typed="q")

    assert result.returncode == 137, result.stdout + result.stderr
    assert "out-of-memory" in result.stdout


@pytest.mark.parametrize("folder", ["~", "~/project", "~someone/project"])
@_PATHS
def test_a_leading_tilde_still_means_the_home_on_that_host(
    host: _Host, sudo_user: str, folder: str
) -> None:
    result = host.run(host.connection("claude-remote", sudo_user, folder))

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, host.tmp if folder == "~" else host.folder)


# F7: "su -" leaves XDG_RUNTIME_DIR unset.
@pytest.mark.parametrize("given", [None, "/own/runtime"], ids=["unset", "set"])
@_PATHS
def test_the_remote_scope_finds_the_users_manager(
    host: _Host, sudo_user: str, given: str | None
) -> None:
    host.launcher_env = {} if given is None else {"XDG_RUNTIME_DIR": given}

    result = host.run(host.connection("claude-remote", sudo_user))

    assert result.returncode == 0, result.stdout + result.stderr
    calls = host.log("systemd-run.log")
    assert len(calls) == 2  # the probe and the session
    for call in calls:
        assert f"xdg={given or f'/run/user/{_UID}'}" in call.split(), call


# F8: without a scope, only an OOM kill or an unjudged SIGKILL reads as 137.
@pytest.mark.parametrize(
    ("how", "counter", "said", "oom"),
    [
        ("oom", True, None, True),
        ("kill", True, "137", False),
        ("kill", False, None, True),
        ("87", True, "1", False),
        ("1", True, "1", False),
    ],
    ids=["oom", "other-kill", "unjudged-kill", "exit-87", "exit-1"],
)
@_PATHS
def test_the_oom_protocol_holds_for_an_unwrapped_claude(
    host: _Host, sudo_user: str, how: str, counter: bool, said: str | None, oom: bool
) -> None:
    host.probe_fails = True
    if not counter:
        host.events.unlink()

    result = host.run(host.connection("claude-remote", sudo_user), how, typed="\nexit 0\nq")

    assert result.returncode == (137 if oom else 0), result.stdout + result.stderr
    assert ("out-of-memory" in result.stdout) is oom
    if said is not None:
        assert f"Claude exited with status: {said}\n" in result.stdout
    assert host.scopes() == []


@_PATHS
def test_the_remote_helper_starts_nothing_when_it_cannot_cd(host: _Host, sudo_user: str) -> None:
    missing = host.tmp / "no such $(touch PWNED) folder"

    result = host.run(host.connection("claude-remote", sudo_user, str(missing)))

    assert f"ERROR: Cannot cd to {missing}\n" in result.stdout, result.stdout + result.stderr
    assert "Connection failed (exit: 1)" in result.stdout
    assert "Continuing" not in result.stdout
    assert host.log("claude.runs") == []
    assert not list(host.tmp.rglob("PWNED"))


@pytest.mark.parametrize("folder", ["~", "~/project", "~someone/project"])
@_LINGER
def test_a_leading_tilde_means_the_target_users_home_with_sudo(
    host: _Host, linger: str, folder: str
) -> None:
    host.linger = linger
    home = _target_home(host)
    (home / "project").mkdir()

    result = host.run(host.connection(folder=folder), typed=_SHELL_THEN_QUIT)

    assert result.returncode == 0, result.stdout + result.stderr
    expected = home if folder == "~" else home / "project"
    _claude_ran_in(host, expected)
    assert host.log("shell.cwd") == [str(expected)]


@_PATHS
def test_the_remote_helper_takes_a_dash_folder_as_a_name(host: _Host, sudo_user: str) -> None:
    # The fake ssh and su keep the launcher's directory, so that is "relative to".
    folder = host.tmp / "-"
    folder.mkdir()
    previous = host.tmp / "previous"
    previous.mkdir()
    host.launcher_env = {"OLDPWD": str(previous)}

    result = host.run(host.connection("claude-remote", sudo_user, "-"))

    assert result.returncode == 0, result.stdout + result.stderr
    _claude_ran_in(host, folder)


@_PATHS
def test_the_remote_helper_does_not_go_back_for_a_missing_dash_folder(
    host: _Host, sudo_user: str
) -> None:
    previous = host.tmp / "previous"
    previous.mkdir()
    host.launcher_env = {"OLDPWD": str(previous)}

    result = host.run(host.connection("claude-remote", sudo_user, "-"))

    assert "ERROR: Cannot cd to -\n" in result.stdout, result.stdout + result.stderr
    assert host.log("claude.runs") == []


@pytest.mark.parametrize(
    "sudo_user",
    ["two words", "o'ther", "x;touch PWNED", "$(touch PWNED)", "`touch PWNED`", "a&&touch PWNED"],
    ids=["space", "quote", "semicolon", "substitution", "backticks", "and"],
)
def test_a_hostile_su_user_name_is_one_argument_to_su(host: _Host, sudo_user: str) -> None:
    result = host.run(host.connection("claude-remote", sudo_user))

    argv = (host.tmp / "su.argv").read_text(encoding="utf-8").split("\0")[:-1]
    assert argv[:3] == ["-", sudo_user, "-c"] and len(argv) == 4, argv
    assert result.returncode == 0, result.stdout + result.stderr
    assert not list(host.tmp.rglob("PWNED"))
