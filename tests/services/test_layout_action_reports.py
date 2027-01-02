# -*- coding: utf-8 -*-
"""A drop or pane action that does not happen is said, not only logged."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from cpsm.controllers.layout_controller import LayoutController


def _controller() -> LayoutController:
    controller = LayoutController(MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock())
    controller._doc = MagicMock()
    controller._screen_layout = MagicMock()
    return controller


def _viewport(name: str) -> MagicMock:
    return MagicMock(id=name)


@pytest.mark.parametrize("missing", ["connection", "launcher"])
def test_a_dropped_connection_that_cannot_be_started_is_signalled(missing: str) -> None:
    controller = _controller()
    if missing == "connection":
        controller._config.find_connection.return_value = None
    else:
        controller._templates.render.side_effect = ValueError("no such key")
    heard: list[str] = []
    controller.action_failed.connect(heard.append)

    controller.on_drop_connection("web", "%1", "right", 0)

    (message,) = heard
    assert "'web'" in message
    controller._backend.split_pane.assert_not_called()


def test_a_pane_drag_between_servers_is_signalled() -> None:
    controller = _controller()
    controller._find_viewport_for_pane = {"%1": _viewport("a"), "%2": _viewport("b")}.get  # type: ignore[method-assign]
    controller._window_of = lambda vp, _pane: vp.id  # type: ignore[method-assign]
    controller._backend.same_server.return_value = False
    heard: list[str] = []
    controller.action_failed.connect(heard.append)

    controller.on_drop_pane("%1", "%2", "center", 0)

    (message,) = heard
    assert "on different tmux servers; not moved." in message
    controller._backend.move_pane.assert_not_called()


def test_an_exited_pane_not_cleared_after_a_swap_is_signalled() -> None:
    controller = _controller()
    vp = _viewport("a")
    controller._find_viewport_for_pane = lambda _pane: vp  # type: ignore[method-assign]
    controller._window_of = lambda _vp, _pane: "s:0"  # type: ignore[method-assign]
    controller._pane = lambda _pane: MagicMock(dead=True)  # type: ignore[method-assign]
    controller._placeholder_command = lambda _vp: "bash"  # type: ignore[method-assign]
    controller._backend.respawn_pane.side_effect = RuntimeError("refused")
    heard: list[str] = []
    controller.action_failed.connect(heard.append)

    controller.on_drop_pane("%1", "%2", "left", 0)

    (message,) = heard
    assert "The exited pane %1 was not cleared" in message


@pytest.mark.parametrize(
    ("action", "args", "command", "said"),
    [
        ("on_kill_pane", ("%1",), "kill_pane", "was not killed"),
        ("on_resize_pane", ("%1", 80, 24), "resize_pane", "was not resized"),
    ],
)
def test_a_pane_action_that_fails_is_signalled(
    action: str, args: tuple[object, ...], command: str, said: str
) -> None:
    controller = _controller()
    getattr(controller._backend, command).side_effect = RuntimeError("refused")
    heard: list[str] = []
    controller.action_failed.connect(heard.append)

    getattr(controller, action)(*args)

    (message,) = heard
    assert said in message and "refused" in message


def test_a_change_that_cannot_be_saved_to_the_layout_is_signalled() -> None:
    controller = _controller()
    controller._layout.apply_change.side_effect = RuntimeError("refused")
    heard: list[str] = []
    controller.action_failed.connect(heard.append)

    controller._apply_and_lock(_viewport("a"), "s:0", "swap")

    (message,) = heard
    assert "not saved to the layout" in message


def test_the_window_shows_a_failed_action(qapp: object, monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    from cpsm.ui.main_window import MainWindow

    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _w, _title, text: shown.append(text))
    window = MainWindow(services=MagicMock(monitor_service=None, discovery=None))

    window._layout_controller.action_failed.emit("not saved")

    assert shown == ["not saved"]
    window.close()
