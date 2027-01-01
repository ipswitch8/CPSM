# -*- coding: utf-8 -*-
"""Error reporting around drops, Stop, server notices and launch warnings."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from cpsm.platform.process_runner import ProcessRunner
from cpsm.platform.routing_backend import RoutingTmuxBackend
from cpsm.platform.tmux_backend import (
    _MARKER,
    DedicatedServerError,
    ServerQueryError,
    TmuxBackend,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="tmux sockets")

_MARKUP = '<b>bold</b> &lt; <img src="nowhere">'
_MAIN_WINDOW = Path(__file__).parents[2] / "cpsm" / "ui" / "main_window.py"


def _warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from PySide6.QtWidgets import QMessageBox

    shown: list[str] = []
    monkeypatch.setattr(
        QMessageBox, "warning", staticmethod(lambda _parent, _title, text, *a: shown.append(text))
    )
    return shown


def test_a_drop_failure_from_a_healthy_own_server_propagates() -> None:
    from cpsm.controllers.layout_controller import _reports_refusal

    error = subprocess.CalledProcessError(1, ["tmux", "join-pane"], "", "no space for new pane")

    class _Controller:
        _backend = MagicMock()
        server_refused = MagicMock()

        @_reports_refusal
        def on_drop(self) -> None:
            raise error

    controller = _Controller()
    controller._backend.own_server_problem.return_value = None

    with pytest.raises(subprocess.CalledProcessError) as caught:
        controller.on_drop()

    assert caught.value is error
    controller.server_refused.emit.assert_not_called()


class _LegacyServer(ProcessRunner):
    """A legacy server that answers *fail* commands with an error."""

    def __init__(self, sessions: str, fail: tuple[str, ...]) -> None:
        self.sessions = sessions
        self.fail = fail

    def run(self, argv, **kwargs):  # type: ignore[no-untyped-def, override]
        if "-V" in argv:
            return subprocess.CompletedProcess(argv, 0, "tmux 3.4", "")
        if any(word in argv for word in self.fail):
            if kwargs.get("check", True):
                raise subprocess.CalledProcessError(1, argv, "", "protocol version mismatch")
            return subprocess.CompletedProcess(argv, 1, "", "protocol version mismatch")
        out = self.sessions if "list-sessions" in argv else ""
        return subprocess.CompletedProcess(argv, 0, out, "")


class _EmptyServer(ProcessRunner):
    def run(self, argv, **kwargs):  # type: ignore[no-untyped-def, override]
        if "-V" in argv:
            return subprocess.CompletedProcess(argv, 0, "tmux 3.4", "")
        if "kill-session" in argv:
            raise subprocess.CalledProcessError(1, argv, "", "can't find session")
        return subprocess.CompletedProcess(argv, 0, "", "")


def _window_over(legacy: ProcessRunner, tmp_path: Path):  # type: ignore[no-untyped-def]
    from cpsm.services.session_service import SessionService
    from cpsm.ui.main_window import MainWindow

    primary = TmuxBackend(socket_name="x", dedicated=True, runner=_EmptyServer())
    old = TmuxBackend(socket_name="old", start_server=False, runner=legacy)
    services = MagicMock()
    services.session = SessionService(
        MagicMock(),
        RoutingTmuxBackend(primary, [old]),
        MagicMock(),
        MagicMock(),
        launcher_tmp_dir=tmp_path,
    )
    return MainWindow(services=services)


@pytest.mark.parametrize(
    "fail",
    [("list-sessions", "list-panes", "kill-session"), ("kill-session",)],
    ids=["server-erroring", "kill-fails"],
)
@pytest.mark.parametrize("action", ["connection", "group"])
def test_stop_does_not_claim_success_for_a_session_it_could_not_kill(
    qapp, monkeypatch, tmp_path: Path, action: str, fail: tuple[str, ...]
) -> None:
    shown = _warnings(monkeypatch)
    window = _window_over(_LegacyServer(f"$1|cpsm-web|0|0|{_MARKER}", fail), tmp_path)

    if action == "connection":
        window._stop_connection(MagicMock(id="web"))
    else:
        window._stop_group(MagicMock(id="g", members=["web"]))

    assert len(shown) == 1, shown
    assert "Stopped" not in window.statusBar().currentMessage()
    window.close()


@pytest.mark.parametrize("action", ["connection", "group"])
def test_stopping_a_session_that_is_not_running_is_not_a_failure(
    qapp, monkeypatch, tmp_path: Path, action: str
) -> None:
    shown = _warnings(monkeypatch)
    window = _window_over(_LegacyServer("", ()), tmp_path)

    if action == "connection":
        window._stop_connection(MagicMock(id="web"))
    else:
        window._stop_group(MagicMock(id="g", members=["web"]))

    assert shown == []
    assert "Stopped" in window.statusBar().currentMessage()
    window.close()


def _long_error() -> subprocess.CalledProcessError:
    return subprocess.CalledProcessError(1, ["tmux", "list-sessions"], "", "x" * 100_000)


@pytest.mark.parametrize("kind", ["query", "dedicated"])
def test_tmux_error_text_is_bounded(kind: str) -> None:
    error = _long_error()
    if kind == "query":
        text = str(ServerQueryError(1, error.cmd, "", error.stderr))
    else:
        text = str(DedicatedServerError(error, "-L x"))

    assert len(text) < 1000 and "xxxx" in text


def test_legacy_server_error_text_is_bounded() -> None:
    legacy = TmuxBackend(socket_name="old", start_server=False, runner=_EmptyServer())
    routing = RoutingTmuxBackend(
        TmuxBackend(socket_name="x", dedicated=True, runner=_EmptyServer()), [legacy]
    )

    routing._note_error(0, _long_error())

    (problem,) = routing.server_problems()
    assert len(problem) < 1000 and "xxxx" in problem


def test_no_dialog_is_given_an_exception_as_markup() -> None:
    """Every QMessageBox call showing ``str(exc)`` goes through ``_literal``."""
    tree = ast.parse(_MAIN_WINDOW.read_text(encoding="utf-8"))
    raw: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        owner = node.func.value
        if not isinstance(owner, ast.Name) or owner.id != "QMessageBox":
            continue
        for argument in node.args[2:3]:
            if isinstance(argument, ast.Call) and getattr(argument.func, "id", "") == "_literal":
                continue
            names = {n.id for n in ast.walk(argument) if isinstance(n, ast.Name)}
            if "exc" in names:
                raw.append(node.lineno)
    assert raw == []


@pytest.mark.parametrize("slot", ["_on_launch_action", "_on_stop_action", "_on_reconnect_action"])
def test_an_action_failure_is_shown_literally(qapp, monkeypatch, slot: str) -> None:
    from PySide6.QtGui import Qt

    from cpsm.ui.main_window import MainWindow

    shown = _warnings(monkeypatch)
    window = MainWindow()

    def _boom() -> None:
        raise RuntimeError(_MARKUP)

    monkeypatch.setattr(window, "_get_selected_item", _boom)

    getattr(window, slot)()

    (text,) = shown
    assert Qt.mightBeRichText(text) and "&lt;b&gt;" in text
    window.close()


def test_the_own_server_notice_is_made_once(qapp) -> None:
    from cpsm.platform.tmux_backend import OWN_SERVER_PROBLEM
    from cpsm.ui.main_window import MainWindow
    from cpsm.workers.status_poller import StatusPoller

    session = MagicMock()
    session.server_problems.return_value = [f"{OWN_SERVER_PROBLEM} (mismatch)."]
    services = MagicMock()
    services.session = session
    services.status_poller = StatusPoller(MagicMock(), interval_ms=100)
    window = MainWindow(services=services)

    services.status_poller.poll_complete.emit([])
    notice = window._own_server_notice
    services.status_poller.poll_complete.emit([])

    assert window._own_server_notice is notice
    window.close()


def test_a_scene_shows_its_own_warning_not_a_groups(qapp, monkeypatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    from cpsm.services.session_service import (
        UNANSWERED_SERVER,
        GroupLaunchResult,
        SceneLaunchResult,
    )
    from cpsm.ui.main_window import MainWindow

    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "exec", lambda box: shown.append(box.text()) or 0)
    scene_warning = f"{UNANSWERED_SERVER} (x); web, db may now be running twice."
    group = GroupLaunchResult(
        True, "g", "cpsm-g", warnings=[f"{UNANSWERED_SERVER} (x); web may now be running twice."]
    )
    window = MainWindow()

    window._report_launch_errors(
        SceneLaunchResult(True, "s", group_results=[group], warnings=[scene_warning])
    )

    assert shown == [scene_warning]
    window.close()
