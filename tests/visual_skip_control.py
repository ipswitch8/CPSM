# -*- coding: utf-8 -*-
"""Fail the run if a collection hook skips tests outside ``tests/ui_visual``.

A test cannot guard against this: a hook that skips everything skips the guard
too, and pytest exits 0.  So the check compares each item's skip marks before
and after every ``pytest_collection_modifyitems`` implementation, without being
one itself, and does not depend on the wording of the skip reason.

``Session.perform_collect`` in ``_pytest/main.py`` (pytest 9.0.3) sets the
order: ``genitems`` calls ``pytest_itemcollected`` for each item, then
``pytest_collection_modifyitems`` is called, then ``pytest_collection_finish``.
All of one hook, wrappers included, returns before the next is called.

It sees only ``skip`` and ``skipif`` marks added between those two points.  Not:
marks already there when the snapshot is taken (an earlier
``pytest_itemcollected`` implementation, or a hook on the parent collector);
``xfail(run=False)``; skips raised at run time; and tests deselected or never
collected.  Items created or replaced after ``pytest_itemcollected`` are ignored.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_VISUAL_DIR = Path(__file__).resolve().parent / "ui_visual"
_NAMED = 5
_BEFORE = pytest.StashKey[int]()


def _skip_marks(item: pytest.Item) -> int:
    return sum(mark.name in ("skip", "skipif") for mark in item.iter_markers())


@pytest.hookimpl(tryfirst=True)
def pytest_itemcollected(item: pytest.Item) -> None:
    item.stash[_BEFORE] = _skip_marks(item)


@pytest.hookimpl(trylast=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    added = [
        item.nodeid
        for item in session.items
        if _BEFORE in item.stash
        and _skip_marks(item) > item.stash[_BEFORE]
        and not item.path.resolve().is_relative_to(_VISUAL_DIR)
    ]
    if added:
        raise pytest.UsageError(
            f"a collection hook skipped {len(added)} test(s) outside tests/ui_visual, "
            f"for example: {', '.join(added[:_NAMED])}"
        )
