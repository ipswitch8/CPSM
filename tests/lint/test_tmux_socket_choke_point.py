# -*- coding: utf-8 -*-
"""
CI lint: tmux is only reached through a backend that knows which socket it means.

A hand-written ``["tmux", ...]`` argv goes to whatever server tmux picks, which
is not the one holding a session.  Parsing ``cpsm/``, this rejects:

* a list or tuple starting with ``"tmux"`` (other than a list of multiplexer
  names), and a string starting ``"tmux <command>"``;
* a ``TmuxBackend(...)`` built outside ``cpsm/platform/``, instead of by
  ``create_tmux_backend``;
* ``kill-server`` anywhere: CPSM never ends a server.

It is a static check of direct use, not a proof.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_PACKAGE = Path(__file__).resolve().parents[2] / "cpsm"
_MULTIPLEXERS = {"tmux", "itmux", "psmux", "auto"}
# The default for backends with no socket of their own (itmux, psmux).
_ALLOWED = {"platform/base.py"}
_SHELL_RE = re.compile(
    r"^tmux (?:-\S+ \S+ )*(?:attach|new-|kill-|list-|send|split|respawn|source|start)"
)


def scan(package: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(package.rglob("*.py")):
        relative = path.relative_to(package).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            where = f"{relative}:{getattr(node, 'lineno', 0)}"
            if isinstance(node, (ast.List, ast.Tuple)) and relative not in _ALLOWED:
                values = [e.value for e in node.elts if isinstance(e, ast.Constant)]
                first = node.elts[0] if node.elts else None
                if (
                    isinstance(first, ast.Constant)
                    and first.value == "tmux"
                    and not (len(values) == len(node.elts) and set(values) <= _MULTIPLEXERS)
                ):
                    found.append(f"{where}: tmux argv without a socket")
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if _SHELL_RE.match(node.value):
                    found.append(f"{where}: tmux command line without a socket")
                if node.value == "kill-server":
                    found.append(f"{where}: kill-server")
            if isinstance(node, ast.Call) and not relative.startswith("platform/"):
                name = getattr(node.func, "attr", getattr(node.func, "id", None))
                if name == "TmuxBackend":
                    found.append(f"{where}: TmuxBackend built outside create_tmux_backend")
    return found


def test_tmux_is_only_reached_through_a_socket_aware_backend() -> None:
    assert scan(_PACKAGE) == []


@pytest.mark.parametrize(
    "source",
    [
        "argv = ['tmux', 'attach', '-t', name]\n",
        "argv = ('tmux', 'ls')\n",
        "import os\nos.system('tmux kill-session -t x')\n",
        "args = ['kill-server']\n",
        "backend = TmuxBackend()\n",
        "backend = mod.TmuxBackend()\n",
    ],
)
def test_planted_violation_is_reported(tmp_path: Path, source: str) -> None:
    (tmp_path / "planted.py").write_text(source, encoding="utf-8")
    assert scan(tmp_path), source


def test_a_list_of_multiplexer_names_is_not_an_argv(tmp_path: Path) -> None:
    source = "OPTIONS = ['tmux', 'itmux', 'psmux', 'auto']\nx = Literal['tmux', 'auto']\n"
    (tmp_path / "fine.py").write_text(source, encoding="utf-8")
    assert scan(tmp_path) == []
