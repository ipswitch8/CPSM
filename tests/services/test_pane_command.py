# -*- coding: utf-8 -*-
"""Every pane launch is ``bash <quoted tmpfile>`` handed to ``respawn-pane``.

Covers the LayoutController drop paths, the placeholder sites, the
SessionService launch sites, custom templates and the command handed to
ReconnectWorker.  The tmpfile directory is redirected through
``tempfile.tempdir`` to a name containing a space and shell metacharacters,
so an unquoted path cannot pass.
"""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cpsm.controllers.layout_controller import LayoutController
from cpsm.data.schema import (
    CpsmDocument,
    CustomConnection,
    GeometryPct,
    Group,
    LaunchTemplate,
    LocalShellConnection,
    Monitor,
    Pane,
    ScreenLayout,
    Settings,
    Viewport,
)
from cpsm.platform.base import MultiplexerBackend
from cpsm.services.layout_service import LayoutService
from cpsm.services.session_service import SessionService, _extract_cpsm_conn_id
from cpsm.services.template_service import TemplateService

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell quoting")

_SCRIPT = "#!/bin/bash\nprintf 'ran' > \"$CPSM_TEST_MARKER\"\n"
_PLACEHOLDER = "#!/bin/bash\n# placeholder\nprintf 'ph' > \"$CPSM_TEST_MARKER\"\n"
_AWKWARD_DIR = "tmp dir $HOME 'q' ;&"


@pytest.fixture
def awkward_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / _AWKWARD_DIR
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _launch_path(command: str) -> Path:
    """Assert *command* is exactly ``bash <quoted path>`` and return the path."""
    argv = shlex.split(command)
    assert len(argv) == 2, f"expected 'bash <path>', got {command!r}"
    assert argv[0] == "bash"
    assert command == f"bash {shlex.quote(argv[1])}"
    return Path(argv[1])


def _assert_launches(command: str, script: str, label: str, directory: Path) -> None:
    path = _launch_path(command)
    assert path.parent == directory
    assert path.name.startswith(f"cpsm-launcher-{label}-")
    assert path.read_text(encoding="utf-8") == script
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o700


def _run_command(command: str, tmp_path: Path) -> str:
    """Run *command* the way tmux does (``sh -c``) and return the marker."""
    marker = tmp_path / f"marker-{uuid.uuid4().hex}"
    subprocess.run(
        ["sh", "-c", command],
        check=True,
        timeout=30,
        env={**os.environ, "CPSM_TEST_MARKER": str(marker)},
    )
    return marker.read_text(encoding="utf-8")


def _viewport(*conn_ids: str | None) -> Viewport:
    return Viewport(
        id="vp-1",
        geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
        panes=[Pane(connection_id=cid) for cid in conn_ids],
    )


def _screen_layout(vp: Viewport) -> ScreenLayout:
    return ScreenLayout(id="ly-1", name="L", monitors=[Monitor(viewports=[vp])])


def _backend() -> MagicMock:
    backend = MagicMock(spec=MultiplexerBackend)
    backend.split_pane.return_value = MagicMock(id="%9")
    backend.capture_layout.return_value = "tiled"
    backend.list_sessions.return_value = []
    return backend


def _templates() -> MagicMock:
    templates = MagicMock(spec=TemplateService)
    templates.render.return_value = _SCRIPT
    templates.render_placeholder.return_value = _PLACEHOLDER
    return templates


def _controller(
    backend: MagicMock,
    *,
    vp: Viewport,
    empty: bool,
    templates: object | None = None,
    doc: CpsmDocument | None = None,
    conn: object | None = None,
    layout_service: object | None = None,
) -> LayoutController:
    config = MagicMock()
    config.find_connection.return_value = conn or MagicMock(launch_profile="local-shell")
    if layout_service is None:
        layout_service = MagicMock()
        layout_service.apply_change.side_effect = lambda d, lay, v, **kw: lay
    ctrl = LayoutController(
        config=config,
        layout=layout_service,
        session=MagicMock(),
        backend=backend,
        templates=templates or _templates(),
    )
    ctrl.set_document(doc or CpsmDocument())
    ctrl.set_screen_layout(_screen_layout(vp))
    ctrl._pane_is_empty = lambda pid, v: empty  # type: ignore[method-assign]
    ctrl._find_viewport_for_pane = lambda pid: vp  # type: ignore[method-assign]
    return ctrl


def _only_respawn(backend: MagicMock) -> tuple[str, str]:
    """Return (target, command) of the single respawn; send_keys must be unused."""
    backend.send_keys.assert_not_called()
    backend.respawn_pane.assert_called_once()
    call = backend.respawn_pane.call_args
    assert call.kwargs.get("kill_existing", True) is True
    target, command = call.args[:2]
    return target, command


# ---------------------------------------------------------------------------
# LayoutController drop paths
# ---------------------------------------------------------------------------


class TestDropPaths:
    def test_drop_on_empty_slot(self, awkward_tmp: Path) -> None:
        backend = _backend()
        ctrl = _controller(backend, vp=_viewport(None), empty=True)

        ctrl.on_drop_connection("web01", "%1", "center", 0)

        target, command = _only_respawn(backend)
        assert target == "%1"
        backend.split_pane.assert_not_called()
        _assert_launches(command, _SCRIPT, "web01", awkward_tmp)

    def test_drop_replace(self, awkward_tmp: Path) -> None:
        backend = _backend()
        ctrl = _controller(backend, vp=_viewport("other"), empty=False)
        ctrl._ask_disambiguation = lambda c, p: "replace"  # type: ignore[method-assign]

        ctrl.on_drop_connection("web01", "%1", "center", 0)

        target, command = _only_respawn(backend)
        assert target == "%1"
        backend.split_pane.assert_not_called()
        _assert_launches(command, _SCRIPT, "web01", awkward_tmp)

    @pytest.mark.parametrize(("choice", "direction"), [("split-right", "h"), ("split-below", "v")])
    def test_drop_split_choice(self, awkward_tmp: Path, choice: str, direction: str) -> None:
        backend = _backend()
        ctrl = _controller(backend, vp=_viewport("other"), empty=False)
        ctrl._ask_disambiguation = lambda c, p: choice  # type: ignore[method-assign]

        ctrl.on_drop_connection("web01", "%1", "center", 0)

        backend.split_pane.assert_called_once_with("%1", direction, before=False)
        target, command = _only_respawn(backend)
        assert target == "%9"
        _assert_launches(command, _SCRIPT, "web01", awkward_tmp)

    @pytest.mark.parametrize(
        ("zone", "direction", "before"),
        [("top", "v", True), ("bottom", "v", False), ("left", "h", True), ("right", "h", False)],
    )
    def test_drop_on_edge(self, awkward_tmp: Path, zone: str, direction: str, before: bool) -> None:
        backend = _backend()
        ctrl = _controller(backend, vp=_viewport("other"), empty=False)

        ctrl.on_drop_connection("web01", "%1", zone, 0)

        backend.split_pane.assert_called_once_with("%1", direction, before=before)
        target, command = _only_respawn(backend)
        assert target == "%9"
        _assert_launches(command, _SCRIPT, "web01", awkward_tmp)

    def test_cancelled_drop_leaves_no_tmpfile(self, awkward_tmp: Path) -> None:
        backend = _backend()
        ctrl = _controller(backend, vp=_viewport("other"), empty=False)
        ctrl._ask_disambiguation = lambda c, p: "cancel"  # type: ignore[method-assign]

        ctrl.on_drop_connection("web01", "%1", "center", 0)

        backend.respawn_pane.assert_not_called()
        backend.send_keys.assert_not_called()
        backend.split_pane.assert_not_called()
        assert list(awkward_tmp.iterdir()) == []

    @pytest.mark.parametrize(
        ("zone", "choice"),
        [("right", None), ("center", "split-right"), ("center", "split-below")],
    )
    def test_tmpfile_failure_does_not_split(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zone: str, choice: str | None
    ) -> None:
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
        backend = _backend()
        ctrl = _controller(backend, vp=_viewport("other"), empty=False)

        ctrl._ask_disambiguation = lambda c, p: choice  # type: ignore[method-assign]

        with pytest.raises(OSError):
            ctrl.on_drop_connection("web01", "%1", zone, 0)

        backend.split_pane.assert_not_called()


# ---------------------------------------------------------------------------
# Placeholder sites
# ---------------------------------------------------------------------------


class TestPlaceholders:
    def test_same_window_edge_drag(self, awkward_tmp: Path) -> None:
        backend = _backend()
        ctrl = _controller(backend, vp=_viewport("aaa", "bbb"), empty=False)
        backend.list_panes_available.return_value = [MagicMock(id="%1", dead=True)]

        ctrl.on_drop_pane("%1", "%2", "right", 0)

        target, command = _only_respawn(backend)
        assert target == "%1"
        _assert_launches(command, _PLACEHOLDER, "placeholder-vp-1", awkward_tmp)

    def test_remove_pane_preserving_geometry(self, awkward_tmp: Path) -> None:
        backend = _backend()
        ctrl = _controller(
            backend,
            vp=_viewport("aaa"),
            empty=False,
            layout_service=LayoutService(backend),
        )

        ctrl.on_remove_pane("%1")

        target, command = _only_respawn(backend)
        assert target == "%1"
        _assert_launches(command, _PLACEHOLDER, "placeholder-vp-1", awkward_tmp)

    def test_remove_pane_falls_back_to_bash_when_write_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
        backend = _backend()
        ctrl = _controller(
            backend,
            vp=_viewport("aaa"),
            empty=False,
            layout_service=LayoutService(backend),
        )

        ctrl.on_remove_pane("%1")

        backend.respawn_pane.assert_called_once_with("%1", "bash")
        assert ctrl.is_dirty

    def test_remove_pane_killing_writes_no_tmpfile(self, awkward_tmp: Path) -> None:
        backend = _backend()
        ctrl = _controller(
            backend,
            vp=_viewport("aaa"),
            empty=False,
            doc=CpsmDocument(settings=Settings(layout_preserve_on_remove=False)),
            layout_service=LayoutService(backend),
        )

        ctrl.on_remove_pane("%1")

        backend.kill_pane.assert_called_once_with("%1")
        backend.respawn_pane.assert_not_called()
        assert list(awkward_tmp.iterdir()) == []


# ---------------------------------------------------------------------------
# SessionService sites
# ---------------------------------------------------------------------------


def _session_service(
    conn: object | None, backend: MagicMock, templates: object, tmp_dir: Path | None = None
) -> SessionService:
    config = MagicMock()
    config.find_connection.return_value = conn
    return SessionService(config, backend, templates, MagicMock(), launcher_tmp_dir=tmp_dir)


def _local_conn() -> LocalShellConnection:
    return LocalShellConnection(id="shell1", launch_profile="local-shell", project_folder="/tmp")


class TestSessionServiceSites:
    def test_launch_runs_the_intended_file(self, awkward_tmp: Path, tmp_path: Path) -> None:
        backend = _backend()
        svc = _session_service(_local_conn(), backend, _templates(), tmp_dir=awkward_tmp)

        result = svc.launch(CpsmDocument(), "shell1", existing_pane="%1")

        assert result.success, result.errors
        _target, command = _only_respawn(backend)
        # Execute first: an unquoted path fails here, on behaviour.
        assert _run_command(command, tmp_path) == "ran"
        _assert_launches(command, _SCRIPT, "shell1", awkward_tmp)

    def test_reconcile_respawn_launcher(self, awkward_tmp: Path) -> None:
        backend = _backend()
        svc = _session_service(_local_conn(), backend, _templates())
        results: list = []
        warnings: list[str] = []

        svc._respawn_layout_pane(
            CpsmDocument(),
            "s",
            _viewport("shell1"),
            Pane(connection_id="shell1"),
            "%1",
            results,
            warnings,
        )

        assert not warnings
        _target, command = _only_respawn(backend)
        _assert_launches(command, _SCRIPT, "shell1", awkward_tmp)

    def test_reconcile_respawn_placeholder(self, awkward_tmp: Path) -> None:
        backend = _backend()
        svc = _session_service(None, backend, _templates())
        warnings: list[str] = []

        svc._respawn_layout_pane(
            CpsmDocument(), "s", _viewport(None), Pane(connection_id=None), "%1", [], warnings
        )

        assert not warnings
        _target, command = _only_respawn(backend)
        _assert_launches(command, _PLACEHOLDER, "placeholder-vp-1", awkward_tmp)

    @pytest.mark.parametrize(
        ("conn_id", "script", "label"),
        [("shell1", _SCRIPT, "shell1"), (None, _PLACEHOLDER, "placeholder-vp-1")],
    )
    def test_fresh_layout_launch(
        self, awkward_tmp: Path, conn_id: str | None, script: str, label: str
    ) -> None:
        backend = _backend()
        backend.list_panes.return_value = [MagicMock(pane_index=0, start_command="", session="")]
        # A layout with only empty slots still needs one member to be launchable.
        group = Group(id="grp", name="G", members=["shell1"], default_layout_id="ly-1")
        doc = CpsmDocument(
            connections=[_local_conn()],
            groups=[group],
            screen_layouts=[_screen_layout(_viewport(conn_id))],
        )
        config = MagicMock()
        config.find_group.return_value = group
        config.find_layout.return_value = doc.screen_layouts[0]
        config.find_connection.return_value = doc.connections[0]
        svc = SessionService(config, backend, _templates(), MagicMock())
        svc._spawn_terminal_for_session = MagicMock()  # type: ignore[method-assign]

        svc.launch_group(doc, "grp")

        _target, command = _only_respawn(backend)
        _assert_launches(command, script, label, awkward_tmp)


# ---------------------------------------------------------------------------
# Custom templates
# ---------------------------------------------------------------------------

# Arbitrary user bash: quoting, expansions, a heredoc, no trailing newline.
_CUSTOM_BASH = (
    "set -u\n"
    "msg='it'\\''s \"quoted\" $(not run) `nor this`'\n"
    "cat > \"$CPSM_TEST_MARKER\" <<'EOF'\n"
    "${HOME} $1 \\n ; & | unicode: é ✓\n"
    "EOF"
)


def _custom_setup() -> tuple[CustomConnection, CpsmDocument]:
    conn = CustomConnection(id="mine", launch_profile="custom", custom_template_id="tpl")
    doc = CpsmDocument(
        connections=[conn],
        launch_templates=[LaunchTemplate(id="tpl", bash=_CUSTOM_BASH)],
    )
    return conn, doc


class TestCustomTemplatePassthrough:
    def test_drop_and_launch_keep_text_unchanged(self, awkward_tmp: Path, tmp_path: Path) -> None:
        conn, doc = _custom_setup()

        dropped = _backend()
        _controller(
            dropped,
            vp=_viewport("other"),
            empty=False,
            templates=TemplateService(),
            doc=doc,
            conn=conn,
        ).on_drop_connection("mine", "%1", "right", 0)

        launched = _backend()
        result = _session_service(conn, launched, TemplateService()).launch(
            doc, "mine", existing_pane="%1"
        )
        assert result.success, result.errors

        for backend in (dropped, launched):
            _target, command = _only_respawn(backend)
            _assert_launches(command, _CUSTOM_BASH, "mine", awkward_tmp)
            assert _run_command(command, tmp_path) == "${HOME} $1 \\n ; & | unicode: é ✓\n"


# ---------------------------------------------------------------------------
# ReconnectWorker
# ---------------------------------------------------------------------------


def test_reconnect_worker_respawns_with_helper_command(awkward_tmp: Path) -> None:
    from cpsm.services.pane_command import build_pane_command
    from cpsm.workers.reconnect_worker import ReconnectWorker

    command = build_pane_command(_SCRIPT, "web01")
    backend = _backend()
    backend.list_panes.return_value = [MagicMock(id="%1", dead=False)]

    ReconnectWorker(
        backend,
        connection_id="web01",
        pane_id="%1",
        launcher_command=command,
        backoff_ms=[1],
        max_attempts=1,
    ).run()

    backend.respawn_pane.assert_called_once_with(target="%1", command=command, kill_existing=True)
    _assert_launches(command, _SCRIPT, "web01", awkward_tmp)


# ---------------------------------------------------------------------------
# Real tmux, private socket
# ---------------------------------------------------------------------------


@pytest.fixture
def private_tmux(monkeypatch: pytest.MonkeyPatch) -> Iterator[object]:
    """A TmuxBackend bound to its own server; only that server is killed."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")
    from cpsm.platform.tmux_backend import TmuxBackend

    # Short path: unix socket names are limited to about 100 bytes.
    home = Path(tempfile.mkdtemp(prefix="cpsm-pc-", dir="/tmp"))
    socket = home / "s"
    monkeypatch.setenv("HOME", str(home))  # no user tmux.conf
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.delenv("TMUX", raising=False)
    try:
        yield TmuxBackend(socket_path=socket)
    finally:
        subprocess.run(["tmux", "-S", str(socket), "kill-server"], check=False, capture_output=True)
        shutil.rmtree(home, ignore_errors=True)


@pytest.mark.integration
@pytest.mark.parametrize(("zone", "choice"), [("right", None), ("center", "split-below")])
def test_drag_drop_pane_is_recognised_as_cpsm_owned(
    private_tmux: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    zone: str,
    choice: str | None,
) -> None:
    directory = tmp_path / _AWKWARD_DIR
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    marker = tmp_path / "marker"
    backend = private_tmux
    backend.new_session("cpsm-test", width=200, height=50, detached=True)  # type: ignore[attr-defined]
    first = backend.list_panes("cpsm-test")[0]  # type: ignore[attr-defined]

    templates = _templates()
    templates.render.return_value = (
        f"#!/bin/bash\nprintf 'ran' > {shlex.quote(str(marker))}\nexec sleep 60\n"
    )
    ctrl = _controller(
        backend,  # type: ignore[arg-type]
        vp=_viewport("other"),
        empty=False,
        templates=templates,
    )
    ctrl._ask_disambiguation = lambda c, p: choice  # type: ignore[method-assign]

    ctrl.on_drop_connection("web-01", first.id, zone, 0)

    deadline = time.monotonic() + 15
    while not (marker.exists() and marker.read_text() == "ran"):
        assert time.monotonic() < deadline, "dropped launcher never ran"
        time.sleep(0.05)
    owned = {
        p.id: _extract_cpsm_conn_id(p.start_command)
        for p in backend.list_panes("cpsm-test")  # type: ignore[attr-defined]
    }
    assert len(owned) == 2
    assert owned.pop(first.id) is None
    assert list(owned.values()) == ["web-01"]


class TestWriteFailure:
    """A failed write leaves no half-written launcher and reports the real error."""

    def test_chmod_error_removes_the_file_and_propagates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cpsm.services import pane_command

        def _fail(path: str, mode: int) -> None:
            raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(pane_command.os, "chmod", _fail)

        with pytest.raises(PermissionError):
            pane_command.build_pane_command("echo hi\n", "web01", tmp_path)

        assert list(tmp_path.iterdir()) == []

    def test_write_error_removes_partial_file_and_propagates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cpsm.services import pane_command

        real_fdopen = os.fdopen

        class _FailingFile:
            def __init__(self, fd: int) -> None:
                self._fh = real_fdopen(fd, "w", encoding="utf-8")

            def __enter__(self) -> _FailingFile:
                return self

            def __exit__(self, *exc: object) -> None:
                self._fh.close()

            def write(self, _text: str) -> int:
                raise OSError(28, "No space left on device")

        monkeypatch.setattr(pane_command.os, "fdopen", lambda fd, *a, **k: _FailingFile(fd))

        with pytest.raises(OSError) as excinfo:
            pane_command.build_pane_command("echo hi\n", "web01", tmp_path)

        assert excinfo.value.errno == 28
        assert list(tmp_path.iterdir()) == []

    def test_fdopen_error_closes_and_removes_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cpsm.services import pane_command

        descriptors: list[int] = []

        def _fail(fd: int, *args: object, **kwargs: object) -> None:
            descriptors.append(fd)
            raise OSError(24, "Too many open files")

        monkeypatch.setattr(pane_command.os, "fdopen", _fail)

        with pytest.raises(OSError) as excinfo:
            pane_command.build_pane_command("echo hi\n", "web01", tmp_path)
        monkeypatch.undo()

        assert excinfo.value.errno == 24
        assert list(tmp_path.iterdir()) == []
        with pytest.raises(OSError):
            os.fstat(descriptors[0])


# ---------------------------------------------------------------------------
# win32 command form
# ---------------------------------------------------------------------------


def test_win32_command_leaves_the_path_unquoted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cpsm.services import pane_command

    directory = tmp_path / "Temp Files"  # POSIX quoting would be visible
    monkeypatch.setattr(pane_command, "sys", SimpleNamespace(platform="win32"))

    command = pane_command.build_pane_command(_SCRIPT, "web01", directory)

    (path,) = directory.iterdir()
    assert command == f"bash {path}"


def test_split_pane_command_keeps_windows_backslashes(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests import pane_command_utils

    monkeypatch.setattr(pane_command_utils, "sys", SimpleNamespace(platform="win32"))
    path = r"C:\Users\Jo Bloggs\AppData\Local\Temp\cpsm-launcher-web01-abc123.sh"

    assert pane_command_utils.split_pane_command(f"bash {path}") == ("bash", path)
