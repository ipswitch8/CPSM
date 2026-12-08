# -*- coding: utf-8 -*-
"""
tests/packaging/test_release_notes_and_versions.py -- release notes are a
tracked, scanned file wired into release.yml, and user-facing docs do not
carry a version that silently goes stale.

Release notes
-------------
``docs/release-notes/v<version>.md`` must exist and be non-empty for the
current ``cpsm.__version__``; release.yml fails before upload if it is
missing and publishes it via ``body_path``.  Every file in that directory is
scanned for private IPs, e-mail addresses, home-directory paths and
internal-hostname suffixes.

Interplay with tests/lint/test_no_real_infrastructure.py: that lint scans
every git-tracked text file, so release notes fall under it unchanged once
tracked (it is NOT weakened or exempted here).  It deliberately permits
private IP ranges and fictional home paths such as /home/ubuntu/ because
they are legitimate in ordinary docs.  Release notes are published verbatim
on a public release page, so this scan is stricter for that directory only:
it forbids all of those.  The two are complementary; neither replaces the
other.

Hard-coded versions
-------------------
README.md and packaging/wix/cpsm.wxs used to hard-code 0.3.0 in a build
example and a header comment.  The build example now derives the version and
the wxs uses a ``<version>`` placeholder.  The AppImage file names in the
README and install.sh usage text are examples a user types, so they stay
concrete but are pinned to ``cpsm.__version__`` here.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

import cpsm

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
NOTES_DIR = REPO_ROOT / "docs" / "release-notes"
RELEASE = REPO_ROOT / ".github" / "workflows" / "release.yml"
VERSION = cpsm.__version__

# ---------------------------------------------------------------------------
# Release-note scanner
# ---------------------------------------------------------------------------

# Deliberately empty: no address is needed in release notes today.
EMAIL_ALLOWLIST: frozenset[str] = frozenset()

_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
_HOME_RE = re.compile(r"(?:/home/[^\s/]+|/Users/[^\s/]+|[A-Za-z]:\\Users\\)", re.IGNORECASE)
_HOSTSUFFIX_RE = re.compile(
    r"\b[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.(?:internal|lan|local|corp)\b", re.IGNORECASE
)

_PRIVATE_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]


def scan_notes(text: str) -> list[tuple[str, str]]:
    """Return (kind, match) for every disallowed item in ``text``."""
    hits: list[tuple[str, str]] = []
    for m in _IPV4_RE.finditer(text):
        try:
            ip = ipaddress.ip_address(m.group(0))
        except ValueError:
            continue
        if any(ip in net for net in _PRIVATE_NETS):
            hits.append(("private-ip", m.group(0)))
    for m in _EMAIL_RE.finditer(text):
        if m.group(0).lower() not in EMAIL_ALLOWLIST:
            hits.append(("email", m.group(0)))
    hits += [("home-path", m.group(0)) for m in _HOME_RE.finditer(text)]
    hits += [("internal-host", m.group(0)) for m in _HOSTSUFFIX_RE.finditer(text)]
    return hits


def _note_files() -> list[Path]:
    return sorted(p for p in NOTES_DIR.rglob("*") if p.is_file())


def test_release_notes_exist_for_current_version() -> None:
    notes = NOTES_DIR / f"v{VERSION}.md"
    assert notes.is_file(), (
        f"{notes.relative_to(REPO_ROOT)} is missing: add release notes before tagging v{VERSION}"
    )
    assert notes.read_text(encoding="utf-8").strip(), f"{notes.name} is empty"


def test_release_notes_directory_has_files() -> None:
    assert _note_files(), "docs/release-notes has no files, so the scan below would be vacuous"


@pytest.mark.parametrize("path", _note_files(), ids=lambda p: p.name)
def test_release_notes_have_no_sensitive_content(path: Path) -> None:
    hits = scan_notes(path.read_text(encoding="utf-8"))
    assert not hits, f"{path.name} contains content unfit for a public release page: {hits}"


@pytest.mark.parametrize(
    ("kind", "sample"),
    [
        ("private-ip", "see 10.1.2.3 for details"),
        ("private-ip", "host 172.16.0.9 and 172.31.255.1"),
        ("private-ip", "gateway 192.168.1.1"),
        ("email", "contact someone@example.com"),
        ("home-path", "saved to /home/alice/.cpsm.yaml"),
        ("home-path", "saved to " + "/Us" + "ers/bob/Library"),
        ("home-path", "saved to C:" + "\\Users\\carol\\AppData"),
        ("internal-host", "connect to build.internal"),
        ("internal-host", "connect to nas.lan"),
        ("internal-host", "connect to box.local"),
        ("internal-host", "connect to git.corp"),
    ],
)
def test_scanner_negative_control_fires(kind: str, sample: str) -> None:
    assert kind in {k for k, _ in scan_notes(sample)}, f"{kind} pattern did not fire on {sample!r}"


_JUST_OUTSIDE_PRIVATE = (
    ("172", "32", "0", "1"),  # past 172.16.0.0/12
    ("192", "169", "0", "1"),  # past 192.168.0.0/16
    ("11", "0", "0", "1"),  # past 10.0.0.0/8
)


@pytest.mark.parametrize(
    "sample",
    [
        # Addresses just OUTSIDE each private range must not fire. They are
        # assembled at runtime: tests/lint/test_no_real_infrastructure.py
        # rejects routable IPv4 literals in tracked files, and only RFC 5737
        # documentation addresses (192.0.2.x etc.) may appear verbatim.
        "public 192.0.2.10 and "
        + " and ".join(".".join(octets) for octets in _JUST_OUTSIDE_PRIVATE),
        "version 0.3.0 and 1.2.3.4.5",
        "see https://github.com/ipswitch8/CPSM/releases and `~/.cpsm.yaml`",
    ],
)
def test_scanner_does_not_flag_clean_text(sample: str) -> None:
    assert scan_notes(sample) == []


def test_email_allowlist_is_empty_and_enforced() -> None:
    # The allowlist is empty on purpose; nothing is exempt.
    assert EMAIL_ALLOWLIST == frozenset()
    assert scan_notes("noreply@anthropic.com") == [("email", "noreply@anthropic.com")]


# ---------------------------------------------------------------------------
# release.yml wiring
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def linux_steps() -> list[dict[str, Any]]:
    wf = YAML(typ="safe").load(RELEASE.read_text(encoding="utf-8"))
    return wf["jobs"]["build-linux"]["steps"]


def _upload_index(steps: list[dict[str, Any]]) -> int:
    idx = [
        i
        for i, s in enumerate(steps)
        if str(s.get("uses", "")).startswith("softprops/action-gh-release@")
    ]
    assert len(idx) == 1, "expected exactly one softprops upload step in build-linux"
    return idx[0]


def _notes_check_index(steps: list[dict[str, Any]]) -> int:
    idx = [i for i, s in enumerate(steps) if "docs/release-notes/v" in str(s.get("run", ""))]
    assert len(idx) == 1, "expected exactly one step that checks the release-notes file"
    return idx[0]


def test_notes_check_precedes_upload(linux_steps) -> None:
    assert _notes_check_index(linux_steps) < _upload_index(linux_steps)


def test_notes_check_fails_on_missing_or_empty_and_uses_env(linux_steps) -> None:
    step = linux_steps[_notes_check_index(linux_steps)]
    run = step["run"]
    assert "-s " in run and "exit 1" in run, "check must fail when the file is missing or empty"
    assert "${{" not in run, "do not interpolate expressions into run:; pass them via env:"
    assert "steps.version.outputs.version" in str(step["env"]["VERSION"])


def test_upload_uses_body_path_with_version(linux_steps) -> None:
    step = linux_steps[_upload_index(linux_steps)]
    body_path = str(step["with"].get("body_path", ""))
    assert body_path.startswith("docs/release-notes/v"), body_path
    assert body_path.endswith(".md")
    assert "steps.version.outputs.version" in body_path
    assert "body" not in step["with"], "an inline body would override/duplicate body_path"


def test_upload_step_still_pinned_to_sha(linux_steps) -> None:
    uses = linux_steps[_upload_index(linux_steps)]["uses"]
    assert re.fullmatch(r"softprops/action-gh-release@[0-9a-f]{40}", uses)


# ---------------------------------------------------------------------------
# Hard-coded versions in user-facing docs
# ---------------------------------------------------------------------------

_ARTIFACT_VERSION_RE = re.compile(r"CPSM-(\d+\.\d+\.\d+)-(?:x86_64|x64)")
# Linux package filenames: cpsm_X.Y.Z_amd64.deb and cpsm-X.Y.Z-1.x86_64.rpm.
_PACKAGE_VERSION_RE = re.compile(
    r"cpsm_(\d+\.\d+\.\d+)_amd64\.deb|cpsm-(\d+\.\d+\.\d+)-1\.x86_64\.rpm"
)
_SEMVER_RE = re.compile(r"(?<![\w.])\d+\.\d+\.\d+(?![\w.])")


@pytest.mark.parametrize("rel", ["README.md", "install.sh", "packaging/install.sh"])
def test_artifact_names_in_docs_match_package_version(rel: str) -> None:
    text = (REPO_ROOT / rel).read_text(encoding="utf-8")
    found = _ARTIFACT_VERSION_RE.findall(text)
    assert found, f"{rel} no longer mentions a versioned artifact; update this test"
    stale = sorted({v for v in found if v != VERSION})
    assert not stale, f"{rel} names artifact version(s) {stale}, but cpsm.__version__ is {VERSION}"


def _package_versions(text: str) -> list[str]:
    return [a or b for a, b in _PACKAGE_VERSION_RE.findall(text)]


@pytest.mark.parametrize(
    "rel",
    [
        "README.md",
        "install.sh",
        "packaging/install.sh",
        "docs/SPEC-v1.3.md",
        f"docs/release-notes/v{VERSION}.md",
    ],
)
def test_package_filenames_in_docs_match_package_version(rel: str) -> None:
    """Any concrete .deb/.rpm filename must carry cpsm.__version__ (none is fine)."""
    text = (REPO_ROOT / rel).read_text(encoding="utf-8")
    stale = sorted({v for v in _package_versions(text) if v != VERSION})
    assert not stale, f"{rel} names package version(s) {stale}, but cpsm.__version__ is {VERSION}"


def test_readme_names_the_package_files_for_the_current_version() -> None:
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    found = set(_package_versions(text))
    assert found == {VERSION}, f"README package filenames carry versions {sorted(found)}"
    assert f"cpsm_{VERSION}_amd64.deb" in text
    assert f"cpsm-{VERSION}-1.x86_64.rpm" in text


def test_package_filename_pattern_negative_controls() -> None:
    assert _package_versions("sudo apt install ./cpsm_9.9.9_amd64.deb") == ["9.9.9"]
    assert _package_versions("sudo dnf install ./cpsm-1.2.3-1.x86_64.rpm") == ["1.2.3"]
    assert _package_versions("./cpsm_<ver>_amd64.deb cpsm-$VERSION-1.x86_64.rpm") == []


def test_readme_build_example_is_derived_or_current() -> None:
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if "CPSM_VERSION=" in ln]
    assert lines, "README no longer shows the CPSM_VERSION build example"
    for ln in lines:
        value = ln.split("CPSM_VERSION=", 1)[1].split()[0]
        assert value.startswith("$(") or value == VERSION, (
            f"README build example hard-codes a stale version: {ln!r}"
        )


def test_wix_header_has_no_hardcoded_version() -> None:
    text = (REPO_ROOT / "packaging" / "wix" / "cpsm.wxs").read_text(encoding="utf-8")
    header = text[: text.index("-->")]
    assert not _SEMVER_RE.findall(header), (
        f"cpsm.wxs header hard-codes a version: {_SEMVER_RE.findall(header)}"
    )
    assert "<version>" in header


def test_hardcoded_version_negative_controls() -> None:
    assert _SEMVER_RE.findall("-dVersion=0.3.0")
    assert not _SEMVER_RE.findall("-dVersion=<version>")
    assert _ARTIFACT_VERSION_RE.findall("CPSM-9.9.9-x64.msi") == ["9.9.9"]
