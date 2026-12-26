"""Hears that the Windows user signs out, or that Windows shuts down or restarts.

A console program that has loaded ``user32.dll``, as this worker has, is sent no
console event for these. Windows tells the windows of such a program instead, so
this makes one that is never shown. ``taskkill`` without ``/F`` asks a program to
close through its window too, so that is taken as a request to stop.
"""

from __future__ import annotations

import ctypes
import itertools
import logging
import os
import sys
import threading
from collections.abc import Callable
from contextlib import suppress

_log = logging.getLogger(__name__)

# How long making the window may take, and stopping may wait for it to be gone.
_START_SECONDS = 5
_STOP_SECONDS = 1
# How long the line about it may hold up a stop. Windows allows about 5 seconds, of
# which the command line's own limits take 4.5.
_LINE_SECONDS = 0.1

if sys.platform == "win32":
    from ctypes import wintypes

    _WM_CLOSE = 0x0010
    _WM_QUIT = 0x0012
    _WM_ENDSESSION = 0x0016
    # The earliest level for a program; all start at 0x280. Windows ends the higher
    # levels first, so the worker reports its jobs before their browsers are closed.
    _SHUTDOWN_LEVEL = 0x3FF

    _WindowProcedure = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )

    class _WindowClass(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("procedure", _WindowProcedure),
            ("class_extra", ctypes.c_int),
            ("window_extra", ctypes.c_int),
            ("instance", wintypes.HINSTANCE),
            ("icon", wintypes.HANDLE),
            ("cursor", wintypes.HANDLE),
            ("background", wintypes.HANDLE),
            ("menu_name", wintypes.LPCWSTR),
            ("class_name", wintypes.LPCWSTR),
        ]

    # Never emptied: Windows can still be inside one while the process ends.
    _procedures: list[object] = []
    _numbers = itertools.count(1)

    def _kernel32() -> ctypes.WinDLL:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.ProcessIdToSessionId.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
        kernel32.SetProcessShutdownParameters.argtypes = [
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        kernel32.SetProcessShutdownParameters.restype = wintypes.BOOL
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        return kernel32

    def _user32() -> ctypes.WinDLL:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        message = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.argtypes = message
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        user32.RegisterClassW.argtypes = [ctypes.POINTER(_WindowClass)]
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        user32.UnregisterClassW.restype = wintypes.BOOL
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            *[ctypes.c_int] * 4,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        user32.DestroyWindow.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.GetMessageW.restype = ctypes.c_int
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.restype = ctypes.c_ssize_t
        user32.PostThreadMessageW.argtypes = [wintypes.DWORD, *message[1:]]
        user32.PostThreadMessageW.restype = wintypes.BOOL
        return user32

    class _Watch:
        """The window, and the thread that Windows calls it on."""

        def __init__(self, on_end: Callable[[], bool]) -> None:
            self._on_end = on_end
            self._user32 = _user32()
            self._told = False  # on_end is called once, whatever comes first
            self._ending = False  # on_end is running, and holds Windows back
            self._made = threading.Event()
            self._error: OSError | None = None
            self._thread = threading.Thread(
                target=self._run, name="session-end", daemon=True
            )

        def start(self) -> None:
            """Raises OSError if Windows gives this process no window."""
            self._thread.start()
            if not self._made.wait(_START_SECONDS):
                raise TimeoutError("Windows did not make the window in time")
            if self._error is not None:
                raise self._error

        def stop(self) -> None:
            thread_id = self._thread.native_id
            if thread_id is not None and self._thread.is_alive():
                self._user32.PostThreadMessageW(thread_id, _WM_QUIT, 0, 0)
            # Not while on_end runs: it may be waiting for the caller, and Windows can
            # end the process after it, so the caller is meant to leave first.
            if not self._ending:
                self._thread.join(_STOP_SECONDS)

        def _run(self) -> None:
            instance = _kernel32().GetModuleHandleW(None)
            name = f"BrowserFleetSessionEnd{next(_numbers)}"
            procedure = _WindowProcedure(self._message)
            _procedures.append(procedure)
            window_class = _WindowClass(
                procedure=procedure, instance=instance, class_name=name
            )
            if not self._user32.RegisterClassW(ctypes.byref(window_class)):
                self._failed()
                return
            # Top-level, though never shown: a message-only window is not told.
            window = self._user32.CreateWindowExW(
                0, name, name, 0, 0, 0, 0, 0, None, None, instance, None
            )
            if not window:
                self._failed()
                self._user32.UnregisterClassW(name, instance)
                return
            self._made.set()
            message = wintypes.MSG()
            while self._user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                self._user32.DispatchMessageW(ctypes.byref(message))
            self._user32.DestroyWindow(window)
            self._user32.UnregisterClassW(name, instance)

        def _failed(self) -> None:
            self._error = ctypes.WinError(ctypes.get_last_error())
            self._made.set()

        def _message(self, window: int, message: int, wparam: int, lparam: int) -> int:
            if message == _WM_ENDSESSION:
                if wparam:  # 0: another program refused, and the session goes on
                    self._end("Windows is ending the session; stopping")
                return 0
            if message == _WM_CLOSE:
                # Not passed on: that would destroy the window.
                self._end("another program asked this worker to close; stopping")
                return 0
            # Among them WM_QUERYENDSESSION, which this answers with "yes".
            return self._user32.DefWindowProcW(window, message, wparam, lparam)

        def _end(self, reason: str) -> None:
            # Messages come one at a time: a second one has waited for the first.
            if self._told:
                return
            self._told = self._ending = True
            # On a thread: standard error may be a full pipe that nobody reads, and
            # then the call never returns.
            line = threading.Thread(target=_log.info, args=(reason,), daemon=True)
            with suppress(Exception):  # no thread can be started: stopping matters more
                line.start()
                line.join(_LINE_SECONDS)
            try:
                self._on_end()
            except Exception:  # noqa: BLE001
                _log.exception("stopping as asked by Windows failed")
            finally:
                self._ending = False


def _in_session_0() -> bool:
    """Whether this is a Windows service's session, which nobody signs out of."""
    if sys.platform != "win32":
        return False
    session = wintypes.DWORD()
    found = _kernel32().ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
    return bool(found) and session.value == 0


def watch_session_end(on_end: Callable[[], bool]) -> Callable[[], None]:
    """Have ``on_end`` called when Windows ends the session, or another program asks
    this one to close; returns how to stop that.

    A sign-out, shutdown or restart that is cancelled does not count. ``on_end`` runs
    once, on a thread of its own. At the end of a session Windows ends the process
    when it returns, or after about 5 seconds. Its result is not used: by then nothing
    can be refused.

    Does nothing on other systems, or in a service's session, which gets the console
    event. Without a window the worker still runs, so that is only a warning.
    """
    if sys.platform != "win32" or _in_session_0():
        return lambda: None
    if not _kernel32().SetProcessShutdownParameters(_SHUTDOWN_LEVEL, 0):
        _log.warning(
            "Windows may close the browsers before this worker at a sign-out (error %d)",
            ctypes.get_last_error(),
        )
    watch = _Watch(on_end)
    try:
        watch.start()
    except OSError as error:
        _log.warning(
            "a sign-out or shutdown will end this worker without a clean stop: %s",
            error,
        )
    return watch.stop
