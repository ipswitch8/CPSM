# -*- coding: utf-8 -*-
"""
tests/packaging/test_release_packages_workflow.py -- the .deb and .rpm wiring
in .github/workflows/release.yml.

The release job packages the SAME dist/cpsm/ the bundle checks already
verified, smoke-tests both packages, and uploads them next to the AppImage.
None of that can be exercised without pushing a tag, so these tests parse the
workflow (ruamel.yaml, already a dependency; actionlint is not available) and
fail if a later edit quietly undoes a property:

  * the build script runs after the AppImage smoke test and before the upload
  * both package files are in the upload ``files:`` list, no MSI/Windows file is
  * every ``uses:`` is pinned to a full commit SHA
  * versions reach ``run:`` scripts through ``env:``, never ``${{ }}``
  * permissions are not widened; the Windows job stays disabled
  * the Fedora image used for the .rpm smoke test is the script's pinned one
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

from tests.bash_utils import BASH

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
RELEASE = REPO_ROOT / ".github" / "workflows" / "release.yml"
SCRIPT = REPO_ROOT / "scripts" / "build_linux_packages.sh"

APPIMAGE_SMOKE = "Smoke-test the final AppImage"
UPLOAD = "Upload AppImage and installer as release assets"
BUILD_PACKAGES = "Build .deb and .rpm from the verified dist"
RPM_SMOKE = "Install the .rpm in a Fedora container and smoke-test it"

_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")


@pytest.fixture(scope="module")
def wf() -> dict[str, Any]:
    return YAML(typ="safe").load(RELEASE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def steps(wf) -> list[dict[str, Any]]:
    return wf["jobs"]["build-linux"]["steps"]


def _idx(steps: list[dict[str, Any]], name: str) -> int:
    hits = [i for i, s in enumerate(steps) if s.get("name") == name]
    assert len(hits) == 1, f"expected exactly one step named {name!r}, found {len(hits)}"
    return hits[0]


def _files(steps: list[dict[str, Any]]) -> list[str]:
    return [
        ln.strip()
        for ln in str(steps[_idx(steps, UPLOAD)]["with"]["files"]).splitlines()
        if ln.strip()
    ]


def _script_image() -> str:
    m = re.search(r'^FEDORA_IMAGE_DEFAULT="([^"]+)"$', SCRIPT.read_text("utf-8"), re.MULTILINE)
    assert m, "FEDORA_IMAGE_DEFAULT not found in the build script"
    return m.group(1)


# ---------------------------------------------------------------------------
# ordering and inputs
# ---------------------------------------------------------------------------


def test_build_script_runs_after_appimage_smoke_and_before_upload(steps) -> None:
    build = _idx(steps, BUILD_PACKAGES)
    assert _idx(steps, APPIMAGE_SMOKE) < build < _idx(steps, UPLOAD)
    run = steps[build]["run"]
    assert "scripts/build_linux_packages.sh" in run
    assert "apt-get install" in run and "rpm" in run, "rpmbuild must be installed first"


def test_build_script_reuses_the_verified_dist_and_takes_version_from_env(steps) -> None:
    step = steps[_idx(steps, BUILD_PACKAGES)]
    assert step["env"]["CPSM_VERSION"] == "${{ steps.version.outputs.version }}"
    assert "pyinstaller" not in step["run"].lower(), "must not rebuild dist/cpsm/"
    # No argument may point the script at some other dist directory.
    assert "CPSM_DIST_DIR" not in step["run"] and "CPSM_DIST_DIR" not in step.get("env", {})
    pyinstaller = [i for i, s in enumerate(steps) if "pyinstaller " in str(s.get("run", ""))]
    assert len(pyinstaller) == 1 and pyinstaller[0] < _idx(steps, BUILD_PACKAGES)


def test_package_smoke_steps_sit_between_build_and_upload(steps) -> None:
    build, upload = _idx(steps, BUILD_PACKAGES), _idx(steps, UPLOAD)
    runs = {i: str(s.get("run", "")) for i, s in enumerate(steps) if build < i < upload}
    joined = "\n".join(runs.values())
    for needle in (
        "dpkg-deb --info",
        "dpkg-deb --contents",
        "apt-get install -y",
        "_amd64.deb",
        "rpm -qpi",
        "rpm -qpl",
        "dnf install -y",
        "--version",
    ):
        assert needle in joined, f"no package smoke step contains {needle!r}"
    assert 'sudo apt-get install -y "./dist-packages/cpsm_${VERSION}_amd64.deb"' in joined


def test_deb_install_smoke_is_offscreen_with_temp_home_and_checks_version(steps) -> None:
    step = steps[_idx(steps, "Install the .deb and smoke-test it")]
    assert step["env"]["QT_QPA_PLATFORM"] == "offscreen"
    assert step["env"]["VERSION"] == "${{ steps.version.outputs.version }}"
    run = step["run"]
    assert "mktemp -d" in run and "HOME=" in run
    assert 'grep -qF "${VERSION}"' in run and "exit 1" in run


# ---------------------------------------------------------------------------
# upload list
# ---------------------------------------------------------------------------


def test_upload_lists_both_packages_and_keeps_existing_assets(steps) -> None:
    v = "${{ steps.version.outputs.version }}"
    files = _files(steps)
    assert f"dist-packages/cpsm_{v}_amd64.deb" in files
    assert f"dist-packages/cpsm-{v}-1.x86_64.rpm" in files
    assert f"CPSM-{v}-x86_64.AppImage" in files
    assert "install.sh" in files
    assert len(files) == 4, f"unexpected extra upload entries: {files}"


def test_no_windows_artifact_in_the_upload_list(steps) -> None:
    for f in _files(steps):
        assert not re.search(r"msi|windows|\.exe", f, re.IGNORECASE), f


def test_msi_job_still_disabled_and_its_upload_untouched(wf) -> None:
    job = wf["jobs"]["build-windows"]
    assert job["if"] == "${{ vars.ENABLE_WINDOWS_MSI == 'true' }}"
    uploads = [s for s in job["steps"] if str(s.get("uses", "")).startswith("softprops/")]
    assert [u["with"]["files"].strip() for u in uploads] == [
        "CPSM-${{ steps.version.outputs.version }}-x64.msi"
    ]
    # The packages are Linux-only: nothing in the Windows job mentions them.
    assert "dist-packages" not in str(job)


# ---------------------------------------------------------------------------
# supply chain and injection hygiene
# ---------------------------------------------------------------------------


def test_every_uses_is_pinned_to_a_full_sha_with_version_comment() -> None:
    lines = RELEASE.read_text(encoding="utf-8").splitlines()
    uses = [ln for ln in lines if re.match(r"^\s*(?:-\s+)?uses:", ln)]
    assert len(uses) >= 6
    for ln in uses:
        assert re.search(r"@[0-9a-f]{40}\s+#\s*v\d+\.\d+\.\d+\s*$", ln), f"unpinned: {ln!r}"


def test_no_downloaded_tools_in_the_linux_job(steps) -> None:
    """Packages come from apt and a digest-pinned image; no curl|sh style fetches."""
    for s in steps:
        run = str(s.get("run", ""))
        assert not re.search(r"\b(curl|wget)\b", run), f"{s.get('name')}: fetches a tool"


def test_package_steps_do_not_interpolate_expressions_into_run(steps) -> None:
    build, upload = _idx(steps, BUILD_PACKAGES), _idx(steps, UPLOAD)
    new_steps = steps[build:upload]
    assert len(new_steps) >= 5
    for s in new_steps:
        run = str(s.get("run", ""))
        assert run, f"{s.get('name')}: expected a run step"
        assert "${{" not in run, f"{s['name']}: ${{{{ }}}} inside run:; pass it through env:"


def test_whole_linux_job_keeps_versions_out_of_run_scripts(steps) -> None:
    for s in steps:
        assert "${{" not in str(s.get("run", "")), f"{s.get('name')}: expression in run:"


def test_permissions_not_widened_and_no_new_secrets(wf) -> None:
    assert wf["permissions"] == {"contents": "write", "actions": "read"}
    for name, job in wf["jobs"].items():
        assert "permissions" not in job or name == "verify-ci", f"{name} sets permissions"
    assert wf["jobs"]["verify-ci"]["permissions"] == {"contents": "read", "actions": "read"}
    text = RELEASE.read_text(encoding="utf-8")
    assert sorted(set(re.findall(r"secrets\.(\w+)", text))) == [
        "SIGN_CERT_PASSWORD",
        "SIGN_CERT_PATH",
    ]
    linux = str(wf["jobs"]["build-linux"])
    assert "secrets." not in linux


# ---------------------------------------------------------------------------
# container image
# ---------------------------------------------------------------------------


def test_script_default_image_is_digest_pinned() -> None:
    assert _DIGEST_RE.search(_script_image()), _script_image()


def test_rpm_smoke_image_equals_the_scripts_pinned_default(steps) -> None:
    run = str(steps[_idx(steps, RPM_SMOKE)]["run"])
    # Any digest written into the workflow must be the script's.
    for digest in _DIGEST_RE.findall(run):
        assert digest in _script_image(), "workflow digest differs from the script's"
    # Otherwise the step must read the image from the script. Run that very
    # assignment against the real script and compare.
    line = next(ln.strip() for ln in run.splitlines() if ln.strip().startswith("image="))
    assert "scripts/build_linux_packages.sh" in line and "FEDORA_IMAGE_DEFAULT" in line
    got = subprocess.run(
        [BASH, "-s"],
        input=f'{line}\nprintf %s "$image"'.encode(),
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    ).stdout.decode()
    assert got == _script_image()
    assert 'case "$image" in' in run and "*@sha256:*" in run, "must refuse an unpinned image"
    assert '"$image" sh -c' in run


def test_rpm_container_smoke_checks_version_and_is_read_only_on_packages(steps) -> None:
    step = steps[_idx(steps, RPM_SMOKE)]
    run = step["run"]
    assert step["env"]["VERSION"] == "${{ steps.version.outputs.version }}"
    assert "docker run --rm" in run
    assert "dist-packages:/pkgs:ro" in run
    assert "dnf install -y" in run and "--version" in run
    assert "QT_QPA_PLATFORM=offscreen" in run
    assert "exit 1" in run
