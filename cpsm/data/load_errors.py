# -*- coding: utf-8 -*-
"""
Turn a failure to load a config file into a few readable lines.

A pydantic error names a position (``connections.1.claude-remote.user``); the
person fixing the file needs the connection's id or name, the field and the
reason.

Everything shown comes from a file that may hold anything, so names are escaped
and length-limited, and values are never repeated: they may be secrets.
"""

from __future__ import annotations

import logging
import re
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from pydantic_core import ErrorDetails
from ruamel.yaml import YAML
from ruamel.yaml.error import ReusedAnchorWarning

__all__ = [
    "LegacyFormatError",
    "ReimportError",
    "describe_failure",
    "describe_load_error",
    "field_problems",
    "ignore_yaml_warnings",
    "load_problems",
    "safe_label",
    "safe_text",
]

logger = logging.getLogger(__name__)

_PROFILES = ("claude-remote", "claude-local", "ssh-shell", "local-shell", "custom")
_MAX_PROBLEMS = 10
_MAX_VALUE = 80
_MAX_MESSAGE = 300
_MAX_TOTAL = 2000
_SECTIONS = {
    "connections": "connection",
    "groups": "group",
    "ssh_keys": "SSH key",
    "screen_layouts": "screen layout",
    "scenes": "scene",
    "launch_templates": "launch template",
}


# Pydantic names a key that is not a string by its repr, which holds its content.
_CONTAINER_KEY = re.compile(r"(ordereddict\(|CommentedMap|CommentedKey|\{)|(\(|\[(?!key\]$))")
_OTHER_KEY = re.compile(r"TaggedScalar\(|b['\"]")


class LegacyFormatError(ValueError):
    """A legacy file that cannot be imported; the message repeats no value."""


class ReimportError(ValueError):
    """A legacy entry that cannot be merged; the message repeats no value."""


@contextmanager
def ignore_yaml_warnings(*, log: bool = True) -> Iterator[None]:
    """Keep the parser's warnings, which quote the file, off stderr.

    A reused anchor, for one, is legal YAML and its warning names the anchor;
    with *log*, that it happened is logged without the name.
    """
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        yield
    if log and any(issubclass(w.category, ReusedAnchorWarning) for w in caught):
        logger.warning("the file uses a reused YAML anchor")


def safe_text(value: object, limit: int = _MAX_VALUE) -> str:
    """*value* as one line of printable text, at most *limit* characters.

    Control and other unprintable characters (ESC, newline, DEL, C1, bidi
    overrides, ...) are written as escapes such as ``\\x1b``.  A value that
    cannot be turned into text (a huge integer) is shown as its type.  Never
    raises: a traceback from here would print the error being described.
    """
    try:
        text = str(value)
        shown = "".join(
            ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii")
            for ch in text[: limit + 1]
        )
    except Exception:
        return f"<{type(value).__name__}>"
    return shown if len(shown) <= limit else shown[: limit - 3] + "..."


def _read_plain(path: Path) -> Any:
    """The file's data without validation; None when it cannot be parsed."""
    try:
        with open(path, encoding="utf-8") as fh, ignore_yaml_warnings(log=False):
            return YAML(typ="safe", pure=True).load(fh)
    except Exception:
        return None


def safe_label(value: object) -> str:
    """An id or name for a label; only a scalar's content is shown."""
    if value is None or isinstance(value, (str, int, float, date)):
        return safe_text(value)
    if isinstance(value, dict):
        return "<mapping>"
    if isinstance(value, (list, tuple, set)):
        return "<list>"
    return "<binary>" if isinstance(value, bytes) else "<value>"


def _non_text_keys(problems: list[ErrorDetails]) -> set[tuple[int | str, ...]]:
    """Where pydantic found a mapping key that is not text, key included."""
    return {
        problem["loc"][:index]
        for problem in problems
        for index, part in enumerate(problem["loc"])
        if part == "[key]"
    }


def _masked(problem: ErrorDetails, keys: set[tuple[int | str, ...]]) -> tuple[int | str, ...]:
    """The problem's location with keys that are not text replaced."""
    location = problem["loc"]
    parts: list[int | str] = []
    for index, part in enumerate(location):
        is_key = location[: index + 1] in keys or (
            problem["type"] == "invalid_key" and index == len(location) - 1
        )
        container = _CONTAINER_KEY.match(part) if isinstance(part, str) else None
        if container:
            part = "<mapping>" if container[1] else "<list>"
        elif is_key or (isinstance(part, str) and _OTHER_KEY.match(part)):
            part = "<key>"
        parts.append(part)
    return tuple(parts)


def _place(location: tuple[int | str, ...], data: Any) -> str:
    """Name *location* by the id and name of the item it is in."""
    parts = list(location)
    if len(parts) < 2 or parts[0] not in _SECTIONS or not isinstance(parts[1], int):
        return ".".join(safe_text(p) for p in parts[:8]) or "the document"
    section, index, rest = str(parts[0]), parts[1], parts[2:]
    try:
        item = dict(data[section][index])
    except (KeyError, IndexError, TypeError, ValueError):
        item = {}
    label = f"{_SECTIONS[section]} #{index + 1}"
    if item.get("id"):
        label = f"{_SECTIONS[section]} '{safe_label(item['id'])}'"
    if item.get("name") and item["name"] != item.get("id"):
        label += f" (name '{safe_label(item['name'])}')"
    # A connection's location also names its type, which is not a field.
    if rest and rest[0] == item.get("launch_profile"):
        rest = rest[1:]
    field = ".".join(safe_text(p) for p in rest[:8])
    return f"{label}, field '{field}'" if field else label


def _reason(problem: ErrorDetails) -> str:
    """Why a value was refused, without repeating the value.

    Our own validators carry a value-free ``reason``.  Pydantic's messages are
    fixed text about the schema, except the one that quotes an unknown tag.
    """
    kind = problem["type"]
    context = problem.get("ctx", {})
    if kind in ("value_error", "assertion_error"):
        reason = getattr(context.get("error"), "reason", None)
        return str(reason) if reason else f"value rejected ({kind})"
    if kind == "union_tag_invalid":
        return f"unknown type; expected one of {context.get('expected_tags')}"
    return problem["msg"]


def load_problems(path: Path, error: ValidationError) -> list[tuple[str, str]]:
    """``(place, reason)`` for the first problems in *error*, safe to show."""
    try:
        return _problems(path, error)
    except Exception:
        return [("the document", "could not be described")]


def _problems(path: Path, error: ValidationError) -> list[tuple[str, str]]:
    data = _read_plain(path)
    problems = error.errors()
    keys = _non_text_keys(problems)
    found = [
        (_place(_masked(problem, keys), data), safe_text(_reason(problem), _MAX_MESSAGE))
        for problem in problems[:_MAX_PROBLEMS]
    ]
    if len(problems) > _MAX_PROBLEMS:
        found.append(("...", f"and {len(problems) - _MAX_PROBLEMS} more problem(s)"))
    return found


def _describe_other(error: BaseException) -> str:
    """Name a failure that is not a schema error.

    An operating-system error is about the file itself, and the importer's own
    errors hold no values.  Anything else comes from parsing the content and may
    quote it (``!!int password`` raises a
    ``ValueError`` holding the text), so only the type and position are given.
    """
    name = type(error).__name__
    if isinstance(error, (OSError, LegacyFormatError)):
        return f"{name}: {safe_text(error, _MAX_MESSAGE)}"
    mark = getattr(error, "problem_mark", None)
    if mark is None:
        return f"{name}: the file could not be read as a config"
    return f"{name} at line {mark.line + 1}, column {mark.column + 1}"


def describe_load_error(path: Path, error: BaseException) -> str:
    """Say what stopped *path* from loading, one problem per line.

    Call it after the ``except`` block that caught *error*, not inside it:
    anything raised in there, while describing or logging, is chained to
    *error*, and its traceback would print the values this leaves out.

    Never raises.
    """
    try:
        if not isinstance(error, ValidationError):
            return _describe_other(error)
        text = "\n".join(f"{place}: {reason}" for place, reason in _problems(path, error))
    except Exception:
        return f"{type(error).__name__}: the problems could not be described"
    return text if len(text) <= _MAX_TOTAL else text[: _MAX_TOTAL - 3] + "..."


def field_problems(error: ValidationError) -> str:
    """``field: reason`` for each problem in *error*, without any value.

    For a failure that is not about a file on disk.  Never raises.
    """
    try:
        problems = error.errors()
        keys = _non_text_keys(problems)
        found = []
        for problem in problems[:_MAX_PROBLEMS]:
            place = ".".join(
                safe_text(part) for part in _masked(problem, keys)[:8] if part not in _PROFILES
            )
            reason = safe_text(_reason(problem), _MAX_MESSAGE)
            found.append(f"{place}: {reason}" if place else reason)
        return "; ".join(found)[:_MAX_TOTAL]
    except Exception:
        return "the problems could not be described"


def describe_failure(error: BaseException) -> str:
    """Why merging or saving a config failed, without repeating any value.

    Never raises.
    """
    name = type(error).__name__
    try:
        if isinstance(error, ValidationError):
            return field_problems(error)
        if isinstance(error, (ReimportError, LegacyFormatError)):
            return safe_text(error, _MAX_TOTAL)
        if isinstance(error, OSError):
            return f"{name}: {safe_text(error, _MAX_MESSAGE)}"
    except Exception:
        pass
    return name
