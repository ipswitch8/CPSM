# -*- coding: utf-8 -*-
"""
tests/lint/test_declared_imports.py — CI lint: import only what is declared.

A module that happens to be installed on a developer's machine imports fine
there and fails at collection on a clean CI runner.  So every import in
``cpsm/`` and ``tests/`` must be of the standard library, of this project, or
of a distribution declared in ``pyproject.toml``: a dependency or any extra.

A distribution that only arrives because another depends on it does not count.
Declare it, or use something that is declared.

Only ``import`` and ``from ... import`` statements are read.  A module named in
a string (``importlib``, ``pytest.importorskip``, code run in a subprocess) is
not seen.  Extras are not told apart, so ``cpsm/`` importing a ``dev`` tool
passes.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_SCANNED = ("cpsm", "tests")

# Distributions whose modules are not their own name with "-" read as "_".
_MODULES = {
    "pillow": ("PIL",),
    "pyinstaller": ("PyInstaller",),
    "pyside6": ("PySide6",),
    "pytest": ("pytest", "_pytest"),
    "python-xlib": ("Xlib",),
    "pywin32": ("win32security",),
    "ruamel-yaml": ("ruamel.yaml",),
}


def _declared() -> set[str]:
    """Return the normalised names of every distribution pyproject.toml lists."""
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    requirements = list(project["dependencies"])
    for extra in project["optional-dependencies"].values():
        requirements += extra
    names = (re.match(r"[A-Za-z0-9._-]+", requirement) for requirement in requirements)
    return {re.sub(r"[-_.]+", "-", name[0]).lower() for name in names if name}


def _allowed() -> set[str]:
    modules = set(sys.stdlib_module_names) | set(_SCANNED)
    for name in _declared():
        modules.update(_MODULES.get(name, (name.replace("-", "_"),)))
    return modules


def _covered(module: str, allowed: set[str]) -> bool:
    """True if *module*, or a package it is in, is allowed."""
    parts = module.split(".")
    return any(".".join(parts[: end + 1]) in allowed for end in range(len(parts)))


def undeclared_imports(source: str, allowed: set[str]) -> list[tuple[int, str]]:
    """Return ``(line, module)`` for each import in *source* that is not allowed."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [(node.lineno, a.name) for a in node.names if not _covered(a.name, allowed)]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            # "from ruamel import yaml" names the module in two parts.
            found += [
                (node.lineno, node.module)
                for a in node.names
                if not _covered(f"{node.module}.{a.name}", allowed)
            ]
    return sorted(set(found))


def test_every_import_is_declared() -> None:
    allowed = _allowed()
    offences = [
        f"{path.relative_to(REPO_ROOT).as_posix()}:{line}: {module}"
        for root in _SCANNED
        for path in sorted((REPO_ROOT / root).rglob("*.py"))
        for line, module in undeclared_imports(path.read_text(encoding="utf-8-sig"), allowed)
    ]
    assert not offences, "Not declared in pyproject.toml:\n" + "\n".join(offences)


def test_the_alias_map_names_only_declared_distributions() -> None:
    assert set(_MODULES) <= _declared()


@pytest.mark.parametrize(
    "source, module",
    [
        ("import yaml\n", "yaml"),
        ("import os, yaml.loader\n", "yaml.loader"),
        ("from yaml import safe_dump\n", "yaml"),
        ("def f():\n    import requests\n", "requests"),
        ("from ruamel import other\n", "ruamel"),
    ],
)
def test_an_undeclared_import_is_found(source: str, module: str) -> None:
    assert [name for _line, name in undeclared_imports(source, _allowed())] == [module]


@pytest.mark.parametrize(
    "source",
    [
        "import os.path\n",
        "from ruamel import yaml\n",
        "import ruamel.yaml.main\n",
        "from PIL import Image\n",
        "from _pytest.mark import structures\n",
        "from cpsm.platform import paths\n",
        "from . import sibling\n",
    ],
)
def test_a_declared_import_passes(source: str) -> None:
    assert undeclared_imports(source, _allowed()) == []
