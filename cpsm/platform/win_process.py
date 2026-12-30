# -*- coding: utf-8 -*-
"""
Process liveness on Windows.

The POSIX probe ``os.kill(pid, 0)`` must never run on Windows: signal 0 is
``CTRL_C_EVENT`` there, so it sends Ctrl-C to the console process group,
interrupting CPSM itself and anything sharing its console.
"""

from __future__ import annotations

import ctypes
from typing import Any, cast

__all__ = ["pid_alive"]

_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 0x00000102
_ERROR_ACCESS_DENIED = 5
_MAX_PID = 0xFFFFFFFF


def _kernel32() -> Any:
    """Return kernel32 with the signatures this module uses."""
    library = cast(Any, ctypes).WinDLL("kernel32", use_last_error=True)
    # Handles are pointer sized; the default int return type would truncate them.
    library.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    library.OpenProcess.restype = ctypes.c_void_p
    library.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    library.WaitForSingleObject.restype = ctypes.c_uint32
    library.CloseHandle.argtypes = [ctypes.c_void_p]
    library.CloseHandle.restype = ctypes.c_int
    return library


def _last_error() -> int:
    return int(cast(Any, ctypes).get_last_error())


def pid_alive(pid: int) -> bool:
    """Return True if process *pid* is running, without signalling it."""
    if not 0 < pid <= _MAX_PID:
        return False
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(_SYNCHRONIZE, False, pid)
    if not handle:
        # Another user's process: it exists but may not be opened.
        return _last_error() == _ERROR_ACCESS_DENIED
    try:
        # An exited process is signalled; a running one times out at once.
        return bool(kernel32.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT)
    finally:
        kernel32.CloseHandle(handle)
