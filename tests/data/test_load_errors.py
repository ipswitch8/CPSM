# -*- coding: utf-8 -*-
"""Load problems are safe to print: escaped, length-limited and free of values."""

from __future__ import annotations

import io
import sys
import warnings
from pathlib import Path

import pytest
import ruamel.yaml.main
from pydantic import BaseModel, ValidationError, field_validator
from ruamel.yaml import YAML

from cpsm.data import schema
from cpsm.data.importer import load_and_convert
from cpsm.data.load_errors import (
    ReimportError,
    _read_plain,
    describe_failure,
    describe_load_error,
    field_problems,
    load_problems,
    safe_label,
    safe_text,
)
from cpsm.data.repository import CpsmRepository

_HOSTILE = "\x1b[31mred\x1b]0;title\x07\x9b2J\x7f\u202e"
_SECRET = "Hunter2-SECRET-value"


def _connection(**fields: object) -> dict:
    base = {"id": "box", "launch_profile": "ssh-shell", "host": "example.com", "user": "alice"}
    return {"schema_version": 1, "connections": [{**base, **fields}]}


def _dump(document: dict) -> str:
    """Return *document* as block YAML, sorted, ASCII-escaped and unfolded."""
    writer = YAML(typ="safe", pure=True)
    writer.default_flow_style = False
    writer.allow_unicode = False
    writer.width = sys.maxsize
    out = io.StringIO()
    writer.dump(document, out)
    return out.getvalue()


def _describe(tmp_path: Path, content: str) -> str:
    path = tmp_path / "cpsm.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(Exception) as raised:
        CpsmRepository().load(path)
    return describe_load_error(path, raised.value)


def _assert_printable(message: str) -> None:
    assert all(line.isprintable() for line in message.split("\n")), repr(message)


@pytest.mark.parametrize(
    "document",
    [
        _connection(name=_HOSTILE, user="-x"),
        _connection(id=_HOSTILE),
        _connection(**{_HOSTILE: 1}),
        _connection(launch_profile=_HOSTILE),
        {"schema_version": 1, _HOSTILE: 1},
    ],
    ids=["name", "id", "field-name", "launch-profile", "top-level-key"],
)
def test_escape_sequences_come_out_escaped(tmp_path: Path, document: dict) -> None:
    message = _describe(tmp_path, _dump(document))

    _assert_printable(message)
    assert "\x1b" not in message


def test_an_escaped_name_is_still_recognisable(tmp_path: Path) -> None:
    message = _describe(tmp_path, _dump(_connection(name="a\x1b]0;t\x07b", user="-x")))

    assert r"name 'a\x1b]0;t\x07b'" in message
    assert "user must not start with '-'" in message


@pytest.mark.parametrize("field", ["name", "id", "a-field"])
def test_a_huge_value_is_truncated(tmp_path: Path, field: str) -> None:
    huge = "n" * 100_000
    fields = {huge: 1} if field == "a-field" else {field: huge, "user": "-x"}
    message = _describe(tmp_path, _dump(_connection(**fields)))

    assert len(message) < 600
    assert "n" * 70 in message and "n" * 81 not in message and "..." in message


def test_many_problems_are_capped_in_total(tmp_path: Path) -> None:
    connection = _connection(**{f"{'k' * 200}{i}": 1 for i in range(500)})
    message = _describe(tmp_path, _dump(connection))

    assert len(message) <= 2000
    assert "more problem(s)" in message


@pytest.mark.parametrize(
    "fields",
    [
        {"password": _SECRET},
        {"passphrase": _SECRET},
        {"api_token": _SECRET},
        {"host": [_SECRET]},
        {"user": "-" + _SECRET},
        {"port": _SECRET},
        {"launch_profile": _SECRET},
        {"folder": "/" + _SECRET},
    ],
    ids=lambda fields: next(iter(fields)),
)
def test_a_value_is_never_repeated(tmp_path: Path, fields: dict) -> None:
    message = _describe(tmp_path, _dump(_connection(**fields)))

    assert "SECRET" not in message, message
    assert next(iter(fields)) in message or "unknown type" in message


@pytest.mark.parametrize(
    "content",
    [
        f"password: [{_SECRET}\n",
        f"password: {_SECRET}\npassword: {_SECRET}\n",
        f"password: *{_SECRET}\n",
        f"password: !!python/name:{_SECRET} x\n  : y\n",
    ],
    ids=["unclosed", "duplicate-key", "undefined-alias", "tag"],
)
def test_a_parse_error_does_not_quote_the_file(tmp_path: Path, content: str) -> None:
    message = _describe(tmp_path, content)

    assert "SECRET" not in message, message
    _assert_printable(message)


def test_safe_text_keeps_spaces_and_unicode() -> None:
    assert safe_text("café box 東京") == "café box 東京"
    assert safe_text("a\nb\tc\x00") == r"a\nb\tc\x00"
    assert safe_text("x" * 81) == "x" * 77 + "..."


@pytest.mark.parametrize(
    "extra",
    [
        "    ? {a: Hunter2SECRET}\n    : 1\n",
        "    ? [Hunter2SECRET]\n    : 1\n",
        "    ? !!python/x Hunter2SECRET\n    : 1\n",
        "    ? !!binary SHVudGVyMlNFQ1JFVA==\n    : 1\n",
        "    env:\n      ? {a: Hunter2SECRET}\n      : text\n",
        "    env:\n      ? [Hunter2SECRET]\n      : 5\n",
        "? {a: Hunter2SECRET}\n: 1\n",
        "settings:\n  ? {a: Hunter2SECRET}\n  : 1\n",
    ],
    ids=["mapping", "list", "tagged", "binary", "env-key", "env-both", "top", "settings"],
)
def test_a_key_that_is_not_text_is_not_printed(tmp_path: Path, extra: str) -> None:
    message = _describe(
        tmp_path,
        "schema_version: 1\nconnections:\n  - id: box\n    launch_profile: local-shell\n" + extra,
    )

    assert "SECRET" not in message and "SHVudGVy" not in message, message
    assert "<mapping>" in message or "<list>" in message or "<key>" in message


@pytest.mark.parametrize("key", ["2024-01-02", "1.5", "7", "true", "null", "2024-01-02 03:04:05"])
@pytest.mark.parametrize("value", ["text", "5"], ids=["good-value", "bad-value"])
def test_a_scalar_key_under_env_that_is_not_text_is_masked(
    tmp_path: Path, key: str, value: str
) -> None:
    message = _describe(
        tmp_path,
        "schema_version: 1\nconnections:\n  - id: box\n    launch_profile: local-shell\n"
        f"    project_folder: /srv\n    env:\n      {key}: {value}\n",
    )

    places = [line.rsplit(": ", 1)[0] for line in message.split("\n")]
    assert places and all("field 'env.<key>" in place for place in places), message


def test_a_parse_error_gives_the_line_and_column(tmp_path: Path) -> None:
    message = _describe(tmp_path, "schema_version: 1\nconnections: [a\nb: 1\n")

    assert " at line 3, column " in message


def test_a_surrogate_is_escaped(tmp_path: Path) -> None:
    assert safe_text("a\ud800b") == r"a\ud800b"

    message = _describe(
        tmp_path,
        'schema_version: 1\nconnections:\n  - id: box\n    name: "n\\ud800"\n'
        "    launch_profile: ssh-shell\n    host: example.com\n    user: -x\n",
    )

    assert r"name 'n\ud800'" in message
    message.encode("utf-8")


class _Unprintable:
    def __str__(self) -> str:
        raise ValueError("Hunter2SECRET")


def test_formatting_cannot_raise(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert safe_text(_Unprintable()) == "<_Unprintable>"
    assert safe_label(_Unprintable()) == "<value>"
    assert safe_text(int("f" * 5000, 16)) == "<int>"
    assert safe_label(int("f" * 5000, 16)) == "<int>"

    def explode(*args: object) -> str:
        raise ValueError("Hunter2SECRET")

    path = tmp_path / "cpsm.yaml"
    path.write_text("nope: 1\n", encoding="utf-8")
    with pytest.raises(Exception) as raised:
        CpsmRepository().load(path)
    monkeypatch.setattr("cpsm.data.load_errors._place", explode)

    message = describe_load_error(path, raised.value)

    assert message == "ValidationError: the problems could not be described"
    assert load_problems(path, raised.value) == [("the document", "could not be described")]


_REUSED_ANCHOR = "schema_version: 1\nconnection_folders: [&Hunter2SECRET a, &Hunter2SECRET b]\n"


def test_a_reused_anchor_prints_no_warning(tmp_path: Path) -> None:
    path = tmp_path / "cpsm.yaml"
    path.write_text(_REUSED_ANCHOR, encoding="utf-8")
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")

        CpsmRepository().load(path)
        path.write_text(_REUSED_ANCHOR + "nope: 1\n", encoding="utf-8")
        _describe(tmp_path, _REUSED_ANCHOR + "nope: 1\n")
        legacy = tmp_path / "legacy.yaml"
        legacy.write_text("x: [&Hunter2SECRET a, &Hunter2SECRET b]\n", encoding="utf-8")
        load_and_convert(legacy)

    assert [str(w.message) for w in seen] == []


def test_a_key_name_is_shown_as_written_and_capped(tmp_path: Path) -> None:
    message = _describe(tmp_path, _dump(_connection(**{"password:hunter2": 1})))
    assert "password:hunter2" in message

    long = _describe(tmp_path, _dump(_connection(**{"k" * 200: 1})))
    assert "k" * 77 + "..." in long and "k" * 78 not in long


def test_a_reused_anchor_is_logged_without_its_name(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "cpsm.yaml"
    path.write_text(_REUSED_ANCHOR, encoding="utf-8")

    CpsmRepository().load(path)

    assert [r.getMessage() for r in caplog.records] == ["the file uses a reused YAML anchor"]
    assert "SECRET" not in caplog.text

    caplog.clear()
    legacy = tmp_path / "legacy.yaml"
    legacy.write_text("x: [&Hunter2SECRET a, &Hunter2SECRET b]\n", encoding="utf-8")
    load_and_convert(legacy)
    assert [r.getMessage() for r in caplog.records] == ["the file uses a reused YAML anchor"]


def test_parsing_does_not_depend_on_the_c_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ruamel.yaml.clib`` is installed on some machines and not others.

    Its parser behaves differently (it refuses a reused anchor), so no load
    path may use it.  A stand-in that fails on use takes its place here.
    """

    class _CParser:
        def __init__(self, *args: object) -> None:
            raise AssertionError("the C parser was used")

    monkeypatch.setattr(ruamel.yaml.main, "CParser", _CParser)
    config, legacy = tmp_path / "cpsm.yaml", tmp_path / "legacy.yaml"
    config.write_text(_REUSED_ANCHOR, encoding="utf-8")
    legacy.write_text("x: [&a 1, &a 2]\n", encoding="utf-8")

    load_and_convert(legacy)
    CpsmRepository().load(config)
    # The reader used to label load problems is a third parser.
    assert _read_plain(config)["schema_version"] == 1


def test_a_rejection_without_a_reason_shows_no_message() -> None:
    class _Model(BaseModel):
        port: str

        @field_validator("port")
        @classmethod
        def refuse(cls, value: str) -> str:
            raise ValueError(f"bad value {value}")

    with pytest.raises(ValidationError) as raised:
        _Model(port="Hunter2SECRET")

    assert field_problems(raised.value) == "port: value rejected (value_error)"


def test_merge_and_save_descriptions_cannot_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError) as raised:
        schema.GeometryPct(x=90, y=0, w=90, h=1)

    def explode(*args: object, **kwargs: object) -> str:
        raise ValueError("Hunter2SECRET")

    monkeypatch.setattr("cpsm.data.load_errors._masked", explode)
    assert field_problems(raised.value) == "the problems could not be described"

    monkeypatch.setattr("cpsm.data.load_errors.safe_text", explode)
    assert describe_failure(ReimportError("x")) == "ReimportError"
    assert describe_failure(OSError("x")) == "OSError"


def test_an_operating_system_failure_is_shown_with_its_text(tmp_path: Path) -> None:
    error = PermissionError(13, "Permission denied")

    described = describe_load_error(tmp_path / "cpsm.yaml", error)

    assert described == "PermissionError: [Errno 13] Permission denied"
