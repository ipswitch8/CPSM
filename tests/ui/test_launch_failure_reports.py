# -*- coding: utf-8 -*-
"""What the window says of a launch that failed, and of what was adopted for it."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest


def test_an_error_on_the_group_alone_is_shown_and_an_adopted_member_still_runs(
    qapp, monkeypatch
) -> None:
    from PySide6.QtWidgets import QMessageBox

    from cpsm.data.schema import Group
    from cpsm.services.session_service import GroupLaunchResult, LaunchResult
    from cpsm.ui.main_window import MainWindow

    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _w, _title, text: shown.append(text))
    error = "Could not create the window of viewport 'v9' on cpsm-g: refused"
    services = MagicMock()
    services.discovery.find_for_connection.return_value = None
    services.session.is_running.return_value = False
    services.session.launch_group.return_value = GroupLaunchResult(
        False, "grp", "cpsm-g", errors=[error]
    )
    services.session.resume.return_value = LaunchResult(True, "cpsm-g", "web")
    window = MainWindow()
    window._services = services
    monkeypatch.setattr(window, "_ensure_auth_for_connection", lambda conn: True)
    monkeypatch.setattr(window, "_resolve_launch_conflicts", lambda ids: {"web": "adopt"})
    monkeypatch.setattr(window, "_find_connection_by_id", lambda cid: MagicMock(id=cid))
    monkeypatch.setattr(window, "_mutate_doc_with_continue", lambda doc, cid: doc)

    window._launch_group(Group(id="grp", name="G", members=["web"]))

    assert shown == [error]
    services.session.resume.assert_called_once()
    assert "Launched" not in window.statusBar().currentMessage()
    window.close()


@pytest.mark.parametrize("path", ["row", "reconnect", "launch"])
def test_an_adopted_connection_a_raising_launch_leaves_is_named(
    path: str, qapp, monkeypatch
) -> None:
    from PySide6.QtWidgets import QMessageBox

    from cpsm.ui.main_window import MainWindow

    shown: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _w, _title, text: shown.append(text))
    services = MagicMock()
    services.session.is_running.return_value = False
    services.session.reconnects_in_place.return_value = path == "reconnect"
    services.session.launch.side_effect = RuntimeError("broken")
    services.session.reconnect_in_place.side_effect = RuntimeError("broken")
    window = MainWindow()
    window._services = services
    conn = MagicMock(id="web", launch_profile="local-shell")
    conn.name = "Web"
    monkeypatch.setattr(window, "_find_connection_by_id", lambda cid: conn)
    monkeypatch.setattr(window, "_refresh_discovered_sessions", lambda: None)
    monkeypatch.setattr(window, "_own_server_refuses", lambda title: False)
    monkeypatch.setattr(window, "_confirm_reconnect", lambda c: (MagicMock(), True))

    if path == "row":
        window._adopt_discovered_session(None, "web")
    elif path == "reconnect":
        window._reconnect_connection(conn)
    else:
        window._launch_connection(conn, (MagicMock(), True))

    (said,) = shown
    assert "'Web' (web) was closed outside CPSM and was not resumed" in said
    window.close()
