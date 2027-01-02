# -*- coding: utf-8 -*-
"""Replies about a pane or window just made, and when such a pane is removed.

The runner is a fake: ``test_new_pane_removal`` does the same against a real
tmux.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, call

import pytest

from cpsm.platform import tmux_backend
from cpsm.platform.itmux_backend import ItmuxBackend
from cpsm.platform.psmux_backend import PsmuxBackend
from cpsm.platform.routing_backend import RoutingTmuxBackend
from cpsm.platform.tmux_backend import _MARKER, TmuxBackend
from cpsm.services.session_service import SessionService

_SECRET = "mysql --password=hunter2"
_WINDOW = f"%5|@2|1|web|b25f,80x24,0,0,5|{_MARKER}\n"
_WINDOW_CUT = "%5|@2|1|\n"
_OTHER_WINDOW = f"%9|@7|3|other|b25f,80x24,0,0,9|{_MARKER}\n"
_PANE = f"%5|s|0|1|100|0|80|24||||||{_MARKER}|bash|{_MARKER}\n"
_PANE_CUT = "%5|s|0|\n"


def _state(
    pane: str = "%5",
    dead: str = "0",
    started: str = "",
    default: str = "",
    shell: str = "/bin/bash",
    running: str = "bash",
) -> str:
    return f"{pane}|{dead}|{started}|{default}|{shell}|{_MARKER}|{running}|{_MARKER}\n"


class _Tmux:
    """A runner answering each tmux command from its list, the last repeating."""

    def __init__(self, **replies: Any) -> None:
        self.replies = {name: list(value) for name, value in replies.items()}
        self.ran: list[list[str]] = []

    def run(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if argv[-1] == "-V":
            return subprocess.CompletedProcess(argv, 0, "tmux 3.4", "")
        args = argv[argv.index("-S") + 2 :] if "-S" in argv else argv[1:]
        self.ran.append(args)
        name = args[0].replace("-", "_")
        if args[-1] == TmuxBackend._BARE_FMT:
            name = "state"
        queue = self.replies.get(name, [""])
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, subprocess.CompletedProcess):
            return reply
        return subprocess.CompletedProcess(argv, 0, reply, "")

    def count(self, command: str) -> int:
        return sum(args[0] == command for args in self.ran)

    def killed(self) -> list[str]:
        return [args[-1] for args in self.ran if args[0] == "kill-pane"]


def _backend(tmux: _Tmux) -> TmuxBackend:
    return TmuxBackend(runner=tmux, sleep=lambda _s: None)  # type: ignore[arg-type]


_MAKERS: dict[str, Callable[[TmuxBackend], Any]] = {
    "new-window": lambda backend: backend.new_window("s", name="web"),
    "break-pane": lambda backend: backend.break_pane("%5"),
}


def _window_tmux(first: str, *requeries: str, command: str) -> _Tmux:
    return _Tmux(
        **{command.replace("-", "_"): [first]},
        display_message=requeries or [""],
        state=[_state()],
    )


# ---------------------------------------------------------------------------
# new-window and break-pane replies
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", _MAKERS)
def test_a_cut_window_reply_is_asked_for_again_by_the_pane_id(command: str) -> None:
    tmux = _window_tmux(_WINDOW_CUT, _WINDOW_CUT, _WINDOW, command=command)

    window = _MAKERS[command](_backend(tmux))

    assert (window.id, window.index, window.pane_id) == ("@2", 1, "%5")
    assert tmux.count(command) == 1
    asked = ["display-message", "-p", "-t", "%5", TmuxBackend._NEW_WINDOW_FMT]
    assert [a for a in tmux.ran if a[0] == "display-message"] == [asked] * 2
    assert not tmux.killed()


@pytest.mark.parametrize("command", _MAKERS)
def test_a_window_reply_cut_every_time_is_a_failure(command: str) -> None:
    tmux = _window_tmux(_WINDOW_CUT, _WINDOW_CUT, command=command)

    with pytest.raises(RuntimeError, match=f"{command}: .*format time limit"):
        _MAKERS[command](_backend(tmux))

    assert tmux.count(command) == 1
    assert tmux.count("display-message") == 3 + (command == "new-window")  # + the state
    # break-pane made no pane: the one it moved is never killed.
    assert tmux.killed() == (["%5"] if command == "new-window" else [])


@pytest.mark.parametrize("command", _MAKERS)
@pytest.mark.parametrize("other", [_OTHER_WINDOW, "%9|@7|\n", "\n"], ids=["whole", "cut", "none"])
def test_an_answer_about_another_window_is_not_taken(command: str, other: str) -> None:
    tmux = _window_tmux(_WINDOW_CUT, other, _WINDOW, command=command)

    if other == "\n":  # nothing at all is a cut row, and is asked for again
        assert _MAKERS[command](_backend(tmux)).id == "@2"
        return
    with pytest.raises(RuntimeError, match="another pane"):
        _MAKERS[command](_backend(tmux))

    assert tmux.count(command) == 1


def test_a_break_pane_reply_naming_another_pane_is_not_taken() -> None:
    tmux = _window_tmux(_OTHER_WINDOW, command="break-pane")

    with pytest.raises(RuntimeError, match="another pane"):
        _backend(tmux).break_pane("%5")


@pytest.mark.parametrize("command", _MAKERS)
def test_a_window_reply_with_no_usable_id(command: str, caplog: pytest.LogCaptureFixture) -> None:
    tmux = _window_tmux("\n", command=command)
    maker = _MAKERS[command]
    if command == "break-pane":  # a target that is no id: only the reply names the pane
        maker = lambda backend: backend.break_pane("s:0.1")  # noqa: E731

    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match=command):
        maker(_backend(tmux))

    assert tmux.count(command) == 1
    assert not tmux.count("display-message") and not tmux.killed()
    assert ("was left" in caplog.text) is (command == "new-window")


# ---------------------------------------------------------------------------
# Nothing tmux printed is shown
# ---------------------------------------------------------------------------

_UNUSABLE = {
    "cut": f"%5|@2|1|{_SECRET}|\n",
    "unparseable": f"{_SECRET}|{_MARKER}\n",
}


@pytest.mark.parametrize("reply", _UNUSABLE)
@pytest.mark.parametrize("command", ["new-window", "break-pane", "split-window", "join-pane"])
def test_an_unusable_reply_is_not_quoted(
    command: str, reply: str, caplog: pytest.LogCaptureFixture
) -> None:
    text = _UNUSABLE[reply]
    tmux = _Tmux(**{command.replace("-", "_"): [text]}, display_message=[text], state=[_state()])
    backend = _backend(tmux)
    calls = {
        **_MAKERS,
        "split-window": lambda b: b.split_pane("%0", "h"),
        "join-pane": lambda b: b.join_pane("%5", "%0", "h"),
    }

    with caplog.at_level(logging.DEBUG), pytest.raises(RuntimeError) as caught:
        calls[command](backend)

    said = f"{caught.value} {caught.value!r} {caplog.text}"
    assert "hunter2" not in said
    assert "characters" in str(caught.value)
    if reply == "unparseable" and command in ("new-window", "break-pane"):
        assert f"{command}" in str(caught.value)
        assert "no parseable output (" in str(caught.value)


@pytest.mark.parametrize("method", ["new_window", "split_pane", "break_pane"])
def test_an_unusable_itmux_reply_is_not_quoted(method: str) -> None:
    runner = MagicMock()
    runner.run.return_value = subprocess.CompletedProcess([], 0, "", "")
    backend = ItmuxBackend(runner=runner)
    backend._parse_windows = lambda *_a: []  # type: ignore[method-assign]
    backend._parse_panes_from_fields = lambda *_a: []  # type: ignore[method-assign]
    runner.run.return_value = subprocess.CompletedProcess([], 0, _SECRET, "")
    arguments: dict[str, tuple[str, ...]] = {
        "new_window": ("s",),
        "split_pane": ("%0", "h"),
        "break_pane": ("%0",),
    }

    with pytest.raises(RuntimeError) as caught:
        getattr(backend, method)(*arguments[method])

    assert "hunter2" not in str(caught.value) and "characters" in str(caught.value)
    command = {"new_window": "new-window", "split_pane": "split-window", "break_pane": "break-pane"}
    assert str(caught.value).startswith(f"{command[method]} returned no parseable output (")


# ---------------------------------------------------------------------------
# What is removed
# ---------------------------------------------------------------------------


def _split(*states: Any, reply: str = _PANE, existing: str = f"%0|{_MARKER}\n") -> Any:
    """A backend that has made pane %5, and its fake tmux."""
    tmux = _Tmux(
        list_panes=[existing], split_window=[reply], display_message=[reply], state=list(states)
    )
    backend = _backend(tmux)
    backend.split_pane("%0", "h")
    return backend, tmux


@pytest.mark.parametrize(
    "state",
    [
        _state(),
        _state(shell="/usr/bin/bash.exe", running="bash"),
        _state(started='"bash --norc"', default="bash --norc", shell="/bin/sh"),
    ],
    ids=["shell", "windows-name", "default-command"],
)
def test_a_new_pane_with_only_its_shell_is_removed(state: str) -> None:
    backend, tmux = _split(state)

    assert backend.remove_new_pane("%5") is True

    assert tmux.killed() == ["%5"]
    assert backend.remove_new_pane("%5") is False  # only once


@pytest.mark.parametrize(
    "state, why",
    [
        (_state(dead="1"), "exited"),
        (_state(started="bash /tmp/cpsm-launcher-web-abcdefgh.sh"), "given a command"),
        (_state(started="top", default="bash"), "given a command"),
        (_state(running="vim"), "other than its initial shell"),
        (_state(running="ssh", default="ssh alice@host"), "other than its initial shell"),
        (_state(pane="%0"), "did not answer about it"),
        ("\n", "could not be read whole"),
        (subprocess.CompletedProcess([], 1, "", "no such pane"), "could not be queried"),
        (subprocess.TimeoutExpired(["tmux"], 5), "could not be asked"),
    ],
    ids=["dead", "launcher", "command", "running", "ssh", "other", "cut", "error", "timeout"],
)
def test_a_pane_that_may_hold_more_is_left(
    state: Any, why: str, caplog: pytest.LogCaptureFixture
) -> None:
    backend, tmux = _split(state)

    with caplog.at_level(logging.WARNING):
        assert backend.remove_new_pane("%5") is False

    assert not tmux.killed()
    assert "Left pane %5" in caplog.text and why in caplog.text


def test_a_shell_still_starting_is_waited_for() -> None:
    backend, _tmux = _split(_state(running="tmux: server"), _state())

    assert backend.remove_new_pane("%5") is True


@pytest.mark.parametrize("act", ["respawn", "kill", "send-keys"])
def test_a_pane_that_was_given_something_is_no_longer_new(act: str) -> None:
    backend, tmux = _split(_state())
    if act == "respawn":
        backend.respawn_pane("%5", "sleep 1")
    elif act == "kill":
        backend.kill_pane("%5")
    else:
        backend.send_keys("%5", "ls")
    killed = tmux.killed()

    assert backend.remove_new_pane("%5") is False
    assert tmux.killed() == killed


def test_a_launcher_that_started_and_failed_keeps_its_pane(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    backend, tmux = _split(_state())
    tmux.replies["display_message"] = ["%5\n"]
    monkeypatch.setattr(tmux_backend, "scope_unit_of", lambda _command: "cpsm-session-web.scope")
    monkeypatch.setattr(
        tmux_backend, "verify_launch", MagicMock(side_effect=RuntimeError("no scope"))
    )

    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match="no scope"):
        backend.respawn_pane("%5", "systemd-run ...")

    assert "Left pane %5: its launcher had started" in caplog.text
    assert backend.remove_new_pane("%5") is False
    assert not tmux.killed()


def test_a_pane_this_backend_did_not_make_is_never_removed() -> None:
    tmux = _Tmux(state=[_state()])

    assert _backend(tmux).remove_new_pane("%5") is False
    assert tmux.ran == []


@pytest.mark.parametrize(
    "existing",
    [f"%0|{_MARKER}\n%5|{_MARKER}\n", "%0|\n"],
    ids=["was-already-there", "panes-unlisted"],
)
def test_a_reply_that_may_name_an_old_pane_removes_nothing(existing: str) -> None:
    backend, tmux = _split(_state(), existing=existing)

    assert backend.remove_new_pane("%5") is False
    assert not tmux.killed()


@pytest.mark.parametrize("reply", ["\n", "title|%5|\n", "%|\n"])
def test_a_split_with_no_id_removes_nothing(reply: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError):
        _split(_state(), reply=reply)

    assert "was left" in caplog.text


def test_a_split_cut_every_time_removes_its_pane() -> None:
    tmux = _Tmux(split_window=[_PANE_CUT], display_message=[_PANE_CUT], state=[_state()])

    with pytest.raises(RuntimeError, match="format time limit"):
        _backend(tmux).split_pane("%0", "h")

    assert tmux.count("split-window") == 1
    assert tmux.killed() == ["%5"]


def test_a_failed_re_query_removes_the_pane() -> None:
    tmux = _Tmux(
        split_window=[_PANE_CUT],
        display_message=[subprocess.TimeoutExpired(["tmux"], 5)],
        state=[_state()],
    )

    with pytest.raises(subprocess.TimeoutExpired):
        _backend(tmux).split_pane("%0", "h")

    assert tmux.killed() == ["%5"]


@pytest.mark.parametrize("command", ["split-window", "new-window", "new-session"])
def test_a_timeout_leaves_whatever_was_made(command: str, caplog: pytest.LogCaptureFixture) -> None:
    tmux = _Tmux(**{command.replace("-", "_"): [subprocess.TimeoutExpired(["tmux"], 5)]})
    backend = _backend(tmux)
    calls: dict[str, Callable[[], Any]] = {
        "split-window": lambda: backend.split_pane("%0", "h"),
        "new-window": lambda: backend.new_window("s"),
        "new-session": lambda: backend.new_session("s", 80, 24),
    }

    with caplog.at_level(logging.WARNING), pytest.raises(subprocess.TimeoutExpired):
        calls[command]()

    assert f"{command} timed out; any pane it made was left" in caplog.text
    assert not tmux.killed() and tmux.count(command) == 1


def test_a_session_that_cannot_be_listed_is_not_left() -> None:
    error = subprocess.CalledProcessError(1, ["tmux"], "", "server exited")
    tmux = _Tmux(new_session=["%5\n"], list_sessions=[error], state=[_state()])

    with pytest.raises(subprocess.CalledProcessError):
        _backend(tmux).new_session("s", 80, 24)

    assert tmux.killed() == ["%5"]


# ---------------------------------------------------------------------------
# What is said about a pane that stays
# ---------------------------------------------------------------------------


def _left(caplog: pytest.LogCaptureFixture, pane: str = "%5") -> list[str]:
    return [m for m in caplog.messages if m.startswith(f"Left pane {pane}:")]


def _twice(backend: Any, caplog: pytest.LogCaptureFixture) -> list[str]:
    with caplog.at_level(logging.WARNING):
        assert backend.remove_new_pane("%5") is False
        assert backend.remove_new_pane("%5") is False
    return _left(caplog)


@pytest.mark.parametrize(
    "act, why",
    [
        ("respawn", "it has been given a command"),
        ("send-keys", "it has been given a command"),
        ("unlisted", "the panes there before it could not be listed"),
        ("never", "it was not shown to be a new pane"),
        ("state", "it is running something other than its initial shell"),
    ],
)
def test_a_pane_left_is_named_once_with_the_reason(
    act: str, why: str, caplog: pytest.LogCaptureFixture
) -> None:
    if act == "never":
        backend = _backend(_Tmux())
    elif act == "unlisted":
        backend, _ = _split(_state(), existing="%0|\n")
        backend._existing_pane_ids = lambda: None  # type: ignore[method-assign]
        backend.split_pane("%0", "h")
    else:
        backend, _ = _split(_state(running="vim"))
        if act == "respawn":
            backend.respawn_pane("%5", "sleep 1")
        elif act == "send-keys":
            backend.send_keys("%5", "ls")

    assert _twice(backend, caplog) == [f"Left pane %5: {why}"]


@pytest.mark.parametrize("act", ["removed", "killed"])
def test_nothing_is_said_about_a_pane_that_is_gone(
    act: str, caplog: pytest.LogCaptureFixture
) -> None:
    backend, _ = _split(_state())
    if act == "removed":
        assert backend.remove_new_pane("%5") is True
    else:
        backend.kill_pane("%5")

    assert _twice(backend, caplog) == []


@pytest.mark.parametrize("act", ["respawn", "send-keys", "kill"])
def test_a_pane_addressed_by_position_is_no_longer_new(
    act: str, caplog: pytest.LogCaptureFixture
) -> None:
    backend, tmux = _split(_state())
    tmux.replies["display_message"] = ["%5\n"]
    if act == "respawn":
        backend.respawn_pane("s:0.1", "bash")
    elif act == "send-keys":
        backend.send_keys("s:0.1", "ls")
    else:
        backend.kill_pane("s:0.1")
    killed = tmux.killed()

    said = _twice(backend, caplog)

    assert tmux.killed() == killed
    assert said == ([] if act == "kill" else ["Left pane %5: it has been given a command"])


def test_a_reused_pane_id_is_judged_afresh() -> None:
    backend, _ = _split(_state())
    backend.kill_pane("%5")

    backend.split_pane("%0", "h")  # a server started again

    assert backend.remove_new_pane("%5") is True


@pytest.mark.parametrize("cls", [ItmuxBackend, PsmuxBackend])
def test_a_backend_that_removes_nothing_says_so(
    cls: type, caplog: pytest.LogCaptureFixture
) -> None:
    runner = MagicMock()
    runner.run.return_value = subprocess.CompletedProcess([], 0, "tmux 3.4", "")
    backend = cls(runner=runner)

    with caplog.at_level(logging.WARNING):
        assert backend.remove_new_pane("%5") is False

    assert len(_left(caplog)) == 1


def test_a_failed_launcher_start_is_said_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    backend, tmux = _split(_state())
    tmux.replies["display_message"] = ["%5\n"]
    monkeypatch.setattr(tmux_backend, "scope_unit_of", lambda _command: "cpsm-session-web.scope")
    monkeypatch.setattr(
        tmux_backend, "verify_launch", MagicMock(side_effect=RuntimeError("no scope"))
    )

    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError):
        backend.respawn_pane("%5", "systemd-run ...")

    assert _twice(backend, caplog) == ["Left pane %5: its launcher had started"]


def test_a_new_session_whose_environment_fails_is_not_left() -> None:
    tmux = _Tmux(new_session=["%5\n"], state=[_state()])
    backend = _backend(tmux)
    backend._dedicated = True
    backend._managed = lambda: False  # type: ignore[method-assign]
    backend.own_server_problem = lambda: None  # type: ignore[method-assign]
    backend._sync_environment = MagicMock(side_effect=[None, RuntimeError("env")])  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="env"):
        backend.new_session("s", 80, 24)

    assert tmux.killed() == ["%5"]


@pytest.mark.parametrize("pane_id", ["%5", ""], ids=["known", "unnamed"])
def test_a_new_session_that_cannot_be_set_up_is_not_silent(
    pane_id: str, caplog: pytest.LogCaptureFixture
) -> None:
    backend = MagicMock()
    backend.list_sessions.return_value = []
    backend.new_session.return_value = MagicMock(pane_id=pane_id)
    backend.set_window_option.side_effect = RuntimeError("refused")
    backend.remove_new_pane.return_value = True
    service = SessionService(MagicMock(), backend, MagicMock(), MagicMock())

    with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError):
        service._ensure_session("cpsm-web")

    assert backend.remove_new_pane.call_args_list == ([call(pane_id)] if pane_id else [])
    assert ("its pane is not known" in caplog.text) is (not pane_id)


# ---------------------------------------------------------------------------
# Two servers
# ---------------------------------------------------------------------------


def test_removal_stays_on_the_server_that_made_the_pane() -> None:
    own = _Tmux(split_window=[_PANE], state=[_state()])
    old = _Tmux(split_window=[_PANE], state=[_state()])
    primary, legacy = _backend(own), _backend(old)
    routing = RoutingTmuxBackend(primary, [legacy])

    made = routing.split_pane("%0~0", "h")

    assert made.id == "%5~0"
    assert routing.remove_new_pane("%5") is False  # the same number, another server
    assert routing.remove_new_pane("%9~0") is False  # a legacy pane made by no one here
    assert not own.killed() and not old.killed()
    assert routing.remove_new_pane(made.id) is True
    assert old.killed() == ["%5"] and not own.killed()


def test_a_new_window_on_a_legacy_server_names_its_pane_there() -> None:
    old = _Tmux(
        list_sessions=[f"$0|s|0|1700000000|{_MARKER}\n"], new_window=[_WINDOW], state=[_state()]
    )
    routing = RoutingTmuxBackend(_backend(_Tmux()), [_backend(old)])

    window = routing.new_window("s")

    assert (window.id, window.pane_id) == ("@2~0", "%5~0")
    assert routing.remove_new_pane(window.pane_id) is True
    assert old.killed() == ["%5"]


def test_a_pane_on_a_server_that_stopped_answering_is_left(tmp_path: Path) -> None:
    old = _Tmux(split_window=[_PANE], state=[_state()])
    legacy = TmuxBackend(
        socket_path=tmp_path / "old",
        runner=old,  # type: ignore[arg-type]
        sleep=lambda _s: None,
    )
    routing = RoutingTmuxBackend(_backend(_Tmux()), [legacy])
    made = routing.split_pane("%0~0", "h")
    routing._note_error(0, subprocess.CalledProcessError(1, ["tmux"], "", "mismatch"))

    assert routing.remove_new_pane(made.id) is False
    assert not old.killed()


def test_a_pane_respawned_in_a_scope_is_no_longer_new(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tmux_backend, "scope_unit_of", lambda _command: "cpsm-session-web.scope")
    monkeypatch.setattr(tmux_backend, "verify_launch", MagicMock(return_value=None))
    tmux = _Tmux(split_window=[_PANE], display_message=["%5"], state=[_state()])
    backend = _backend(tmux)
    pane = backend.split_pane("s:0", "h")

    backend.respawn_pane(pane.id, "sh launcher.sh")

    assert backend.remove_new_pane(pane.id) is False
    assert not tmux.killed()


def test_keys_for_a_missing_target_do_not_mark_another_pane_as_used() -> None:
    # display-message would answer with the active pane, here the new one.
    missing = subprocess.CompletedProcess([], 1, "", "can't find pane")
    tmux = _Tmux(
        split_window=[_PANE],
        show_options=[missing],
        display_message=["%5"],
        send_keys=[subprocess.CalledProcessError(1, ["tmux"], "", "can't find pane")],
        state=[_state()],
    )
    backend = _backend(tmux)
    backend.split_pane("s:0", "h")

    with pytest.raises(subprocess.CalledProcessError):
        backend.send_keys("s:0.7", "ls")

    assert backend.remove_new_pane("%5") is True


@pytest.mark.parametrize("command", ["split-window", "new-window", "new-session"])
@pytest.mark.parametrize("error", [subprocess.CalledProcessError(1, ["tmux"]), OSError("gone")])
def test_a_failed_command_that_may_have_made_a_pane_is_not_silent(
    command: str, error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    tmux = _Tmux(**{command.replace("-", "_"): [error]})
    backend = _backend(tmux)
    makers = {
        "split-window": lambda: backend.split_pane("s:0", "h"),
        "new-window": lambda: backend.new_window("s"),
        "new-session": lambda: backend.new_session("s", 80, 24),
    }

    with caplog.at_level(logging.WARNING), pytest.raises(type(error)):
        makers[command]()

    assert f"{command} failed; if tmux made a pane, it was left" in caplog.text
    assert not tmux.killed()
