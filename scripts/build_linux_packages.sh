#!/bin/bash
# Build CPSM's .deb and .rpm from the PyInstaller one-folder dist.
#
# DESIGN
#   Packages the verified one-folder dist (dist/cpsm/, built by
#   packaging/cpsm.spec), NOT the AppImage. Payload:
#     /opt/cpsm/                                   the full dist, unmodified
#     /usr/bin/cpsm                                symlink -> /opt/cpsm/cpsm
#     /usr/share/applications/net.itwerx.cpsm.desktop   (packaging/linux/)
#     /usr/share/icons/hicolor/scalable/apps/net.itwerx.cpsm.svg
#                                                  (cpsm/resources/icons/cpsm.svg)
#     /usr/share/doc/cpsm/{copyright,LICENSE}      AGPLv3 must travel with it
#   The icon is the existing SVG installed as "scalable", the same asset
#   build_appimage_plain.sh uses; no PNG sizes are invented.
#
# TOOL CHOICE (no downloaded tool, so nothing to checksum)
#   .deb  dpkg-deb. Present locally and on CI's Ubuntu runner. No fetch needed.
#   .rpm  rpmbuild. Used directly when on PATH (CI: `apt-get install rpm`).
#         Otherwise it runs inside podman in a Fedora image pinned BY DIGEST
#         (FEDORA_IMAGE_DEFAULT below; the multi-arch index digest), with
#         rpm-build installed by dnf at run time. rpmbuild/rpm are absent on
#         the dev host, and a fetched nfpm/fpm binary would be an unprobed
#         download (an earlier binary download was refused here), so the
#         container path was the one proven locally.
#   Override the image with CPSM_FEDORA_IMAGE (must be digest-pinned).
#
# BUNDLED-BINARY HANDLING (rpm)
#   The dist is prebuilt. AutoReqProv is off (otherwise rpm would demand
#   PyInstaller-internal sonames such as libpython/libQt6* that no package
#   provides), and strip, build-id links, debuginfo and brp post-processing
#   are disabled. Runtime Requires are therefore listed by hand.
#
# DEPENDENCIES
#   libwayland-cursor0, libwayland-egl1 (Fedora: libwayland-cursor, libwayland-egl)
#   are required: the bundled Wayland Qt plugins link them and the dist does
#   not ship them. libwayland-client is not listed: it resolves without it.
#   libxcb-cursor0 / xcb-util-cursor are NOT needed: the dist bundles
#   _internal/libxcb-cursor.so.0 and its other xcb-* helper libs. This was
#   measured once on a real PyInstaller bundle (2026-12-08: ldd over every bundled
#   .so inside a Fedora 41 container after dnf install, and on the local Ubuntu
#   host, with the bundle dir on LD_LIBRARY_PATH) and is NOT enforced by tests;
#   a fixture dist cannot check it. Re-measure when PySide6 is bumped. Only host-provided
#   libraries (GL/EGL, dbus, glib, libsecret, libxcb core, xkbcommon-x11 and the
#   xcb-util-wm/image/keysyms/renderutil libs the plugin links) are required.
#
# USAGE
#   scripts/build_linux_packages.sh [VERSION [DIST_DIR [OUT_DIR]]]
#   Environment (arguments win): CPSM_VERSION, CPSM_DIST_DIR (default dist/cpsm),
#   CPSM_OUT_DIR (default dist-packages), CPSM_FORMATS (default "deb rpm").
#   With no version given it is read from cpsm/__init__.py (__version__) by
#   text match; it must match ^[0-9]+\.[0-9]+\.[0-9]+$ and is never eval'd or
#   interpolated into generated code (it reaches rpmbuild via --define).
#
# Output: cpsm_<ver>_amd64.deb and cpsm-<ver>-1.x86_64.rpm in OUT_DIR.

set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

FEDORA_IMAGE_DEFAULT="registry.fedoraproject.org/fedora@sha256:893f7eeffce8e3e2bb2bc62786ba5603fb1e0bd6ba07091acb892266b95bafdf"
FEDORA_IMAGE="${CPSM_FEDORA_IMAGE:-$FEDORA_IMAGE_DEFAULT}"

MAINTAINER="ITwerx <inquiries@itwerx.net>"
HOMEPAGE="https://github.com/ipswitch8/CPSM"
SUMMARY="Cross-Platform Session Manager"
DESCRIPTION="Desktop GUI for managing tmux/SSH sessions and Claude Code projects."

DEB_DEPENDS="libgl1, libegl1, libdbus-1-3, libsecret-1-0, libglib2.0-0, libxcb-icccm4, libxcb-image0, libxcb-keysyms1, libxcb-randr0, libxcb-render-util0, libxcb-xinerama0, libxcb-xkb1, libxkbcommon-x11-0, libwayland-cursor0, libwayland-egl1"
RPM_REQUIRES=(mesa-libGL mesa-libEGL dbus-libs libsecret glib2 libxcb xcb-util-wm xcb-util-image xcb-util-keysyms xcb-util-renderutil libxkbcommon-x11 libwayland-cursor libwayland-egl)

VERSION="${1:-${CPSM_VERSION:-}}"
DIST="${2:-${CPSM_DIST_DIR:-$REPO/dist/cpsm}}"
OUT="${3:-${CPSM_OUT_DIR:-$REPO/dist-packages}}"
FORMATS="${CPSM_FORMATS:-deb rpm}"

if [ -z "$VERSION" ]; then
    VERSION="$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' "$REPO/cpsm/__init__.py" | head -n1)"
fi
VERSION_RE='^[0-9]+\.[0-9]+\.[0-9]+$'
if ! [[ "$VERSION" =~ $VERSION_RE ]]; then
    echo "ERROR: version must match $VERSION_RE (got a non-conforming value)" >&2
    exit 2
fi

for f in $FORMATS; do
    case "$f" in deb | rpm) ;; *) echo "ERROR: unknown format '$f' in CPSM_FORMATS" >&2; exit 2 ;; esac
done

[ -x "$DIST/cpsm" ] || {
    echo "ERROR: $DIST/cpsm not found or not executable. Build it first:" >&2
    echo "  ./.venv/bin/python -m PyInstaller --noconfirm packaging/cpsm.spec" >&2
    exit 1
}

DESKTOP_SRC="$REPO/packaging/linux/net.itwerx.cpsm.desktop"
ICON_SRC="$REPO/cpsm/resources/icons/cpsm.svg"
LICENSE_SRC="$REPO/LICENSE"
for f in "$DESKTOP_SRC" "$ICON_SRC" "$LICENSE_SRC"; do
    [ -f "$f" ] || { echo "ERROR: missing asset $f" >&2; exit 1; }
done

mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
STAGE="$WORK/stage"

echo "staging payload for $VERSION from $DIST ..."
mkdir -p "$STAGE/opt" "$STAGE/usr/bin" "$STAGE/usr/share/applications" \
         "$STAGE/usr/share/icons/hicolor/scalable/apps" "$STAGE/usr/share/doc/cpsm"
cp -a "$DIST" "$STAGE/opt/cpsm"
ln -s /opt/cpsm/cpsm "$STAGE/usr/bin/cpsm"
install -m 0644 "$DESKTOP_SRC" "$STAGE/usr/share/applications/net.itwerx.cpsm.desktop"
install -m 0644 "$ICON_SRC" "$STAGE/usr/share/icons/hicolor/scalable/apps/net.itwerx.cpsm.svg"
install -m 0644 "$LICENSE_SRC" "$STAGE/usr/share/doc/cpsm/LICENSE"
install -m 0644 "$LICENSE_SRC" "$STAGE/usr/share/doc/cpsm/copyright"
# Normalise modes: no group/other write; keep exec bits; dirs traversable.
chmod -R go-w,a+rX "$STAGE"

build_deb() {
    command -v dpkg-deb >/dev/null || { echo "ERROR: dpkg-deb not found" >&2; return 1; }
    local debroot="$WORK/deb" size
    mkdir -p "$debroot"
    cp -a "$STAGE/." "$debroot/"
    mkdir -p "$debroot/DEBIAN"
    size="$(du -sk "$STAGE" | cut -f1)"
    cat > "$debroot/DEBIAN/control" <<CONTROL
Package: cpsm
Version: ${VERSION}
Architecture: amd64
Maintainer: ${MAINTAINER}
Installed-Size: ${size}
Depends: ${DEB_DEPENDS}
Section: utils
Priority: optional
Homepage: ${HOMEPAGE}
Description: ${SUMMARY}
 ${DESCRIPTION}
CONTROL
    chmod 0755 "$debroot/DEBIAN"
    chmod 0644 "$debroot/DEBIAN/control"
    dpkg-deb --root-owner-group -Zxz --build "$debroot" "$OUT/cpsm_${VERSION}_amd64.deb" >/dev/null
    echo "built $OUT/cpsm_${VERSION}_amd64.deb"
}

# The spec is generated with a fixed body; every variable value (version, url,
# maintainer, description) reaches it through rpmbuild --define, never by
# interpolation into the spec text. STAGEDIR is a --define too.
write_spec() {
    local spec="$1" r
    {
        cat <<'SPEC1'
Name:           cpsm
Version:        %{cpsm_version}
Release:        1
Summary:        Cross-Platform Session Manager
License:        AGPL-3.0-only
URL:            %{cpsm_url}
Vendor:         %{cpsm_maint}
Packager:       %{cpsm_maint}
BuildArch:      x86_64
# Prebuilt PyInstaller bundle: do not scan it for requires/provides, do not
# strip it, and do not generate build-id links or debuginfo for it.
AutoReqProv:    no
SPEC1
        for r in "${RPM_REQUIRES[@]}"; do echo "Requires:       $r"; done
        cat <<'SPEC2'

%global debug_package %{nil}
%global _build_id_links none
%global _missing_build_ids_terminate_build 0
%global __strip /bin/true
%global __os_install_post %{nil}
%global _binary_payload w9.gzdio
%global source_date_epoch_from_changelog 0

%description
%{cpsm_desc}

%prep
%build

%install
mkdir -p %{buildroot}
cp -a %{cpsm_stage}/. %{buildroot}/

%files
%defattr(-,root,root,-)
/opt/cpsm
/usr/bin/cpsm
/usr/share/applications/net.itwerx.cpsm.desktop
/usr/share/icons/hicolor/scalable/apps/net.itwerx.cpsm.svg
%dir /usr/share/doc/cpsm
/usr/share/doc/cpsm/LICENSE
/usr/share/doc/cpsm/copyright
SPEC2
    } > "$spec"
}

build_rpm() {
    local spec="$WORK/cpsm.spec" topdir="$WORK/rpmtop"
    mkdir -p "$topdir"
    write_spec "$spec"
    local defs=(
        --define "cpsm_version $VERSION"
        --define "cpsm_url $HOMEPAGE"
        --define "cpsm_maint $MAINTAINER"
        --define "cpsm_desc $DESCRIPTION"
        --define "_buildhost cpsm-build"   # not the builder's hostname
        --target x86_64
    )
    if command -v rpmbuild >/dev/null; then
        rpmbuild -bb --define "_topdir $topdir" --define "cpsm_stage $STAGE" "${defs[@]}" "$spec" >/dev/null
    elif command -v podman >/dev/null; then
        case "$FEDORA_IMAGE" in *@sha256:*) ;; *) echo "ERROR: CPSM_FEDORA_IMAGE must be digest-pinned" >&2; return 1 ;; esac
        echo "rpmbuild not on PATH; building in podman ($FEDORA_IMAGE) ..."
        podman run --rm \
            -v "$STAGE:/mnt/stage:ro,Z" -v "$spec:/mnt/cpsm.spec:ro,Z" -v "$topdir:/mnt/top:Z" \
            "$FEDORA_IMAGE" sh -c '
                set -e
                dnf install -y rpm-build >/dev/null
                rpmbuild -bb --define "_topdir /mnt/top" --define "cpsm_stage /mnt/stage" "$@" /mnt/cpsm.spec >/dev/null
            ' sh "${defs[@]}"
    else
        echo "ERROR: neither rpmbuild nor podman is available to build the .rpm" >&2
        return 1
    fi
    cp "$topdir/RPMS/x86_64/cpsm-${VERSION}-1.x86_64.rpm" "$OUT/"
    echo "built $OUT/cpsm-${VERSION}-1.x86_64.rpm"
}

for f in $FORMATS; do
    case "$f" in
        deb) build_deb ;;
        rpm) build_rpm ;;
    esac
done

echo
ls -la "$OUT"
