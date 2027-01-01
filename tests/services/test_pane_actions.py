# -*- coding: utf-8 -*-
"""SessionService.attach_pane and kill_pane, over a mocked backend."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from cpsm.platform import terminal_launcher
from cpsm.platform.base import Pane, Session
from cpsm.services.session_service import SessionService


def _pane(pane_id: str, command: str) -> Pane:
    return Pane(
        id=pane_id,
        session="cpsm-web",
        window_index=0,
        pane_index=0,
        pid=None,
        dead=False,
        current_command="bash",
        width=80,
        height=24,
        start_command=command,
    )


def _service(tmp_path: Path, *panes: Pane) -> tuple[SessionService, MagicMock]:
    backend = MagicMock()
    backend.list_panes.return_value = list(panes)
    backend.list_panes_complete.return_value = []
    backend.is_legacy.side_effect = lambda target: "~" in target
    service = SessionService(
        config=MagicMock(),
        backend=backend,
        templates=MagicMock(),
        layout=MagicMock(),
        launcher_tmp_dir=tmp_path,
    )
    return service, backend


def test_kill_pane_kills_that_pane_and_discards_its_launcher(tmp_path: Path) -> None:
    launcher = tmp_path / "cpsm-launcher-web-abcdef12.sh"
    launcher.write_text("true\n", encoding="utf-8")
    command = f"bash {launcher.as_posix()}"
    service, backend = _service(tmp_path, _pane("%7", command), _pane("%8", "vim"))

    assert service.kill_pane("%7", command) is True

    backend.kill_pane.assert_called_once_with("%7")
    backend.kill_session.assert_not_called()
    assert not launcher.exists()


def test_kill_pane_spares_a_pane_that_reused_the_id(tmp_path: Path) -> None:
    service, backend = _service(tmp_path, _pane("%7", "vim"))

    assert service.kill_pane("%7", "bash old.sh") is False

    backend.kill_pane.assert_not_called()


def test_kill_pane_refuses_a_legacy_pane(tmp_path: Path) -> None:
    service, backend = _service(tmp_path, _pane("%7~0", "vim"))

    with pytest.raises(RuntimeError):
        service.kill_pane("%7~0", "vim")

    backend.kill_pane.assert_not_called()


@pytest.mark.parametrize("attached", [True, False])
def test_attach_pane_opens_a_terminal_unless_one_is_attached(
    tmp_path: Path, attached: bool
) -> None:
    service, backend = _service(tmp_path, _pane("%7", "vim"))
    backend.list_sessions.return_value = [
        Session(id="$0", name="cpsm-web", attached=attached, created_at=datetime.now(tz=UTC))
    ]
    spawn = MagicMock(return_value=True)
    service._spawn_terminal_for_session = spawn  # type: ignore[method-assign]

    assert service.attach_pane("%7", "vim", "Web") == ("cpsm-web", not attached)

    assert spawn.call_count == (0 if attached else 1)


def test_attach_pane_raises_when_no_terminal_opens(tmp_path: Path) -> None:
    service, backend = _service(tmp_path, _pane("%7", "vim"))
    backend.list_sessions.return_value = []
    service._spawn_terminal_for_session = MagicMock(return_value=False)  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="No terminal"):
        service.attach_pane("%7", "vim", "Web")


def test_attach_pane_reports_a_gone_pane(tmp_path: Path) -> None:
    service, _ = _service(tmp_path)

    assert service.attach_pane("%7", "vim", "Web") is None


def test_attach_pane_ignores_a_pane_that_reused_the_id(tmp_path: Path) -> None:
    service, backend = _service(tmp_path, _pane("%7", "vim"))
    backend.list_sessions.return_value = []  # nothing attached: it would open one
    spawn = MagicMock(return_value=True)
    service._spawn_terminal_for_session = spawn  # type: ignore[method-assign]

    assert service.attach_pane("%7", "bash old.sh", "Web") is None

    spawn.assert_not_called()


class _Launcher:
    """A terminal launcher that records what it is asked to open."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.spawned: list[list[str]] = []

    def spawn(self, argv: list[str], **kwargs: object) -> int:
        self.spawned.append(argv)
        if self.error is not None:
            raise self.error
        return 1


_NO_TERMINAL = ("none found", "only the local shell", "the terminal fails", "nothing attaches")


def _leave_no_terminal(
    case: str, backend: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> list[_Launcher]:
    """Set up one way of no terminal opening; return the launchers that could record."""
    launcher = _Launcher(OSError("cannot run") if case == "the terminal fails" else None)
    found: list[Any] = {
        "none found": [],
        "only the local shell": [terminal_launcher.LocalShellLauncher()],
    }.get(case, [launcher])
    monkeypatch.setattr(terminal_launcher, "discover_launchers", lambda: found)
    backend.attach_argv.return_value = (
        [] if case == "nothing attaches" else ["tmux", "attach-session"]
    )
    return [launcher]


def _detached() -> list[Session]:
    return [Session(id="$0", name="cpsm-web", attached=False, created_at=datetime.now(tz=UTC))]


@pytest.mark.parametrize("case", _NO_TERMINAL)
def test_attach_pane_raises_when_the_real_spawn_opens_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    service, backend = _service(tmp_path, _pane("%7", "vim"))
    backend.list_sessions.return_value = _detached()
    (launcher,) = _leave_no_terminal(case, backend, monkeypatch)

    with pytest.raises(RuntimeError, match="No terminal could be opened"):
        service.attach_pane("%7", "vim", "Web")

    if case == "nothing attaches":
        assert launcher.spawned == []


@pytest.mark.parametrize("case", _NO_TERMINAL)
def test_launch_of_a_running_connection_warns_when_no_terminal_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    command = "bash launchers/cpsm-launcher-web-abcdef12.sh"
    service, backend = _service(tmp_path, _pane("%7", command))
    backend.list_sessions.return_value = _detached()
    _leave_no_terminal(case, backend, monkeypatch)

    result = service.launch(MagicMock(groups=[]), "web")

    assert result.success and result.already_running, result
    assert result.errors == []
    assert result.warnings == [
        "'web' is already running.",
        "Session 'cpsm-web' is running, but no terminal could be opened.",
    ]


def test_launch_prefers_the_connections_own_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = "bash launchers/cpsm-launcher-web-abcdef12.sh"
    # Neither the first pane listed nor the last is the one in its own session.
    others = ["cpsm-group-g-mon-0", "cpsm-group-h-mon-0"]
    before, after = (
        replace(_pane(f"%{i}", command), session=name) for i, name in enumerate(others)
    )
    service, backend = _service(tmp_path, before, _pane("%7", command), after)
    backend.list_sessions.return_value = [
        *(replace(_detached()[0], id=f"${i + 1}", name=name) for i, name in enumerate(others)),
        *_detached(),
    ]
    launcher = _Launcher()
    monkeypatch.setattr(terminal_launcher, "discover_launchers", lambda: [launcher])
    backend.attach_argv.return_value = ["tmux", "attach-session"]

    result = service.launch(MagicMock(groups=[]), "web")

    assert result.success and result.already_running, result
    assert result.session_name == "cpsm-web"
    backend.attach_argv.assert_called_once_with("cpsm-web")
    assert len(launcher.spawned) == 1
