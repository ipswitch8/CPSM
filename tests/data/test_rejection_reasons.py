# -*- coding: utf-8 -*-
"""A schema rejection's ``reason`` repeats no value from the file.

Load errors show only that reason.  Every place in the schema that raises one is
triggered here with a marked value.  The one thing a reason does name is the
connection a ``jump_host`` chain starts at, which is how it is found.
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import ValidationError

from cpsm.data import schema

_MARK = "Hunter2SECRET"
_SLUG = "secretmark"  # a value that must itself be a valid id


def _connection(**fields: object) -> dict:
    base = {"id": "box", "launch_profile": "ssh-shell", "host": "example.com", "user": "alice"}
    return {**base, **fields}


def _document(*connections: dict) -> None:
    schema.CpsmDocument.model_validate({"connections": list(connections)})


def _split(children: int = 2, **fields: object) -> None:
    schema.Split.model_validate({"direction": "h", "children": [{}] * children, **fields})


def _viewport(ident: str, x: float = 0.0, w: float = 100.0) -> dict:
    return {"id": ident, "geometry_pct": {"x": x, "y": 0, "w": w, "h": 100}}


def _monitor(*viewports: dict) -> None:
    schema.Monitor.model_validate({"viewports": list(viewports)})


def _chain(*ids: str, back_to: str | None = None) -> None:
    hops = [*ids[1:], back_to]
    _document(*(_connection(id=i, jump_host=hop) for i, hop in zip(ids, hops, strict=True)))


def _folder(value: object) -> Callable[[], None]:
    return lambda: _document(_connection(folder=value))


# name: (trigger, text that must not be in the reason)
_CASES: dict[str, tuple[Callable[[], object], str]] = {
    "dash": (lambda: _document(_connection(user=f"-{_MARK}")), _MARK),
    "rc-name": (
        lambda: _document(
            _connection(
                launch_profile="claude-remote",
                project_folder="/srv",
                remote_control_name=f"{_MARK} two",
            )
        ),
        _MARK,
    ),
    "folder-type": (lambda: schema.normalize_folder_path(918273645), "918273645"),  # type: ignore[arg-type]
    "folder-control": (_folder(f"{_MARK}\x01"), _MARK),
    "folder-empty": (_folder(" \u3000 "), "\u3000"),
    "folder-slash": (_folder(f"/{_MARK}"), _MARK),
    "folder-segments": (_folder(f"{_MARK}//a"), _MARK),
    "folder-depth": (_folder("/".join([_MARK] * 9)), _MARK),
    "folder-length": (_folder(_MARK + "x" * 80), _MARK),
    "id-slug": (lambda: _document(_connection(id=_MARK)), _MARK),
    "width": (
        lambda: schema.GeometryPct.model_validate({"x": 61.5432, "y": 0, "w": 50, "h": 1}),
        "61.5432",
    ),
    "height": (
        lambda: schema.GeometryPct.model_validate({"x": 0, "y": 61.5432, "w": 1, "h": 50}),
        "61.5432",
    ),
    "split-children": (lambda: _split(1), "got 1"),
    "ratios-length": (lambda: _split(ratios=[0.12345, 0.23456]), "0.12345"),
    "ratio-range": (lambda: _split(ratios=[1.54321]), "1.54321"),
    "ratios-sum": (lambda: _split(3, ratios=[0.61234, 0.71234]), "0.61234"),
    "pane-twice": (
        lambda: schema.Viewport.model_validate(
            {**_viewport("vp1"), "panes": [{"connection_id": _SLUG}] * 2}
        ),
        _SLUG,
    ),
    "viewport-id": (lambda: _monitor(_viewport(_SLUG, 0, 50), _viewport(_SLUG, 50, 50)), _SLUG),
    "overlap": (
        lambda: _monitor(_viewport(f"{_SLUG}-a"), _viewport(f"{_SLUG}-b")),
        _SLUG,
    ),
    "cycle": (lambda: _chain("aa", _SLUG, back_to="aa"), _SLUG),
    "long-cycle": (lambda: _chain("aa", "bb", "cc", _SLUG, back_to="aa"), _SLUG),
    "too-deep": (lambda: _chain("aa", "bb", "cc", "dd", _SLUG), _SLUG),
}


def _reason(trigger: Callable[[], object]) -> str:
    try:
        trigger()
    except ValidationError as exc:
        [problem] = exc.errors()
        error = problem["ctx"]["error"]
    except ValueError as exc:
        error = exc
    else:
        pytest.fail("nothing was rejected")
    return str(error.reason)  # type: ignore[attr-defined]


@pytest.mark.parametrize("trigger, value", _CASES.values(), ids=_CASES.keys())
def test_the_reason_does_not_repeat_the_value(trigger: Callable[[], object], value: str) -> None:
    reason = _reason(trigger)

    assert reason and value not in reason, reason


def test_every_rejection_in_the_schema_is_covered(monkeypatch: pytest.MonkeyPatch) -> None:
    raised_at: set[int] = set()

    class _Recording(schema._Rejected):
        def __init__(self, message: str, reason: str) -> None:
            raised_at.add(sys._getframe(1).f_lineno)
            super().__init__(message, reason)

    tree = ast.parse(Path(schema.__file__).read_text(encoding="utf-8"))
    sites = [
        range(node.lineno, (node.end_lineno or node.lineno) + 1)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_Rejected"
    ]
    monkeypatch.setattr(schema, "_Rejected", _Recording)

    for trigger, _ in _CASES.values():
        _reason(trigger)

    missed = [site.start for site in sites if not raised_at.intersection(site)]
    assert sites and missed == []
    # A plain ValueError would carry no reason at all.
    assert "raise ValueError(" not in Path(schema.__file__).read_text(encoding="utf-8")
