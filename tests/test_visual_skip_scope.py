# -*- coding: utf-8 -*-
"""The no-DISPLAY skip of ``tests/ui_visual`` must not reach other tests.

A conftest in a subdirectory receives every collected item in
``pytest_collection_modifyitems``, so an unfiltered hook there skips the whole
suite on a machine with no display.  Each case below runs a real, separate
pytest over a throwaway tree holding one visual and one non-visual test.

These tests would themselves be skipped by such a hook, so the run as a whole
is protected by ``tests/visual_skip_control.py``, which is also tested here.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import visual_skip_control

_CONFTEST = Path(__file__).parent / "ui_visual" / "conftest.py"
_CONTROL = Path(__file__).parent / "visual_skip_control.py"

# The hook as it was: it marks every item it is handed.
_UNFILTERED_HOOK = """\
# -*- coding: utf-8 -*-
import os

import pytest


def pytest_collection_modifyitems(config, items):
    if os.environ.get("DISPLAY"):
        return
    skip_marker = pytest.mark.skip(reason="No DISPLAY")
    for item in items:
        item.add_marker(skip_marker)
"""


def _run_tree(
    root: Path, conftest_source: str, *, control: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run both tests under *conftest_source*, optionally with the control."""
    if control:
        (root / "conftest.py").write_text(_CONTROL.read_text(encoding="utf-8"), encoding="utf-8")
    visual = root / "ui_visual"
    visual.mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (visual / "conftest.py").write_text(conftest_source, encoding="utf-8")
    (visual / "test_visual.py").write_text("def test_visual():\n    pass\n", encoding="utf-8")
    # A sibling whose name only starts like the visual directory.
    sibling = root / "ui_visual_not"
    sibling.mkdir()
    (sibling / "test_plain.py").write_text("def test_plain():\n    pass\n", encoding="utf-8")

    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "PYTEST_ADDOPTS")}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "-p", "no:cacheprovider", str(root)],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )


def _outcomes(result: subprocess.CompletedProcess[str]) -> dict[str, str]:
    """Map each test name in a successful verbose run to its outcome."""
    assert result.returncode == 0, result.stdout + result.stderr
    outcomes = {}
    for line in result.stdout.splitlines():
        node, _, rest = line.partition(" ")
        if "::" in node:
            outcomes[node.rsplit("::", 1)[1]] = rest.split()[0]
    return outcomes


def test_only_visual_tests_are_skipped_without_a_display(tmp_path: Path) -> None:
    outcomes = _outcomes(_run_tree(tmp_path, _CONFTEST.read_text(encoding="utf-8")))

    assert outcomes == {"test_visual": "SKIPPED", "test_plain": "PASSED"}


def test_an_unfiltered_hook_is_detected(tmp_path: Path) -> None:
    """The check above can tell: the old hook skips the non-visual test too."""
    outcomes = _outcomes(_run_tree(tmp_path, _UNFILTERED_HOOK))

    assert outcomes == {"test_visual": "SKIPPED", "test_plain": "SKIPPED"}


# The unfiltered hook in every position it could take relative to other hooks.
# Each entry is the decorator and the body after the marker is made.
_MARK_ALL = "for item in items:\n        item.add_marker(skip_marker)\n"
_HOOK_VARIANTS = {
    "plain": ("", _MARK_ALL),
    "tryfirst": ("@pytest.hookimpl(tryfirst=True)", _MARK_ALL),
    "trylast": ("@pytest.hookimpl(trylast=True)", _MARK_ALL),
    "wrapper": ("@pytest.hookimpl(wrapper=True)", _MARK_ALL + "    return (yield)\n"),
    "hookwrapper": ("@pytest.hookimpl(hookwrapper=True)", _MARK_ALL + "    yield\n"),
    "wrapper-tryfirst": (
        "@pytest.hookimpl(wrapper=True, tryfirst=True)",
        _MARK_ALL + "    return (yield)\n",
    ),
    "wrapper-after-yield": (
        "@pytest.hookimpl(wrapper=True, tryfirst=True)",
        "yield\n    " + _MARK_ALL,
    ),
}


def _hook_source(decorator: str, body: str) -> str:
    return (
        "# -*- coding: utf-8 -*-\n"
        "import pytest\n\n\n"
        f"{decorator}\n"
        "def pytest_collection_modifyitems(config, items):\n"
        "    skip_marker = pytest.mark.skip(reason='any wording')\n"
        f"    {body}"
    )


@pytest.mark.parametrize("variant", _HOOK_VARIANTS)
def test_the_control_fails_the_run_on_an_unfiltered_hook(tmp_path: Path, variant: str) -> None:
    result = _run_tree(tmp_path, _hook_source(*_HOOK_VARIANTS[variant]), control=True)

    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "skipped 1 test(s) outside tests/ui_visual" in result.stderr
    assert "test_plain.py::test_plain" in result.stderr


def test_the_control_allows_a_wrapper_that_marks_nothing(tmp_path: Path) -> None:
    source = _hook_source("@pytest.hookimpl(wrapper=True)", "return (yield)\n")

    outcomes = _outcomes(_run_tree(tmp_path, source, control=True))

    assert outcomes == {"test_visual": "PASSED", "test_plain": "PASSED"}


def test_the_control_allows_the_filtered_hook(tmp_path: Path) -> None:
    result = _run_tree(tmp_path, _CONFTEST.read_text(encoding="utf-8"), control=True)

    assert _outcomes(result) == {"test_visual": "SKIPPED", "test_plain": "PASSED"}


@pytest.mark.parametrize("name", ["pytest_itemcollected", "pytest_collection_finish"])
def test_the_control_is_active_in_this_session(pytestconfig: pytest.Config, name: str) -> None:
    """The cases above copy the module; this checks that the suite itself loads it."""
    hook = getattr(pytestconfig.pluginmanager.hook, name)
    loaded_by = [
        Path(impl.plugin.__file__).resolve()
        for impl in hook.get_hookimpls()
        if impl.function is getattr(visual_skip_control, name)
    ]

    assert loaded_by == [Path(__file__).resolve().parent / "conftest.py"]
