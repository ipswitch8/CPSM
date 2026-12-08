# -*- coding: utf-8 -*-
"""
tests/packaging/test_bundle_has_no_dev_tooling.py -- the packaged bundle must
not carry developer tooling.

Why this exists
---------------
The AppImage used to ship ~72 compiled mypy extension modules and
setuptools' vendored data (e.g. ``jaraco/text/Lorem ipsum.txt``). Nothing in
CPSM imports them. They arrived through PyInstaller hooks: pydantic's hook
collects ``pydantic.mypy`` / ``pydantic.v1.mypy`` (the mypy plugin), which
import mypy, and the ``pyi_rth_setuptools`` runtime hook pulls in setuptools.

``packaging/cpsm.spec`` now lists them in ``excludes``. This test is the
control for that change: it inspects the built ``dist/cpsm`` directly.

Runs only when ``dist/cpsm`` exists, i.e. after a real PyInstaller build, like
tests/packaging/test_bundle_has_no_build_paths.py. release.yml runs it in an
explicit step after the build.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DIST = REPO_ROOT / "dist" / "cpsm"

# The release job sets CPSM_REQUIRE_BUNDLE=1: there, a missing dist/ must FAIL
# rather than skip, or the check would pass without checking anything.
REQUIRE_BUNDLE = os.environ.get("CPSM_REQUIRE_BUNDLE") == "1"

pytestmark = pytest.mark.skipif(
    not DIST.is_dir() and not REQUIRE_BUNDLE,
    reason="no dist/cpsm -- run `pyinstaller --noconfirm packaging/cpsm.spec` first",
)


def test_bundle_is_present() -> None:
    assert DIST.is_dir(), f"{DIST} is missing; build it before running this check"


# Top-level package/distribution names that must never be in the bundle.
# Deliberately NOT listed: jaraco.classes / jaraco.functools / jaraco.context,
# importlib_metadata, zipp -- keyring needs those at runtime.
FORBIDDEN = (
    "mypy",
    "mypyc",
    "mypy_extensions",
    "setuptools",
    "pkg_resources",
    "_distutils_hack",
    "distutils",
    "wheel",
    "pip",
    "pytest",
    "_pytest",
    "PyInstaller",
)


def _bundle_paths() -> list[Path]:
    paths = sorted(DIST.rglob("*"))
    # Guard against a vacuous pass on an empty or half-built directory.
    assert len(paths) > 100, f"{DIST} looks empty or incomplete ({len(paths)} entries)"
    return paths


def _norm(name: str) -> str:
    return name.lower().replace("-", "_")


def _offending(paths: list[Path]) -> list[str]:
    bad: list[str] = []
    forbidden = {_norm(f) for f in FORBIDDEN}
    for p in paths:
        parts = p.relative_to(DIST).parts
        for i, part in enumerate(parts):
            # Files inside some other package's metadata (every dist-info has
            # a file literally called WHEEL) say nothing about wheel itself.
            if i and parts[i - 1].endswith((".dist-info", ".egg-info")):
                break
            stem = part
            for suffix in (".dist-info", ".egg-info"):
                if stem.endswith(suffix):
                    # "wheel-0.45.1.dist-info" -> "wheel"
                    stem = stem[: -len(suffix)].rsplit("-", 1)[0]
            # "mypy.cpython-312-x86_64-linux-gnu.so" -> "mypy"
            stem = stem.split(".", 1)[0]
            if _norm(stem) in forbidden:
                bad.append(str(p.relative_to(DIST)))
                break
    return bad


def test_no_dev_tooling_packages_in_bundle() -> None:
    bad = _offending(_bundle_paths())
    assert not bad, (
        f"{len(bad)} dev-tooling path(s) in dist/cpsm, e.g. {bad[:5]}. "
        "Add the package to `excludes` in packaging/cpsm.spec."
    )


def test_no_mypy_files_anywhere_in_bundle() -> None:
    mypy_files = [
        p for p in _bundle_paths() if "mypy" in p.name.lower() or "mypy" in p.parent.name.lower()
    ]
    assert not mypy_files, (
        f"mypy files in the bundle: {[str(p.relative_to(DIST)) for p in mypy_files[:5]]}"
    )


def test_no_lorem_ipsum_in_bundle() -> None:
    """setuptools' vendored jaraco.text data file -- the tell-tale of setuptools."""
    found = [p for p in _bundle_paths() if p.name == "Lorem ipsum.txt"]
    assert not found, (
        f"setuptools vendor data in the bundle: {[str(p.relative_to(DIST)) for p in found]}"
    )


def _pyz_modules() -> set[str]:
    """Module names inside the executable's embedded PYZ (pure-python code).

    Most of mypy/setuptools is pure python, so it lives in the PYZ archive
    rather than as files under _internal/ -- a directory listing alone would
    miss it.
    """
    readers = pytest.importorskip("PyInstaller.archive.readers")
    exe = DIST / ("cpsm.exe" if (DIST / "cpsm.exe").is_file() else "cpsm")
    carchive = readers.CArchiveReader(str(exe))
    pyz_names = [n for n in carchive.toc if n.endswith(".pyz")]
    assert pyz_names, f"no PYZ archive found in {exe}"
    return set(carchive.open_embedded_archive(pyz_names[0]).toc)


def test_pyz_has_no_dev_tooling_modules() -> None:
    forbidden = {_norm(f) for f in FORBIDDEN}
    bad = sorted(m for m in _pyz_modules() if _norm(m.split(".", 1)[0]) in forbidden)
    assert not bad, f"{len(bad)} dev-tooling module(s) in the PYZ, e.g. {bad[:5]}"


def test_pyz_keeps_runtime_dependencies() -> None:
    """The exclusions must not have eaten what keyring/ruamel/pydantic need."""
    mods = _pyz_modules()
    for required in (
        "cpsm",
        "keyring",
        "jaraco.classes",
        "jaraco.functools",
        "jaraco.context",
        "ruamel.yaml",
        "pydantic",
        "pydantic.v1",
        # SSH key generation and the keyring backends depend on it.
        "cryptography",
        "cryptography.hazmat.primitives.kdf.pbkdf2",
    ):
        assert required in mods, f"{required} missing from the bundle's PYZ"
