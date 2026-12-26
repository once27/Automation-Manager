"""Whether this Windows session shows a desktop that a headed browser can use.

A headed worker runs in a signed-in user's session. The user can lock it, close its
Remote Desktop window or switch to another user at any time, and then no headed job
may start. ``HeadedWatch`` follows that while the worker runs.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from browserfleet_worker.environments.base import BrowserEnvironment
from browserfleet_worker.environments.headed_check import HeadedCheckError, check_headed

logger = logging.getLogger(__name__)

_POLL_SECONDS = 5
# Usable readings in a row before headed is offered again: 10 seconds.
_QUIET_READINGS = 2
_RETRY_SECONDS = 60  # after a check that failed on a usable desktop
# How long one check may take to open its page, launch included.
_CHECK_SECONDS = 60
# For ending a check's browser and driver; the second when the worker is stopping.
_END_SECONDS = 10
_STOP_SECONDS = 1
# A program that holds the clipboard normally lets go within milliseconds.
_CLIPBOARD_TRIES = 5
_CLIPBOARD_PAUSE_SECONDS = 0.02
_CLIPBOARD_SECONDS = 0.5

_SESSION_MUTEX = "Local\\BrowserFleetHeadedWorker"

_WTS_ACTIVE = 0  # WTSActive: a user is signed in and connected
_LOCKED, _UNLOCKED = 0, 1  # WTS_SESSIONSTATE_LOCK and _UNLOCK


@dataclass(frozen=True, slots=True)
class DesktopState:
    """``problem`` says why a headed browser cannot be used here; None if it can."""

    name: str
    problem: str | None

    @property
    def usable(self) -> bool:
        return self.problem is None


USABLE = DesktopState("usable", None)
SERVICE_SESSION = DesktopState(
    "service_session", "this is a Windows service's session, which has no desktop"
)
DISCONNECTED = DesktopState(
    "disconnected", "the Windows session is not connected to a screen"
)
LOCKED = DesktopState("locked", "the Windows session is locked")
LOCK_UNKNOWN = DesktopState(
    "lock_unknown", "Windows does not say whether the session is locked"
)
NOT_SHOWN = DesktopState(
    "not_shown",
    "the user's desktop is not the one shown: a secure screen, or no desktop at all",
)


@dataclass(frozen=True, slots=True)
class _Reading:
    """What Windows says about this process's session."""

    session: int
    connect_state: int
    lock_flag: int
    station_visible: bool
    input_desktop: str | None  # None if Windows does not let this process open it


def _judge(reading: _Reading) -> DesktopState:
    if reading.session == 0:
        return SERVICE_SESSION
    # Before the desktop: a disconnected session still has an input desktop.
    if reading.connect_state != _WTS_ACTIVE:
        return DISCONNECTED
    if reading.lock_flag == _LOCKED:
        return LOCKED
    if reading.lock_flag != _UNLOCKED:
        return LOCK_UNKNOWN
    if not reading.station_visible or reading.input_desktop != "Default":
        return NOT_SHOWN
    return USABLE


if sys.platform == "win32":
    from ctypes import wintypes

    _CURRENT_SESSION = 0xFFFFFFFF
    _SESSION_INFO_EX = 25  # WTSSessionInfoEx
    _UOI_FLAGS, _UOI_NAME = 1, 2
    _STATION_VISIBLE = 1  # WSF_VISIBLE
    _DESKTOP_READOBJECTS = 1
    _ACCESS_DENIED, _ALREADY_EXISTS = 5, 183

    class _SessionInfo(ctypes.Structure):  # WTSINFOEX, with its only level, 1
        _fields_ = [
            ("level", wintypes.DWORD),
            # Windows aligns the union below on 8 bytes, for its 64-bit times.
            ("padding", wintypes.DWORD),
            ("session", wintypes.DWORD),
            ("connect_state", ctypes.c_int),
            ("lock_flag", ctypes.c_long),
        ]

    class _StationFlags(ctypes.Structure):  # USEROBJECTFLAGS
        _fields_ = [
            ("inherit", wintypes.BOOL),
            ("reserved", wintypes.BOOL),
            ("flags", wintypes.DWORD),
        ]

    def _kernel32() -> ctypes.WinDLL:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.ProcessIdToSessionId.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
        kernel32.CreateMutexW.argtypes = [
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        return kernel32

    def _user32() -> ctypes.WinDLL:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetProcessWindowStation.argtypes = []
        user32.GetProcessWindowStation.restype = wintypes.HANDLE
        user32.OpenInputDesktop.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        user32.CloseDesktop.restype = wintypes.BOOL
        user32.GetUserObjectInformationW.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetUserObjectInformationW.restype = wintypes.BOOL
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.EmptyClipboard.argtypes = []
        user32.EmptyClipboard.restype = wintypes.BOOL
        user32.CloseClipboard.argtypes = []
        user32.CloseClipboard.restype = wintypes.BOOL
        user32.GetClipboardSequenceNumber.argtypes = []
        user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
        return user32

    def _failed(call: str) -> OSError:
        code = ctypes.get_last_error()
        return OSError(f"{call}: {ctypes.FormatError(code)} (error {code})")

    def _session_info() -> tuple[int, int]:
        """The session's connect state and lock flag."""
        wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
        query = wtsapi32.WTSQuerySessionInformationW
        query.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.DWORD),
        ]
        query.restype = wintypes.BOOL
        wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        wtsapi32.WTSFreeMemory.restype = None
        buffer, size = ctypes.c_void_p(), wintypes.DWORD()
        if not query(
            None,
            _CURRENT_SESSION,
            _SESSION_INFO_EX,
            ctypes.byref(buffer),
            ctypes.byref(size),
        ):
            raise _failed("WTSQuerySessionInformation")
        try:
            if size.value < ctypes.sizeof(_SessionInfo):
                raise OSError("WTSQuerySessionInformation: a short answer")
            info = _SessionInfo.from_address(buffer.value or 0)
            if info.level != 1:
                raise OSError("WTSQuerySessionInformation: an unknown level")
            return info.connect_state, info.lock_flag
        finally:
            wtsapi32.WTSFreeMemory(buffer)

    def _read() -> _Reading:
        session = wintypes.DWORD()
        if not _kernel32().ProcessIdToSessionId(os.getpid(), ctypes.byref(session)):
            raise _failed("ProcessIdToSessionId")
        connect_state, lock_flag = _session_info()
        user32 = _user32()
        flags, needed = _StationFlags(), wintypes.DWORD()
        if not user32.GetUserObjectInformationW(
            user32.GetProcessWindowStation(),
            _UOI_FLAGS,
            ctypes.byref(flags),
            ctypes.sizeof(flags),
            ctypes.byref(needed),
        ):
            raise _failed("GetUserObjectInformation")
        visible = bool(flags.flags & _STATION_VISIBLE)
        name: str | None = None
        desktop = user32.OpenInputDesktop(0, False, _DESKTOP_READOBJECTS)
        if desktop:
            try:
                text = ctypes.create_unicode_buffer(256)
                if not user32.GetUserObjectInformationW(
                    desktop,
                    _UOI_NAME,
                    text,
                    ctypes.sizeof(text),
                    ctypes.byref(needed),
                ):
                    raise _failed("GetUserObjectInformation")
                name = text.value
            finally:
                user32.CloseDesktop(desktop)
        # A secure screen denies access, and a station that is not shown has none.
        elif visible and ctypes.get_last_error() != _ACCESS_DENIED:
            raise _failed("OpenInputDesktop")
        return _Reading(
            session=session.value,
            connect_state=connect_state,
            lock_flag=lock_flag,
            station_visible=visible,
            input_desktop=name,
        )

    def hold_headed_session() -> Callable[[], None]:
        """Make this the only headed worker of the Windows session, until the process
        ends or the returned function is called. RuntimeError if there is another.

        They would share one desktop, and with it the focus and the clipboard.
        """
        kernel32 = _kernel32()
        handle = kernel32.CreateMutexW(None, False, _SESSION_MUTEX)
        code = ctypes.get_last_error()
        if handle and code != _ALREADY_EXISTS:

            def release() -> None:
                kernel32.CloseHandle(handle)

            return release
        if handle:
            kernel32.CloseHandle(handle)
        if code in (_ALREADY_EXISTS, _ACCESS_DENIED):  # the second: another account's
            raise RuntimeError(
                "another headed worker already runs in this Windows session, and one "
                "desktop can hold one: stop it, or take 'headed' out of worker.json"
            )
        raise RuntimeError(
            f"cannot tell whether another headed worker runs here (error {code})"
        )

    def clipboard_number() -> int | None:
        """Another one after each change of the clipboard; None if Windows, which
        then says 0, does not tell. Reading the clipboard is no change."""
        return _user32().GetClipboardSequenceNumber() or None

    def _empty_clipboard(unless_changed_from: int | None = None) -> bool:
        user32 = _user32()
        for attempt in range(_CLIPBOARD_TRIES):
            if attempt:
                time.sleep(_CLIPBOARD_PAUSE_SECONDS)
            if user32.OpenClipboard(None):
                try:
                    # Here, where no other program can change it any more.
                    if unless_changed_from is not None and clipboard_number() not in (
                        None,
                        unless_changed_from,
                    ):
                        return True
                    return bool(user32.EmptyClipboard())
                finally:
                    user32.CloseClipboard()
        return False

else:

    def _read() -> _Reading:
        raise OSError("this is not Windows")

    def hold_headed_session() -> Callable[[], None]:
        raise RuntimeError("this is not Windows")

    def clipboard_number() -> int | None:
        return None

    def _empty_clipboard(unless_changed_from: int | None = None) -> bool:
        return False


def read_desktop() -> DesktopState:
    """Whether a headed browser may be opened here now. Never raises: a desktop that
    cannot be read counts as one that cannot be used."""
    try:
        return _judge(_read())
    except Exception as error:  # noqa: BLE001
        return DesktopState(
            "unreadable", f"the desktop's state cannot be read: {error}"
        )


async def clear_clipboard(unless_changed_from: int | None = None) -> bool:
    """Empty this session's clipboard; False if that did not work in time.

    With the ``clipboard_number`` of before, one that has changed since is left
    alone, which counts as emptied: what was there then is gone.

    On a daemon thread: emptying waits for the program that filled it, which may hang.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[bool] = loop.create_future()

    def finish(emptied: bool) -> None:
        if not done.done():
            done.set_result(emptied)

    def work() -> None:
        try:
            emptied = _empty_clipboard(unless_changed_from)
        except Exception:  # noqa: BLE001
            emptied = False
        with suppress(RuntimeError):  # the loop has closed meanwhile
            loop.call_soon_threadsafe(finish, emptied)

    threading.Thread(target=work, name="clipboard", daemon=True).start()
    try:
        async with asyncio.timeout(_CLIPBOARD_SECONDS):
            return await done
    except TimeoutError:
        return False


async def open_headed_browsers(
    environment: BrowserEnvironment, browsers: list[str]
) -> None:
    """``check_headed`` within a time limit. Raises HeadedCheckError."""
    try:
        async with asyncio.timeout(_CHECK_SECONDS):
            await check_headed(environment, browsers)
    except TimeoutError as error:
        slow = TimeoutError(f"no page within {_CHECK_SECONDS} seconds")
        raise HeadedCheckError(", ".join(browsers), slow) from error


class HeadedWatch:
    """Withdraws and restores a running worker's offer of headed jobs.

    Withdrawn at the first reading that is not usable. Offered again after a quiet
    while and a headed browser that opened: a wrong "available" costs a job, a wrong
    "unavailable" a short wait.
    """

    def __init__(
        self,
        *,
        offered: bool,
        browsers: list[str],
        make_environment: Callable[[], BrowserEnvironment],
        busy: Callable[[], bool],
        offer: Callable[[bool], None],
    ) -> None:
        """``offer`` is told of each change. ``make_environment`` gives each check a
        driver of its own: ending it ends a browser that was still starting."""
        self._offered = offered
        self._browsers = browsers
        self._make_environment = make_environment
        self._busy = busy
        self._offer = offer

    async def run(self) -> None:
        """Until cancelled."""
        loop = asyncio.get_running_loop()
        usable_readings = 0
        retry_at = loop.time()
        while True:
            await asyncio.sleep(_POLL_SECONDS)
            desktop = read_desktop()
            if not desktop.usable:
                usable_readings = 0
                if self._offered:
                    self._offered = False
                    logger.warning("headed jobs are withdrawn: %s", desktop.problem)
                    self._offer(False)
                continue
            if self._offered:
                continue
            usable_readings += 1
            # Not beside a running job, whose window would lose the focus to the
            # check's. No other headed job could start here before it ends anyway.
            if (
                usable_readings < _QUIET_READINGS
                or loop.time() < retry_at
                or self._busy()
            ):
                continue
            if await self._check():
                self._offered = True
                logger.info("headed jobs are offered again")
                self._offer(True)
            else:
                usable_readings = 0
                if read_desktop().usable:
                    retry_at = loop.time() + _RETRY_SECONDS

    async def _check(self) -> bool:
        """Open a headed browser, and give up as soon as the desktop goes away."""
        stopping = False  # the worker, and with it this check
        environment = self._make_environment()
        check = asyncio.create_task(open_headed_browsers(environment, self._browsers))
        try:
            while True:
                await asyncio.wait({check}, timeout=_POLL_SECONDS)
                desktop = read_desktop()
                if not desktop.usable:
                    logger.info(
                        "the desktop went away during its check: %s", desktop.problem
                    )
                    return False
                if check.done():
                    error = check.exception()
                    if error is not None:
                        logger.warning("headed jobs stay withdrawn: %s", error)
                    return error is None
        except asyncio.CancelledError:
            stopping = True
            raise
        finally:
            check.cancel()
            interrupted = await _finish(
                check, _STOP_SECONDS if stopping else _END_SECONDS
            )
            if check.done() and not check.cancelled():
                check.exception()  # read, so that asyncio does not log it
            limit = _STOP_SECONDS if stopping or interrupted else _END_SECONDS
            ending = asyncio.create_task(_stop_environment(environment, limit))
            interrupted |= await _finish(ending, limit + 1)
            if interrupted:  # by a stop that came during this cleanup
                raise asyncio.CancelledError


async def _finish(task: asyncio.Task[None], limit: float) -> bool:
    """Wait for ``task``, at most ``limit``. True if the worker's stop came meanwhile;
    the task then had ``_STOP_SECONDS`` more, not the longer limit."""
    try:
        await asyncio.wait({task}, timeout=limit)
    except asyncio.CancelledError:
        await asyncio.wait({task}, timeout=_STOP_SECONDS)
        return True
    return False


async def _stop_environment(environment: BrowserEnvironment, limit: float) -> None:
    try:
        async with asyncio.timeout(limit):
            await environment.stop()
    except Exception as error:  # noqa: BLE001
        logger.warning("the browser runtime of a check did not stop cleanly: %r", error)
