# -*- coding: utf-8 -*-
"""Tests for cpsm.app — first-run welcome dispatch wiring in run_gui().

Covers the dispatch logic: how `run_gui()` and `_run_first_run_flow()` route
based on the user's WelcomeDialog choice. The dialog widget itself is covered
in tests/ui/test_welcome.py.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# Ensure offscreen Qt platform before any Qt imports
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from cpsm.data.schema import CpsmDocument, Settings
from cpsm.ui.dialogs.welcome import WelcomeDialog


@pytest.fixture
def fake_services():
    """A SimpleNamespace whose members are MagicMocks."""
    return SimpleNamespace(
        config=MagicMock(),
        session=MagicMock(),
        layout=MagicMock(),
        templates=MagicMock(),
        repository=MagicMock(),
    )


@pytest.fixture
def empty_doc() -> CpsmDocument:
    return CpsmDocument(
        schema_version=1,
        settings=Settings(),
        ssh_keys=[],
        connections=[],
        groups=[],
        screen_layouts=[],
        scenes=[],
        launch_templates=[],
    )


def _stub_dialog_exec(monkeypatch, choice: WelcomeDialog.Choice, source_path=None):
    """Patch WelcomeDialog.exec so the dispatch sees the requested choice
    without spinning a real event loop. Uses a real WelcomeDialog instance so
    the `is`-comparison against the real Choice enum works.
    """

    def fake_exec(self):
        self._choice = choice
        self._source_path = source_path
        return 1 if choice is not WelcomeDialog.Choice.CANCEL else 0

    monkeypatch.setattr(WelcomeDialog, "exec", fake_exec)


# ---------------------------------------------------------------------------
# _run_first_run_flow — branch on each Choice
# ---------------------------------------------------------------------------


class TestFirstRunFlowBranches:
    def test_cancel_returns_none(self, qapp, fake_services, tmp_path, monkeypatch) -> None:
        from cpsm.app import _run_first_run_flow

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        _stub_dialog_exec(monkeypatch, WelcomeDialog.Choice.CANCEL)

        result = _run_first_run_flow(fake_services, None)
        assert result is None

    def test_empty_writes_minimal_doc(self, qapp, fake_services, tmp_path, monkeypatch) -> None:
        from cpsm.app import _run_first_run_flow

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        _stub_dialog_exec(monkeypatch, WelcomeDialog.Choice.EMPTY)

        result = _run_first_run_flow(fake_services, None)

        assert result is not None
        assert fake_services.repository.save.called, "Empty branch must save the new doc"
        saved_doc = fake_services.repository.save.call_args.args[0]
        assert isinstance(saved_doc, CpsmDocument)
        assert saved_doc.connections == []
        assert saved_doc.groups == []

    def test_open_returns_user_picked_path(
        self, qapp, fake_services, tmp_path, monkeypatch
    ) -> None:
        from cpsm.app import _run_first_run_flow

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        picked = tmp_path / "my-config.yaml"
        _stub_dialog_exec(monkeypatch, WelcomeDialog.Choice.OPEN, source_path=picked)

        result = _run_first_run_flow(fake_services, None)
        assert result == picked
        assert not fake_services.repository.save.called

    def test_import_runs_import_service(self, qapp, fake_services, tmp_path, monkeypatch) -> None:
        from cpsm.app import _run_first_run_flow

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        legacy = tmp_path / "legacy.yaml"
        legacy.write_text("projects: []\n")
        _stub_dialog_exec(monkeypatch, WelcomeDialog.Choice.IMPORT, source_path=legacy)

        with patch("cpsm.services.import_service.ImportService") as mock_import_class:
            result = _run_first_run_flow(fake_services, None)

        assert result is not None
        assert mock_import_class.return_value.import_legacy_to.called
        call_args = mock_import_class.return_value.import_legacy_to.call_args
        assert call_args.args[0] == legacy

    def test_import_with_no_source_returns_none(
        self, qapp, fake_services, tmp_path, monkeypatch
    ) -> None:
        """IMPORT but source_path is None — exits gracefully."""
        from cpsm.app import _run_first_run_flow

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        _stub_dialog_exec(monkeypatch, WelcomeDialog.Choice.IMPORT, source_path=None)

        result = _run_first_run_flow(fake_services, None)
        assert result is None


# ---------------------------------------------------------------------------
# run_gui — fast path when config exists, vs. welcome path when it doesn't
# ---------------------------------------------------------------------------


class TestRunGuiDispatch:
    def test_existing_config_skips_welcome(self, qapp, fake_services, tmp_path, empty_doc) -> None:
        """If the resolved config exists, run_gui loads it directly."""
        config_path = tmp_path / ".cpsm.yaml"
        config_path.write_text("schema_version: 1\nsettings: {}\n", encoding="utf-8")

        with (
            patch("cpsm.app._make_services", return_value=fake_services),
            patch("cpsm.app._run_first_run_flow") as mock_flow,
            patch("cpsm.ui.main_window.MainWindow") as mock_window_class,
        ):
            fake_services.config.load.return_value = empty_doc
            # qapp is a real QApplication; stub its exec()
            with patch.object(qapp, "exec", return_value=0):
                from cpsm.app import run_gui

                rc = run_gui(config_path=config_path)

        assert rc == 0
        assert not mock_flow.called, "welcome flow must not run when config exists"
        mock_window_class.assert_called_once()

    def test_missing_config_runs_welcome(self, qapp, fake_services, tmp_path, empty_doc) -> None:
        """If the resolved config doesn't exist, run_gui invokes the welcome flow."""
        config_path = tmp_path / "nope.yaml"
        chosen_path = tmp_path / "chosen.yaml"
        chosen_path.write_text("schema_version: 1\nsettings: {}\n")

        with (
            patch("cpsm.app._make_services", return_value=fake_services),
            patch("cpsm.app._run_first_run_flow", return_value=chosen_path) as mock_flow,
            patch("cpsm.ui.main_window.MainWindow") as mock_window_class,
        ):
            fake_services.config.load.return_value = empty_doc
            with patch.object(qapp, "exec", return_value=0):
                from cpsm.app import run_gui

                rc = run_gui(config_path=config_path)

        assert rc == 0
        mock_flow.assert_called_once()
        mock_window_class.assert_called_once()

    def test_welcome_cancel_exits_without_main_window(self, qapp, fake_services, tmp_path) -> None:
        """If welcome flow returns None (Cancel), main window is not shown."""
        config_path = tmp_path / "nope.yaml"

        with (
            patch("cpsm.app._make_services", return_value=fake_services),
            patch("cpsm.app._run_first_run_flow", return_value=None),
            patch("cpsm.ui.main_window.MainWindow") as mock_window_class,
        ):
            from cpsm.app import run_gui

            rc = run_gui(config_path=config_path)

        assert rc == 0
        assert not mock_window_class.called, "main window must not show when user cancels"


# ---------------------------------------------------------------------------
# _make_services — basic shape
# ---------------------------------------------------------------------------


def test_make_services_returns_full_stack() -> None:
    """_make_services should produce a SimpleNamespace with all expected attrs."""
    from cpsm.app import _make_services

    services = _make_services()
    for name in ("config", "session", "layout", "templates", "repository"):
        assert hasattr(services, name), f"missing attr: {name}"


# ---------------------------------------------------------------------------
# Fix #8 — config_path persistence
# ---------------------------------------------------------------------------


class TestConfigPathPersistence:
    """run_gui sets services.config_path = target after loading the config."""

    def test_existing_config_sets_config_path(
        self, qapp, fake_services, tmp_path, empty_doc
    ) -> None:
        """When config exists, services.config_path must be set to that path."""
        config_path = tmp_path / ".cpsm.yaml"
        config_path.write_text("schema_version: 1\nsettings: {}\n", encoding="utf-8")

        with (
            patch("cpsm.app._make_services", return_value=fake_services),
            patch("cpsm.app._run_first_run_flow"),
            patch("cpsm.ui.main_window.MainWindow"),
        ):
            fake_services.config.load.return_value = empty_doc
            with patch.object(qapp, "exec", return_value=0):
                from cpsm.app import run_gui

                run_gui(config_path=config_path)

        assert fake_services.config_path == config_path

    def test_welcome_flow_sets_config_path(self, qapp, fake_services, tmp_path, empty_doc) -> None:
        """When welcome flow picks a path, services.config_path must be that path."""
        config_path = tmp_path / "nope.yaml"
        chosen_path = tmp_path / "chosen.yaml"
        chosen_path.write_text("schema_version: 1\nsettings: {}\n", encoding="utf-8")

        with (
            patch("cpsm.app._make_services", return_value=fake_services),
            patch("cpsm.app._run_first_run_flow", return_value=chosen_path),
            patch("cpsm.ui.main_window.MainWindow"),
        ):
            fake_services.config.load.return_value = empty_doc
            with patch.object(qapp, "exec", return_value=0):
                from cpsm.app import run_gui

                run_gui(config_path=config_path)

        assert fake_services.config_path == chosen_path


# ---------------------------------------------------------------------------
# Fix #2 — status_poller started in run_gui
# ---------------------------------------------------------------------------


class TestStatusPollerStarted:
    def test_status_poller_started_when_present(
        self, qapp, fake_services, tmp_path, empty_doc
    ) -> None:
        """run_gui calls status_poller.start() when the attribute is present."""
        config_path = tmp_path / ".cpsm.yaml"
        config_path.write_text("schema_version: 1\nsettings: {}\n", encoding="utf-8")

        fake_services.status_poller = MagicMock()
        fake_services.config_path = None

        with (
            patch("cpsm.app._make_services", return_value=fake_services),
            patch("cpsm.app._run_first_run_flow"),
            patch("cpsm.ui.main_window.MainWindow"),
        ):
            fake_services.config.load.return_value = empty_doc
            with patch.object(qapp, "exec", return_value=0):
                from cpsm.app import run_gui

                run_gui(config_path=config_path)

        fake_services.status_poller.start.assert_called_once()

    def test_make_services_includes_status_poller(self) -> None:
        """_make_services now includes a status_poller attribute."""
        from cpsm.app import _make_services

        services = _make_services()
        assert hasattr(services, "status_poller"), "status_poller missing from services"

    def test_make_services_includes_config_path(self) -> None:
        """_make_services now includes config_path=None."""
        from cpsm.app import _make_services

        services = _make_services()
        assert hasattr(services, "config_path"), "config_path missing from services"
        assert services.config_path is None

    def test_make_services_includes_key_service(self) -> None:
        """_make_services now includes key_service."""
        from cpsm.app import _make_services

        services = _make_services()
        assert hasattr(services, "key_service"), "key_service missing from services"


@pytest.mark.parametrize("available", [True, False])
def test_legacy_server_is_moved_only_when_scopes_work(
    qapp, fake_services, tmp_path, empty_doc, monkeypatch, available
) -> None:
    from cpsm import app
    from cpsm.platform import scope_isolation

    config_path = tmp_path / ".cpsm.yaml"
    config_path.write_text("schema_version: 1\nsettings: {}\n", encoding="utf-8")
    fake_services.config.load.return_value = empty_doc
    status = scope_isolation.IsolationStatus(supported=True, available=available)
    monkeypatch.setattr(scope_isolation, "activate", lambda: status)
    move = app._relocate_legacy_servers
    threads = []
    monkeypatch.setattr(app, "_relocate_legacy_servers", lambda s: threads.append(move(s)))

    with (
        patch("cpsm.app._make_services", return_value=fake_services),
        patch("cpsm.ui.main_window.MainWindow"),
        patch.object(qapp, "exec", return_value=0),
    ):
        app.run_gui(config_path=config_path)

    for thread in threads:
        thread.join(10)
    assert fake_services.session._backend.relocate_legacy_servers.called is available


def test_a_server_that_stops_answering_is_explained_once_and_warned_per_launch(
    qapp, monkeypatch
) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QMessageBox

    from cpsm.services.session_service import UNANSWERED_SERVER, LaunchResult
    from cpsm.ui.main_window import MainWindow
    from cpsm.workers.status_poller import StatusPoller

    shown: list[str] = []
    formats: list[Qt.TextFormat] = []

    def _exec(box: QMessageBox) -> int:
        shown.append(box.text())
        formats.append(box.textFormat())
        return 0

    monkeypatch.setattr(QMessageBox, "exec", _exec)
    session = MagicMock()
    session.server_problems.return_value = ["socket s: protocol version mismatch"]
    services = MagicMock()
    services.session = session
    services.status_poller = StatusPoller(MagicMock(), interval_ms=100)
    window = MainWindow(services=services)

    # The signal a finished status poll sends.
    services.status_poller.poll_complete.emit([])
    notice = window._server_notice
    services.status_poller.poll_complete.emit([])

    assert window._server_notice is notice and not notice.isModal()
    assert "protocol version mismatch" in notice.text()
    assert notice.textFormat() == Qt.TextFormat.PlainText
    warning = f"{UNANSWERED_SERVER} (x); web may now be running twice."
    result = LaunchResult(True, "cpsm-web", "web", warnings=[warning, "something else"])
    assert window._report_launch_errors(result)
    assert shown == [warning]
    assert formats == [Qt.TextFormat.PlainText]
    window.close()


@pytest.mark.parametrize("command", ["launch", "launch-group", "launch-scene"])
def test_every_cli_launch_prints_its_warnings(monkeypatch, capsys, command) -> None:
    from cpsm import cli
    from cpsm.services.session_service import (
        GroupLaunchResult,
        LaunchResult,
        SceneLaunchResult,
    )

    services = MagicMock()
    services.session.launch.return_value = LaunchResult(True, "cpsm-x", "x", warnings=["twice"])
    services.session.launch_group.return_value = GroupLaunchResult(
        True, "x", "cpsm-x", warnings=["twice"]
    )
    services.session.launch_scene.return_value = SceneLaunchResult(True, "x", warnings=["twice"])
    monkeypatch.setattr(cli, "_make_services", lambda: services)
    monkeypatch.setattr(cli, "_activate_isolation", lambda: None)
    monkeypatch.setattr(cli, "_report_placement", lambda svc: None)

    assert cli.dispatch([command, "x"]) == 0

    assert "[WARN] twice" in capsys.readouterr().out


def test_a_scene_warning_names_the_connections_of_every_group(
    monkeypatch, capsys, tmp_path
) -> None:
    """The real SessionService, over a backend whose legacy server is silent."""

    from cpsm import cli
    from cpsm.data.schema import Group, LocalShellConnection, Scene
    from cpsm.platform.base import Pane
    from cpsm.services.session_service import UNANSWERED_SERVER, SessionService

    ids = ("web", "db")
    doc = CpsmDocument(
        connections=[
            LocalShellConnection(id=i, launch_profile="local-shell", project_folder="work")
            for i in ids
        ],
        groups=[Group(id=f"g-{i}", name=i, members=[i]) for i in ids],
        scenes=[Scene(id="day", groups=[f"g-{i}" for i in ids])],
    )
    backend = MagicMock()
    backend.is_legacy.return_value = False
    backend.own_server_problem.return_value = None
    backend.server_problems.return_value = ["socket old: no answer"]
    # Nothing is found running, so the scene starts both.
    backend.list_sessions.return_value = []
    backend.list_panes.return_value = [
        Pane(
            id=f"%{n}",
            session=f"cpsm-{i}",
            window_index=0,
            pane_index=0,
            pid=None,
            dead=False,
            current_command="bash",
            width=80,
            height=24,
            start_command=f"bash launchers/cpsm-launcher-{i}-abcdef12.sh",
        )
        for n, i in enumerate(ids)
    ]
    config = MagicMock()
    config.load.return_value = doc
    for kind, items in (
        ("connection", doc.connections),
        ("group", doc.groups),
        ("scene", doc.scenes),
    ):
        lookup = {item.id: item for item in items}
        getattr(config, f"find_{kind}").side_effect = lambda d, key, found=lookup: found.get(key)
    templates = MagicMock()
    templates.render.return_value = "exec sleep 1\n"
    service = SessionService(config, backend, templates, MagicMock(), launcher_tmp_dir=tmp_path)
    monkeypatch.setattr(service, "_open_terminal", lambda *args, **kwargs: None)
    of_scene = (
        f"{UNANSWERED_SERVER} (socket old: no answer); sessions on it can't be checked, "
        "so web, db may now be running twice."
    )

    assert service.launch_scene(doc, "day").warnings == [of_scene]

    monkeypatch.setattr(
        cli, "_make_services", lambda: SimpleNamespace(session=service, config=config)
    )
    monkeypatch.setattr(cli, "_activate_isolation", lambda: None)
    monkeypatch.setattr(cli, "_report_placement", lambda svc: None)
    assert cli.dispatch(["launch-scene", "day"]) == 0

    warned = [line for line in capsys.readouterr().out.splitlines() if "[WARN]" in line]
    assert warned == [f"  [WARN] {of_scene}"]


def _rendered(text: str) -> str:
    """What a message box shows for *text*: markup only if Qt takes it for markup."""
    from PySide6.QtGui import Qt, QTextDocument

    if not Qt.mightBeRichText(text):
        return text
    document = QTextDocument()
    document.setHtml(text)
    return document.toPlainText()


_MARKUP = '<b>bold</b> &lt; <img src="nowhere">'


def _warnings(monkeypatch) -> list[str]:
    from PySide6.QtWidgets import QMessageBox

    shown: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda _parent, _title, text, *a: shown.append(text))
    )
    return shown


def test_a_launch_failure_is_shown_literally(qapp, monkeypatch) -> None:
    from cpsm.ui.main_window import MainWindow

    shown = _warnings(monkeypatch)
    window = MainWindow()
    message = f"c1: {_MARKUP}\nsecond line"

    window._show_launch_failure(message)

    (text,) = shown
    assert _rendered(text) == message
    # Non-breaking spaces would stop wrapping and be copied with the text.
    assert "\xa0" not in text and "&nbsp;" not in text
    window.close()


def test_a_save_failure_is_shown_literally(qapp, monkeypatch, tmp_path) -> None:
    from cpsm.ui.main_window import MainWindow

    shown = _warnings(monkeypatch)
    services = MagicMock()
    services.config_path = tmp_path / "doc.yaml"
    services.repository.save.side_effect = OSError(_MARKUP)
    window = MainWindow(services=services)

    window._save_document()

    (text,) = shown
    assert _rendered(text) == "Could not save the config:\n\nOSError: " + _MARKUP
    window.close()


_OWN = "CPSM's tmux server is not responding (<b>reply</b>). Its sessions can't be managed."


def test_the_poll_keeps_running_and_explains_an_erroring_own_server(qapp, tmp_path) -> None:
    import subprocess

    from cpsm.platform.process_runner import ProcessRunner
    from cpsm.platform.routing_backend import RoutingTmuxBackend
    from cpsm.platform.tmux_backend import TmuxBackend
    from cpsm.services.session_service import SessionService
    from cpsm.ui.main_window import MainWindow
    from cpsm.workers.status_poller import StatusPoller

    class _Mismatch(ProcessRunner):
        def run(self, argv, **kwargs):
            if "-V" in argv:
                return subprocess.CompletedProcess(argv, 0, "tmux 3.4", "")
            if kwargs.get("check", True):
                raise subprocess.CalledProcessError(1, argv, "", "protocol version mismatch")
            return subprocess.CompletedProcess(argv, 1, "", "protocol version mismatch")

    primary = TmuxBackend(socket_name="x", dedicated=True, runner=_Mismatch())
    backend = RoutingTmuxBackend(primary, [])
    services = MagicMock()
    services.session = SessionService(
        MagicMock(), backend, MagicMock(), MagicMock(), launcher_tmp_dir=tmp_path
    )
    services.status_poller = StatusPoller(backend, interval_ms=100)
    window = MainWindow(services=services)
    polls: list[object] = []

    def _count(statuses: object) -> None:
        polls.append(statuses)
        if len(polls) == 2:
            services.status_poller.stop()

    services.status_poller.poll_complete.connect(_count)
    services.status_poller.run()

    assert len(polls) == 2
    notice = window._own_server_notice
    assert not notice.isModal() and notice.objectName() == "message_own_server_not_responding"
    assert "protocol version mismatch" in notice.text() and "tmux -L x" in notice.text()
    assert getattr(window, "_server_notice", None) is None
    window.close()


@pytest.mark.parametrize("action", ["stop", "stop-group", "reconnect"])
def test_stop_and_reconnect_say_why_the_own_server_refuses(qapp, monkeypatch, action) -> None:
    from cpsm.ui.main_window import MainWindow

    shown = _warnings(monkeypatch)
    services = MagicMock()
    services.session.own_server_problem.return_value = _OWN
    # Only the first kill fails; a group's other members must still be tried.
    services.session.kill_session.side_effect = [False, True]
    window = MainWindow(services=services)
    conn = MagicMock(id="web")
    # The real relaunch can open a modal dialog.
    relaunch = MagicMock()
    monkeypatch.setattr(window, "_launch_connection", relaunch)

    if action == "stop":
        window._stop_connection(conn)
    elif action == "stop-group":
        window._stop_group(MagicMock(id="g", members=["web", "db"]))
    else:
        window._reconnect_connection(conn)

    assert [_rendered(text) for text in shown] == [_OWN]
    if action == "reconnect":
        services.session.kill_session.assert_not_called()
        relaunch.assert_not_called()
    if action == "stop-group":
        assert services.session.kill_session.call_count == 2
    assert "Stopped" not in window.statusBar().currentMessage()
    window.close()


def test_stop_group_reports_every_failure_once_after_trying_all(qapp, monkeypatch) -> None:
    from cpsm.ui.main_window import MainWindow

    shown = _warnings(monkeypatch)
    services = MagicMock()
    services.session.own_server_problem.return_value = _OWN
    services.session.kill_session.side_effect = [RuntimeError("boom"), False, False, True]
    window = MainWindow(services=services)

    window._stop_group(MagicMock(id="g", members=["a", "b", "c", "d"]))

    assert services.session.kill_session.call_count == 4
    (text,) = shown
    assert _rendered(text) == f"a: boom\n{_OWN}"
    window.close()


def _erroring_window(tmp_path, legacy_sessions: str = ""):
    """A window over the real service and router, its own tmux server erroring."""
    from cpsm.data.schema import CpsmDocument
    from cpsm.ui.main_window import MainWindow
    from tests.services.test_tmux_sockets import _own, _Server, _session_service

    server = _Server()
    legacy = _Server(broken=False, sessions=legacy_sessions)
    services = MagicMock()
    services.session = _session_service(_own(server, legacy), tmp_path)
    services.templates.render.return_value = "#!/bin/bash\n"
    window = MainWindow(services=services, document=CpsmDocument())
    return window, services, server, legacy


def test_stop_group_still_stops_the_legacy_members(qapp, monkeypatch, tmp_path) -> None:
    from cpsm.platform.tmux_backend import _MARKER

    shown = _warnings(monkeypatch)
    window, _services, _server, legacy = _erroring_window(tmp_path, f"$1|cpsm-b|0|0|{_MARKER}")

    window._stop_group(MagicMock(id="g", members=["a", "b"]))

    assert "kill-session" in legacy.commands()
    assert len(shown) == 1 and "protocol version mismatch" in shown[0]
    window.close()


def test_a_layout_resync_says_why_nothing_was_applied(qapp, monkeypatch, tmp_path) -> None:
    from tests.services.test_tmux_sockets import _READ_ONLY, _REFUSAL

    shown = _warnings(monkeypatch)
    window, _services, server, _legacy = _erroring_window(tmp_path)

    window._resync_tmux_to_layout("g")

    assert [_rendered(text) for text in shown] == [_REFUSAL]
    assert set(server.commands()) <= _READ_ONLY
    window.close()


@pytest.mark.parametrize("gesture", ["connection", "pane"])
def test_a_refused_live_drop_is_shown_and_leaves_the_document(
    qapp, monkeypatch, tmp_path, gesture
) -> None:
    from tests.services.test_tmux_sockets import _REFUSAL
    from tests.ui.test_screen_map_gestures import _make_layout, _make_pane, _make_viewport

    shown = _warnings(monkeypatch)
    window, _services, _server, _legacy = _erroring_window(tmp_path)
    layout = _make_layout(viewports=[_make_viewport(panes=[_make_pane("db")])])
    window._layout_controller.set_document(window._document)
    window._layout_controller.set_screen_layout(layout)
    window._radio_screens_live.setChecked(True)
    # What a drop that went through would do next.
    followed_up = MagicMock()
    for name in ("_save_document", "load_document", "_refresh_screens_members_list"):
        monkeypatch.setattr(window, name, getattr(followed_up, name))

    if gesture == "connection":
        window._on_screen_map_drop_connection("web", "db", "right", 0)
    else:
        window._on_screen_map_drop_pane("%0", "", "center", 0)

    assert [_rendered(text) for text in shown] == [_REFUSAL]
    assert followed_up.mock_calls == []
    window.close()


@pytest.mark.parametrize("available", [True, False], ids=["isolated", "not-isolated"])
def test_gui_startup_reports_inotify_usage_only_with_isolation(
    qapp, fake_services, tmp_path, empty_doc, monkeypatch, available
) -> None:
    from types import SimpleNamespace

    from cpsm import app

    config_path = tmp_path / ".cpsm.yaml"
    config_path.write_text("schema_version: 1\nsettings: {}\n", encoding="utf-8")
    fake_services.config.load.return_value = empty_doc
    reported: list[bool] = []

    def _isolation(services) -> None:
        services.isolation = SimpleNamespace(available=available, warning=None)
        services.slice_warning = None

    monkeypatch.setattr(app, "_start_isolation", _isolation)
    monkeypatch.setattr(app, "_report_inotify_in_background", lambda: reported.append(True))
    with (
        patch("cpsm.app._make_services", return_value=fake_services),
        patch("cpsm.ui.main_window.MainWindow"),
        patch.object(qapp, "exec", return_value=0),
    ):
        assert app.run_gui(config_path=config_path) == 0

    assert reported == ([True] if available else [])
