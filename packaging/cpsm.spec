# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for CPSM — one-folder build.
# Generated for PyInstaller >= 6.5
# Usage: pyinstaller --noconfirm packaging/cpsm.spec

import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Locate the project root (parent of this spec's directory)
# ---------------------------------------------------------------------------
spec_dir = Path(SPECPATH)          # noqa: F821  (SPECPATH injected by PyInstaller)
project_root = spec_dir.parent

# ---------------------------------------------------------------------------
# Build stamp — record which commit this artifact was built from
# ---------------------------------------------------------------------------
# A packaged binary carries no git metadata, so `cpsm --version` could only
# ever print "0.1.0" -- identical for a build made today and one made months
# ago. That made "is the installed binary the one with the fix?" unanswerable
# without unpacking the archive. Writing the commit in at package time makes
# it a one-line question.
#
# The file is gitignored and rewritten on every build; it is an artifact of
# packaging, not source.
import subprocess as _sp


def _git(*args):
    try:
        r = _sp.run(["git", *args], cwd=str(project_root),
                    capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


_commit = _git("rev-parse", "--short", "HEAD") or "unknown"
if _git("status", "--porcelain"):
    _commit += "-dirty"
_built_at = __import__("datetime").datetime.now(
    __import__("datetime").timezone.utc
).strftime("%Y-%m-%dT%H:%M:%SZ")

(project_root / "cpsm" / "_build_stamp.py").write_text(
    "# -*- coding: utf-8 -*-\n"
    '"""Generated at package time by packaging/cpsm.spec. Do not edit."""\n'
    f'COMMIT = "{_commit}"\n'
    f'BUILT_AT = "{_built_at}"\n',
    encoding="utf-8",
)
print(f"build stamp: {_commit} @ {_built_at}")

# ---------------------------------------------------------------------------
# Data files — resources bundled alongside the binary
# ---------------------------------------------------------------------------
datas = [
    (str(project_root / "cpsm" / "resources" / "launcher_templates"), "cpsm/resources/launcher_templates"),
    (str(project_root / "cpsm" / "resources" / "icons"),               "cpsm/resources/icons"),
    (str(project_root / "cpsm" / "resources" / "translations"),        "cpsm/resources/translations"),
]

# ---------------------------------------------------------------------------
# Hidden imports needed at runtime but not detected by static analysis
# ---------------------------------------------------------------------------
hiddenimports = [
    # Pydantic v2 internals
    "pydantic.deprecated.decorator",
    "pydantic.deprecated.class_validators",
    "pydantic.v1",
    # ruamel.yaml
    "ruamel.yaml.comments",
    "ruamel.yaml.representer",
    "ruamel.yaml.constructor",
    # cryptography
    "cryptography.hazmat.primitives.kdf.pbkdf2",
    "cryptography.hazmat.backends.openssl.backend",
    "bcrypt",  # passphrase-encrypted OpenSSH keys
    # keyring backends
    "keyring.backends",
    "keyring.backends.fail",
    "keyring.backends.null",
]

if sys.platform == "linux":
    hiddenimports += [
        "keyring.backends.SecretService",
        "keyring.backends.libsecret",
    ]
elif sys.platform == "win32":
    hiddenimports += [
        "keyring.backends.Windows",
        "keyring.backends.chainer",
    ]

# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------
a = Analysis(
    [str(project_root / "cpsm" / "__main__.py")],
    pathex=[str(project_root)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "_tkinter",
        "matplotlib",
        "numpy",
        "scipy",
        "pandas",
        "IPython",
        "notebook",
        "PIL",
        # Dev / build tooling that must not ship in the artifact. None of it
        # is imported by cpsm at runtime. Root causes, from PyInstaller's
        # xref-cpsm.html:
        #  * pydantic's PyInstaller hook collects pydantic.mypy and
        #    pydantic.v1.mypy (the mypy *plugin*), which import mypy and drag
        #    in ~72 compiled mypy extension modules.
        #  * the pyi_rth_setuptools runtime hook pulls in setuptools, its
        #    vendored jaraco.text ("Lorem ipsum.txt"), pkg_resources and the
        #    distutils shim.
        # NOT excluded on purpose: jaraco.classes/functools/context (keyring
        # imports them), importlib_metadata and zipp (keyring needs them on
        # Python < 3.12), tomli -- all real runtime dependencies.
        "mypy",
        "mypyc",
        "mypy_extensions",
        "pydantic.mypy",
        "pydantic.v1.mypy",
        "setuptools",
        "pkg_resources",
        "_distutils_hack",
        "distutils",
        "wheel",
        "pip",
        "pytest",
        "_pytest",
        "PyInstaller",
    ],
    noarchive=False,
    optimize=1,
)

# ---------------------------------------------------------------------------
# Strip __pycache__ out of the bundled data.
#
# The `datas` entries above copy whole resource directories, which sweeps in
# any __pycache__ left behind by a local test run. Those .pyc files embed the
# absolute source path they were compiled from — so a release artefact built
# here shipped `/home/<developer>/<project>/cpsm/resources/...` inside two
# compiled files. Harmless in itself, but it is precisely the kind of
# build-machine detail tests/lint/test_no_real_infrastructure.py keeps out of
# the source tree, and that guard cannot see inside a compiled artefact.
#
# Filtering here rather than cleaning before the build, so it holds no matter
# what state the working tree is in when someone packages a release.
a.datas = [
    (dest, src, kind)
    for (dest, src, kind) in a.datas
    if "__pycache__" not in dest.replace("\\", "/").split("/")
    and not dest.endswith((".pyc", ".pyo"))
]

pyz = PYZ(a.pure)  # noqa: F821

# ---------------------------------------------------------------------------
# EXE — the thin launcher / entry-point binary
# ---------------------------------------------------------------------------
exe = EXE(           # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,          # binaries go into the folder, not the exe
    name="cpsm",                    # produces  dist/cpsm/cpsm  (or cpsm.exe on Windows)
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,                   # CLI app — keep console window
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

# ---------------------------------------------------------------------------
# COLLECT — assemble the one-folder dist
# ---------------------------------------------------------------------------
coll = COLLECT(      # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="cpsm",                    # → dist/cpsm/
)
