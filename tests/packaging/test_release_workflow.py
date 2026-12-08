# -*- coding: utf-8 -*-
"""
tests/packaging/test_release_workflow.py -- structural guarantees of the
GitHub workflows that cannot be exercised without pushing a tag.

Each test pins one property of .github/workflows/*.yml that was added to make
a release safer, and fails if a later edit quietly undoes it:

  * release requires green CI for the tagged commit (verify-ci job + needs)
  * the FINAL AppImage is executed before it is uploaded
  * every third-party action is pinned to a commit SHA
  * the bundle-contents test runs in the release job
  * the Windows MSI job stays disabled behind ENABLE_WINDOWS_MSI

actionlint is not available in this environment, so these parse the YAML
directly (ruamel.yaml, already a dependency).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"
RELEASE = WORKFLOW_DIR / "release.yml"


def _load(path: Path) -> dict[str, Any]:
    data = YAML(typ="safe").load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path} did not parse to a mapping"
    return data


@pytest.fixture(scope="module")
def wf() -> dict[str, Any]:
    return _load(RELEASE)


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job["steps"]
    assert steps, "job has no steps"
    return steps


def _index(steps: list[dict[str, Any]], name: str) -> int:
    hits = [i for i, s in enumerate(steps) if s.get("name") == name]
    assert len(hits) == 1, f"expected exactly one step named {name!r}, found {len(hits)}"
    return hits[0]


def _needs(job: dict[str, Any]) -> list[str]:
    n = job.get("needs", [])
    return [n] if isinstance(n, str) else list(n)


def _effective_permissions(wf: dict[str, Any], job: dict[str, Any]) -> dict[str, str]:
    """A job-level `permissions:` REPLACES the workflow-level one entirely."""
    perms = job.get("permissions", wf.get("permissions"))
    assert isinstance(perms, dict), "permissions must be an explicit mapping (least privilege)"
    return perms


# ---------------------------------------------------------------------------
# verify-ci
# ---------------------------------------------------------------------------


def test_verify_ci_job_exists(wf) -> None:
    assert "verify-ci" in wf["jobs"]


def test_build_jobs_need_verify_ci(wf) -> None:
    assert "verify-ci" in _needs(wf["jobs"]["build-linux"])
    assert "verify-ci" in _needs(wf["jobs"]["build-windows"])


def test_every_other_job_is_gated_by_verify_ci(wf) -> None:
    """A future job added to release.yml must not publish ahead of the CI gate."""
    for name, job in wf["jobs"].items():
        if name != "verify-ci":
            assert "verify-ci" in _needs(job), f"job {name!r} does not depend on verify-ci"


def test_workflow_permissions_include_contents_write_and_actions_read(wf) -> None:
    perms = wf["permissions"]
    assert perms.get("contents") == "write"
    assert perms.get("actions") == "read"


def test_effective_permissions_of_gated_jobs(wf) -> None:
    jobs = wf["jobs"]
    # verify-ci only needs to read workflow runs; it must not be able to write.
    verify = _effective_permissions(wf, jobs["verify-ci"])
    assert verify == {"contents": "read", "actions": "read"}
    # The upload job must still be able to create release assets.
    assert _effective_permissions(wf, jobs["build-linux"]).get("contents") == "write"
    # Nothing is granted beyond what the release needs.
    for name, job in jobs.items():
        extra = set(_effective_permissions(wf, job)) - {"contents", "actions"}
        assert not extra, f"job {name!r} has unexpected permissions: {extra}"


def test_verify_ci_runs_the_script_with_sha_and_token(wf) -> None:
    steps = _steps(wf["jobs"]["verify-ci"])
    runs = [s for s in steps if "verify_ci_green.sh" in s.get("run", "")]
    assert len(runs) == 1, "verify-ci must run scripts/verify_ci_green.sh exactly once"
    step = runs[0]
    assert "${{ github.sha }}" in step["run"]
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert step["env"]["GH_REPO"] == "${{ github.repository }}"
    # The script has to be on disk first.
    checkout = [i for i, s in enumerate(steps) if s.get("uses", "").startswith("actions/checkout@")]
    assert checkout and checkout[0] < steps.index(step)
    assert (REPO_ROOT / "scripts" / "verify_ci_green.sh").is_file()


def test_verify_ci_script_targets_the_ci_workflow() -> None:
    ci = _load(WORKFLOW_DIR / "ci.yml")
    assert "push" in ci["on"], (
        "release gates on push-event CI runs; ci.yml must still trigger on push"
    )
    script = (REPO_ROOT / "scripts" / "verify_ci_green.sh").read_text(encoding="utf-8")
    assert "CPSM_CI_WORKFLOW:-ci.yml" in script


# ---------------------------------------------------------------------------
# final AppImage smoke test
# ---------------------------------------------------------------------------


def test_final_appimage_is_run_after_build_and_before_upload(wf) -> None:
    steps = _steps(wf["jobs"]["build-linux"])
    build = _index(steps, "Build AppImage")
    upload = _index(steps, "Upload AppImage and installer as release assets")
    smoke = _index(steps, "Smoke-test the final AppImage")
    assert build < smoke < upload


def test_final_appimage_smoke_step_checks_the_version(wf) -> None:
    steps = _steps(wf["jobs"]["build-linux"])
    step = steps[_index(steps, "Smoke-test the final AppImage")]
    run = step["run"]
    assert "-x86_64.AppImage --appimage-extract-and-run --version" in run
    assert "CPSM-${VERSION}-x86_64.AppImage" in run
    assert step["env"]["VERSION"] == "${{ steps.version.outputs.version }}"
    # It must FAIL when the version is absent: a grep on the output, with an exit.
    assert 'grep -qF "${VERSION}"' in run
    assert "exit 1" in run
    # The version the step checks is the one the upload step publishes.
    upload = steps[_index(steps, "Upload AppImage and installer as release assets")]
    assert "steps.version.outputs.version" in upload["with"]["files"]


# ---------------------------------------------------------------------------
# bundle-contents test wiring
# ---------------------------------------------------------------------------


def test_dev_tooling_test_runs_in_release_job_after_pyinstaller_build(wf) -> None:
    steps = _steps(wf["jobs"]["build-linux"])
    build = _index(steps, "Build PyInstaller one-folder dist")
    check = _index(steps, "Check the bundle ships no dev tooling")
    appimage = _index(steps, "Build AppImage")
    assert build < check < appimage
    assert "tests/packaging/test_bundle_has_no_dev_tooling.py" in steps[check]["run"]
    assert "pytest" in steps[check]["run"]
    # Without this the test would skip (and the step pass) if dist/ were missing.
    assert str(steps[check].get("env", {}).get("CPSM_REQUIRE_BUNDLE")) == "1"
    assert (REPO_ROOT / "tests" / "packaging" / "test_bundle_has_no_dev_tooling.py").is_file()


def test_spec_excludes_dev_tooling() -> None:
    spec = (REPO_ROOT / "packaging" / "cpsm.spec").read_text(encoding="utf-8")
    for name in (
        "mypy",
        "pydantic.mypy",
        "pydantic.v1.mypy",
        "setuptools",
        "pkg_resources",
        "wheel",
        "pytest",
    ):
        assert f'"{name}"' in spec, f"packaging/cpsm.spec no longer excludes {name}"
    # keyring's real runtime dependencies must stay bundled.
    for name in (
        "jaraco",
        "jaraco.classes",
        "jaraco.functools",
        "jaraco.context",
        "importlib_metadata",
        "zipp",
    ):
        assert f'"{name}"' not in spec, f"{name} must not be excluded -- keyring needs it"


def test_release_job_still_installs_pytest(wf) -> None:
    """The release job runs pytest steps, so the dev extra must stay installed."""
    steps = _steps(wf["jobs"]["build-linux"])
    install = steps[_index(steps, "Install Python dependencies")]
    assert ".[dev" in install["run"]


# ---------------------------------------------------------------------------
# action pinning
# ---------------------------------------------------------------------------

_USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<ref>\S+)(?P<rest>.*)$")
_PINNED = re.compile(r"^[\w.-]+/[\w.-]+(?:/[\w./-]+)?@[0-9a-f]{40}$")
_VERSION_COMMENT = re.compile(r"^\s+#\s*v\d+\.\d+\.\d+\s*$")


def _workflow_files() -> list[Path]:
    files = sorted([*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml")])
    assert {f.name for f in files} >= {"ci.yml", "release.yml"}
    return files


@pytest.mark.parametrize("path", _workflow_files(), ids=lambda p: p.name)
def test_every_action_is_pinned_to_a_commit_sha_with_version_comment(path: Path) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    found = 0
    for n, line in enumerate(lines, start=1):
        m = _USES_LINE.match(line)
        if not m:
            assert "uses:" not in line.split("#", 1)[0], f"{path.name}:{n}: unparsed uses: {line!r}"
            continue
        found += 1
        ref = m["ref"]
        assert not ref.startswith("./"), f"{path.name}:{n}: local action not expected: {ref}"
        assert _PINNED.match(ref), f"{path.name}:{n}: not pinned to a 40-hex SHA: {ref}"
        assert _VERSION_COMMENT.match(m["rest"]), (
            f"{path.name}:{n}: missing '# vX.Y.Z' comment: {line!r}"
        )
    assert found, f"{path.name}: found no `uses:` lines -- parser broken?"


@pytest.mark.parametrize("path", _workflow_files(), ids=lambda p: p.name)
def test_pin_scanner_agrees_with_the_yaml_parser(path: Path) -> None:
    """The text scan must see exactly the `uses:` entries the YAML defines."""
    data = _load(path)
    parsed = [
        s["uses"] for job in data["jobs"].values() for s in job.get("steps", []) if "uses" in s
    ]
    scanned = [
        m["ref"]
        for m in (_USES_LINE.match(line) for line in path.read_text(encoding="utf-8").splitlines())
        if m
    ]
    assert sorted(parsed) == sorted(scanned)


def test_same_action_uses_the_same_pin_everywhere() -> None:
    pins: dict[str, set[str]] = {}
    for path in _workflow_files():
        for m in (_USES_LINE.match(x) for x in path.read_text(encoding="utf-8").splitlines()):
            if m:
                name, sha = m["ref"].split("@")
                pins.setdefault(name, set()).add(f"{sha} {m['rest'].strip()}")
    for name, variants in pins.items():
        assert len(variants) == 1, f"{name} is pinned inconsistently: {variants}"


# ---------------------------------------------------------------------------
# Windows MSI stays off
# ---------------------------------------------------------------------------


def test_build_windows_stays_gated_on_enable_windows_msi(wf) -> None:
    cond = wf["jobs"]["build-windows"].get("if")
    assert cond == "${{ vars.ENABLE_WINDOWS_MSI == 'true' }}"
    text = RELEASE.read_text(encoding="utf-8")
    assert "    if: ${{ vars.ENABLE_WINDOWS_MSI == 'true' }}" in text
