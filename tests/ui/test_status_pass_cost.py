# -*- coding: utf-8 -*-
"""One poll reads the snapshot and the layouts a fixed number of times.

Guards the GUI thread: the cost of a poll must not grow as connections times
panes.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from cpsm.data.schema import ClaudeLocalConnection, CpsmDocument, Group
from cpsm.ui.main_window import MainWindow
from cpsm.workers.status_poller import PaneState
from tests.ui.test_oom_tile import _monitor, _status
from tests.ui.test_screen_map_gestures import _make_layout, _make_pane, _make_viewport


class _Counted(list):  # type: ignore[type-arg]
    reads = 0

    def __iter__(self) -> Iterator[Any]:
        type(self).reads += 1
        return super().__iter__()


def _command_of(connection_id: str) -> str:
    return f"bash cpsm-launcher-{connection_id}-aaaaaaaa.sh"


def _window(count: int) -> tuple[MainWindow, Any]:
    ids = [f"c{i}" for i in range(count)]
    connections = [
        ClaudeLocalConnection(id=i, launch_profile="claude-local", project_folder="work")
        for i in ids
    ]
    layout = _make_layout(viewports=[_make_viewport(panes=[_make_pane(i) for i in ids[:4]])])
    document = CpsmDocument(
        connections=connections,
        screen_layouts=[layout],
        groups=[Group(id="grp", name="G", members=ids[:4], default_layout_id=layout.id)],
    )
    poller = SimpleNamespace(last_snapshot=_Counted())
    window = MainWindow(document=document)
    window._services = SimpleNamespace(
        config=None, session=None, status_poller=poller, session_health=None, discovery=None
    )
    # Offscreen there is no such monitor, so the canvas would draw no pane and
    # look nothing up.
    window._query_live_monitors = lambda: [_monitor()]  # type: ignore[method-assign]
    window._screen_map_widget.set_layout(layout, [_monitor()])
    poller.last_snapshot = _Counted(
        _status(pane_id=f"%{i}", session=f"cpsm-{cid}", start_command=_command_of(cid))
        for i, cid in enumerate(ids)
    )
    return window, poller


@pytest.mark.parametrize("count", [10, 100])
def test_a_poll_reads_the_snapshot_a_fixed_number_of_times(
    qapp, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    window, poller = _window(count)
    looked_up: list[str] = []
    real = window._find_layout_by_id
    monkeypatch.setattr(window, "_find_layout_by_id", lambda i: looked_up.append(i) or real(i))
    canvas = _spy_on_the_canvas(window)
    _Counted.reads = 0

    window._on_status_poll_complete(poller.last_snapshot)

    assert len(canvas) == 4
    assert _Counted.reads == 1
    assert len(looked_up) == 1
    window.close()


def _spy_on_the_canvas(window: MainWindow) -> list[str]:
    """Record the statuses the screen map looks up while drawing."""
    widget = window._screen_map_widget
    looked: list[str] = []
    real = widget._status_lookup
    assert real is not None
    widget._status_lookup = lambda cid: looked.append(cid) or real(cid)
    return looked


def test_a_redraw_outside_a_poll_reads_the_snapshot_once(qapp) -> None:
    window, _poller = _window(50)
    widget = window._screen_map_widget
    looked = _spy_on_the_canvas(window)
    _Counted.reads = 0

    widget.set_layout(widget._layout_data, [_monitor()])

    assert len(looked) == 4
    assert _Counted.reads == 1
    window.close()


def test_nothing_is_kept_after_the_poll(qapp) -> None:
    window, poller = _window(5)
    window._on_status_poll_complete(poller.last_snapshot)
    assert window._lookup_connection_status("c4") == "connected"

    poller.last_snapshot = [
        _status(state=PaneState.ERROR, exit_code=1, start_command=_command_of("c4"))
    ]

    assert window._lookup_connection_status("c4") == "error"
    window.close()
