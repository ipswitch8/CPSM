# -*- coding: utf-8 -*-
"""The "killed for memory" tile state and the flag for a misplaced pane."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QGraphicsRectItem, QGraphicsTextItem

from cpsm.data.schema import ClaudeLocalConnection, CpsmDocument, LocalShellConnection
from cpsm.services.monitor_service import MonitorInfo
from cpsm.services.session_health import OomCause
from cpsm.ui.main_window import MainWindow, _derive_external_status
from cpsm.workers.status_poller import PaneState, PaneStatus
from tests.ui.test_screen_map_gestures import _make_layout, _make_pane, _make_viewport


def _status(state: PaneState = PaneState.CONNECTED, **kwargs: object) -> PaneStatus:
    values: dict[str, object] = {
        "pane_id": "%1",
        "session": "cpsm-web",
        "state": state,
        "last_seen": datetime.now(tz=UTC),
        "exit_code": None,
        "last_output_tail": None,
        "window_index": 0,
        "pane_index": 0,
        "current_command": "bash",
        "start_command": "bash /nowhere/cpsm-launcher-web-aaaaaaaa.sh",
    }
    values.update(kwargs)
    return PaneStatus(**values)  # type: ignore[arg-type]


class _Health:
    def __init__(self, cause: OomCause | None = None) -> None:
        self.current = cause

    def cause(self, connection_id: str) -> OomCause | None:
        return self.current if connection_id == "web" else None


def _window(
    health: _Health, snapshot: list[PaneStatus], profile: str = "claude-local"
) -> MainWindow:
    connection = (
        ClaudeLocalConnection(
            id="web", name="Web", launch_profile="claude-local", project_folder="/nowhere"
        )
        if profile == "claude-local"
        else LocalShellConnection(
            id="web", name="Web", launch_profile="local-shell", project_folder="/nowhere"
        )
    )
    services = SimpleNamespace(
        config=None,
        session=None,
        status_poller=SimpleNamespace(last_snapshot=snapshot),
        session_health=health,
        discovery=None,
    )
    window = MainWindow(document=CpsmDocument(connections=[connection]))
    window._services = services
    return window


def _cause(exit_status: bool = False) -> OomCause:
    return OomCause("web", 1.0, None if exit_status else "u", from_exit_status=exit_status)


@pytest.mark.parametrize(
    "snapshot",
    [
        [],
        [_status()],
        [_status(PaneState.ERROR, exit_code=137)],
        [_status(PaneState.UNKNOWN)],
    ],
    ids=["reaped", "still-running", "dead", "gone"],
)
def test_a_memory_kill_shows_whatever_the_pane_does(qapp, snapshot: list[PaneStatus]) -> None:
    window = _window(_Health(_cause()), snapshot)

    assert window._lookup_connection_status("web") == "oom"
    window.close()


def test_without_a_cause_the_status_is_as_before(qapp) -> None:
    window = _window(_Health(), [_status(PaneState.ERROR, exit_code=1)])

    assert window._lookup_connection_status("web") == "error"
    window.close()


@pytest.mark.parametrize(("profile", "shown"), [("claude-local", True), ("local-shell", False)])
def test_exit_status_alone_counts_only_for_claude_launchers(
    qapp, profile: str, shown: bool
) -> None:
    """A shell that itself exits 137 is not a memory kill."""
    window = _window(_Health(_cause(exit_status=True)), [], profile)

    assert (window._lookup_connection_status("web") == "oom") is shown
    window.close()


def test_the_sidebar_marks_it_apart_from_exited_and_dropped(qapp) -> None:
    health = _Health(_cause())
    window = _window(health, [])

    window._refresh_sidebar_status_dots()
    item = next(iter(window._session_list.iter_leaf_items("category_cat_connections")))
    marked = item.text(0)

    assert item.toolTip(0) == "Killed for memory"
    assert not any(marked.startswith(dot) for dot in ("🟢", "🟡", "🔵", "🔴"))

    health.current = None
    window._refresh_sidebar_status_dots()
    assert item.toolTip(0) == "" and item.text(0) != marked
    window.close()


def _monitor() -> MonitorInfo:
    return MonitorInfo(
        identifier="mon-1",
        name="HDMI-1",
        geometry=(0, 0, 1920, 1080),
        available_geometry=(0, 0, 1920, 1080),
        physical_size_mm=(527.0, 296.0),
        device_pixel_ratio=1.0,
        orientation="landscape",
        manufacturer="",
        model="",
        serial="",
        qt_index=0,
    )


def test_the_tile_says_killed_for_memory(qapp) -> None:
    from cpsm.ui.widgets.screen_map import ScreenMapWidget

    layout = _make_layout(viewports=[_make_viewport(panes=[_make_pane("web")])])
    pens: dict[str, str] = {}
    for status in ("oom", "error", "dropped", "disconnected", "connected"):
        widget = ScreenMapWidget(status_lookup=lambda _cid, s=status: s)
        widget.set_layout(layout, [_monitor()])
        items = widget.scene.items()
        texts = [i.toPlainText() for i in items if isinstance(i, QGraphicsTextItem)]
        assert ("Killed for memory" in texts) is (status == "oom"), status
        pens[status] = next(
            i.pen().color().name()
            for i in items
            if isinstance(i, QGraphicsRectItem) and i.pen().widthF() == 3.0
        )
        widget.deleteLater()

    assert len(set(pens.values())) == len(pens)


@pytest.mark.parametrize("profile", ["claude-local", "claude-remote"])
def test_a_misplaced_pane_is_flagged_like_a_dropped_connection(profile: str) -> None:
    status = _status(current_command="ssh", unisolated=True)

    assert _derive_external_status(status, profile) == "dropped"


def test_a_misplaced_pane_is_flagged_even_when_detached() -> None:
    assert _derive_external_status(_status(unisolated=True, attached=False), "custom") == "dropped"


def test_the_screen_map_keeps_the_dropped_colour_for_it(qapp) -> None:
    window = _window(_Health(), [_status(unisolated=True)])

    assert window._lookup_connection_status("web") == "dropped"
    window.close()


def test_the_app_wires_launches_and_polls_to_one_tracker() -> None:
    from cpsm import app

    services = app._make_services()

    assert services.status_poller._health is services.session_health
    backend = services.session._backend
    # Only a POSIX host has the routing backend with its own and legacy servers.
    if os.name == "posix":
        backend = backend.primary
    listener = backend.launch_listener
    assert listener == services.session_health.note_launch


def test_a_session_charged_to_the_launching_user_says_so(qapp) -> None:
    window = _window(_Health(), [_status(charged_to_launcher=True, attached=True)])

    assert window._connection_note("web") == "charged to the launching user"
    assert window._lookup_connection_status("web") == "connected"
    window._refresh_sidebar_status_dots()
    (item,) = list(window._session_list.iter_leaf_items("category_cat_connections"))
    assert item.text(0).endswith("ⓘ")
    assert item.toolTip(0) == "charged to the launching user"
    window.close()


def test_the_tile_says_who_is_charged(qapp) -> None:
    from cpsm.ui.widgets.screen_map import ScreenMapWidget

    layout = _make_layout(viewports=[_make_viewport(panes=[_make_pane("web")])])
    widget = ScreenMapWidget(
        status_lookup=lambda _cid: "connected",
        note_lookup=lambda _cid: "charged to the launching user",
    )
    widget.set_layout(layout, [_monitor()])
    texts = [i.toPlainText() for i in widget.scene.items() if isinstance(i, QGraphicsTextItem)]
    widget.deleteLater()

    assert "charged to the launching user" in texts
