# -*- coding: utf-8 -*-
"""Claude options are optional for claude-local and claude-remote connections.

Empty options mean "run plain ``claude``". That has to hold at every layer a
connection passes through: the config file, the editor dialog, the model the
main window rebuilds from the dialog, and the launcher script that finally runs
``claude``. Each layer used to insist on a value; these tests pin all of them.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import shlex
from pathlib import Path
from typing import Any

import pytest

from cpsm.data.repository import CpsmRepository
from cpsm.data.schema import ClaudeLocalConnection, ClaudeRemoteConnection, CpsmDocument
from cpsm.services.template_service import TemplateService
from cpsm.ui.dialogs.connection_editor import ConnectionEditorDialog
from cpsm.ui.main_window import MainWindow
from tests.bash_utils import BASH

_LOCAL: dict[str, Any] = {
    "id": "conn-local",
    "name": "Local Conn",
    "launch_profile": "claude-local",
    "project_folder": "~/projects/app",
}
_REMOTE: dict[str, Any] = {
    "id": "conn-remote",
    "name": "Remote Conn",
    "launch_profile": "claude-remote",
    "host": "dev.example.com",
    "user": "deploy",
    "project_folder": "/opt/app",
}


# ---------------------------------------------------------------------------
# Config file
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "options_line", ["", "    claude_options: null\n", '    claude_options: ""\n']
)
def test_config_without_options_loads(tmp_path: Path, options_line: str) -> None:
    cfg = tmp_path / "cpsm.yaml"
    cfg.write_text(
        "schema_version: 1\n"
        "connections:\n"
        "  - id: loc\n"
        "    launch_profile: claude-local\n"
        "    project_folder: ~/app\n"
        f"{options_line}"
        "  - id: rem\n"
        "    launch_profile: claude-remote\n"
        "    host: h.example.com\n"
        "    user: u\n"
        "    project_folder: /srv\n"
        f"{options_line}",
        encoding="utf-8",
    )
    doc = CpsmRepository().load(cfg)
    assert [c.claude_options for c in doc.connections] == ["", ""]  # type: ignore[union-attr]


def test_options_survive_a_save_round_trip(tmp_path: Path) -> None:
    cfg = tmp_path / "cpsm.yaml"
    repo = CpsmRepository()
    doc = CpsmDocument(
        connections=[
            ClaudeLocalConnection(**_LOCAL),
            ClaudeLocalConnection(**{**_LOCAL, "id": "with-opts", "claude_options": "--resume"}),
        ]
    )
    repo.save(doc, cfg)
    again = repo.load(cfg)
    assert [c.claude_options for c in again.connections] == ["", "--resume"]  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# Editor dialog -> model the main window rebuilds
# ---------------------------------------------------------------------------


def _dialog(qtbot: Any, data: dict[str, Any]) -> ConnectionEditorDialog:
    dlg = ConnectionEditorDialog(
        connection_data=data,
        groups=[],
        available_key_ids=[],
        available_template_ids=[],
        available_connection_ids=[],
        is_new=False,
    )
    qtbot.addWidget(dlg)
    dlg.show()
    return dlg


@pytest.mark.parametrize("data", [_LOCAL, _REMOTE], ids=["claude-local", "claude-remote"])
def test_editor_accepts_empty_options(qtbot: Any, data: dict[str, Any]) -> None:
    dlg = _dialog(qtbot, {**data, "claude_options": "--resume"})
    form = dlg._form
    form._edit_claude_options.setText("")
    form._validate_field("claude_options")
    dlg._validate_name()
    dlg._validate_id()

    assert not form._err_claude_options.isVisible()
    assert "claude_options" not in form._errors
    assert dlg._btn_save.isEnabled()

    out = dlg.get_connection_data()
    rebuilt = MainWindow._reconstruct_connection(None, out)  # type: ignore[arg-type]
    assert rebuilt is not None, f"editor output no longer builds a model: {out!r}"
    assert rebuilt.claude_options == ""  # type: ignore[union-attr]


@pytest.mark.parametrize("data", [_LOCAL, _REMOTE], ids=["claude-local", "claude-remote"])
def test_editor_keeps_nonempty_options(qtbot: Any, data: dict[str, Any]) -> None:
    dlg = _dialog(qtbot, {**data, "claude_options": "--resume"})
    out = dlg.get_connection_data()
    rebuilt = MainWindow._reconstruct_connection(None, out)  # type: ignore[arg-type]
    assert rebuilt is not None
    assert rebuilt.claude_options == "--resume"  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# Launcher script
# ---------------------------------------------------------------------------


def _options_assignment(rendered: str) -> str:
    lines = [ln for ln in rendered.splitlines() if ln.startswith("_CLAUDE_OPTIONS=")]
    assert len(lines) == 1, rendered
    return lines[0]


@pytest.mark.parametrize(
    "conn",
    [ClaudeLocalConnection(**_LOCAL), ClaudeRemoteConnection(**_REMOTE)],
    ids=["claude-local", "claude-remote"],
)
def test_launcher_renders_with_empty_options(conn: Any) -> None:
    rendered = TemplateService().render(conn.launch_profile, conn)
    line = _options_assignment(rendered)
    # The variable is assigned the empty string, so ``claude ${_CLAUDE_OPTIONS}``
    # runs plain ``claude``.
    assert shlex.split(line.split("=", 1)[1]) == [""]


def test_launcher_passes_options_through_unchanged() -> None:
    conn = ClaudeLocalConnection(**{**_LOCAL, "claude_options": "--resume --verbose"})
    line = _options_assignment(TemplateService().render("claude-local", conn))
    assert shlex.split(line.split("=", 1)[1]) == ["--resume --verbose"]


# ---------------------------------------------------------------------------
# Only the options became optional: the connection's minimum is still enforced
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "data", "required"),
    [
        (ClaudeLocalConnection, _LOCAL, "project_folder"),
        (ClaudeRemoteConnection, _REMOTE, "project_folder"),
        (ClaudeRemoteConnection, _REMOTE, "host"),
        (ClaudeRemoteConnection, _REMOTE, "user"),
    ],
)
def test_connection_minimum_still_required(model: Any, data: dict[str, Any], required: str) -> None:
    from pydantic import ValidationError

    bare = {k: v for k, v in data.items() if k != required}
    with pytest.raises(ValidationError):
        model(**bare)


@pytest.mark.parametrize(
    ("data", "field"),
    [(_LOCAL, "project_folder"), (_REMOTE, "project_folder"), (_REMOTE, "host"), (_REMOTE, "user")],
)
def test_editor_still_blocks_missing_minimum(qtbot: Any, data: dict[str, Any], field: str) -> None:
    dlg = _dialog(qtbot, {**data, "claude_options": ""})
    form = dlg._form
    getattr(form, f"_edit_{field}").setText("")
    form._validate_field(field)
    dlg._validate_name()
    dlg._validate_id()
    assert field in form._errors
    assert not dlg._btn_save.isEnabled()


# ---------------------------------------------------------------------------
# What actually reaches the claude executable
# ---------------------------------------------------------------------------

_ARGV_CASES = [("", []), ("--resume", ["--resume"]), ("--resume -v", ["--resume", "-v"])]


def _argv_seen_by_claude(script: str) -> list[str]:
    """Run *script* in bash with ``claude`` stubbed to print its argv."""
    import subprocess

    # Print the argument count first: ``printf`` with no arguments still emits
    # its format once, which would be indistinguishable from one empty argument.
    stub = 'claude() { printf "%s\\0" "$#" "$@"; }\n'
    out = subprocess.run(
        [BASH, "-s"], input=(stub + script).encode(), capture_output=True, check=True, timeout=10
    ).stdout
    fields = [a.decode() for a in out.split(b"\0")[:-1]]
    count, argv = int(fields[0]), fields[1:]
    assert count == len(argv)
    return argv


@pytest.mark.parametrize(("options", "expected"), _ARGV_CASES)
def test_local_launch_line_passes_exact_argv(options: str, expected: list[str]) -> None:
    conn = ClaudeLocalConnection(**{**_LOCAL, "claude_options": options})
    rendered = TemplateService().render("claude-local", conn)
    assignment = _options_assignment(rendered)
    # The template's own direct invocation line, not a copy of it.
    lines = [ln.strip() for ln in rendered.splitlines()]
    invocation = next(ln for ln in lines if ln == "claude ${_CLAUDE_OPTIONS}")
    assert _argv_seen_by_claude(f"{assignment}\n{invocation}\n") == expected


@pytest.mark.parametrize("wrapped", [False, True], ids=["unwrapped", "in-a-scope"])
@pytest.mark.parametrize(("options", "expected"), _ARGV_CASES)
def test_remote_helper_passes_exact_argv(
    tmp_path: Path, options: str, expected: list[str], wrapped: bool
) -> None:
    """The rendered helper itself runs, with a stand-in claude and systemd-run."""
    import subprocess

    conn = ClaudeRemoteConnection(**{**_REMOTE, "claude_options": options})
    rendered = TemplateService().render("claude-remote", conn)
    helper = tmp_path / "helper.sh"
    body = rendered.split("<< 'REMOTE_SCRIPT_EOF'\n", 1)[1].split("\nREMOTE_SCRIPT_EOF", 1)[0]
    helper.write_text(body, encoding="utf-8", newline="\n")
    value = shlex.split(_options_assignment(rendered).split("=", 1)[1])[0]
    seen = tmp_path / "argv"
    fakes = tmp_path / "bin"
    fakes.mkdir()
    # Without a scope, systemd-run refuses; with one, it runs what follows "--".
    run = 'while [ "$1" != -- ] && [ $# -gt 1 ]; do shift; done; shift; exec "$@"'
    for name, script in {
        "claude": f'printf "%s\\0" "$#" "$@" > {shlex.quote(str(seen))}',
        "systemd-run": run if wrapped else "exit 1",
    }.items():
        (fakes / name).write_text(f"#!/bin/bash\n{script}\n", encoding="utf-8", newline="\n")
        (fakes / name).chmod(0o755)

    subprocess.run(
        [BASH, str(helper), str(tmp_path), value],
        capture_output=True,
        check=True,
        timeout=10,
        env={"PATH": f"{fakes}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path)},
    )

    count, *argv = [a.decode() for a in seen.read_bytes().split(b"\0")[:-1]]
    assert int(count) == len(argv)
    assert argv == expected


def test_continue_flag_with_empty_options() -> None:
    from cpsm.services.discovery_service import append_continue_flag

    assert append_continue_flag("") == "--continue"
