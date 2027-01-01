# -*- coding: utf-8 -*-
"""A launcher file is deleted when CPSM ends or replaces the pane running it.

Each test drives one of CPSM's paths against a real tmux server on a private
socket, then checks that the launcher files on disk are exactly those some
pane still names.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import Qt

from cpsm.controllers.layout_controller import LayoutController
from cpsm.data.schema import (
    CpsmDocument,
    GeometryPct,
    Group,
    LocalShellConnection,
    Monitor,
    Pane,
    Scene,
    ScreenLayout,
    Viewport,
)
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services import pane_command
from cpsm.services.layout_service import LayoutService
from cpsm.services.pane_command import build_pane_command
from cpsm.services.session_service import SessionService

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux"),
]

_RUNS = "exec sleep 600\n"
_IDS = ("web", "db", "api")
_SHIFT = Qt.KeyboardModifier.ShiftModifier.value


class Rig:
    def __init__(self, backend: TmuxBackend, directory: Path) -> None:
        self.backend = backend
        self.directory = directory
        self.templates = MagicMock()
        self.templates.render.return_value = _RUNS
        self.templates.render_placeholder.return_value = _RUNS

    def files(self) -> set[Path]:
        return set(self.directory.glob("cpsm-launcher-*"))

    def named(self) -> set[Path]:
        paths = (pane_command._launcher_of(p.start_command) for p in self.backend.list_panes(None))
        return {path for path in paths if path is not None}

    def command(self, label: str, script: str = _RUNS) -> str:
        return build_pane_command(script, label)

    def session(self, *labels: str) -> list[str]:
        """A session "cpsm-web" with one launcher pane per label; return the pane ids."""
        self.backend.new_session("cpsm-web", width=200, height=50)
        self.backend.set_window_option("cpsm-web:0", "remain-on-exit", "on")
        panes = [self.backend.list_panes("cpsm-web")[0].id]
        for _ in labels[1:]:
            panes.append(self.backend.split_pane(panes[-1], "h").id)
        for pane, label in zip(panes, labels, strict=True):
            self.backend.respawn_pane(pane, self.command(label))
        assert self.files() == self.named() and len(self.files()) == len(labels)
        return panes

    def file_of(self, pane_id: str) -> Path:
        (pane,) = [p for p in self.backend.list_panes(None) if p.id == pane_id]
        path = pane_command._launcher_of(pane.start_command)
        assert path is not None
        return path

    def wait_dead(self, pane_id: str) -> None:
        deadline = time.monotonic() + 15
        while not any(p.id == pane_id and p.dead for p in self.backend.list_panes(None)):
            assert time.monotonic() < deadline, "pane did not exit"
            time.sleep(0.05)


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    with tempfile.TemporaryDirectory(prefix="cpsm-t-") as root:
        directory = Path(root) / "launchers"
        directory.mkdir()
        socket = Path(root) / "s"
        monkeypatch.setattr(tempfile, "tempdir", str(directory))
        try:
            yield Rig(TmuxBackend(socket_path=socket), directory)
        finally:
            subprocess.run(["tmux", "-S", str(socket), "kill-server"], check=False)


def _viewport(vp_id: str, *ids: str | None) -> Viewport:
    return Viewport(
        id=vp_id,
        geometry_pct=GeometryPct(x=0, y=0, w=100, h=100),
        panes=[Pane(connection_id=i) for i in ids],
    )


def _document(*monitors: Viewport, preserve: bool = True) -> CpsmDocument:
    connections = [
        LocalShellConnection(id=i, launch_profile="local-shell", project_folder="work")
        for i in _IDS
    ]
    layout = ScreenLayout(
        id="lay", name="lay", monitors=[Monitor(viewports=[vp]) for vp in monitors]
    )
    group = Group(id="grp", name="grp", members=list(_IDS), default_layout_id="lay")
    doc = CpsmDocument(connections=connections, groups=[group], screen_layouts=[layout])
    doc.settings.layout_preserve_on_remove = preserve
    return doc


def _service(rig: Rig) -> SessionService:
    config = MagicMock()
    for kind, of in (("connection", "connections"), ("group", "groups")):
        getattr(config, f"find_{kind}").side_effect = lambda doc, key, of=of: next(
            (item for item in getattr(doc, of) if item.id == key), None
        )
    config.find_layout.side_effect = lambda doc, key: doc.screen_layouts[0]
    config.find_scene.side_effect = lambda doc, key: doc.scenes[0]
    service = SessionService(
        config, rig.backend, rig.templates, MagicMock(), launcher_tmp_dir=rig.directory
    )
    service._spawn_terminal_for_session = MagicMock()  # type: ignore[method-assign]
    return service


def _controller(rig: Rig, viewport: Viewport) -> LayoutController:
    doc = _document(viewport)
    controller = LayoutController(
        MagicMock(), LayoutService(rig.backend), MagicMock(), rig.backend, rig.templates
    )
    controller._config.find_connection.return_value = doc.connections[0]  # type: ignore[attr-defined]
    controller.set_document(doc)
    controller.set_screen_layout(doc.screen_layouts[0])
    controller._find_viewport_for_pane = lambda _id: viewport  # type: ignore[method-assign]
    controller._window_target = lambda _vp: "cpsm-web:0"  # type: ignore[method-assign]
    controller._window_of = lambda _vp, _id: "cpsm-web:0"  # type: ignore[method-assign]
    controller._apply_and_lock = MagicMock()  # type: ignore[method-assign]
    return controller


# ---------------------------------------------------------------------------
# The layout: remove a pane, drag one out, drop onto one
# ---------------------------------------------------------------------------


def _remove(rig: Rig, pane: str, command: str, *, preserve: bool) -> None:
    viewport = _viewport("vp", "web", "db")
    doc = _document(viewport, preserve=preserve)
    LayoutService(rig.backend).remove_pane(
        doc,
        doc.screen_layouts[0],
        viewport,
        0,
        window_target="cpsm-web:0",
        pane_target=pane,
        placeholder_command=command,
    )


def test_remove_from_layout_that_kills_the_pane(rig: Rig) -> None:
    first, _ = rig.session("web", "db")
    gone = rig.file_of(first)

    _remove(rig, first, "bash", preserve=False)

    assert not gone.exists()
    assert rig.files() == rig.named() and len(rig.files()) == 1


def test_remove_from_layout_that_respawns_a_placeholder(rig: Rig) -> None:
    first, _ = rig.session("web", "db")
    gone = rig.file_of(first)

    _remove(rig, first, rig.command("placeholder-vp"), preserve=True)

    assert not gone.exists()
    assert rig.files() == rig.named() and len(rig.files()) == 2


def test_respawning_the_same_launcher_keeps_its_file(rig: Rig) -> None:
    (pane,) = rig.session("web")
    (path,) = rig.files()
    (command,) = [p.start_command for p in rig.backend.list_panes(None)]
    same = f"bash {path}"
    assert pane_command._launcher_of(command) == path

    _remove(rig, pane, same, preserve=True)

    assert path.exists()


@pytest.mark.parametrize("modifiers, left", [(_SHIFT, 1), (0, 2)], ids=["shift-kills", "moves"])
def test_dragging_a_pane_out(rig: Rig, modifiers: int, left: int) -> None:
    first, _ = rig.session("web", "db")

    _controller(rig, _viewport("vp", "web")).on_drop_pane(first, "", "center", modifiers)

    assert rig.files() == rig.named() and len(rig.files()) == left


@pytest.mark.parametrize("empty", [True, False], ids=["empty-slot", "replace"])
def test_dropping_a_connection_over_a_launcher_pane(rig: Rig, empty: bool) -> None:
    (pane,) = rig.session("placeholder-vp" if empty else "db")
    gone = rig.file_of(pane)
    controller = _controller(rig, _viewport("vp", "db"))
    controller._pane_is_empty = lambda _id, _vp: empty  # type: ignore[method-assign]
    controller._ask_disambiguation = lambda _c, _p: "replace"  # type: ignore[method-assign]

    controller.on_drop_connection("web", pane, "center", 0)

    assert not gone.exists()
    assert rig.files() == rig.named() and len(rig.files()) == 1


def test_a_dead_pane_cleared_after_a_swap(rig: Rig) -> None:
    first, second = rig.session("web", "db")
    rig.backend.respawn_pane(first, rig.command("api", "exit 1\n"))
    rig.wait_dead(first)
    gone = rig.file_of(first)

    _controller(rig, _viewport("vp", "web", "db")).on_drop_pane(first, second, "left", 0)

    assert not gone.exists()


# ---------------------------------------------------------------------------
# Launch and reconnect
# ---------------------------------------------------------------------------


def test_launching_into_a_pane_that_runs_a_launcher(rig: Rig) -> None:
    (pane,) = rig.session("db")
    gone = rig.file_of(pane)

    assert (
        _service(rig).launch(_document(_viewport("vp", "web")), "web", existing_pane=pane).success
    )

    assert not gone.exists()
    assert rig.files() == rig.named() and len(rig.files()) == 1


@pytest.mark.parametrize("copies", [1, 2], ids=["respawn", "respawn-and-remove-copy"])
def test_reconnecting_in_place(rig: Rig, copies: int) -> None:
    rig.session(*["web"] * copies)
    before = rig.files()

    result = _service(rig).reconnect_in_place(_document(_viewport("vp", "web")), "web")

    assert result.success, result.errors
    assert not before & rig.files()
    assert rig.files() == rig.named() and len(rig.files()) == 1


# ---------------------------------------------------------------------------
# Group launch over what an earlier launch left
# ---------------------------------------------------------------------------


def _launch(rig: Rig, doc: CpsmDocument) -> None:
    result = _service(rig).launch_group(doc, "grp")
    assert result.success, (result.errors, result.warnings)


def _launched(rig: Rig, *monitors: Viewport) -> set[Path]:
    _launch(rig, _document(*monitors))
    assert rig.files() == rig.named()
    return rig.files()


@pytest.mark.parametrize(
    "second",
    [
        pytest.param([("web",), ("api",)], id="pane-taken-out"),
        pytest.param([("web", None), ("api",)], id="slot-emptied"),
        pytest.param([("web", "db"), ()], id="monitor-emptied"),
    ],
)
def test_a_group_launch_after_a_change(rig: Rig, second: list[tuple[str | None, ...]]) -> None:
    before = _launched(rig, _viewport("va", "web", "db"), _viewport("vb", "api"))

    _launch(
        rig, _document(*(_viewport(v, *ids) for v, ids in zip(("va", "vb"), second, strict=True)))
    )

    assert before - rig.files(), "nothing was discarded"
    assert rig.files() == rig.named()


def test_a_scene_launch_after_a_change(rig: Rig) -> None:
    def _scene(*monitors: Viewport) -> None:
        doc = _document(*monitors)
        doc.scenes = [Scene(id="scene", groups=["grp"])]
        result = _service(rig).launch_scene(doc, "scene")
        assert result.success, result

    _scene(_viewport("va", "web", "db"))
    before = rig.files()
    assert before == rig.named() and len(before) == 2

    _scene(_viewport("va", "web"))

    assert len(before - rig.files()) == 1
    assert rig.files() == rig.named()


def test_emptying_a_monitor_the_user_also_works_in(rig: Rig) -> None:
    _launched(rig, _viewport("va", "web"), _viewport("vb", "api"))
    (pane,) = rig.backend.list_panes("cpsm-group-grp-mon-1")
    gone = rig.file_of(pane.id)
    rig.backend.split_pane(pane.id, "h")  # the user's own shell

    _launch(rig, _document(_viewport("va", "web"), _viewport("vb")))

    assert not gone.exists()
    assert rig.files() == rig.named()


def test_a_group_launch_replaces_a_dead_pane(rig: Rig) -> None:
    rig.templates.render.return_value = "exit 1\n"
    _launched(rig, _viewport("va", "web"))
    (pane,) = rig.backend.list_panes("cpsm-group-grp-mon-0")
    rig.wait_dead(pane.id)
    gone = rig.file_of(pane.id)
    rig.templates.render.return_value = _RUNS

    _launch(rig, _document(_viewport("va", "web")))

    assert not gone.exists()
    assert rig.files() == rig.named() and len(rig.files()) == 1


def test_a_pane_a_group_launch_only_moves_keeps_its_file(rig: Rig) -> None:
    before = _launched(rig, _viewport("va", "web", "db"), _viewport("vb", "api"))
    (web,) = [p for p in rig.backend.list_panes(None) if "launcher-web-" in p.start_command]
    moved = rig.file_of(web.id)

    _launch(rig, _document(_viewport("va", "db"), _viewport("vb", "api", "web")))

    assert moved.exists() and rig.file_of(web.id) == moved
    assert before <= rig.files() and rig.files() == rig.named()
