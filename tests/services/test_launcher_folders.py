# -*- coding: utf-8 -*-
"""Where the rendered launchers start, for any project folder name.

ssh joins its command words into one string that the remote login shell parses
again, so the fake ssh here does the same (:mod:`tests.fake_net`).  A folder
name must reach ``cd`` exactly as written, and one that cannot be entered must
start nothing.
"""

from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

import pytest
from _pytest.mark.structures import ParameterSet

from cpsm.services.template_service import TemplateService
from tests.bash_utils import BASH
from tests.fake_net import (
    path_preamble,
    read_calls,
    write_executable,
    write_fake_net,
)

# Left in the directory a session starts in.
_MARK = "cpsm-started-here"
# What the started shell is told to do.
_LEAVE_MARK = f": > {_MARK}\nexit 0\n"
# Stands in for getent: "someone" is the one other account.
# The home field cannot hold the ":" of "C:/...", so Git Bash needs "/c/...".
_GETENT = """#!/bin/bash
[ "$2" = someone ] || exit 2
home=$CPSM_SOMEONE_HOME
if command -v cygpath >/dev/null; then home=$(cygpath -u "$home"); fi
echo "someone:x:4242:4242::$home:/bin/sh"
"""


class _Box:
    """A home on each side, fakes first on ``PATH``, and one launcher run."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.home = tmp / "home"
        self.someone = tmp / "someone"
        self.bin = tmp / "bin"
        for directory in (self.home, self.someone, self.bin):
            directory.mkdir()
        self.log = tmp / "calls.log"
        write_fake_net(self.bin, self.log)
        write_executable(self.bin / "getent", _GETENT)
        write_executable(self.bin / "claude", f"#!/bin/bash\n: > {_MARK}\n")
        # $SHELL is an absolute path, and may hold spaces (C:/Program Files/...).
        shells = tmp / "my shells"
        shells.mkdir()
        self.shell = shells / "fake-shell"
        write_executable(self.shell, f"#!/bin/bash\n: > {_MARK}\n")
        # A login shell rebuilds PATH, then reads this.
        (self.home / ".profile").write_text(path_preamble(self.bin), encoding="utf-8", newline="\n")

    def run(
        self,
        profile: str,
        folder: str,
        *,
        typed: str = _LEAVE_MARK,
        remote_shell: str = "bash",
        previous: Path | None = None,
        **fields: object,
    ) -> subprocess.CompletedProcess[str]:
        connection = types.SimpleNamespace(
            id="c1",
            launch_profile=profile,
            host="host.example.com",
            user="alice",
            identity_file=None,
            project_folder=folder,
            claude_options="",
            sudo_user=None,
            env={},
            **fields,
        )
        script = self.tmp / "launcher.sh"
        script.write_text(
            path_preamble(self.bin) + TemplateService().render(profile, connection),
            encoding="utf-8",
            newline="\n",
        )
        env = dict(
            os.environ,
            HOME=self.home.as_posix(),
            # Git Bash rewrites a relative SHELL against its starting directory.
            SHELL=self.shell.as_posix(),
            HISTFILE="/dev/null",
            # Keeps a Git for Windows login shell in the directory it starts in.
            CHERE_INVOKING="1",
            CPSM_FAKE_REMOTE_HOME=self.home.as_posix(),
            CPSM_FAKE_REMOTE_SHELL=remote_shell,
            CPSM_SOMEONE_HOME=self.someone.as_posix(),
        )
        env.pop("TMUX_PANE", None)
        env.pop("OLDPWD", None)
        if previous is not None:  # where "cd -" would go
            env["OLDPWD"] = previous.as_posix()
        result = subprocess.run(
            [BASH, script.as_posix()],
            input=typed,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            env=env,
            cwd=self.tmp,
            start_new_session=True,
        )
        assert result.returncode != 99, "the fake ssh/scp/claude were not first on PATH"
        return result

    def started_in(self) -> list[Path]:
        return [mark.parent for mark in self.tmp.rglob(_MARK)]

    def injected(self) -> list[Path]:
        return list(self.tmp.rglob("PWNED"))


@pytest.fixture
def box(tmp_path: Path) -> _Box:
    return _Box(tmp_path)


def _name(value: str, label: str) -> ParameterSet:
    """A folder name as a parameter; NTFS cannot hold some of them."""
    return pytest.param(
        value,
        marks=pytest.mark.skipif(
            sys.platform == "win32" and any(c in value for c in '"|\n'),
            reason="Windows forbids this character in a directory name",
        ),
        id=label,
    )


_ORDINARY = [
    _name("project", "plain"),
    _name("my project", "spaces"),
    _name("alice's project", "single-quote"),
    _name('the "best" project', "double-quotes"),
    _name("""all 'of' "it" $HOME \\ * """.rstrip(), "mixed"),
]
_HOSTILE = [
    ("x $(touch PWNED)", "substitution"),
    ("x `touch PWNED`", "backticks"),
    ("x; touch PWNED", "semicolon"),
    ("x && touch PWNED", "and"),
    ("x | touch PWNED", "pipe"),
    ("x\ntouch PWNED", "newline"),
    ("x'; touch PWNED; '", "quote-breakout"),
]
_HOSTILE_DIRS = [_name(value, label) for value, label in _HOSTILE]
_HOSTILE_VALUES = [pytest.param(value, id=label) for value, label in _HOSTILE]


@pytest.mark.parametrize("remote_shell", ["bash", "sh"])
@pytest.mark.parametrize("name", [*_ORDINARY, *_HOSTILE_DIRS])
def test_ssh_shell_starts_in_the_project_folder(box: _Box, name: str, remote_shell: str) -> None:
    folder = box.tmp / name
    folder.mkdir()

    result = box.run("ssh-shell", folder.as_posix(), remote_shell=remote_shell)

    assert result.returncode == 0, result.stdout + result.stderr
    assert box.started_in() == [folder], result.stdout + result.stderr
    assert box.injected() == []
    # One command string after the destination.
    ((program, *arguments),) = read_calls(box.log)
    assert program == "ssh"
    assert len(arguments[arguments.index("alice@host.example.com") + 1 :]) == 1, arguments


@pytest.mark.parametrize("remote_shell", ["bash", "sh"])
@pytest.mark.parametrize("name", [*_HOSTILE_VALUES, pytest.param("not there", id="plain")])
def test_ssh_shell_starts_nothing_in_a_missing_folder(
    box: _Box, name: str, remote_shell: str
) -> None:
    folder = f"{box.tmp.as_posix()}/{name}"

    result = box.run("ssh-shell", folder, remote_shell=remote_shell)

    assert result.returncode != 0
    assert f"ERROR: Cannot cd to {folder}" in result.stdout, result.stdout + result.stderr
    assert box.started_in() == []
    assert box.injected() == []
    assert [call[0] for call in read_calls(box.log)] == ["ssh"]


def test_ssh_shell_without_a_folder_starts_a_login_shell(box: _Box) -> None:
    result = box.run("ssh-shell", "")

    assert result.returncode == 0, result.stdout + result.stderr
    assert box.started_in() == [box.home]
    ((program, *arguments),) = read_calls(box.log)
    assert program == "ssh"
    assert arguments[-5:] == ["--", "alice@host.example.com", "exec", "bash", "-il"]


_TILDE = [
    ("~", "home", ""),
    ("~/project", "home", "project"),
    ("~/my project's dir", "home", "my project's dir"),
    ("~someone", "someone", ""),
    ("~someone/project", "someone", "project"),
]


@pytest.mark.parametrize("profile", ["ssh-shell", "local-shell", "claude-local"])
@pytest.mark.parametrize(("written", "whose", "below"), _TILDE, ids=[t[0] for t in _TILDE])
def test_a_leading_tilde_means_a_home(
    box: _Box, profile: str, written: str, whose: str, below: str
) -> None:
    folder = getattr(box, whose) / below
    folder.mkdir(exist_ok=True)
    typed = {"ssh-shell": _LEAVE_MARK, "local-shell": "", "claude-local": "q"}[profile]

    result = box.run(profile, written, typed=typed)

    assert result.returncode == 0, result.stdout + result.stderr
    assert box.started_in() == [folder], result.stdout + result.stderr


@pytest.mark.parametrize("name", [*_ORDINARY, *_HOSTILE_DIRS])
def test_local_shell_starts_in_the_project_folder(box: _Box, name: str) -> None:
    folder = box.tmp / name
    folder.mkdir()

    result = box.run("local-shell", folder.as_posix(), typed="")

    assert result.returncode == 0, result.stdout + result.stderr
    assert box.started_in() == [folder]
    assert box.injected() == []


@pytest.mark.parametrize("folder", ["missing", "~/missing", "x $(touch PWNED)"])
def test_local_shell_starts_nothing_in_a_missing_folder(box: _Box, folder: str) -> None:
    result = box.run("local-shell", folder, typed="")

    assert result.returncode != 0
    assert f"ERROR: Cannot cd to {folder}\n" in result.stdout, result.stdout + result.stderr
    assert box.started_in() == []
    assert box.injected() == []


def test_claude_local_starts_nothing_in_a_missing_folder(box: _Box) -> None:
    result = box.run("claude-local", "~/missing", typed="q")

    assert "ERROR: Cannot cd to ~/missing\n" in result.stdout, result.stdout + result.stderr
    assert "Connection failed (exit: 1)" in result.stdout
    assert box.started_in() == []


_PROFILES = ["ssh-shell", "local-shell", "claude-local"]
_TYPED = {"ssh-shell": _LEAVE_MARK, "local-shell": "", "claude-local": "q"}


@pytest.mark.parametrize("folder", ["-", "-project", "-P"])
@pytest.mark.parametrize("profile", _PROFILES)
def test_a_folder_starting_with_a_dash_is_a_name(box: _Box, profile: str, folder: str) -> None:
    # Relative: it is looked up where the session starts.
    start = box.home if profile == "ssh-shell" else box.tmp
    (start / folder).mkdir()
    previous = box.tmp / "previous"
    previous.mkdir()

    result = box.run(profile, folder, typed=_TYPED[profile], previous=previous)

    assert result.returncode == 0, result.stdout + result.stderr
    assert box.started_in() == [start / folder], result.stdout + result.stderr


@pytest.mark.parametrize("profile", _PROFILES)
def test_a_missing_dash_folder_is_not_the_previous_directory(box: _Box, profile: str) -> None:
    previous = box.tmp / "previous"
    previous.mkdir()

    result = box.run(profile, "-", typed=_TYPED[profile], previous=previous)

    assert "ERROR: Cannot cd to -\n" in result.stdout, result.stdout + result.stderr
    assert box.started_in() == []


@pytest.mark.parametrize(
    ("name", "word"),
    [
        ("My Server", "My-Server"),
        ("web --dangerously-skip-permissions", "web---dangerously-skip-permissions"),
        ("-p $(touch PWNED) *", "p-touch-PWNED"),
        ("***", "c1"),
    ],
    ids=["spaces", "option-like", "metacharacters", "nothing-left"],
)
def test_the_remote_control_name_is_one_argument(box: _Box, name: str, word: str) -> None:
    write_executable(box.bin / "claude", '#!/bin/bash\nprintf "%s\\n" "$@" > "$HOME/claude.args"\n')

    result = box.run(
        "claude-local",
        box.home.as_posix(),
        typed="q",
        name=name,
        remote_control_enabled=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    arguments = (box.home / "claude.args").read_text(encoding="utf-8").splitlines()
    assert arguments == ["--remote-control", word]
    assert box.injected() == []


def test_claude_local_takes_dollar_signs_in_a_folder_name_literally(box: _Box) -> None:
    folder = box.home / "a $HOME b $(touch PWNED)"
    folder.mkdir()

    result = box.run("claude-local", folder.as_posix(), typed="q")

    assert result.returncode == 0, result.stdout + result.stderr
    assert box.started_in() == [folder], result.stdout + result.stderr
    assert box.injected() == []
