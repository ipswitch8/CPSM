# -*- coding: utf-8 -*-
"""One running instance per connection, against real tmux on private sockets.

Both servers here are private to one test: ``own`` stands in for CPSM's server
and ``legacy`` for the one an earlier CPSM used.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from cpsm.data.schema import (
    ClaudeLocalConnection,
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
from cpsm.platform.process_runner import ProcessRunner
from cpsm.platform.routing_backend import RoutingTmuxBackend
from cpsm.platform.tmux_backend import TmuxBackend
from cpsm.services.monitor_service import MonitorInfo
from cpsm.services.pane_command import build_pane_command
from cpsm.services.session_service import SessionService, _extract_cpsm_conn_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not found on PATH"),
]

_SCRIPT = "#!/bin/bash\nexec sleep 120\n"
_USER_WORK = "sleep 300"


class _Silent(ProcessRunner):
    """A server that, once ``silent``, does not answer in time."""

    silent = False

    def run(self, argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if self.silent and "-V" not in argv:
            raise subprocess.TimeoutExpired(list(argv), 5.0)
        return super().run(argv, **kwargs)


@dataclass
class Rig:
    backend: RoutingTmuxBackend
    legacy_runner: _Silent
    legacy_socket: Path
    tmp: Path

    def launcher(self, cid: str) -> str:
        return build_pane_command(_SCRIPT, cid, self.tmp, isolate=False)

    def session(self, name: str, *windows: Sequence[str | None]) -> None:
        """Create *name* with one window per item: a launcher per connection
        id, and the user's own work for None."""
        self.backend.new_session(name, width=200, height=50)
        for index, content in enumerate(windows):
            if index:
                index = self.backend.new_window(name).index
            target = f"{name}:{index}"
            self.backend.set_window_option(target, "remain-on-exit", "on")
            pane = self.backend.list_panes(target)[0].id
            for position, cid in enumerate(content):
                if position:
                    pane = self.backend.split_pane(pane, "h").id
                self.backend.respawn_pane(pane, _USER_WORK if cid is None else self.launcher(cid))

    def panes(self) -> dict[str, tuple[str, int | None, bool]]:
        return {p.id: (p.session, p.pid, p.dead) for p in self.backend.list_panes(None)}

    def live(self, cid: str) -> list[tuple[str, str]]:
        """``(session, pane id)`` of every live instance of *cid*."""
        return [
            (p.session, p.id)
            for p in self.backend.list_panes(None)
            if not p.dead and _extract_cpsm_conn_id(p.start_command) == cid
        ]

    def exit_pane(self, pane_id: str) -> None:
        pid = self.panes()[pane_id][1]
        assert pid is not None
        os.kill(pid, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while not self.panes()[pane_id][2]:
            assert time.monotonic() < deadline, "pane did not exit"
            time.sleep(0.05)


@pytest.fixture
def rig(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    home = tmp_path_factory.mktemp("t")
    monkeypatch.setenv("HOME", str(home))  # no user tmux.conf
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.delenv("TMUX", raising=False)
    runner = _Silent()
    own, legacy = home / "own", home / "legacy"
    backend = RoutingTmuxBackend(
        TmuxBackend(socket_path=own),
        [TmuxBackend(socket_path=legacy, start_server=False, runner=runner)],
    )
    try:
        yield Rig(backend, runner, legacy, home)
    finally:
        for socket in (own, legacy):
            subprocess.run(
                ["tmux", "-S", str(socket), "kill-server"], check=False, capture_output=True
            )


def _document(*per_group: str) -> CpsmDocument:
    conns = [
        LocalShellConnection(id=i, launch_profile="local-shell", project_folder="work")
        for i in ("web", "db", "api")
    ]
    groups = [Group(id=g, name=g, members=["web"], isolation="per-group") for g in per_group]
    return CpsmDocument(connections=conns, groups=groups)


def _service(rig: Rig, doc: CpsmDocument) -> SessionService:
    config = MagicMock()
    config.find_connection.side_effect = lambda d, key: next(
        (c for c in d.connections if c.id == key), None
    )
    config.find_group.side_effect = lambda d, key: next((g for g in d.groups if g.id == key), None)
    config.find_layout.side_effect = lambda d, key: next(
        (s for s in d.screen_layouts if s.id == key), None
    )
    templates = MagicMock()
    templates.render.return_value = _SCRIPT
    templates.render_placeholder.return_value = "#!/bin/bash\nexec sleep infinity\n"
    service = SessionService(config, rig.backend, templates, MagicMock(), launcher_tmp_dir=rig.tmp)
    service._spawn_terminal_for_session = MagicMock()  # type: ignore[method-assign]
    return service


def _window(qtbot: Any, rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A main window whose launches go to the private servers."""
    from PySide6.QtWidgets import QMessageBox

    from cpsm.ui.main_window import MainWindow

    shown: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda parent, title, text, *a: shown.append(text))
    )
    doc = _document()
    services = SimpleNamespace(session=_service(rig, doc))
    window = MainWindow(services=services)
    qtbot.addWidget(window)
    window._document = doc
    monkeypatch.setattr(window, "_resolve_launch_conflicts", lambda ids: {})
    window.shown_warnings = shown
    return window


# ---------------------------------------------------------------------------
# Launching what already runs in another session
# ---------------------------------------------------------------------------


def _from_service(rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _service(rig, _document()).launch(_document(), "web")
    assert result.success and result.already_running, result


def _from_gui(rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    window = _window(qtbot, rig, monkeypatch)
    assert window._launch_connection(window._document.connections[0]) is True
    assert window.statusBar().currentMessage() == "web is already running"


def _from_cli(rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from cpsm import cli

    doc = _document()
    services = SimpleNamespace(session=_service(rig, doc), config=MagicMock())
    services.config.load.return_value = doc
    monkeypatch.setattr(cli, "_make_services", lambda: services)
    monkeypatch.setattr(cli, "_activate_isolation", lambda: None)
    assert cli.dispatch(["launch", "web"]) == cli.EXIT_OK


@pytest.mark.parametrize("entry", [_from_service, _from_gui, _from_cli])
@pytest.mark.parametrize("session", ["cpsm-group-grp", "cpsm-group-grp-mon-1", "cpsm-db"])
def test_a_connection_in_another_own_session_is_not_launched_again(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    session: str,
    entry: Callable[[Rig, Any, pytest.MonkeyPatch], None],
) -> None:
    rig.session(session, ["db"], ["api", "web"])  # second window, second pane
    before = rig.panes()

    entry(rig, qtbot, monkeypatch)

    assert rig.panes() == before


def test_an_exited_pane_in_a_group_session_does_not_count(rig: Rig) -> None:
    rig.session("cpsm-group-grp-mon-0", ["db", "web"])
    ((_, pane),) = rig.live("web")
    rig.exit_pane(pane)

    result = _service(rig, _document()).launch(_document(), "web")

    assert result.success and not result.already_running, result
    assert [s for s, _ in rig.live("web")] == ["cpsm-web"]


@pytest.mark.parametrize(
    ("session", "separate"),
    [
        ("cpsm-group-mine", False),
        ("cpsm-group-mine-mon-0", False),
        ("cpsm-web", False),
        ("cpsm-other-web", True),
        ("cpsm-group-other", True),
        ("cpsm-group-other-mon-0", True),
    ],
)
def test_per_group_launch_ignores_only_another_groups_own_copy(
    rig: Rig, session: str, separate: bool
) -> None:
    rig.session(session, ["web"])
    doc = _document("mine", "other")

    result = _service(rig, doc).launch(doc, "web", group_id="mine")

    assert result.success, result.errors
    assert result.already_running is (not separate)
    expected = {session, "cpsm-mine-web"} if separate else {session}
    assert {s for s, _ in rig.live("web")} == expected
    assert len(rig.live("web")) == len(expected)


@pytest.mark.parametrize("session", ["cpsm-mine-web", "cpsm-group-mine", "cpsm-group-mine-mon-0"])
def test_a_shared_launch_counts_a_per_group_groups_copy(rig: Rig, session: str) -> None:
    rig.session(session, ["web"])
    before = rig.panes()
    doc = _document("mine")

    result = _service(rig, doc).launch(doc, "web")

    assert result.success and result.already_running, result
    assert result.session_name == session
    assert rig.panes() == before


# ---------------------------------------------------------------------------
# Reconnect
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("exited", [False, True], ids=["running", "exited"])
def test_reconnect_replaces_only_the_pane_in_a_group_session(
    rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch, exited: bool
) -> None:
    rig.session("cpsm-group-grp-mon-0", ["db", "web", None], ["api"])
    ((_, pane),) = rig.live("web")
    if exited:
        rig.exit_pane(pane)
    before = rig.panes()
    window = _window(qtbot, rig, monkeypatch)

    window._reconnect_connection(window._document.connections[0])

    assert window.shown_warnings == []
    assert window.statusBar().currentMessage() == "Reconnected web"
    assert rig.live("web") == [("cpsm-group-grp-mon-0", pane)]
    after = rig.panes()
    assert after[pane][1] != before[pane][1]
    assert {k: v for k, v in after.items() if k != pane} == {
        k: v for k, v in before.items() if k != pane
    }


def test_reconnect_leaves_one_instance_of_a_doubled_connection(
    rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.session("cpsm-group-grp-mon-0", ["db", "web"])
    ((_, pane),) = rig.live("web")
    rig.session("cpsm-web", ["web", None])  # what a double launch left
    others = {k: v for k, v in rig.panes().items() if k not in {p for _, p in rig.live("web")}}
    window = _window(qtbot, rig, monkeypatch)

    window._reconnect_connection(window._document.connections[0])

    assert rig.live("web") == [("cpsm-group-grp-mon-0", pane)]
    assert {k: v for k, v in rig.panes().items() if k != pane} == others


@pytest.mark.parametrize("state", ["running", "exited", "gone"])
def test_reconnect_in_its_own_session_spares_the_users_split(
    rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    rig.session("cpsm-web", ["web", None])
    ((_, pane),) = rig.live("web")
    (split,) = set(rig.panes()) - {pane}
    if state == "exited":
        rig.exit_pane(pane)
    elif state == "gone":
        rig.backend.kill_pane(pane)
    before = rig.panes()[split]
    window = _window(qtbot, rig, monkeypatch)

    window._reconnect_connection(window._document.connections[0])

    assert window.shown_warnings == []
    assert window.statusBar().currentMessage() == "Reconnected web"
    after = rig.panes()
    assert after[split] == before
    ((session, restarted),) = rig.live("web")
    assert session == "cpsm-web"
    assert set(after) == {split, restarted}
    if state != "gone":
        assert restarted == pane


@pytest.mark.parametrize("shared", [False, True], ids=["copies-only", "beside-a-shared-one"])
def test_reconnect_keeps_each_per_group_copy(rig: Rig, shared: bool) -> None:
    rig.session("cpsm-group-one-mon-0", ["web"])
    rig.session("cpsm-two-web", ["web"])
    if shared:
        rig.session("cpsm-group-shared", ["web"])
    before = {s: (p, rig.panes()[p][1]) for s, p in rig.live("web")}
    doc = _document("one", "two")

    result = _service(rig, doc).reconnect_in_place(doc, "web")

    assert result.success, result.errors
    after = {s: (p, rig.panes()[p][1]) for s, p in rig.live("web")}
    assert {s: p for s, (p, _) in after.items()} == {s: p for s, (p, _) in before.items()}
    restarted = {s for s in after if after[s][1] != before[s][1]}
    assert restarted == ({"cpsm-group-shared"} if shared else set(before))


def test_a_per_group_restart_leaves_the_shared_copy(rig: Rig) -> None:
    rig.session("cpsm-web", ["web"])
    rig.session("cpsm-mine-web", ["web"])
    panes = dict(rig.live("web"))
    before = rig.panes()
    doc = _document("mine")

    result = _service(rig, doc).resume(doc, "web", group_id="mine")

    assert result.success, result.errors
    assert result.session_name == "cpsm-mine-web"
    assert dict(rig.live("web")) == panes
    after = rig.panes()
    assert after[panes["cpsm-web"]] == before[panes["cpsm-web"]]
    assert after[panes["cpsm-mine-web"]][1] != before[panes["cpsm-mine-web"]][1]


def test_a_per_group_restart_does_not_revive_its_exited_copy(rig: Rig) -> None:
    rig.session("cpsm-web", ["web"])
    rig.session("cpsm-mine-web", ["web"])
    panes = dict(rig.live("web"))
    shared, exited = panes["cpsm-web"], panes["cpsm-mine-web"]
    rig.exit_pane(exited)
    before = rig.panes()
    doc = _document("mine")

    result = _service(rig, doc).resume(doc, "web", group_id="mine")

    assert result.success, result.errors
    assert rig.live("web") == [("cpsm-web", shared)]
    after = rig.panes()
    assert after[shared][1] != before[shared][1]
    assert after[exited] == before[exited]


def test_reconnect_does_not_revive_an_exited_copy_beside_a_live_one(rig: Rig) -> None:
    rig.session("cpsm-one-web", ["web"])
    rig.session("cpsm-two-web", ["web"])
    panes = dict(rig.live("web"))
    live, exited = panes["cpsm-one-web"], panes["cpsm-two-web"]
    rig.exit_pane(exited)
    before = rig.panes()
    doc = _document("one", "two")

    result = _service(rig, doc).reconnect_in_place(doc, "web")

    assert result.success, result.errors
    assert rig.live("web") == [("cpsm-one-web", live)]
    after = rig.panes()
    assert after[live][1] != before[live][1]
    assert after[exited] == before[exited]


def test_resume_removes_a_second_live_copy_in_the_same_scope(rig: Rig) -> None:
    rig.session("cpsm-group-grp-mon-0", ["db", "web"])
    ((_, pane),) = rig.live("web")
    rig.session("cpsm-web", ["web", None])  # what a double launch left
    copies = {p for _, p in rig.live("web")}
    pid = rig.panes()[pane][1]
    others = {k: v for k, v in rig.panes().items() if k not in copies}
    doc = _document()

    result = _service(rig, doc).resume(doc, "web")

    assert result.success, result.errors
    assert rig.live("web") == [("cpsm-group-grp-mon-0", pane)]
    assert rig.panes()[pane][1] != pid
    assert {k: v for k, v in rig.panes().items() if k != pane} == others


@pytest.mark.parametrize("restart", ["resume", "reconnect_in_place"])
def test_a_group_sessions_copy_is_kept_over_the_connections_own(rig: Rig, restart: str) -> None:
    # "cpsm-api" is listed before "cpsm-group-...", so name order would keep it.
    rig.session("cpsm-api", ["api", None])
    rig.session("cpsm-group-grp-mon-0", ["db", "api"])
    panes = dict(rig.live("api"))
    assert [where for where, _ in rig.live("api")] == ["cpsm-api", "cpsm-group-grp-mon-0"]
    doc = _document()

    result = getattr(_service(rig, doc), restart)(doc, "api")

    assert result.success, result.errors
    assert result.session_name == "cpsm-group-grp-mon-0"
    assert rig.live("api") == [("cpsm-group-grp-mon-0", panes["cpsm-group-grp-mon-0"])]


# ---------------------------------------------------------------------------
# A server that does not answer
# ---------------------------------------------------------------------------


def _start_legacy(rig: Rig) -> None:
    """Start the legacy server.  Before any other use of the backend, which
    stops asking a legacy server it has found to be gone."""
    subprocess.run(
        ["tmux", "-S", str(rig.legacy_socket), "new-session", "-d", "-s", "mine", _USER_WORK],
        check=True,
    )


def _own_panes(rig: Rig) -> dict[str, tuple[str, int | None]]:
    return {p.id: (p.session, p.pid) for p in rig.backend.primary.list_panes(None)}


def test_a_silent_server_does_not_hide_an_instance_in_an_own_group_session(rig: Rig) -> None:
    _start_legacy(rig)
    rig.session("cpsm-group-grp-mon-0", ["web"])
    before = _own_panes(rig)
    rig.legacy_runner.silent = True

    result = _service(rig, _document()).launch(_document(), "web")

    assert result.success and result.already_running, result
    assert _own_panes(rig) == before


def test_a_launch_goes_ahead_and_says_so_when_a_server_never_answers(rig: Rig) -> None:
    _start_legacy(rig)
    rig.legacy_runner.silent = True

    result = _service(rig, _document()).launch(_document(), "web")

    assert result.success and not result.already_running, result
    assert any("web may now be running twice" in w for w in result.warnings), result.warnings
    assert [p.session for p in rig.backend.primary.list_panes(None)] == ["cpsm-web"]


def test_stop_ends_our_copy_first_and_the_legacy_one_when_asked_again(rig: Rig) -> None:
    _start_legacy(rig)
    legacy = ["tmux", "-S", str(rig.legacy_socket)]
    subprocess.run(
        [*legacy, "new-session", "-d", "-s", "cpsm-web", rig.launcher("web")], check=True
    )

    def on_legacy() -> list[str]:
        listed = subprocess.run(
            [*legacy, "list-sessions", "-F", "#{session_name}"],
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        return sorted(listed.stdout.split())

    rig.legacy_runner.silent = True
    assert _service(rig, _document()).launch(_document(), "web").success
    rig.legacy_runner.silent = False

    # Both copies are known now, so nothing is started and nothing is guessed.
    again = _service(rig, _document()).launch(_document(), "web")
    assert again.already_running, again
    assert again.warnings == ["'web' is already running."]

    rig.backend.kill_session("cpsm-web")
    assert rig.backend.primary.list_sessions() == []
    assert on_legacy() == ["cpsm-web", "mine"]

    rig.backend.kill_session("cpsm-web")
    assert on_legacy() == ["mine"]


def test_stop_does_not_end_a_copy_in_a_group_session(rig: Rig) -> None:
    _start_legacy(rig)
    legacy = ["tmux", "-S", str(rig.legacy_socket)]
    subprocess.run(
        [*legacy, "new-session", "-d", "-s", "cpsm-web", rig.launcher("web")], check=True
    )
    rig.session("cpsm-group-grp-mon-0", ["web"])
    before = _own_panes(rig)

    rig.backend.kill_session("cpsm-web")

    assert _own_panes(rig) == before
    gone = subprocess.run([*legacy, "has-session", "-t", "=cpsm-web"], capture_output=True)
    assert gone.returncode != 0


@pytest.mark.parametrize("session", ["cpsm-web", "cpsm-group-grp-mon-0"])
def test_reconnect_stops_nothing_while_a_server_is_silent(
    rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch, session: str
) -> None:
    _start_legacy(rig)
    rig.session(session, ["web"])
    before = _own_panes(rig)
    window = _window(qtbot, rig, monkeypatch)
    rig.legacy_runner.silent = True

    window._reconnect_connection(window._document.connections[0])

    assert any("Could not tell" in text for text in window.shown_warnings), window.shown_warnings
    assert _own_panes(rig) == before


# ---------------------------------------------------------------------------
# Launching into the connection's own session
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("windows", ["same-window", "later-window"])
def test_launch_reuses_the_connections_dead_pane_and_spares_the_split(
    rig: Rig, windows: str
) -> None:
    layout = (["web", None],) if windows == "same-window" else ([None], ["web", None])
    rig.session("cpsm-web", *layout)
    ((_, pane),) = rig.live("web")
    rig.exit_pane(pane)
    window = next(p.window_index for p in rig.backend.list_panes(None) if p.id == pane)
    rig.backend.select_pane(f"cpsm-web:{window}.1")  # the user's split is active
    before = rig.panes()

    result = _service(rig, _document()).launch(_document(), "web")

    assert result.success, result.errors
    assert rig.live("web") == [("cpsm-web", pane)]
    after = rig.panes()
    assert {k: v for k, v in after.items() if k != pane} == {
        k: v for k, v in before.items() if k != pane
    }


def test_launch_splits_when_only_the_users_pane_is_left(rig: Rig) -> None:
    rig.session("cpsm-web", [None])
    before = rig.panes()

    result = _service(rig, _document()).launch(_document(), "web")

    assert result.success, result.errors
    after = rig.panes()
    assert before.items() <= after.items()
    ((session, pane),) = rig.live("web")
    assert session == "cpsm-web" and pane not in before
    assert len(after) == len(before) + 1


@pytest.mark.parametrize("own_exited", [True, False], ids=["own-dead-first", "other-dead"])
def test_launch_picks_the_connections_dead_pane_before_another(rig: Rig, own_exited: bool) -> None:
    rig.session("cpsm-web", ["db", "web" if own_exited else None])
    first, second = (p.id for p in rig.backend.list_panes(None))
    rig.exit_pane(first)
    if own_exited:
        rig.exit_pane(second)
    rig.backend.select_pane("cpsm-web:0.0")  # not the connection's own
    before = rig.panes()
    chosen = second if own_exited else first

    result = _service(rig, _document()).launch(_document(), "web")

    assert result.success, result.errors
    assert ("cpsm-web", chosen) in rig.live("web")
    after = rig.panes()
    assert {k: v for k, v in after.items() if k != chosen} == {
        k: v for k, v in before.items() if k != chosen
    }


def test_reconnect_keeps_a_legacy_pane_and_reports_a_second_one(rig: Rig) -> None:
    _start_legacy(rig)
    for name in ("cpsm-group-old-mon-0", "cpsm-web"):
        subprocess.run(
            [
                "tmux",
                "-S",
                str(rig.legacy_socket),
                "new-session",
                "-d",
                "-s",
                name,
                rig.launcher("web"),
            ],
            check=True,
        )
    rig.session("cpsm-group-new-mon-0", ["db", "web"])
    before = {s: rig.panes()[p][1] for s, p in rig.live("web")}
    doc = _document()

    result = _service(rig, doc).reconnect_in_place(doc, "web")

    assert result.success, result.errors
    after = {s: rig.panes()[p][1] for s, p in rig.live("web")}
    # The dedicated duplicate is removed; neither legacy instance is.
    assert set(after) == {"cpsm-group-old-mon-0", "cpsm-web"}
    assert after["cpsm-group-old-mon-0"] != before["cpsm-group-old-mon-0"]
    assert after["cpsm-web"] == before["cpsm-web"]
    assert any("also running in 'cpsm-web'" in w for w in result.warnings), result.warnings


# ---------------------------------------------------------------------------
# Reconnect with a session started outside CPSM
# ---------------------------------------------------------------------------


@pytest.fixture
def outside() -> Iterator[subprocess.Popen[bytes]]:
    """A process standing in for a claude the user started by hand."""
    process = subprocess.Popen(["sleep", "300"])
    reaper = threading.Thread(target=process.wait, daemon=True)
    reaper.start()
    try:
        yield process
    finally:
        process.kill()
        reaper.join(timeout=10)


def _answer_dialogs(
    monkeypatch: pytest.MonkeyPatch,
    choice: str,
    *,
    meanwhile: Callable[[], object] | None = None,
    prompts: list[str] | None = None,
) -> list[str]:
    """Click through the real conflict and adopt dialogs; record which opened."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QDialog, QLabel, QRadioButton

    from cpsm.ui.dialogs.adopt_session import AdoptSessionDialog
    from cpsm.ui.dialogs.launch_conflict import LaunchConflictDialog

    opened: list[str] = []

    def _conflict(dialog: LaunchConflictDialog) -> int:
        opened.append("conflict")
        if meanwhile is not None:
            meanwhile()
        if choice == "cancel":
            return int(QDialog.DialogCode.Rejected)
        radio = dialog.findChild(QRadioButton, f"radio_conflict_web_{choice}")
        assert radio is not None
        radio.setChecked(True)
        dialog._on_accept()
        return int(QDialog.DialogCode.Accepted)

    real_exec = AdoptSessionDialog.exec

    def _adopt(dialog: AdoptSessionDialog) -> int:
        opened.append("adopt")
        if prompts is not None:
            prompt = dialog.findChild(QLabel, "label_adopt_prompt")
            assert prompt is not None
            prompts.append(prompt.text())
        QTimer.singleShot(0, lambda: dialog._on_phase1_choice("sigterm"))
        return int(real_exec(dialog))

    monkeypatch.setattr(LaunchConflictDialog, "exec", _conflict)
    monkeypatch.setattr(AdoptSessionDialog, "exec", _adopt)
    return opened


def _outside_window(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    outside: subprocess.Popen[bytes],
    *groups: Group,
) -> tuple[Any, list[str]]:
    """A window that finds *outside* running ``web``, and what it warned about."""
    from PySide6.QtWidgets import QMessageBox

    from cpsm.services.discovery_service import DiscoveredSession
    from cpsm.ui.main_window import MainWindow

    web = ClaudeLocalConnection(id="web", launch_profile="claude-local", project_folder="work")
    doc = CpsmDocument(connections=[web], groups=list(groups))
    service = _service(rig, doc)
    service._templates.render.side_effect = (  # type: ignore[attr-defined]
        lambda profile, conn, **kw: f"#!/bin/bash\n# opts={conn.claude_options}\nexec sleep 120\n"
    )
    found = DiscoveredSession(
        pid=outside.pid,
        kind="claude-local",
        cmdline="claude",
        cwd="work",
        host="",
        user="",
        tty="",
        suggested_connection_id="web",
    )
    discovery = MagicMock()
    discovery.find_for_connection.side_effect = lambda d, cid: (
        found if outside.poll() is None else None
    )
    discovery.find_outside_sessions.return_value = []
    shown: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda parent, title, text, *a: shown.append(text))
    )
    window = MainWindow(services=SimpleNamespace(session=service, discovery=discovery))
    qtbot.addWidget(window)
    window._document = doc
    return window, shown


def _continued(rig: Rig, pane_id: str) -> bool:
    """True when the launcher running in *pane_id* was rendered with --continue."""
    (started,) = [p.start_command for p in rig.backend.list_panes(None) if p.id == pane_id]
    launcher = Path(started.strip('"').split()[-1].strip("'"))
    return "--continue" in launcher.read_text(encoding="utf-8")


@pytest.mark.parametrize("choice", ["adopt", "duplicate", "skip", "cancel"])
@pytest.mark.parametrize("state", ["exited-in-group", "gone-beside-split"])
def test_reconnect_asks_about_a_session_started_outside(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    outside: subprocess.Popen[bytes],
    state: str,
    choice: str,
) -> None:
    session = "cpsm-group-grp-mon-0" if state == "exited-in-group" else "cpsm-web"
    rig.session(session, ["web", None])
    ((_, pane),) = rig.live("web")
    if state == "exited-in-group":
        rig.exit_pane(pane)
    else:
        rig.backend.kill_pane(pane)
    before = rig.panes()

    window, shown = _outside_window(rig, qtbot, monkeypatch, outside)
    web = window._document.connections[0]
    opened = _answer_dialogs(monkeypatch, choice)

    window._reconnect_connection(web)

    assert shown == []
    assert opened == (["conflict", "adopt"] if choice == "adopt" else ["conflict"])
    if choice in ("skip", "cancel"):
        assert rig.panes() == before
        assert rig.live("web") == []
        assert outside.poll() is None
        return
    ((where, restarted),) = rig.live("web")
    assert where == session
    assert _continued(rig, restarted) is (choice == "adopt")
    if choice == "adopt":
        outside.wait(timeout=10)
    else:
        assert outside.poll() is None
    for other, value in before.items():
        if other != restarted:
            assert rig.panes()[other] == value


@pytest.mark.parametrize("outside_state", ["running", "exited-meanwhile"])
@pytest.mark.parametrize("session", ["cpsm-web", "cpsm-group-grp-mon-0"])
def test_adopting_on_reconnect_of_an_exited_pane_continues_the_conversation(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    outside: subprocess.Popen[bytes],
    session: str,
    outside_state: str,
) -> None:
    # Nothing runs in the session: its own is stopped and launched again, a
    # group's pane is respawned in place.
    rig.session(session, ["web"])
    ((_, pane),) = rig.live("web")
    rig.exit_pane(pane)
    window, shown = _outside_window(rig, qtbot, monkeypatch, outside)

    def _close_it_by_hand() -> None:
        outside.kill()
        outside.wait(timeout=10)

    exits = outside_state == "exited-meanwhile"
    opened = _answer_dialogs(monkeypatch, "adopt", meanwhile=_close_it_by_hand if exits else None)

    window._reconnect_connection(window._document.connections[0])

    assert shown == []
    assert opened == (["conflict"] if exits else ["conflict", "adopt"])
    outside.wait(timeout=10)
    ((where, restarted),) = rig.live("web")
    assert where == session
    assert _continued(rig, restarted)


@pytest.mark.parametrize("granted", [False, True], ids=["refused", "granted"])
@pytest.mark.parametrize(
    ("session", "exited"),
    [("cpsm-group-grp-mon-0", False), ("cpsm-web", True)],
    ids=["in-place", "stop-and-relaunch"],
)
def test_reconnect_asks_for_authentication_first(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    outside: subprocess.Popen[bytes],
    session: str,
    exited: bool,
    granted: bool,
) -> None:
    rig.session(session, ["web"])
    ((_, pane),) = rig.live("web")
    if exited:
        rig.exit_pane(pane)
    before = rig.panes()
    window, shown = _outside_window(rig, qtbot, monkeypatch, outside)
    opened = _answer_dialogs(monkeypatch, "duplicate")

    def _auth(conn: Any) -> bool:
        assert conn.id == "web"
        assert rig.panes() == before
        opened.append("auth")
        return granted

    monkeypatch.setattr(window, "_ensure_auth_for_connection", _auth)

    window._reconnect_connection(window._document.connections[0])

    assert shown == []
    assert outside.poll() is None
    if granted:
        assert opened == ["auth", "conflict"]
        assert [where for where, _ in rig.live("web")] == [session]
        assert rig.panes() != before
    else:
        assert opened == ["auth"]
        assert rig.panes() == before


# ---------------------------------------------------------------------------
# Adopting an outside session while launching
# ---------------------------------------------------------------------------

_GRP = Group(id="grp", name="G", members=["web"])


def _launch_from(window: Any, entry: str) -> None:
    if entry == "single":
        window._launch_connection(window._document.connections[0])
    else:
        window._launch_group(window._document.groups[0])


@pytest.mark.parametrize("entry", ["single", "group"])
@pytest.mark.parametrize("session", ["cpsm-web", "cpsm-group-grp-mon-0", "cpsm-group-other", None])
def test_adopting_on_launch_leaves_one_resumed_instance(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    outside: subprocess.Popen[bytes],
    session: str | None,
    entry: str,
) -> None:
    if session is not None:
        rig.session(session, ["web", None])
    # With no session there is no server yet to list.
    before = rig.panes() if session is not None else {}
    running = [pane for _, pane in rig.live("web")] if session is not None else []
    window, shown = _outside_window(rig, qtbot, monkeypatch, outside, _GRP)
    opened = _answer_dialogs(monkeypatch, "adopt")

    _launch_from(window, entry)

    assert shown == []
    assert opened == ["conflict", "adopt"]
    outside.wait(timeout=10)
    ((where, resumed),) = rig.live("web")
    assert _continued(rig, resumed)
    if session is None:
        assert where == "cpsm-web"
    else:
        assert [resumed] == running and where == session
        after = rig.panes()
        assert {k: v for k, v in after.items() if k != resumed} == {
            k: v for k, v in before.items() if k != resumed
        }


def test_adopting_in_a_per_group_launch_leaves_the_other_groups_copy(
    rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch, outside: subprocess.Popen[bytes]
) -> None:
    rig.session("cpsm-other-web", ["web"])
    before = rig.panes()
    mine = Group(id="mine", name="M", members=["web"], isolation="per-group")
    other = Group(id="other", name="O", members=["web"], isolation="per-group")
    window, shown = _outside_window(rig, qtbot, monkeypatch, outside, mine, other)
    _answer_dialogs(monkeypatch, "adopt")

    _launch_from(window, "group")

    assert shown == []
    live = dict(rig.live("web"))
    assert set(live) == {"cpsm-mine-web", "cpsm-other-web"}
    assert _continued(rig, live["cpsm-mine-web"])
    assert {k: v for k, v in rig.panes().items() if k in before} == before


def test_adopting_on_reconnect_resumes_only_one_per_group_copy(
    rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch, outside: subprocess.Popen[bytes]
) -> None:
    rig.session("cpsm-one-web", ["web"])
    rig.session("cpsm-two-web", ["web"])
    groups = [Group(id=g, name=g, members=["web"], isolation="per-group") for g in ("one", "two")]
    window, shown = _outside_window(rig, qtbot, monkeypatch, outside, *groups)
    _answer_dialogs(monkeypatch, "adopt")

    window._reconnect_connection(window._document.connections[0])

    assert shown == []
    live = rig.live("web")
    assert len(live) == 2
    assert [_continued(rig, pane) for _, pane in live].count(True) == 1


@pytest.mark.parametrize("entry", ["single", "group"])
def test_adopting_closes_nothing_while_a_server_is_silent(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    outside: subprocess.Popen[bytes],
    entry: str,
) -> None:
    _start_legacy(rig)
    rig.session("cpsm-web", ["web"])
    before = _own_panes(rig)
    window, shown = _outside_window(rig, qtbot, monkeypatch, outside, _GRP)
    opened = _answer_dialogs(monkeypatch, "adopt")
    rig.legacy_runner.silent = True

    _launch_from(window, entry)

    assert opened == ["conflict"]
    assert any("Could not tell" in text for text in shown), shown
    assert outside.poll() is None
    assert _own_panes(rig) == before


@pytest.mark.parametrize("entry", ["single", "discovered-row"])
def test_adopting_resumes_only_one_per_group_copy(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    outside: subprocess.Popen[bytes],
    entry: str,
) -> None:
    rig.session("cpsm-one-web", ["web"])
    rig.session("cpsm-two-web", ["web"])
    before = rig.panes()
    groups = [Group(id=g, name=g, members=["web"], isolation="per-group") for g in ("one", "two")]
    window, shown = _outside_window(rig, qtbot, monkeypatch, outside, *groups)
    _answer_dialogs(monkeypatch, "adopt")

    if entry == "single":
        _launch_from(window, entry)
    else:
        found = window._services.discovery.find_for_connection(window._document, "web")
        window._adopt_discovered_session(found, "web")

    assert shown == []
    outside.wait(timeout=10)
    live = rig.live("web")
    assert sorted(where for where, _ in live) == ["cpsm-one-web", "cpsm-two-web"]
    (resumed,) = [pane for _, pane in live if rig.panes()[pane] != before[pane]]
    assert _continued(rig, resumed)


# ---------------------------------------------------------------------------
# What the adopt dialog says, and what changes while a dialog is open
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("running", [True, False], ids=["cpsm-pane", "nothing"])
@pytest.mark.parametrize("entry", ["single", "group", "reconnect", "sidebar"])
def test_the_adopt_dialog_says_when_cpsms_own_pane_is_restarted(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    outside: subprocess.Popen[bytes],
    entry: str,
    running: bool,
) -> None:
    if running:
        rig.session("cpsm-web", ["web"])
    window, shown = _outside_window(rig, qtbot, monkeypatch, outside, _GRP)
    prompts: list[str] = []
    _answer_dialogs(monkeypatch, "adopt", prompts=prompts)

    if entry == "reconnect":
        window._reconnect_connection(window._document.connections[0])
    elif entry == "sidebar":
        found = window._services.discovery.find_for_connection(window._document, "web")
        window._adopt_discovered_session(found, "web")
    else:
        _launch_from(window, entry)

    assert shown == []
    (prompt,) = prompts
    sentence = "CPSM's own running pane for this connection will be restarted."
    assert (sentence in prompt) is running, prompt


@pytest.mark.parametrize("choice", ["adopt", "duplicate"])
def test_reconnect_spares_a_split_made_while_a_dialog_was_open(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    outside: subprocess.Popen[bytes],
    choice: str,
) -> None:
    rig.session("cpsm-web", ["web"])
    ((_, pane),) = rig.live("web")
    # Nothing runs in the session, so reconnect would stop it and start over.
    rig.exit_pane(pane)
    window, shown = _outside_window(rig, qtbot, monkeypatch, outside)
    split: dict[str, tuple[str, int | None]] = {}

    def _split() -> None:
        user = rig.backend.split_pane(pane, "h").id
        rig.backend.respawn_pane(user, _USER_WORK)
        split[user] = _own_panes(rig)[user]

    _answer_dialogs(monkeypatch, choice, meanwhile=_split)

    window._reconnect_connection(window._document.connections[0])

    assert shown == []
    ((user, value),) = split.items()
    assert _own_panes(rig)[user] == value
    ((where, _),) = rig.live("web")
    assert where == "cpsm-web"


# ---------------------------------------------------------------------------
# Group launch with a screen layout
# ---------------------------------------------------------------------------


def _screens(*monitors: Sequence[Sequence[str | None]]) -> ScreenLayout:
    """A layout from monitors, each a list of viewports' connection ids."""
    return ScreenLayout(
        id="layout",
        name="L",
        monitors=[
            Monitor(
                viewports=[
                    Viewport(
                        id=f"vp-{m}-{v}",
                        geometry_pct=GeometryPct(
                            x=v * 100 / len(viewports), y=0, w=100 / len(viewports), h=100
                        ),
                        panes=[Pane(connection_id=cid) for cid in ids],
                    )
                    for v, ids in enumerate(viewports)
                ]
            )
            for m, viewports in enumerate(monitors)
        ],
    )


def _laid_out(*monitors: Sequence[Sequence[str | None]], per_group: bool = False) -> CpsmDocument:
    """Group ``grp`` with that layout, beside a per-group group ``other``."""
    mine = Group(
        id="grp",
        name="G",
        members=["web", "db"],
        isolation="per-group" if per_group else "shared",
        default_layout_id="layout",
    )
    other = Group(id="other", name="O", members=["web"], isolation="per-group")
    return _document().model_copy(
        update={"groups": [mine, other], "screen_layouts": [_screens(*monitors)]}
    )


def _launch_laid_out(rig: Rig, doc: CpsmDocument) -> Any:
    result = _service(rig, doc).launch_group(doc, "grp")
    assert result.success, result
    return result


def _in_session(rig: Rig, name: str) -> list[str]:
    return [pane for pane, (session, _, _) in rig.panes().items() if session == name]


_MON0 = "cpsm-group-grp-mon-0"


@pytest.mark.parametrize("per_group", [False, True], ids=["shared", "per-group"])
@pytest.mark.parametrize(
    ("running", "slots"),
    [
        (["web", None], ["web", "db"]),
        (["web", None], ["web", None]),
        (["web", None], ["web"]),
        ([None], ["web"]),
    ],
    ids=["second-member", "empty-slot", "no-slot", "only-the-users"],
)
def test_layout_launch_leaves_the_users_pane(
    rig: Rig, running: list[str | None], slots: list[str | None], per_group: bool
) -> None:
    rig.session(_MON0, running)
    users = {p: v for p, v in rig.panes().items() if p not in [x for _, x in rig.live("web")]}
    web = rig.live("web")
    web_before = {p: rig.panes()[p] for _, p in web}

    _launch_laid_out(rig, _laid_out([slots], per_group=per_group))

    after = rig.panes()
    assert {p: after.get(p) for p in users} == users
    assert {p: after.get(p) for p in web_before} == web_before
    for cid in filter(None, slots):
        assert [where for where, _ in rig.live(cid)] == [_MON0]
    # One pane per slot, and the user's beside them.
    assert len(_in_session(rig, _MON0)) == len(slots) + len(users)


@pytest.mark.parametrize("per_group", [False, True], ids=["shared", "per-group"])
def test_layout_launch_leaves_the_users_pane_on_an_emptied_monitor(
    rig: Rig, per_group: bool
) -> None:
    second = "cpsm-group-grp-mon-1"
    rig.session(second, ["db", None])
    ((_, db),) = rig.live("db")
    (user,) = [p for p in rig.panes() if p != db]
    before = rig.panes()[user]

    result = _launch_laid_out(rig, _laid_out([["web"]], [[]], per_group=per_group))

    assert rig.panes()[user] == before
    assert _in_session(rig, second) == [user]
    assert any(f"'{second}' was left running" in w for w in result.warnings), result.warnings


def test_layout_launch_still_removes_an_emptied_monitor_of_its_own_panes(rig: Rig) -> None:
    second = "cpsm-group-grp-mon-1"
    rig.session(second, ["db"])

    _launch_laid_out(rig, _laid_out([["web"]], [[]]))

    assert _in_session(rig, second) == []
    assert rig.live("db") == []


def test_layout_launch_leaves_no_new_shell_behind(rig: Rig) -> None:
    rig.session("cpsm-web", ["web"])
    ((_, web),) = rig.live("web")
    pid = rig.panes()[web][1]
    # web is moved into a session this launch creates.
    doc = _laid_out([["web", "db"]])

    _launch_laid_out(rig, doc)

    assert len(_in_session(rig, _MON0)) == 2
    assert rig.panes()[web] == (_MON0, pid, False)

    # A second viewport needs a new window, which starts with a shell.
    _launch_laid_out(rig, _laid_out([["web", "db"], ["api"]]))

    assert len(_in_session(rig, _MON0)) == 3
    assert [where for where, _ in rig.live("api")] == [_MON0]


_OTHERS_COPY = ["cpsm-other-web", "cpsm-group-other", "cpsm-group-other-mon-0"]


@pytest.mark.parametrize("session", _OTHERS_COPY)
def test_per_group_layout_launch_leaves_the_other_groups_copy(rig: Rig, session: str) -> None:
    rig.session(session, ["web"])
    before = rig.panes()

    _launch_laid_out(rig, _laid_out([["web"]], per_group=True))

    assert {p: rig.panes().get(p) for p in before} == before
    assert sorted(where for where, _ in rig.live("web")) == sorted([session, _MON0])


@pytest.mark.parametrize("session", _OTHERS_COPY)
def test_shared_layout_launch_counts_but_does_not_move_a_per_group_copy(
    rig: Rig, session: str
) -> None:
    rig.session(session, ["web"])
    before = rig.panes()

    result = _launch_laid_out(rig, _laid_out([["web", "db"]]))

    assert {p: rig.panes().get(p) for p in before} == before
    assert [where for where, _ in rig.live("web")] == [session]
    assert [where for where, _ in rig.live("db")] == [_MON0]
    (web,) = [m for m in result.member_results if m.connection_id == "web"]
    assert web.already_running and web.session_name == session


def test_per_group_layout_launch_takes_its_own_copy_over_a_dead_one(rig: Rig) -> None:
    rig.session("cpsm-grp-web", ["web"])
    ((_, own),) = rig.live("web")
    pid = rig.panes()[own][1]
    rig.session("cpsm-web", ["web"])
    exited = next(p for where, p in rig.live("web") if where == "cpsm-web")
    rig.exit_pane(exited)

    _launch_laid_out(rig, _laid_out([["web"]], per_group=True))

    assert rig.live("web") == [(_MON0, own)]
    assert rig.panes()[own][1] == pid


@pytest.mark.parametrize("per_group", [False, True], ids=["shared", "per-group"])
def test_layout_launch_takes_the_groups_own_copy_over_another(rig: Rig, per_group: bool) -> None:
    # Two live copies; the one outside the group's session is listed last.
    rig.session(_MON0, ["web"])
    rig.session("cpsm-web", ["web"])
    before = rig.panes()

    _launch_laid_out(rig, _laid_out([["web"]], per_group=per_group))

    assert rig.panes() == before


@pytest.mark.parametrize("slot", ["web", None], ids=["in-layout", "not-in-layout"])
@pytest.mark.parametrize("own", [None, "cpsm-mine-web"], ids=["not-running", "running"])
def test_adopting_in_a_per_group_layout_launch(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    outside: subprocess.Popen[bytes],
    own: str | None,
    slot: str | None,
) -> None:
    rig.session("cpsm-group-other-mon-0", ["web"])
    if own is not None:
        rig.session(own, ["web"])
    others = {p: v for p, v in rig.panes().items() if v[0] == "cpsm-group-other-mon-0"}
    mine = Group(
        id="mine", name="M", members=["web"], isolation="per-group", default_layout_id="layout"
    )
    other = Group(id="other", name="O", members=["web"], isolation="per-group")
    window, shown = _outside_window(rig, qtbot, monkeypatch, outside, mine, other)
    window._document = window._document.model_copy(update={"screen_layouts": [_screens([[slot]])]})
    _answer_dialogs(monkeypatch, "adopt")

    _launch_from(window, "group")

    assert shown == []
    outside.wait(timeout=10)
    assert {p: rig.panes().get(p) for p in others} == others
    mine_live = [(where, p) for where, p in rig.live("web") if p not in others]
    ((where, resumed),) = mine_live
    assert _continued(rig, resumed)
    if slot is not None:
        assert where == "cpsm-group-mine-mon-0"


def test_relaunching_a_layout_reuses_the_empty_slots_pane(rig: Rig) -> None:
    doc = _laid_out([["web", None]])
    _launch_laid_out(rig, doc)
    first = rig.panes()
    assert len(first) == 2

    for _ in range(2):
        _launch_laid_out(rig, doc)

        after = rig.panes()
        assert set(after) == set(first)
        assert not any(dead for _, _, dead in after.values())


# ---------------------------------------------------------------------------
# Terminals
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _client(rig: Rig, session: str) -> Iterator[None]:
    """A real tmux client (control mode) attached to *session*."""
    client = subprocess.Popen(
        ["tmux", "-S", str(rig.tmp / "own"), "-C", "attach-session", "-t", f"={session}"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while not any(s.name == session and s.attached for s in rig.backend.list_sessions()):
            assert time.monotonic() < deadline, "client did not attach"
            time.sleep(0.05)
        yield
    finally:
        client.kill()
        client.wait(timeout=10)


@pytest.mark.parametrize("attached", [True, False], ids=["has-a-client", "no-client"])
def test_relaunching_a_layout_opens_a_terminal_only_without_a_client(
    rig: Rig, attached: bool
) -> None:
    doc = _laid_out([["web"]])
    _launch_laid_out(rig, doc)
    service = _service(rig, doc)

    with _client(rig, _MON0) if attached else contextlib.nullcontext():
        result = service.launch_group(doc, "grp")

    assert result.success, result
    spawned = service._spawn_terminal_for_session.call_args_list  # type: ignore[attr-defined]
    assert [c.args[0] for c in spawned] == ([] if attached else [_MON0])


_SCREEN = MonitorInfo(
    identifier="m1",
    name="HDMI-1",
    geometry=(100, 50, 1920, 1080),
    available_geometry=(100, 50, 1920, 1080),
    physical_size_mm=(527.0, 296.0),
    device_pixel_ratio=1.0,
    orientation="landscape",
    manufacturer="",
    model="",
    serial="",
    qt_index=0,
)


def _geometries(service: SessionService) -> list[Any]:
    spawned = service._spawn_terminal_for_session.call_args_list  # type: ignore[attr-defined]
    return [c.kwargs.get("geometry") for c in spawned]


def test_a_group_launched_from_the_window_gets_the_monitors_geometry(
    rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QMessageBox

    from cpsm.ui.main_window import MainWindow

    shown: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda parent, title, text, *a: shown.append(text))
    )
    doc = _laid_out([["web"]])
    service = _service(rig, doc)
    monitors = MagicMock()
    monitors.snapshot.return_value = [_SCREEN]
    window = MainWindow(services=SimpleNamespace(session=service, monitor_service=monitors))
    qtbot.addWidget(window)
    window._document = doc
    monkeypatch.setattr(window, "_resolve_launch_conflicts", lambda ids: {})

    window._launch_group(doc.groups[0])

    assert shown == []
    assert _geometries(service) == [_SCREEN.geometry]


@pytest.mark.parametrize("command", ["launch-group", "launch-scene"])
def test_a_group_launched_from_the_cli_or_a_scene_gets_no_geometry(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    from cpsm import cli

    doc = _laid_out([["web"]]).model_copy(update={"scenes": [Scene(id="scene", groups=["grp"])]})
    service = _service(rig, doc)
    service._config.find_scene.side_effect = lambda d, key: next(  # type: ignore[attr-defined]
        (s for s in d.scenes if s.id == key), None
    )
    services = SimpleNamespace(session=service, config=MagicMock())
    services.config.load.return_value = doc
    monkeypatch.setattr(cli, "_make_services", lambda: services)
    monkeypatch.setattr(cli, "_activate_isolation", lambda: None)

    assert cli.dispatch([command, "grp" if command == "launch-group" else "scene"]) == cli.EXIT_OK

    assert _geometries(service) == [None]


# ---------------------------------------------------------------------------
# The session a launch creates, finds and reports
# ---------------------------------------------------------------------------


def test_a_launched_session_keeps_its_exited_pane(rig: Rig) -> None:
    result = _service(rig, _document()).launch(_document(), "web")
    assert result.success, result.errors

    option = subprocess.run(
        [
            "tmux",
            "-S",
            str(rig.tmp / "own"),
            "show-options",
            "-w",
            "-v",
            "-t",
            "=cpsm-web:0",
            "remain-on-exit",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    assert option.stdout.strip() == "on"


@pytest.mark.parametrize("existing", [False, True], ids=["new-session", "new-split"])
def test_a_launch_targets_a_pane_id(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    if existing:
        rig.session("cpsm-web", [None])
    targets: list[str] = []
    respawn = rig.backend.respawn_pane

    def _record(target: str, command: str) -> None:
        targets.append(target)
        respawn(target, command)

    monkeypatch.setattr(rig.backend, "respawn_pane", _record)

    result = _service(rig, _document()).launch(_document(), "web")

    assert result.success, result.errors
    (target,) = targets
    assert re.fullmatch(r"%\d+", target), target


def test_the_connections_own_session_is_the_one_reported_running(rig: Rig) -> None:
    # "cpsm-group-..." is listed before "cpsm-web", so list order would pick it.
    rig.session("cpsm-group-grp-mon-0", ["web"])
    rig.session("cpsm-web", ["web"])

    result = _service(rig, _document()).launch(_document(), "web")

    assert result.success and result.already_running, result
    assert result.session_name == "cpsm-web"


def _launch_it(service: SessionService, doc: CpsmDocument) -> None:
    result = service.launch(doc, "web")
    assert result.success and not result.already_running, result


def _resume_it(service: SessionService, doc: CpsmDocument) -> None:
    result = service.resume(doc, "web")
    assert result.success, result.errors


def _reconnect_it(service: SessionService, doc: CpsmDocument) -> None:
    assert service.reconnects_in_place(doc, "web") is False
    _launch_it(service, doc)


@pytest.mark.parametrize("act", [_launch_it, _resume_it, _reconnect_it])
def test_only_cpsm_sessions_count(
    rig: Rig, act: Callable[[SessionService, CpsmDocument], None]
) -> None:
    rig.session("cpsm-db", ["db"])  # a CPSM session, so the panes are listed
    rig.session("mine", ["web"])  # the user's, running a launcher of web's
    before = rig.panes()

    act(_service(rig, _document()), _document())

    assert {p: rig.panes().get(p) for p in before} == before
    assert sorted(where for where, _ in rig.live("web")) == ["cpsm-web", "mine"]


def test_a_layout_launch_leaves_a_session_that_is_not_cpsms(rig: Rig) -> None:
    rig.session("mine", ["web"])
    before = rig.panes()

    _launch_laid_out(rig, _laid_out([["web"]]))

    assert {p: rig.panes().get(p) for p in before} == before
    assert sorted(where for where, _ in rig.live("web")) == [_MON0, "mine"]


@pytest.mark.parametrize("act", ["resume", "reconnect_in_place"])
def test_a_launch_made_inside_another_warns_of_a_silent_server_once(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, act: str
) -> None:
    if act == "reconnect_in_place":
        rig.session("cpsm-web", [None])  # something else runs, so launch beside it
    service = _service(rig, _document())
    monkeypatch.setattr(service, "server_problems", lambda: ["socket legacy: refused"])

    result = getattr(service, act)(_document(), "web")

    assert result.success, result.errors
    (warning,) = result.warnings
    assert "socket legacy: refused" in warning


# ---------------------------------------------------------------------------
# Editing the layout of a running group
# ---------------------------------------------------------------------------


def _where(rig: Rig) -> dict[str, list[tuple[str, int, str, int | None]]]:
    """``(session, window, pane id, pid)`` of each connection's live panes."""
    found: dict[str, list[tuple[str, int, str, int | None]]] = {}
    for p in rig.backend.list_panes(None):
        cid = _extract_cpsm_conn_id(p.start_command)
        if cid and not p.dead:
            found.setdefault(cid, []).append((p.session, p.window_index, p.id, p.pid))
    return found


def _identity(rig: Rig) -> dict[str, list[tuple[str, int | None]]]:
    """Which process runs each connection, wherever it is."""
    return {cid: [(pane, pid) for _, _, pane, pid in at] for cid, at in _where(rig).items()}


def _placed(rig: Rig) -> dict[str, list[tuple[str, int]]]:
    return {
        cid: [(session, window) for session, window, _, _ in at] for cid, at in _where(rig).items()
    }


_MON1 = "cpsm-group-grp-mon-1"

# id: (layout before, layout after); monitors of viewports of connection ids
_EDITS = {
    "into-the-first-viewport": (
        ([["web"], ["db", "api"]],),
        ([["web", "db"], ["api"]],),
    ),
    "into-a-later-viewport": (
        ([["web", "db"], ["api"]],),
        ([["web"], ["api", "db"]],),
    ),
    "swapped-viewports": (([["web"], ["db"]],), ([["db"], ["web"]],)),
    "rotated-viewports": (
        ([["web"], ["db"], ["api"]],),
        ([["api"], ["web"], ["db"]],),
    ),
    "viewport-removed": (([["web"], ["db"]],), ([["web", "db"]],)),
    "into-a-new-viewport": (([["web", "db"]],), ([["web"], ["db"]],)),
    "first-viewport-emptied": (([["web", "db"]],), ([[], ["web", "db"]],)),
    "launched-with-an-empty-viewport": (
        ([["web"], [], ["db"]],),
        ([["web"], [], ["db"]],),
    ),
    "past-an-empty-viewport": (([["web"], ["db"]],), ([["web"], [], ["db"]],)),
    "swapped-monitors": (([["web"]], [["db"]]), ([["db"]], [["web"]])),
    "to-another-monitors-second-viewport": (
        ([["web", "db"]], [["api"]]),
        ([["web"]], [["api"], ["db"]]),
    ),
}


def _expected(layout: Sequence[Sequence[Sequence[str]]]) -> dict[str, list[tuple[str, int]]]:
    return {
        cid: [(f"cpsm-group-grp-mon-{m}", v)]
        for m, viewports in enumerate(layout)
        for v, ids in enumerate(viewports)
        for cid in ids
    }


@pytest.mark.parametrize("edit", list(_EDITS))
def test_editing_a_running_layout_moves_the_live_panes(rig: Rig, edit: str) -> None:
    before_layout, after_layout = _EDITS[edit]
    _launch_laid_out(rig, _laid_out(*before_layout))
    assert _placed(rig) == _expected(before_layout)
    running = _identity(rig)

    result = _launch_laid_out(rig, _laid_out(*after_layout))

    assert result.warnings == []
    assert _identity(rig) == running  # the same processes, one of each
    assert _placed(rig) == _expected(after_layout)
    assert len(rig.panes()) == len(running)  # and nothing beside them
    # The next launch finds everything where the status lookup looks for it.
    _launch_laid_out(rig, _laid_out(*after_layout))
    assert _identity(rig) == running
    assert _placed(rig) == _expected(after_layout)


# id: (layout before, layout after); "db" is in the first and not the second
_REMOVALS = {
    "viewport-removed": (([["web"], ["db"]],), ([["web"]],)),
    "viewport-emptied": (([["web"], ["db"]],), ([["web"], []],)),
    "first-viewport-emptied": (([["db"], ["web"]],), ([[], ["web"]],)),
    "middle-viewport-emptied": (([["web"], ["db"], ["api"]],), ([["web"], [], ["api"]],)),
    "monitor-removed": (([["web"]], [["db"]]), ([["web"]],)),
}


@pytest.mark.parametrize("users", [None, "running", "exited"])
@pytest.mark.parametrize("removal", list(_REMOVALS))
def test_removing_from_a_running_layout_stops_only_cpsms_pane(
    rig: Rig, removal: str, users: str | None
) -> None:
    before_layout, after_layout = _REMOVALS[removal]
    _launch_laid_out(rig, _laid_out(*before_layout))
    ((_, _, db, _),) = _where(rig)["db"]
    theirs: dict[str, tuple[str, int | None, bool]] = {}
    if users:
        split = rig.backend.split_pane(db, "h").id
        rig.backend.respawn_pane(split, _USER_WORK)
        if users == "exited":
            rig.exit_pane(split)
        theirs = {split: rig.panes()[split]}
    kept = {cid: at for cid, at in _identity(rig).items() if cid != "db"}

    _launch_laid_out(rig, _laid_out(*after_layout))

    assert _identity(rig) == kept
    after = rig.panes()
    assert db not in after
    assert {p: after.get(p) for p in theirs} == theirs
    assert len(after) == len(kept) + len(theirs)


def test_a_group_session_with_only_exited_panes_is_kept(rig: Rig) -> None:
    rig.session("mine", [None])  # keeps the server, so pane ids are not reused
    rig.session(_MON0, ["web"])
    ((_, pane),) = rig.live("web")
    rig.exit_pane(pane)

    _launch_laid_out(rig, _laid_out([["web"]]))

    assert rig.live("web") == [(_MON0, pane)]


def test_a_second_copy_in_another_window_is_stopped(rig: Rig) -> None:
    rig.session(_MON0, ["web"], ["web"])
    first = rig.live("web")[0]

    _launch_laid_out(rig, _laid_out([["web"], ["db"]]))

    assert rig.live("web") == [first]


def test_a_layout_with_no_pane_left_leaves_the_sessions(rig: Rig) -> None:
    _launch_laid_out(rig, _laid_out([["web", "db"]]))
    running = _identity(rig)

    _launch_laid_out(rig, _laid_out([[]]))

    assert _identity(rig) == running


def test_a_recreated_first_window_keeps_its_exited_pane(rig: Rig) -> None:
    _launch_laid_out(rig, _laid_out([["web"], ["db"]]))
    _launch_laid_out(rig, _laid_out([[], ["db"]]))  # window 0 goes with its pane

    _launch_laid_out(rig, _laid_out([["web"], ["db"]]))

    option = subprocess.run(
        [
            "tmux",
            "-S",
            str(rig.tmp / "own"),
            "show-options",
            "-wv",
            "-t",
            f"={_MON0}:0",
            "remain-on-exit",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert option.stdout.strip() == "on"


def test_a_pane_that_cannot_be_moved_is_left_running(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _launch_laid_out(rig, _laid_out([["web"], ["db"]]))
    running = _identity(rig)

    def _refuse(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("no room")

    monkeypatch.setattr(rig.backend, "join_pane", _refuse)

    result = _launch_laid_out(rig, _laid_out([["web", "db"]]))

    assert _identity(rig) == running
    assert any("could not move pane" in w for w in result.warnings), result.warnings


# ---------------------------------------------------------------------------
# One connection on several slots
# ---------------------------------------------------------------------------

# id: monitors of viewports of connection ids (a viewport takes an id once)
_REPEATED = {
    "two-monitors": ([["web"]], [["web"]]),
    "two-monitors-beside-others": ([["web", "db"]], [["web", "api"]]),
    "second-viewport-of-the-second-monitor": ([["web"]], [["db"], ["web"]]),
    "twice-in-two-viewports-and-once-more": ([["web"], ["web", "db"]], [["web"]]),
    "three-monitors": ([["web"]], [["web"]], [["web"]]),
}


def _slots(layout: Sequence[Sequence[Sequence[str]]]) -> list[tuple[str, int, str]]:
    """``(session, window, connection id)`` of every slot."""
    return sorted(
        (f"cpsm-group-grp-mon-{m}", v, cid)
        for m, viewports in enumerate(layout)
        for v, ids in enumerate(viewports)
        for cid in ids
    )


def _filled(rig: Rig) -> list[tuple[str, int, str]]:
    return sorted(
        (session, window, cid) for cid, at in _where(rig).items() for session, window, _, _ in at
    )


@pytest.mark.parametrize("repeat", list(_REPEATED))
def test_relaunching_keeps_each_copy_of_a_repeated_connection(rig: Rig, repeat: str) -> None:
    layout = _REPEATED[repeat]
    doc = _laid_out(*layout)
    _launch_laid_out(rig, doc)
    assert _filled(rig) == _slots(layout)
    before = rig.panes()

    for _ in range(3):
        result = _launch_laid_out(rig, doc)

        assert result.warnings == []
        assert rig.panes() == before  # same panes, same processes


# id: (layout before, layout after); every process running before must remain
_REPEATS_EDITED = {
    "a-second-monitor-wants-it": (([["web"]], [["db"]]), ([["web"]], [["web", "db"]])),
    "a-copy-changes-monitor": (
        ([["web"]], [["web"]]),
        ([["web"]], [["db"]], [["web"]]),
    ),
    "a-second-viewport-wants-it": (([["web"]],), ([["web"], ["web"]],)),
}


@pytest.mark.parametrize("edit", list(_REPEATS_EDITED))
def test_editing_a_layout_keeps_copies_that_are_already_in_place(rig: Rig, edit: str) -> None:
    before_layout, after_layout = _REPEATS_EDITED[edit]
    _launch_laid_out(rig, _laid_out(*before_layout))
    running = _where(rig)["web"]

    _launch_laid_out(rig, _laid_out(*after_layout))

    assert _filled(rig) == _slots(after_layout)
    after = _where(rig)["web"]
    assert {(pane, pid) for _, _, pane, pid in running} <= {
        (pane, pid) for _, _, pane, pid in after
    }
    # A copy whose slot still wants it has not moved.
    wanted = _slots(after_layout)
    assert {at for at in running if (at[0], at[1], "web") in wanted} <= set(after)


def test_only_a_surplus_copy_moves_to_the_monitor_without_one(rig: Rig) -> None:
    rig.session(_MON0, ["web"])
    rig.session("cpsm-web", ["web"])
    running = _identity(rig)
    layout = ([["web"]], [["web"]])

    _launch_laid_out(rig, _laid_out(*layout))

    assert _identity(rig) == running
    assert _filled(rig) == _slots(layout)


def test_the_copy_already_in_the_wanting_window_stays(rig: Rig) -> None:
    rig.session(_MON0, ["web"], ["web"])
    first, second = (pane for _, pane in rig.live("web"))
    layout = ([["web"], ["db"]], [["web"]])

    _launch_laid_out(rig, _laid_out(*layout))

    assert _filled(rig) == _slots(layout)
    assert [(session, window, pane) for session, window, pane, _ in _where(rig)["web"]] == [
        (_MON0, 0, first),
        (_MON1, 0, second),
    ]


def test_the_groups_own_surplus_copy_moves_before_anyone_elses(rig: Rig) -> None:
    rig.session(_MON1, ["web"])  # a monitor the layout no longer has
    ((_, ours),) = rig.live("web")
    rig.session("cpsm-web", ["web"])
    theirs = next(pane for where, pane in rig.live("web") if where == "cpsm-web")

    _launch_laid_out(rig, _laid_out([["web"]]))

    assert sorted(rig.live("web")) == [(_MON0, ours), ("cpsm-web", theirs)]


# ---------------------------------------------------------------------------
# Reconnect and adopt when a connection runs more than once
# ---------------------------------------------------------------------------


def _click_row(window: Any, rig: Rig, pane_id: str) -> None:
    """ "Reconnect" on the Active Sessions row of *pane_id*."""
    (command,) = [p.start_command for p in rig.backend.list_panes(None) if p.id == pane_id]
    window._services.status_poller = SimpleNamespace(
        last_snapshot=[SimpleNamespace(pane_id=pane_id, start_command=command)]
    )
    window._on_active_session_reconnect(pane_id)


@pytest.mark.parametrize("exited", [False, True], ids=["running", "exited"])
@pytest.mark.parametrize("clicked", [0, 1], ids=["monitor-0", "monitor-1"])
def test_reconnect_on_a_row_restarts_that_pane_and_says_what_it_stopped(
    rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch, clicked: int, exited: bool
) -> None:
    rig.session(_MON0, ["web"])
    rig.session(_MON1, ["web"])
    panes = dict(rig.live("web"))
    session = [_MON0, _MON1][clicked]
    other = [_MON1, _MON0][clicked]
    pane = panes[session]
    if exited:
        rig.exit_pane(pane)
    pid = rig.panes()[pane][1]
    window = _window(qtbot, rig, monkeypatch)

    _click_row(window, rig, pane)

    assert rig.live("web") == [(session, pane)]
    assert rig.panes()[pane][1] != pid
    (note,) = window.shown_warnings
    assert f"Stopped another running copy of 'web' in session '{other}'" in note


def test_reconnect_from_the_sidebar_says_what_it_stopped(
    rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.session(_MON0, ["web"])
    rig.session(_MON1, ["web"])
    window = _window(qtbot, rig, monkeypatch)

    window._reconnect_connection(window._document.connections[0])

    assert len(rig.live("web")) == 1
    (note,) = window.shown_warnings
    assert "Stopped another running copy of 'web'" in note


@pytest.mark.parametrize("clicked", ["cpsm-mine-web", "cpsm-web"])
def test_reconnect_on_a_row_leaves_the_other_scopes_copy(
    rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch, clicked: str
) -> None:
    rig.session("cpsm-web", ["web"])
    rig.session("cpsm-mine-web", ["web"])
    panes = dict(rig.live("web"))
    before = rig.panes()
    window = _window(qtbot, rig, monkeypatch)
    window._document = _document("mine")

    _click_row(window, rig, panes[clicked])

    assert window.shown_warnings == []
    assert dict(rig.live("web")) == panes
    changed = [pane for pane, value in rig.panes().items() if value != before[pane]]
    assert changed == [panes[clicked]]


def test_a_legacy_copy_is_the_one_reconnected_whichever_row_is_clicked(
    rig: Rig, qtbot: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _start_legacy(rig)
    subprocess.run(
        [
            "tmux",
            "-S",
            str(rig.legacy_socket),
            "new-session",
            "-d",
            "-s",
            _MON1,
            rig.launcher("web"),
        ],
        check=True,
    )
    rig.session(_MON0, ["db", "web"])
    panes = dict(rig.live("web"))
    pid = rig.panes()[panes[_MON1]][1]
    window = _window(qtbot, rig, monkeypatch)

    _click_row(window, rig, panes[_MON0])

    assert rig.live("web") == [(_MON1, panes[_MON1])]
    assert rig.panes()[panes[_MON1]][1] != pid


@pytest.mark.parametrize(
    "running", [None, _MON0, _MON1, "cpsm-web"], ids=["nothing", "mon-0", "mon-1", "own"]
)
def test_adopting_a_connection_listed_twice_resumes_it_once(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    outside: subprocess.Popen[bytes],
    running: str | None,
) -> None:
    if running is not None:
        rig.session(running, ["web"])
    group = Group(id="grp", name="G", members=["web"], default_layout_id="layout")
    window, shown = _outside_window(rig, qtbot, monkeypatch, outside, group)
    window._document = window._document.model_copy(
        update={"screen_layouts": [_screens([["web"]], [["web"]])]}
    )
    _answer_dialogs(monkeypatch, "adopt")

    _launch_from(window, "group")

    assert shown == []
    outside.wait(timeout=10)
    live = rig.live("web")
    assert sorted(where for where, _ in live) == [_MON0, _MON1]
    assert [_continued(rig, pane) for _, pane in live].count(True) == 1


@pytest.mark.parametrize("entry", ["group", "discovered-row"])
def test_adopting_over_two_running_copies_says_what_it_stopped(
    rig: Rig,
    qtbot: Any,
    monkeypatch: pytest.MonkeyPatch,
    outside: subprocess.Popen[bytes],
    entry: str,
) -> None:
    rig.session(_MON0, ["web"])
    rig.session(_MON1, ["web"])
    group = Group(id="grp", name="G", members=["web"], default_layout_id="layout")
    window, shown = _outside_window(rig, qtbot, monkeypatch, outside, group)
    window._document = window._document.model_copy(
        update={"screen_layouts": [_screens([["web"]], [["web"]])]}
    )
    _answer_dialogs(monkeypatch, "adopt")

    if entry == "group":
        _launch_from(window, entry)
    else:
        found = window._services.discovery.find_for_connection(window._document, "web")
        window._adopt_discovered_session(found, "web")

    (note,) = shown
    assert "Stopped another running copy of 'web'" in note
    outside.wait(timeout=10)
    continued = [_continued(rig, pane) for _, pane in rig.live("web")]
    # The group launch starts the stopped copy again, without --continue.
    assert sorted(continued) == ([False, True] if entry == "group" else [True])
