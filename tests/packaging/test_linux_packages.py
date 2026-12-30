# -*- coding: utf-8 -*-
"""
tests/packaging/test_linux_packages.py -- scripts/build_linux_packages.sh turns
the PyInstaller one-folder dist into a .deb and an .rpm.

Static tests pin the script's contract (strict bash, dependency lists, desktop
entry, version handling).  The build-and-inspect tests run the real script
against a tiny FIXTURE dist (a fake ``cpsm`` executable), so they exercise the
packaging logic without needing a PyInstaller build:

  * the .deb is built with dpkg-deb and inspected with dpkg-deb
  * the .rpm is built with rpmbuild, or with the script's pinned Fedora podman
    image when rpmbuild is absent, and inspected with rpm (or inside that image)

A test skips only with an explicit reason when the needed tool is genuinely
missing; it never passes silently.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import cpsm
from tests.bash_utils import BASH

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = REPO_ROOT / "scripts" / "build_linux_packages.sh"
DESKTOP = REPO_ROOT / "packaging" / "linux" / "net.itwerx.cpsm.desktop"
ICON = REPO_ROOT / "cpsm" / "resources" / "icons" / "cpsm.svg"

VERSION = "9.8.7"  # fixture version, deliberately not the real package version
MAINTAINER = "ITwerx <inquiries@itwerx.net>"

DEB_DEPS = [
    "libgl1",
    "libegl1",
    "libdbus-1-3",
    "libsecret-1-0",
    "libglib2.0-0",
    "libxcb-icccm4",
    "libxcb-image0",
    "libxcb-keysyms1",
    "libxcb-randr0",
    "libxcb-render-util0",
    "libxcb-xinerama0",
    "libxcb-xkb1",
    "libxkbcommon-x11-0",
    "libwayland-cursor0",
    "libwayland-egl1",
]
RPM_DEPS = [
    "mesa-libGL",
    "mesa-libEGL",
    "dbus-libs",
    "libsecret",
    "glib2",
    "xcb-util-wm",
    "xcb-util-image",
    "xcb-util-keysyms",
    "xcb-util-renderutil",
    "libxkbcommon-x11",
    "libwayland-cursor",
    "libwayland-egl",
]


def _script_text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def _desktop_fields() -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in DESKTOP.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            fields[key] = value
    return fields


def _fedora_image() -> str:
    m = re.search(r'^FEDORA_IMAGE_DEFAULT="([^"]+)"', _script_text(), re.M)
    assert m, "FEDORA_IMAGE_DEFAULT not found in the script"
    return m.group(1)


def _run_script(
    tmp_path: Path,
    version: str | None,
    dist: Path,
    formats: str,
    out: Path,
    extra_env: dict[str, str] | None = None,
    path: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the script. ``version=None`` leaves CPSM_VERSION unset."""
    env = {
        **os.environ,
        "CPSM_DIST_DIR": str(dist),
        "CPSM_OUT_DIR": str(out),
        "CPSM_FORMATS": formats,
        "TMPDIR": str(tmp_path),
        **(extra_env or {}),
    }
    env.pop("CPSM_VERSION", None)
    if version is not None:
        env["CPSM_VERSION"] = version
    if path is not None:
        env["PATH"] = path
    return subprocess.run(
        [BASH, SCRIPT.as_posix()],
        env=env,
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
    )


@pytest.fixture
def fixture_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "fixture-dist" / "cpsm"
    (dist / "_internal").mkdir(parents=True)
    exe = dist / "cpsm"
    exe.write_text(
        f'#!/bin/sh\nif [ "$1" = "--version" ]; then echo "cpsm {VERSION}"; else echo fixture-cpsm; fi\n',
        encoding="utf-8",
    )
    exe.chmod(0o755)
    (dist / "_internal" / "data.txt").write_text("payload\n", encoding="utf-8")
    return dist


# --------------------------------------------------------------------------
# static contract
# --------------------------------------------------------------------------


class TestScriptContract:
    def test_exists_and_executable(self) -> None:
        assert SCRIPT.is_file(), f"{SCRIPT} missing"
        assert os.access(SCRIPT, os.X_OK), f"{SCRIPT} is not executable"

    def test_strict_mode(self) -> None:
        code = [
            ln
            for ln in _script_text().splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")
        ]
        assert code[0] == "set -euo pipefail"

    def test_bash_syntax(self) -> None:
        r = subprocess.run([BASH, "-n", SCRIPT.as_posix()], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr

    def test_header_records_tool_choice(self) -> None:
        text = _script_text()
        assert "TOOL CHOICE" in text
        assert "dpkg-deb" in text and "rpmbuild" in text
        assert "@sha256:" in text, "container image must be pinned by digest"

    def test_new_python_files_have_utf8_header(self) -> None:
        first_two = Path(__file__).read_text(encoding="utf-8").splitlines()[:2]
        assert any("coding: utf-8" in ln for ln in first_two)


class TestDesktopEntry:
    def test_fields(self) -> None:
        f = _desktop_fields()
        assert f["Type"] == "Application"
        assert f["Name"] == "CPSM"
        assert f["Icon"] == "net.itwerx.cpsm"
        assert f["Exec"].split()[0] == "cpsm"
        assert "Categories" in f and f["Categories"].endswith(";")

    def test_icon_asset_exists(self) -> None:
        assert ICON.is_file()

    def test_desktop_file_validates(self) -> None:
        if shutil.which("desktop-file-validate") is None:
            pytest.skip("desktop-file-validate is not installed")
        r = subprocess.run(["desktop-file-validate", str(DESKTOP)], capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr


class TestDependencies:
    def test_deb_dependencies(self) -> None:
        m = re.search(r'^DEB_DEPENDS="([^"]+)"', _script_text(), re.M)
        assert m
        have = [d.strip() for d in m.group(1).split(",")]
        assert set(DEB_DEPS) <= set(have)

    def test_rpm_dependencies(self) -> None:
        m = re.search(r"^RPM_REQUIRES=\(([^)]*)\)", _script_text(), re.M)
        assert m
        have = m.group(1).split()
        assert set(RPM_DEPS) <= set(have)

    def test_no_tmux_or_ssh_dependency(self) -> None:
        """The README says the packages do not install tmux or ssh."""
        text = _script_text()
        deb = re.search(r'^DEB_DEPENDS="([^"]+)"', text, re.M)
        rpm = re.search(r"^RPM_REQUIRES=\(([^)]*)\)", text, re.M)
        assert deb and rpm
        names = [d.strip() for d in deb.group(1).split(",")] + rpm.group(1).split()
        banned = re.compile(r"tmux|ssh|sshpass", re.IGNORECASE)
        hits = [n for n in names if banned.search(n)]
        assert not hits, f"unexpected tmux/ssh dependency: {hits}"

    def test_rpm_disables_autoreq_strip_buildid_debuginfo(self) -> None:
        text = _script_text()
        for needle in (
            "AutoReqProv:    no",
            "debug_package %{nil}",
            "_build_id_links none",
            "__os_install_post %{nil}",
            "__strip /bin/true",
        ):
            assert needle in text, needle

    def test_rpm_build_host_is_pinned_on_every_path(self) -> None:
        """One shared defs array feeds both the native and the podman rpmbuild."""
        text = _script_text()
        assert text.count('--define "_buildhost cpsm-build"') == 1
        assert text.index("_buildhost") < text.index("if command -v rpmbuild")
        assert text.count('"${defs[@]}"') == 2, "native and container paths must both use defs"
        assert "--hostname" not in text

    def test_maintainer_and_homepage(self) -> None:
        text = _script_text()
        assert f'MAINTAINER="{MAINTAINER}"' in text
        assert "https://github.com/ipswitch8/CPSM" in text


class TestVersionHandling:
    def test_version_not_hard_coded(self) -> None:
        text = _script_text()
        assert cpsm.__version__ not in text, "script must not embed the package version"
        assert "cpsm/__init__.py" in text and "CPSM_VERSION" in text

    def test_version_never_evaluated(self) -> None:
        text = _script_text()
        assert not re.search(r"^\s*eval\b", text, re.M)
        assert "bash -c" not in text

    @pytest.mark.parametrize(
        "bad",
        [
            "1.2",
            "v1.2.3",
            "1.2.3-rc1",
            "1.2.3; touch pwned",
            "$(id)",
            "1.2.3\n",
            "../1.2.3",
            "a.b.c",
        ],
    )
    def test_invalid_version_rejected(self, bad: str, tmp_path: Path, fixture_dist: Path) -> None:
        out = tmp_path / "out"
        r = _run_script(tmp_path, bad, fixture_dist, "deb", out)
        assert r.returncode == 2, r.stdout + r.stderr
        assert "version must match" in r.stderr
        assert not out.exists() or not any(out.iterdir())
        assert not (tmp_path / "pwned").exists()
        assert not (REPO_ROOT / "pwned").exists()

    def test_version_read_from_package_when_unset(self, tmp_path: Path, fixture_dist: Path) -> None:
        if shutil.which("dpkg-deb") is None:
            pytest.skip("dpkg-deb is not installed; the .deb cannot be built")
        out = tmp_path / "out"
        r = _run_script(tmp_path, None, fixture_dist, "deb", out)
        assert r.returncode == 0, r.stdout + r.stderr
        assert [p.name for p in out.iterdir()] == [f"cpsm_{cpsm.__version__}_amd64.deb"]


class TestInputValidation:
    @pytest.mark.parametrize("formats", ["zip", "deb zip", "rpm; touch pwned"])
    def test_unknown_format_rejected(
        self, formats: str, tmp_path: Path, fixture_dist: Path
    ) -> None:
        out = tmp_path / "out"
        r = _run_script(tmp_path, VERSION, fixture_dist, formats, out)
        assert r.returncode == 2, r.stdout + r.stderr
        assert "unknown format" in r.stderr
        assert not out.exists() or not any(out.iterdir())
        assert not (tmp_path / "pwned").exists()
        assert not (REPO_ROOT / "pwned").exists()

    def test_default_image_is_digest_reference(self) -> None:
        assert re.fullmatch(r"[\w./-]+@sha256:[0-9a-f]{64}", _fedora_image()), _fedora_image()

    def _container_path_env(self, tmp_path: Path) -> tuple[str, Path]:
        """A PATH with the tools the script needs, no rpmbuild, and a fake podman."""
        bindir = tmp_path / "bin"
        bindir.mkdir()
        for tool in (
            "bash",
            "mktemp",
            "cp",
            "ln",
            "install",
            "chmod",
            "du",
            "sed",
            "head",
            "cut",
            "ls",
            "rm",
            "mkdir",
            "cat",
            "dirname",
            "dpkg-deb",
        ):
            found = shutil.which(tool)
            if found:
                (bindir / tool).symlink_to(found)
        marker = tmp_path / "podman-called"
        podman = bindir / "podman"
        podman.write_text(f'#!/bin/sh\necho called > "{marker}"\nexit 1\n', encoding="utf-8")
        podman.chmod(0o755)
        assert shutil.which("rpmbuild", path=str(bindir)) is None
        return str(bindir), marker

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Linux package build needs symlinked Linux tools"
    )
    def test_unpinned_image_refused_before_podman(self, tmp_path: Path, fixture_dist: Path) -> None:
        path, marker = self._container_path_env(tmp_path)
        out = tmp_path / "out"
        r = _run_script(
            tmp_path,
            VERSION,
            fixture_dist,
            "rpm",
            out,
            extra_env={"CPSM_FEDORA_IMAGE": "registry.fedoraproject.org/fedora:41"},
            path=path,
        )
        assert r.returncode != 0, r.stdout + r.stderr
        assert "digest-pinned" in r.stderr
        assert not marker.exists(), "podman was invoked with an unpinned image"

    @pytest.mark.skipif(
        sys.platform == "win32", reason="Linux package build needs symlinked Linux tools"
    )
    def test_pinned_image_reaches_podman(self, tmp_path: Path, fixture_dist: Path) -> None:
        # Positive control: proves the refusal test above isn't passing vacuously.
        path, marker = self._container_path_env(tmp_path)
        r = _run_script(tmp_path, VERSION, fixture_dist, "rpm", tmp_path / "out", path=path)
        assert marker.exists(), r.stdout + r.stderr
        assert r.returncode != 0  # the fake podman fails


# --------------------------------------------------------------------------
# build and inspect
# --------------------------------------------------------------------------


@pytest.fixture
def built_deb(tmp_path: Path, fixture_dist: Path) -> Path:
    if shutil.which("dpkg-deb") is None:
        pytest.skip("dpkg-deb is not installed; the .deb cannot be built or inspected")
    out = tmp_path / "out"
    r = _run_script(tmp_path, VERSION, fixture_dist, "deb", out)
    assert r.returncode == 0, r.stdout + r.stderr
    deb = out / f"cpsm_{VERSION}_amd64.deb"
    assert deb.is_file() and deb.stat().st_size > 0
    return deb


class TestBuildDeb:
    def test_control_fields(self, built_deb: Path) -> None:
        r = subprocess.run(
            ["dpkg-deb", "--field", str(built_deb)], capture_output=True, text=True, check=True
        )
        fields = dict(
            ln.split(": ", 1)
            for ln in r.stdout.splitlines()
            if ": " in ln and not ln.startswith(" ")
        )
        assert fields["Package"] == "cpsm"
        assert fields["Version"] == VERSION
        assert fields["Architecture"] == "amd64"
        assert fields["Maintainer"] == MAINTAINER
        deps = [d.strip() for d in fields["Depends"].split(",")]
        assert set(DEB_DEPS) <= set(deps)

    def test_no_maintainer_scripts(self, built_deb: Path, tmp_path: Path) -> None:
        """No preinst/postinst/prerm/postrm/config/triggers: install and removal
        run no code, which is why the README can say ~/.cpsm.yaml is never touched."""
        ctrl = tmp_path / "ctrl"
        subprocess.run(["dpkg-deb", "-e", str(built_deb), str(ctrl)], check=True)
        assert sorted(p.name for p in ctrl.iterdir()) == ["control"]

    def test_payload(self, built_deb: Path) -> None:
        r = subprocess.run(
            ["dpkg-deb", "--contents", str(built_deb)], capture_output=True, text=True, check=True
        )
        listing = r.stdout
        for path in (
            "./usr/share/doc/cpsm/LICENSE",
            "./usr/share/doc/cpsm/copyright",
            "./opt/cpsm/cpsm",
            "./opt/cpsm/_internal/data.txt",
            "./usr/share/applications/net.itwerx.cpsm.desktop",
            "./usr/share/icons/hicolor/scalable/apps/net.itwerx.cpsm.svg",
        ):
            assert path in listing, path
        link = [
            ln for ln in listing.splitlines() if ln.endswith("./usr/bin/cpsm -> /opt/cpsm/cpsm")
        ]
        assert link and link[0].startswith("l"), listing

    def test_ownership_and_modes(self, built_deb: Path) -> None:
        r = subprocess.run(
            ["dpkg-deb", "--contents", str(built_deb)], capture_output=True, text=True, check=True
        )
        entries = r.stdout.splitlines()
        assert entries
        for ln in entries:
            perms, owner = ln.split()[:2]
            assert owner == "root/root", ln
            if not perms.startswith("l"):
                assert perms[8] != "w", f"world-writable: {ln}"

    def test_extract_and_run(self, built_deb: Path, tmp_path: Path) -> None:
        dest = tmp_path / "extracted"
        dest.mkdir()
        subprocess.run(["dpkg-deb", "-x", str(built_deb), str(dest)], check=True)
        exe = str(dest / "opt" / "cpsm" / "cpsm")
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, check=True)
        pkg_version = subprocess.run(
            ["dpkg-deb", "-f", str(built_deb), "Version"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        assert r.stdout.strip() == f"cpsm {pkg_version}"
        assert (dest / "usr" / "bin" / "cpsm").readlink() == Path("/opt/cpsm/cpsm")


def _rpm_runner() -> tuple[str, list[str]]:
    """Return ("native"|"podman", prefix) or skip with an explicit reason."""
    if shutil.which("rpmbuild") and shutil.which("rpm"):
        return "native", []
    if shutil.which("podman") is None:
        pytest.skip("neither rpmbuild/rpm nor podman is installed; the .rpm cannot be built")
    image = _fedora_image()
    if subprocess.run(["podman", "image", "exists", image]).returncode != 0:
        pytest.skip(f"podman is present but the pinned Fedora image is not pulled: {image}")
    return "podman", ["podman", "run", "--rm", image]


class TestBuildRpm:
    def test_build_and_inspect(self, tmp_path: Path, fixture_dist: Path) -> None:
        mode, _ = _rpm_runner()
        out = tmp_path / "out"
        r = _run_script(tmp_path, VERSION, fixture_dist, "rpm", out)
        assert r.returncode == 0, r.stdout + r.stderr
        rpm = out / f"cpsm-{VERSION}-1.x86_64.rpm"
        assert rpm.is_file() and rpm.stat().st_size > 0

        if mode == "native":

            def rpm_q(*args: str) -> str:
                return subprocess.run(
                    ["rpm", *args, str(rpm)], capture_output=True, text=True, check=True
                ).stdout
        else:
            image = _fedora_image()

            def rpm_q(*args: str) -> str:
                return subprocess.run(
                    [
                        "podman",
                        "run",
                        "--rm",
                        "-v",
                        f"{out}:{out}:ro,Z",
                        "-w",
                        str(out),
                        image,
                        "rpm",
                        *args,
                        rpm.name,
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout

        info = rpm_q("-qpi")
        assert re.search(r"^Name\s*: cpsm$", info, re.M)
        assert re.search(rf"^Version\s*: {re.escape(VERSION)}$", info, re.M)
        assert re.search(r"^Release\s*: 1$", info, re.M)
        assert re.search(r"^Build Host\s*: cpsm-build$", info, re.M)
        assert re.search(r"^Architecture\s*: x86_64$", info, re.M)
        assert re.search(rf"^Vendor\s*: {re.escape(MAINTAINER)}$", info, re.M)
        assert re.search(rf"^Packager\s*: {re.escape(MAINTAINER)}$", info, re.M)

        files = rpm_q("-qpl").split()
        for path in (
            "/opt/cpsm/cpsm",
            "/usr/bin/cpsm",
            "/usr/share/applications/net.itwerx.cpsm.desktop",
            "/usr/share/icons/hicolor/scalable/apps/net.itwerx.cpsm.svg",
            "/usr/share/doc/cpsm/LICENSE",
            "/usr/share/doc/cpsm/copyright",
        ):
            assert path in files, path

        # Ownership / modes: root:root everywhere, nothing world-writable.
        verbose = [ln.split() for ln in rpm_q("-qplv").splitlines() if ln.strip()]
        assert verbose
        for parts in verbose:
            perms, owner, group = parts[0], parts[2], parts[3]
            assert (owner, group) == ("root", "root"), parts
            if not perms.startswith("l"):
                assert perms[8] != "w", f"world-writable: {parts}"

        # No install-time scriptlets: nothing runs as root at install.
        assert rpm_q("-qp", "--scripts").strip() == ""

        requires = set(rpm_q("-qpR").split())
        assert set(RPM_DEPS) <= requires
        assert not any(r.endswith(".so") or ".so." in r for r in requires), requires
