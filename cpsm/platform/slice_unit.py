# -*- coding: utf-8 -*-
"""
The ``cpsm.slice`` user unit: one cap over all CPSM sessions together
(docs/SESSION-SCOPE-ISOLATION.md R3).

CPSM owns the file only while it is exactly what CPSM last wrote: a header
carries a hash of the rest.  A file without that header, or edited since, is
the user's, and is left alone with a warning.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from cpsm.platform.child_env import child_env
from cpsm.platform.scope_isolation import read_meminfo, total_ram_bytes

logger = logging.getLogger(__name__)

SLICE_NAME = "cpsm.slice"
_MEMORY_FRACTION = 0.65
_MARKER = "# cpsm-sha256: "
_HEADER_RE = re.compile(
    rf"\A# Written by CPSM\.[^\n]*\n{_MARKER}([0-9a-f]{{64}})\n(.*)\Z", re.DOTALL
)

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def default_unit_dir() -> Path:
    """Return the user's systemd unit directory."""
    base = os.environ.get("XDG_CONFIG_HOME", "")
    # As systemd and the XDG spec do: a relative value is ignored.
    if not os.path.isabs(base):
        base = str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def _run_systemctl(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=15,
        check=False,
        env=child_env(),
    )


def slice_content(ram_bytes: int) -> str:
    """Return the whole unit file for a machine with *ram_bytes* of RAM."""
    body = (
        "[Unit]\n"
        "Description=CPSM sessions\n"
        "\n"
        "[Slice]\n"
        f"MemoryMax={int(ram_bytes * _MEMORY_FRACTION)}\n"
        f"MemorySwapMax={ram_bytes * 3 // 8}\n"
        "ManagedOOMSwap=kill\n"
        "ManagedOOMMemoryPressure=kill\n"
        "ManagedOOMMemoryPressureLimit=80%\n"
    )
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return (
        f"# Written by CPSM. Once edited, CPSM leaves this file alone.\n{_MARKER}{digest}\n{body}"
    )


def _is_ours(text: str) -> bool:
    match = _HEADER_RE.match(text)
    if match is None:
        return False
    return hashlib.sha256(match.group(2).encode("utf-8")).hexdigest() == match.group(1)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".cpsm-slice-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def install_slice(
    unit_dir: Path | None = None,
    *,
    meminfo: Callable[[], str] = read_meminfo,
    runner: Runner | None = None,
) -> str | None:
    """Write ``cpsm.slice`` and reload the user manager if it changed.

    Returns a warning for the user when the slice could not be brought up to
    date, else None.
    """
    path = (unit_dir or default_unit_dir()) / SLICE_NAME
    ram = total_ram_bytes(meminfo)
    if ram is None:
        return f"{SLICE_NAME} was not written: the size of physical RAM is unknown"
    content = slice_content(ram)
    try:
        if path.is_symlink():
            return f"{path} is a link, so CPSM leaves it alone"
        if path.exists():
            current = path.read_text(encoding="utf-8", errors="replace")
            if current == content:
                return None
            if not _is_ours(current):
                return (
                    f"{path} has been customised, so CPSM leaves it alone; "
                    "its own limits for cpsm.slice are not applied"
                )
        _write(path, content)
    except OSError as exc:
        return f"Could not write {path}: {exc}"
    try:
        result = (runner or _run_systemctl)(["systemctl", "--user", "daemon-reload"])
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{SLICE_NAME} was written but daemon-reload failed: {exc}"
    if result.returncode != 0:
        reason = (result.stderr or "").strip()[:500] or f"exit {result.returncode}"
        return f"{SLICE_NAME} was written but daemon-reload failed: {reason}"
    logger.info("Wrote %s", path)
    return None
