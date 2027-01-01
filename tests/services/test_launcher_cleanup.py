# -*- coding: utf-8 -*-
"""Launcher files are deleted once CPSM has ended the only pane that names them."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cpsm.controllers.layout_controller import LayoutController
from cpsm.platform.base import PaneListingError
from cpsm.platform.itmux_backend import ItmuxBackend
from cpsm.platform.psmux_backend import PsmuxBackend
from cpsm.platform.routing_backend import RoutingTmuxBackend
from cpsm.platform.tmux_backend import _MARKER, TmuxBackend
from cpsm.services import pane_command
from cpsm.services.pane_command import build_pane_command, discard_launchers
from cpsm.services.session_service import SessionService
from cpsm.workers.status_poller import PaneState
from tests.tmux_cli import native


def _launcher(directory: Path, label: str = "web") -> tuple[Path, str]:
    """A launcher file and the start command tmux would report for it."""
    path = directory / f"cpsm-launcher-{label}-aaaaaaaa.sh"
    path.write_text("true\n", encoding="utf-8")
    return path, _as_tmux_reports(f"bash {shlex.quote(str(path))}")


def _as_tmux_reports(command: str) -> str:
    """Quoted, with the backslashes of a Windows path doubled, as tmux does."""
    escaped = command.replace("\\", "\\\\")
    return f'"{escaped}"'


def _pane(pane_id: str, session: str, command: str) -> SimpleNamespace:
    return SimpleNamespace(id=pane_id, session=session, start_command=command)


def _backend(*panes: SimpleNamespace) -> MagicMock:
    """A backend whose panes go away when they are killed."""
    live = list(panes)
    backend = MagicMock()
    backend.list_panes.side_effect = lambda _target=None: list(live)
    backend.list_sessions.side_effect = lambda: [p.session for p in live]

    def _kill_pane(pane_id: str) -> None:
        live[:] = [p for p in live if p.id != pane_id]

    def _kill_session(name: str) -> None:
        live[:] = [p for p in live if p.session != name]

    backend.list_panes_complete.side_effect = lambda: list(live)
    backend.kill_pane.side_effect = _kill_pane
    backend.kill_session.side_effect = _kill_session
    return backend


def _service(backend: object, tmp_dir: Path) -> SessionService:
    service = SessionService(
        MagicMock(), backend, MagicMock(), MagicMock(), launcher_tmp_dir=tmp_dir
    )
    service._is_legacy = lambda _target: False  # type: ignore[method-assign]
    return service


def test_stopping_a_session_deletes_its_launcher_files_only(tmp_path: Path) -> None:
    gone, gone_command = _launcher(tmp_path, "gone")
    kept, kept_command = _launcher(tmp_path, "kept")
    backend = _backend(
        _pane("%1", "cpsm-gone", gone_command), _pane("%2", "cpsm-kept", kept_command)
    )

    assert _service(backend, tmp_path).kill_session("cpsm-gone")

    assert not gone.exists() and kept.exists()


def test_a_session_that_is_not_stopped_keeps_its_file(tmp_path: Path) -> None:
    path, command = _launcher(tmp_path)
    backend = _backend(_pane("%1", "cpsm-web", command))
    backend.kill_session.side_effect = RuntimeError("no")

    assert not _service(backend, tmp_path).kill_session("cpsm-web")

    assert path.exists()


def test_reaping_a_dead_pane_deletes_its_launcher_file(tmp_path: Path) -> None:
    path, command = _launcher(tmp_path)
    backend = _backend(_pane("cpsm:%1", "cpsm-web", command))
    status = SimpleNamespace(
        session="cpsm-web",
        state=PaneState.DISCONNECTED_CLEAN,
        pane_id="cpsm:%1",
        start_command=command,
    )
    service = _service(backend, tmp_path)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "cpsm.services.session_service._DEDICATED_PANE_ID_RE",
            MagicMock(fullmatch=lambda _id: True),
        )
        assert service.cleanup_dead_panes([status]) == 1

    assert not path.exists()


def test_killing_a_pane_from_the_layout_deletes_its_launcher_file() -> None:
    path = Path(tempfile.gettempdir()) / "cpsm-launcher-web-bbbbbbbb.sh"
    path.write_text("true\n", encoding="utf-8")
    controller = LayoutController.__new__(LayoutController)
    controller._backend = _backend(_pane("%1", "cpsm-web", f"bash {shlex.quote(str(path))}"))
    controller._check_ready = lambda _slot: True  # type: ignore[method-assign]
    controller._find_viewport_for_pane = lambda _id: None  # type: ignore[method-assign]

    controller.on_kill_pane("%1")

    assert not path.exists()


def test_a_file_another_pane_names_is_kept(tmp_path: Path) -> None:
    path, command = _launcher(tmp_path)
    backend = _backend(_pane("%1", "cpsm-a", command), _pane("%2", "cpsm-b", command))

    assert _service(backend, tmp_path).kill_session("cpsm-a")

    assert path.exists()


def test_a_file_that_cannot_be_deleted_raises_nothing_and_stops_nothing(
    tmp_path: Path,
) -> None:
    """unlink fails for a file that is already gone; the rest are still deleted."""
    gone = [_launcher(tmp_path, label) for label in ("web", "db", "api", "log")]
    for path, _command in gone:
        path.unlink()
    there, command = _launcher(tmp_path, "there")

    discard_launchers(_backend(), [*(c for _p, c in gone), command], tmp_path)

    assert not there.exists()


def test_a_file_is_kept_when_the_panes_cannot_be_listed(tmp_path: Path) -> None:
    path, command = _launcher(tmp_path)
    backend = MagicMock()
    backend.list_panes_complete.side_effect = PaneListingError("no reply")

    discard_launchers(backend, [command], tmp_path)

    assert path.exists()


@pytest.mark.parametrize(
    "name, command",
    [
        ("cpsm-launcher-web-aaaaaaaa.sh", "vim {path}"),
        ("notes.sh", "bash {quoted}"),
        ("cpsm-launcher-web-aaaaaaaa.sh", "bash '{path}"),
    ],
    ids=["not-run-by-bash", "not-a-launcher", "unparsable"],
)
def test_only_a_launcher_command_names_a_file_to_delete(
    tmp_path: Path, name: str, command: str
) -> None:
    path = tmp_path / name
    path.write_text("", encoding="utf-8")

    discard_launchers(
        _backend(), [command.format(path=path, quoted=shlex.quote(str(path)))], tmp_path
    )

    assert path.exists()


def test_a_launcher_outside_the_launcher_directory_is_kept(tmp_path: Path) -> None:
    path, command = _launcher(tmp_path)

    discard_launchers(_backend(), [command], tmp_path / "launchers")

    assert path.exists()


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")
def test_stopping_a_real_session_deletes_its_launcher_file(tmp_path: Path) -> None:
    """With the command as real tmux reports it, spaces in the path and all."""
    directory = tmp_path / "with space"
    command = build_pane_command("exec sleep 600\n", "web", directory)
    (path,) = directory.iterdir()
    with tempfile.TemporaryDirectory(prefix="cpsm-t-") as sockets:
        socket = str(Path(sockets) / "s")
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        tmux = ["tmux", "-S", socket]
        subprocess.run(
            native([*tmux, "-f", os.devnull, "new-session", "-d", "-s", "cpsm-web", command]),
            check=True,
            env=env,
        )
        try:
            service = _service(TmuxBackend(socket_path=Path(socket)), directory)
            assert service.kill_session("cpsm-web")
        finally:
            subprocess.run([*tmux, "kill-server"], check=False, capture_output=True, env=env)

    assert not path.exists()


# Directory names that a shell would read as something else if left unquoted.
# All but the backslashes are legal on Windows, where those separate directories.
_AWKWARD_DIRS = {
    "space": "alice smith",
    "apostrophe": "alice's files",
    "dollar": "a$HOME ${x} $(id)",
    "backslashes": "a\\b\\\\c",
    "all": "Temp (x86) & more; 'q' $p\\\\#{r}",
}


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
@pytest.mark.parametrize("name", _AWKWARD_DIRS.values(), ids=_AWKWARD_DIRS)
def test_sh_hands_bash_the_exact_path_of_a_windows_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """tmux runs a pane command with ``sh -c``, MSYS2 and Cygwin tmux included."""
    monkeypatch.setattr(pane_command, "sys", SimpleNamespace(platform="win32"))
    directory = tmp_path / name
    command = build_pane_command("true\n", "web", directory)
    (path,) = directory.iterdir()
    # On stdin, so that no command line quoting comes between; a function
    # stands in for bash and prints its arguments.
    script = f"bash() {{ printf '<%s>' \"$@\"; }}\n{command}\n"

    done = subprocess.run(["sh"], input=script.encode("utf-8"), capture_output=True, check=True)

    assert done.stdout.decode("utf-8") == f"<{path}>"


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")
@pytest.mark.parametrize("name", _AWKWARD_DIRS.values(), ids=_AWKWARD_DIRS)
def test_a_real_tmux_runs_a_launcher_and_cpsm_reads_its_path_back(name: str) -> None:
    """The whole round: launch, what tmux then reports, and the deletion."""
    with tempfile.TemporaryDirectory(prefix="cpsm-t-") as root:
        directory = Path(root) / name
        command = build_pane_command(': > "$0.ran"\nexec sleep 600\n', "web", directory)
        (path,) = directory.iterdir()
        ran = path.with_name(path.name + ".ran")
        socket = Path(root) / "s"
        backend = TmuxBackend(socket_path=socket)
        try:
            backend.new_session("cpsm-web", 80, 24)
            (pane,) = backend.list_panes()
            backend.respawn_pane(pane.id, command)
            deadline = time.monotonic() + 15
            while not ran.exists():
                assert time.monotonic() < deadline, backend.capture_pane(pane.id)
                time.sleep(0.05)
            (pane,) = backend.list_panes()

            assert pane_command._launcher_of(pane.start_command) == path
            assert _service(backend, directory).kill_session("cpsm-web")
            assert not path.exists()
        finally:
            subprocess.run(["tmux", "-S", str(socket), "kill-server"], check=False)


@pytest.mark.parametrize("quote", ["", '"'], ids=["bare", "quoted"])
def test_the_backslashes_of_a_windows_path_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, quote: str
) -> None:
    monkeypatch.setattr(pane_command, "sys", SimpleNamespace(platform="win32"))
    directory = tmp_path / "Local\\Temp"  # one name here, two parts on Windows
    directory.mkdir(parents=True)
    path, _command = _launcher(directory)

    command = f"bash {shlex.quote(str(path))}"
    discard_launchers(_backend(), [_as_tmux_reports(command) if quote else command], directory)

    assert not path.exists()


# ---------------------------------------------------------------------------
# A listing that is not whole clears nothing
# ---------------------------------------------------------------------------


def _done(argv: list[str], stdout: str = "", code: int = 0, err: str = "") -> object:
    return subprocess.CompletedProcess(argv, code, stdout, err)


def _tmux_server(**replies: object) -> TmuxBackend:
    """A TmuxBackend whose commands get *replies*, by tmux command name."""

    def _run(argv: list[str], *, check: bool = True, **_kw: object) -> object:
        if "-V" in argv:
            return _done(argv, "tmux 3.4")
        command = next(a for a in argv if a in ("list-sessions", "list-panes"))
        reply = replies[command.replace("-", "_")]
        if isinstance(reply, str):
            return _done(argv, reply)
        if isinstance(reply, Exception):
            raise reply
        code, err = reply  # type: ignore[misc]
        if check:
            raise subprocess.CalledProcessError(code, argv, "", err)
        return _done(argv, "", code, err)

    runner = MagicMock()
    runner.run.side_effect = _run
    return TmuxBackend(socket_name="x", runner=runner, start_server=False)


_SESSION_ROW = f"$0|cpsm-new|0|0|{_MARKER}\n"
_NO_SERVER = (1, "no server running on /tmp/s")


@pytest.mark.parametrize(
    "legacy",
    [
        {"list_sessions": (1, "protocol version mismatch"), "list_panes": (1, "mismatch")},
        {"list_sessions": _SESSION_ROW, "list_panes": (1, "mismatch")},
        {"list_sessions": _SESSION_ROW, "list_panes": subprocess.TimeoutExpired("tmux", 5)},
    ],
    ids=["answers-with-errors", "panes-fail", "panes-time-out"],
)
def test_a_legacy_server_that_cannot_be_listed_keeps_the_file(
    tmp_path: Path, legacy: dict[str, object]
) -> None:
    path, command = _launcher(tmp_path)
    backend = RoutingTmuxBackend(
        _tmux_server(list_sessions=_SESSION_ROW, list_panes=""), [_tmux_server(**legacy)]
    )

    discard_launchers(backend, [command], tmp_path)

    assert path.exists()


def test_a_legacy_server_that_is_gone_does_not_keep_the_file(tmp_path: Path) -> None:
    path, command = _launcher(tmp_path)
    backend = RoutingTmuxBackend(
        _tmux_server(list_sessions=_SESSION_ROW, list_panes=""),
        [_tmux_server(list_sessions=_NO_SERVER, list_panes=_NO_SERVER)],
    )

    discard_launchers(backend, [command], tmp_path)

    assert not path.exists()


def test_the_dedicated_server_not_replying_keeps_the_file(tmp_path: Path) -> None:
    path, command = _launcher(tmp_path)
    backend = _tmux_server(list_sessions=(1, ""), list_panes=(1, ""))

    discard_launchers(backend, [command], tmp_path)

    assert path.exists()


@pytest.mark.parametrize(
    "reply", [("", 1), ("[]", 0), ("", 0)], ids=["listing-fails", "no-panes", "no-output"]
)
def test_psmux_keeps_the_file(tmp_path: Path, reply: tuple[str, int]) -> None:
    """It cannot say what a pane runs, whether or not its listing works."""
    path, command = _launcher(tmp_path)
    runner = MagicMock()
    runner.run.side_effect = lambda argv, **_kw: _done(argv, reply[0], reply[1])
    backend = PsmuxBackend(runner=runner)

    discard_launchers(backend, [command], tmp_path)

    assert path.exists()


@pytest.mark.integration
@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")
def test_the_itmux_backend_deletes_a_real_sessions_launcher_file(tmp_path: Path) -> None:
    """itmux is tmux, so the backend is driven against tmux here."""
    directory = tmp_path / "with space"
    command = build_pane_command("exec sleep 600\n", "web", directory)
    (path,) = directory.iterdir()
    with tempfile.TemporaryDirectory(prefix="cpsm-t-") as sockets:
        socket = str(Path(sockets) / "s")
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        tmux = ["tmux", "-S", socket]
        subprocess.run(
            native([*tmux, "-f", os.devnull, "new-session", "-d", "-s", "cpsm-web", command]),
            check=True,
            env=env,
        )
        try:
            backend = ItmuxBackend(socket_path=socket, itmux_binary="tmux")
            assert _service(backend, directory).kill_session("cpsm-web")
        finally:
            subprocess.run([*tmux, "kill-server"], check=False, capture_output=True, env=env)

    assert not path.exists()
