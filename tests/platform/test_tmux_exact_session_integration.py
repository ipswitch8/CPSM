# -*- coding: utf-8 -*-
"""Session targets against real tmux on a private socket.

tmux resolves a bare session name by prefix, so with only ``cpsm-web01``
running, ``cpsm-web`` reaches it.  Every test here starts in that state.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cpsm.data.schema import CpsmDocument, LocalShellConnection
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.session_service import SessionService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not found on PATH"),
]

_SHORT = "cpsm-web"
_LONG = "cpsm-web01"


@pytest.fixture
def backend(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TmuxBackend]:
    home = tmp_path_factory.mktemp("t")
    socket = home / "s"
    monkeypatch.setenv("HOME", str(home))  # no user tmux.conf
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.delenv("TMUX", raising=False)
    try:
        yield TmuxBackend(socket_path=socket)
    finally:
        subprocess.run(["tmux", "-S", str(socket), "kill-server"], check=False, capture_output=True)


def _state(backend: TmuxBackend) -> list[tuple[str, str, int | None, str]]:
    """Everything a stray command could change: panes, their processes, options."""
    options = backend._run(["show-options", "-w", "-t", f"={_LONG}:0"]).stdout
    return [(p.session, p.id, p.pid, options) for p in backend.list_panes(None)]


def _service(backend: TmuxBackend, tmp_path: Path, *ids: str) -> SessionService:
    conns = {
        i: LocalShellConnection(id=i, launch_profile="local-shell", project_folder="work")
        for i in ids
    }
    config = MagicMock()
    config.find_connection.side_effect = lambda doc, cid: conns[cid]
    templates = MagicMock()
    templates.render.return_value = "#!/bin/bash\nexec sleep 120\n"
    service = SessionService(config, backend, templates, MagicMock(), launcher_tmp_dir=tmp_path)
    service._spawn_terminal_for_session = MagicMock()  # type: ignore[method-assign]
    return service


def test_killing_a_missing_session_fails_and_spares_the_longer_name(
    backend: TmuxBackend, tmp_path: Path
) -> None:
    backend.new_session(_LONG, width=200, height=50)

    assert _service(backend, tmp_path).kill_session(_SHORT) is False

    assert [s.name for s in backend.list_sessions()] == [_LONG]


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda b: b.list_windows(_SHORT), id="list_windows"),
        pytest.param(lambda b: b.list_panes(_SHORT), id="list_panes-session"),
        pytest.param(lambda b: b.list_panes(f"{_SHORT}:0"), id="list_panes-window"),
        pytest.param(lambda b: b.new_window(_SHORT), id="new_window"),
        pytest.param(
            lambda b: b.set_window_option(f"{_SHORT}:0", "remain-on-exit", "on"),
            id="set_window_option",
        ),
        pytest.param(lambda b: b.split_pane(f"{_SHORT}:0", "h"), id="split_pane"),
        pytest.param(lambda b: b.respawn_pane(f"{_SHORT}:0", "sleep 60"), id="respawn_pane"),
        pytest.param(lambda b: b.send_keys(f"{_SHORT}:0", "x"), id="send_keys"),
        pytest.param(lambda b: b.kill_window(f"{_SHORT}:0"), id="kill_window"),
    ],
)
def test_commands_on_a_missing_session_fail_and_change_nothing(
    backend: TmuxBackend, call: Callable[[TmuxBackend], object]
) -> None:
    backend.new_session(_LONG, width=200, height=50)
    before = _state(backend)

    with pytest.raises(subprocess.CalledProcessError):
        call(backend)

    assert _state(backend) == before


def test_attaching_to_a_missing_session_cannot_find_it(backend: TmuxBackend) -> None:
    backend.new_session(_LONG, width=200, height=50)

    with pytest.raises(subprocess.CalledProcessError) as failure:
        backend.attach_session(_SHORT)

    # Without a tty a found session fails too, but with "not a terminal".
    assert "can't find session" in failure.value.stderr


def test_exact_targets_still_reach_an_existing_session(backend: TmuxBackend) -> None:
    backend.new_session(_LONG, width=200, height=50)
    backend.set_window_option(f"{_LONG}:0", "remain-on-exit", "on")
    first = backend.list_panes(_LONG)[0].id
    second = backend.split_pane(f"{_LONG}:0", "h").id
    window = backend.new_window(_LONG, name="extra")
    backend.move_pane(second, f"{_LONG}:{window.index}")
    backend.respawn_pane(f"{_LONG}:0.0", "sleep 60")

    assert [w.index for w in backend.list_windows(_LONG)] == [0, window.index]
    assert [p.id for p in backend.list_panes(f"{_LONG}:0")] == [first]
    assert second in [p.id for p in backend.list_panes(f"{_LONG}:{window.index}")]
    assert backend.capture_layout(f"{_LONG}:0")
    backend.kill_session(_LONG)
    assert backend.list_sessions() == []


def test_launch_is_not_already_running_because_of_a_longer_name(
    backend: TmuxBackend, tmp_path: Path
) -> None:
    service = _service(backend, tmp_path, "web", "web01")
    assert service.launch(CpsmDocument(), "web01").success
    (other,) = backend.list_panes(None)

    result = service.launch(CpsmDocument(), "web")

    assert result.success, result.errors
    assert not result.already_running
    panes = {p.session: p for p in backend.list_panes(None)}
    assert set(panes) == {_SHORT, _LONG}
    assert panes[_LONG].pid == other.pid


def test_capture_layout_of_a_missing_window_fails(backend: TmuxBackend) -> None:
    """display-message would answer with the active window's layout."""
    backend.new_session(_LONG, width=200, height=50)

    with pytest.raises(subprocess.CalledProcessError):
        backend.capture_layout(f"{_LONG}:7")
    assert backend.capture_layout(f"{_LONG}:0")
