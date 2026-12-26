"""One running worker for each worker ID on a machine.

Two with the same ID would remove each other's recordings and take the connection to
the API from each other. What tells them apart is a name that the operating system
keeps for a process and frees when that ends, however it ends: nothing is left behind,
and no folder has to be writable.

On Windows that is a mutex, which every session and account sees. On Linux it is a
socket name outside the file system, which every user sees, also from a service with a
``/tmp`` of its own. A container with a network of its own has such names of its own:
a second one with the same worker ID is NOT noticed.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from uuid import UUID

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _ACCESS_DENIED = 5
    _ALREADY_EXISTS = 183
    _SYNCHRONIZE = 0x00100000

    def _kernel32() -> ctypes.WinDLL:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.OpenMutexW.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.OpenMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        return kernel32

    def hold_worker_id(worker_id: UUID) -> Callable[[], None] | None:
        """Hold the ID until the process ends or the returned function is called.

        None if another worker holds it. OSError if that cannot be told.
        """
        kernel32 = _kernel32()
        # Creating a mutex there needs no privilege, unlike shared memory. No child
        # process inherits the handle.
        name = f"Global\\BrowserFleetWorker-{worker_id}"
        handle = kernel32.CreateMutexW(None, False, name)
        code = ctypes.get_last_error()
        if handle and code != _ALREADY_EXISTS:

            def release() -> None:
                kernel32.CloseHandle(handle)

            return release
        if handle:
            kernel32.CloseHandle(handle)
            return None
        if code == _ACCESS_DENIED:
            # Another account's, unless it is the creating that is not allowed.
            other = kernel32.OpenMutexW(_SYNCHRONIZE, False, name)
            if other:
                kernel32.CloseHandle(other)
                return None
            if ctypes.get_last_error() == _ACCESS_DENIED:
                return None
        raise ctypes.WinError(code)

else:
    import errno
    import socket

    def hold_worker_id(worker_id: UUID) -> Callable[[], None] | None:
        """Hold the ID until the process ends or the returned function is called.

        None if another worker holds it. OSError if that cannot be told.
        """
        # Not inheritable, as every descriptor Python opens: a browser that outlives
        # the worker does not go on holding the name.
        held = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            held.bind(f"\0browserfleet-worker-{worker_id}")
        except OSError as error:
            held.close()
            if error.errno == errno.EADDRINUSE:
                return None
            raise
        return held.close
