# -*- coding: utf-8 -*-
"""An operation that fails leaves no empty pane behind.

Each test drives one of CPSM's paths against a real tmux server on a private
socket, forces it to fail after tmux has made a pane, and counts the panes.
The failures are made by the runner: a reply cut short, as tmux 3.7+ can print
one, or a command refused.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from cpsm.controllers import layout_controller
from cpsm.controllers.layout_controller import LayoutController
from cpsm.data.schema import (
    CpsmDocument,
    GeometryPct,
    Group,
    LocalShellConnection,
    Monitor,
    Pane,
    ScreenLayout,
    Viewport,
)
from cpsm.platform.process_runner import ProcessRunner
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.session_service import LocalProfileLeakError, SessionService
from tests.tmux_cli import native

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux"),
]

_RUNS = "exec sleep 600\n"
_IDS = ("web", "db", "api")


class Faults(ProcessRunner):
    """A real runner that can cut a reply short or refuse a command."""

    def __init__(self) -> None:
        self.cut = ""  # a key of the formats below: its reply and re-queries
        self.refuse: set[str] = set()
        self.refuse_after = 0  # how many of a refused command go through first

    def run(self, argv, **kwargs):  # type: ignore[no-untyped-def]
        command = argv[3] if len(argv) > 3 else ""  # tmux -S <socket> <command>
        if command in self.refuse:
            if not self.refuse_after:
                raise subprocess.CalledProcessError(1, list(argv), "", "refused by the test")
            self.refuse_after -= 1
        result = super().run(argv, **kwargs)
        # The command's own reply, and each time its row is asked for again.
        formats = {
            "split-window": TmuxBackend._SPLIT_PANE_FMT,
            "new-window": TmuxBackend._NEW_WINDOW_FMT,
            "break-pane": TmuxBackend._NEW_WINDOW_FMT,
            "state": TmuxBackend._BARE_FMT,
        }
        if self.cut and formats[self.cut] in argv:
            result.stdout = result.stdout.split("|", 1)[0] + "|\n"
        return result


class Rig:
    def __init__(self, socket: Path, directory: Path) -> None:
        self.socket = socket
        self.directory = directory
        self.faults = Faults()
        self.backend = TmuxBackend(socket_path=socket, runner=self.faults)
        self.templates = MagicMock()
        self.templates.render.return_value = _RUNS
        self.templates.render_placeholder.return_value = _RUNS

    def tmux(self, *args: str) -> str:
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        argv = ["tmux", "-S", str(self.socket), *args]
        done = subprocess.run(
            native(argv), check=True, capture_output=True, text=True, env=env, timeout=30
        )
        return done.stdout.strip()

    def panes(self) -> list[str]:
        return sorted(p.id for p in self.backend.list_panes_complete())  # [] with no server

    def sessions(self) -> list[str]:
        return sorted(s.name for s in self.backend.list_sessions())

    def session(self, name: str = "cpsm-web") -> str:
        """A session with one pane running something; return the pane id."""
        self.tmux("-f", os.devnull, "new-session", "-d", "-s", name, "-x", "200", "-y", "50",
                  "sleep 600")  # fmt: skip
        return self.tmux("display-message", "-p", "-t", f"={name}:", "#{pane_id}")

    def service(self) -> SessionService:
        config = MagicMock()
        for kind, of in (("connection", "connections"), ("group", "groups")):
            getattr(config, f"find_{kind}").side_effect = lambda doc, key, of=of: next(
                (item for item in getattr(doc, of) if item.id == key), None
            )
        config.find_layout.side_effect = lambda doc, key: doc.screen_layouts[0]
        service = SessionService(
            config, self.backend, self.templates, MagicMock(), launcher_tmp_dir=self.directory
        )
        service._spawn_terminal_for_session = MagicMock()  # type: ignore[method-assign]
        return service


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    # On Windows a server that is still exiting holds its socket open.
    with tempfile.TemporaryDirectory(prefix="cpsm-t-", ignore_cleanup_errors=True) as root:
        directory = Path(root) / "launchers"
        directory.mkdir()
        monkeypatch.setenv("HOME", root)  # no user tmux.conf or shell files
        monkeypatch.delenv("TMUX", raising=False)
        monkeypatch.setattr(tempfile, "tempdir", str(directory))
        rig = Rig(Path(root) / "s", directory)
        try:
            yield rig
        finally:
            subprocess.run(["tmux", "-S", str(rig.socket), "kill-server"], check=False)


def _viewport(vp_id: str, *ids: str | None) -> Viewport:
    return Viewport(
        id=vp_id,
        # Side by side: two viewports of one monitor may not overlap.
        geometry_pct=GeometryPct(x=50 if vp_id == "vb" else 0, y=0, w=50, h=100),
        panes=[Pane(connection_id=i) for i in ids],
    )


def _document(*viewports: Viewport) -> CpsmDocument:
    connections = [
        LocalShellConnection(id=i, launch_profile="local-shell", project_folder="work")
        for i in _IDS
    ]
    layout = ScreenLayout(id="lay", name="lay", monitors=[Monitor(viewports=list(viewports))])
    group = Group(id="grp", name="grp", members=list(_IDS), default_layout_id="lay")
    return CpsmDocument(connections=connections, groups=[group], screen_layouts=[layout])


# ---------------------------------------------------------------------------
# The backend: one test for a split, one for a new window
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("default_command", ["", "bash --norc"], ids=["shell", "default-command"])
@pytest.mark.parametrize("command", ["split-window", "new-window"])
def test_a_reply_that_stays_cut_leaves_no_pane(
    rig: Rig, command: str, default_command: str
) -> None:
    first = rig.session()
    if default_command:
        rig.tmux("set-option", "-g", "default-command", default_command)
    before = rig.panes()
    rig.faults.cut = command

    with pytest.raises(RuntimeError, match="format time limit"):
        if command == "split-window":
            rig.backend.split_pane(first, "h")
        else:
            rig.backend.new_window("cpsm-web")

    assert rig.panes() == before


def test_a_cut_reply_is_read_again(rig: Rig) -> None:
    rig.session()
    window = rig.backend.new_window("cpsm-web", name="more")
    assert window.pane_id in rig.panes()

    moved = rig.backend.break_pane(rig.backend.split_pane(window.pane_id, "h").id)

    assert moved.pane_id in rig.panes() and moved.id != window.id


@pytest.mark.parametrize(
    "given",
    [
        pytest.param(("send-keys", "sleep 600", "Enter"), id="typed-command"),
        pytest.param(("respawn-pane", "-k", "sleep 600"), id="respawned"),
        pytest.param(("send-keys", "exit", "Enter"), id="exited"),
    ],
)
def test_a_pane_used_since_is_left(
    rig: Rig, given: tuple[str, ...], caplog: pytest.LogCaptureFixture
) -> None:
    first = rig.session()
    rig.tmux("set-option", "-g", "remain-on-exit", "on")
    made = rig.backend.split_pane(first, "h").id
    rig.tmux(given[0], "-t", made, *given[1:])
    if given[0] == "send-keys":  # wait for the shell to have run it
        fmt, expected = (
            ("#{pane_dead}", "1") if given[1] == "exit" else ("#{pane_current_command}", "sleep")
        )
        deadline = time.monotonic() + 15
        while rig.tmux("display-message", "-p", "-t", made, fmt) != expected:
            assert time.monotonic() < deadline
            time.sleep(0.05)

    with caplog.at_level(logging.WARNING):
        assert rig.backend.remove_new_pane(made) is False

    assert made in rig.panes() and f"Left pane {made}" in caplog.text


def test_a_pane_whose_state_cannot_be_asked_is_left(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    made = rig.backend.split_pane(rig.session(), "h").id
    rig.faults.refuse = {"display-message"}

    with caplog.at_level(logging.WARNING):
        assert rig.backend.remove_new_pane(made) is False

    assert made in rig.panes() and f"Left pane {made}" in caplog.text


# ---------------------------------------------------------------------------
# Single launch
# ---------------------------------------------------------------------------


def _fails(rig: Rig, fault: str) -> None:
    if fault == "cut":
        rig.faults.cut = "split-window"
    else:
        rig.faults.refuse = {fault}


def _recovers(rig: Rig) -> None:
    rig.faults.cut, rig.faults.refuse = "", set()


@pytest.mark.parametrize("fault", ["cut", "respawn-pane"])
def test_a_failed_launch_into_a_session_leaves_no_pane(rig: Rig, fault: str) -> None:
    rig.session()
    service, doc = rig.service(), _document(_viewport("vp", "web"))
    before = rig.panes()
    _fails(rig, fault)

    for _ in range(2):
        assert not service.launch(doc, "web").success
        assert rig.panes() == before

    _recovers(rig)
    assert service.launch(doc, "web").success
    assert len(rig.panes()) == len(before) + 1


@pytest.mark.parametrize("fault", ["respawn-pane", "set-window-option", "list-panes"])
def test_a_failed_launch_of_its_own_session_leaves_none(rig: Rig, fault: str) -> None:
    rig.session("other")
    service, doc = rig.service(), _document(_viewport("vp", "web"))
    before = rig.panes()
    if fault == "list-panes":  # the search for a running copy lists first
        service._launch_target = MagicMock(  # type: ignore[method-assign]
            side_effect=subprocess.CalledProcessError(1, "list-panes")
        )
    else:
        _fails(rig, fault)

    assert not service.launch(doc, "web").success

    assert rig.panes() == before and rig.sessions() == ["other"]
    _recovers(rig)
    assert rig.service().launch(doc, "web").success
    assert len(rig.panes()) == len(before) + 1  # not split beside a left-over


# ---------------------------------------------------------------------------
# Group launch and reconcile
# ---------------------------------------------------------------------------

_MONITOR = "cpsm-group-grp-mon-0"
_TWO_WINDOWS = (_viewport("va", "web", "db"), _viewport("vb", "api"))


@pytest.mark.parametrize(
    "fault, after, panes",
    [
        pytest.param("respawn-pane", 0, 0, id="nothing-starts"),
        pytest.param("respawn-pane", 1, 1, id="split-not-started"),
        pytest.param("respawn-pane", 2, 2, id="new-window-not-started"),
        pytest.param("cut-split-window", 0, 2, id="split-cut"),
        pytest.param("cut-new-window", 0, 2, id="new-window-cut"),
    ],
)
def test_a_failed_group_launch_leaves_no_bare_pane(
    rig: Rig, fault: str, after: int, panes: int
) -> None:
    if fault.startswith("cut-"):
        rig.faults.cut = fault.removeprefix("cut-")
    else:
        rig.faults.refuse, rig.faults.refuse_after = {fault}, after

    rig.service().launch_group(_document(*_TWO_WINDOWS), "grp")

    assert len(rig.panes()) == panes
    assert all("cpsm-launcher-" in p.start_command for p in rig.backend.list_panes_complete())


def test_an_empty_first_viewport_keeps_the_sessions_shell(rig: Rig) -> None:
    result = rig.service().launch_group(_document(_viewport("va"), _viewport("vb", "api")), "grp")

    assert result.success, result.warnings
    assert len(rig.panes()) == 2


@pytest.mark.parametrize(
    "fault, second",
    [
        pytest.param("respawn-pane", [("web", "db")], id="split-not-started"),
        pytest.param("cut-split-window", [("web", "db")], id="split-cut"),
        pytest.param("respawn-pane", [("web",), ("db",)], id="window-not-started"),
        pytest.param("cut-new-window", [("web",), ("db",)], id="window-cut"),
        pytest.param("respawn-pane", [("web", None)], id="placeholder-not-started"),
        pytest.param("respawn-pane", [("web", "db", "api")], id="two-splits"),
    ],
)
def test_a_failed_reconcile_leaves_no_bare_pane(
    rig: Rig, fault: str, second: list[tuple[str | None, ...]]
) -> None:
    service = rig.service()
    assert service.launch_group(_document(_viewport("va", "web")), "grp").success
    before = rig.panes()
    doc = _document(*(_viewport(v, *ids) for v, ids in zip(("va", "vb"), second, strict=False)))
    if fault.startswith("cut-"):
        rig.faults.cut = fault.removeprefix("cut-")
    else:
        rig.faults.refuse = {fault}

    for _ in range(2):
        service.launch_group(doc, "grp")
        assert rig.panes() == before

    _recovers(rig)
    assert service.launch_group(doc, "grp").success
    assert len(rig.panes()) == sum(len(ids) for ids in second)


# ---------------------------------------------------------------------------
# Drag and drop
# ---------------------------------------------------------------------------


def _controller(rig: Rig, viewport_of: Callable[[str], Viewport]) -> LayoutController:
    viewport = viewport_of("")
    doc = _document(viewport)
    controller = LayoutController(MagicMock(), MagicMock(), MagicMock(), rig.backend, rig.templates)
    controller._config.find_connection.return_value = doc.connections[0]  # type: ignore[attr-defined]
    controller.set_document(doc)
    controller.set_screen_layout(doc.screen_layouts[0])
    controller._find_viewport_for_pane = viewport_of  # type: ignore[method-assign]
    controller._window_target = lambda _vp: "cpsm-web:0"  # type: ignore[method-assign]
    controller._apply_and_lock = MagicMock()  # type: ignore[method-assign]
    controller._pane_is_empty = lambda _id, _vp: False  # type: ignore[method-assign]
    return controller


@pytest.mark.parametrize("fault", ["cut", "respawn-pane"])
@pytest.mark.parametrize(
    "zone, choice",
    [
        ("left", None),
        ("right", None),
        ("top", None),
        ("bottom", None),
        ("center", "split-right"),
        ("center", "split-below"),
    ],
)
def test_a_failed_drop_leaves_no_pane(rig: Rig, zone: str, choice: str | None, fault: str) -> None:
    pane = rig.session()
    viewport = _viewport("vp", "db")
    controller = _controller(rig, lambda _id: viewport)
    controller._ask_disambiguation = lambda _c, _p: choice  # type: ignore[method-assign,assignment,return-value]
    before = rig.panes()
    _fails(rig, fault)

    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
        controller.on_drop_connection("web", pane, zone, 0)

    assert rig.panes() == before


@pytest.mark.parametrize("fault", ["cut", "respawn-pane"])
def test_a_failed_split_after_a_drag_between_viewports(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    source = rig.session()
    rig.tmux("split-window", "-t", source, "sleep 600")
    target = rig.tmux("new-window", "-d", "-t", "=cpsm-web:", "-P", "-F", "#{pane_id}", "sleep 600")
    here, there = _viewport("va", "web"), _viewport("vb", "db")
    controller = _controller(rig, lambda pane: there if pane == target else here)
    controller._window_of = lambda vp, _id: f"cpsm-web:{int(vp is there)}"  # type: ignore[method-assign]
    # As with scope isolation, where the split's shell is started again.
    monkeypatch.setattr(layout_controller, "build_shell_command", lambda _label: "sleep 600")
    before = rig.panes()
    _fails(rig, fault)

    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
        controller.on_drop_pane(source, target, "right", 0)

    assert rig.panes() == before


# ---------------------------------------------------------------------------
# A pane that stays keeps its place
# ---------------------------------------------------------------------------


def _in_order(rig: Rig) -> list[str]:
    panes = rig.backend.list_panes_complete()
    return [p.id for p in sorted(panes, key=lambda p: (p.window_index, p.pane_index))]


def test_a_refused_placeholder_leaves_the_running_panes_in_order(rig: Rig) -> None:
    doc = _document(_viewport("va", None, "web"))
    service = rig.service()
    assert service.launch_group(doc, "grp").success
    before = _in_order(rig)
    rig.faults.refuse = {"respawn-pane"}

    service.launch_group(doc, "grp")

    assert _in_order(rig) == before


def test_a_new_pane_that_could_not_be_removed_takes_its_place(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    service = rig.service()
    assert service.launch_group(_document(_viewport("va", "web")), "grp").success
    (web,) = _in_order(rig)
    rig.faults.refuse, rig.faults.cut = {"respawn-pane"}, "state"

    with caplog.at_level(logging.WARNING):
        service.launch_group(_document(_viewport("va", "db", "web")), "grp")

    (made,) = set(rig.panes()) - {web}
    assert _in_order(rig) == [made, web]
    assert caplog.text.count(f"Left pane {made}") == 1


# ---------------------------------------------------------------------------
# An error that ends a group launch half way
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("running", [True, False], ids=["reconcile", "first-launch"])
def test_a_leak_refusal_leaves_no_bare_pane(rig: Rig, running: bool) -> None:
    service = rig.service()
    if running:
        assert service.launch_group(_document(_viewport("va", "web")), "grp").success
    # The second thing rendered would start ssh from a local profile.
    rig.templates.render.side_effect = [_RUNS] * (not running) + ["ssh alice@host\n"]

    with pytest.raises(LocalProfileLeakError):
        service.launch_group(_document(_viewport("va", "web", "db")), "grp")

    (pane,) = rig.backend.list_panes_complete()  # web, running
    assert "cpsm-launcher-web" in pane.start_command


def test_sessions_made_to_move_into_are_not_left_when_listing_fails(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.session("other")
    service = rig.service()
    assert service.launch(_document(_viewport("va", "web")), "web").success
    before = rig.panes()

    def _refused(*_args: Any, **_kwargs: Any) -> None:
        rig.faults.refuse = {"list-sessions"}  # from now on
        raise subprocess.CalledProcessError(1, "join-pane", "", "refused by the test")

    monkeypatch.setattr(rig.backend, "join_pane", _refused)

    result = service.launch_group(_document(_viewport("va", "web")), "grp")

    assert "Could not list tmux sessions" in result.errors[0]
    assert rig.panes() == before


# ---------------------------------------------------------------------------
# A pane addressed by its position
# ---------------------------------------------------------------------------


def test_a_pane_respawned_by_position_is_no_longer_new(rig: Rig) -> None:
    rig.session()
    rig.tmux("set-option", "-g", "default-command", "bash")
    made = rig.backend.split_pane("cpsm-web:0.0", "h").id

    # The same command a new pane gets, so only CPSM knows it was started.
    rig.backend.respawn_pane("cpsm-web:0.1", "bash")

    assert rig.backend.remove_new_pane(made) is False
    assert made in rig.panes()


# ---------------------------------------------------------------------------
# A break-pane reply that stays cut
# ---------------------------------------------------------------------------


def _two_windows(rig: Rig) -> tuple[str, str, LayoutController]:
    """A drag source with a neighbour, a target window, and the controller."""
    source = rig.session()
    rig.tmux("split-window", "-t", source, "sleep 600")
    target = rig.tmux("new-window", "-d", "-t", "=cpsm-web:", "-P", "-F", "#{pane_id}", "sleep 600")
    here, there = _viewport("va", "web"), _viewport("vb", "db")
    controller = _controller(rig, lambda pane: there if pane == target else here)
    controller._window_of = lambda vp, _id: f"cpsm-web:{int(vp is there)}"  # type: ignore[method-assign]
    return source, target, controller


def _where(rig: Rig) -> dict[str, tuple[int, int | None]]:
    return {p.id: (p.window_index, p.pid) for p in rig.backend.list_panes_complete()}


def test_a_drag_goes_on_when_the_break_pane_reply_stays_cut(rig: Rig) -> None:
    source, target, controller = _two_windows(rig)
    pid = _where(rig)[source][1]
    rig.faults.cut = "break-pane"

    controller.on_drop_pane(source, target, "center", 0)

    now = _where(rig)
    assert now[source] == (now[target][0], pid)


def test_a_dragged_pane_that_cannot_be_moved_is_reported(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    source, target, controller = _two_windows(rig)
    pid = _where(rig)[source][1]
    rig.faults.cut, rig.faults.refuse = "break-pane", {"move-pane"}

    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError) as caught:
        controller.on_drop_pane(source, target, "center", 0)

    assert f"Pane {source} could not be moved" in str(caught.value)
    assert "window of its own" in str(caught.value) and str(caught.value) in caplog.text
    now = _where(rig)
    assert now[source][1] == pid  # still running, alone
    assert [w for w, _ in now.values()].count(now[source][0]) == 1


def test_a_drag_tmux_refuses_outright_says_only_that(rig: Rig) -> None:
    source, target, controller = _two_windows(rig)
    before = _where(rig)
    rig.faults.refuse = {"break-pane"}

    with pytest.raises(subprocess.CalledProcessError):
        controller.on_drop_pane(source, target, "center", 0)

    assert _where(rig) == before


def test_a_pane_dragged_out_is_out_though_the_reply_stays_cut(rig: Rig) -> None:
    source, _target, controller = _two_windows(rig)
    pid = _where(rig)[source][1]
    rig.faults.cut = "break-pane"

    controller.on_drop_pane(source, "", "center", 0)

    now = _where(rig)
    assert now[source][1] == pid
    assert [w for w, _ in now.values()].count(now[source][0]) == 1


def test_a_drag_out_that_moved_nothing_fails(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    source, _target, controller = _two_windows(rig)
    monkeypatch.setattr(rig.backend, "break_pane", MagicMock(side_effect=RuntimeError("no")))

    with pytest.raises(RuntimeError, match="no"):
        controller.on_drop_pane(source, "", "center", 0)
