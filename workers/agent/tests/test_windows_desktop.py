# pyright: reportPrivateUsage=false
"""Whether the Windows desktop can be used, and how a running worker follows that.

A real lock, user switch or sign-out would take the desktop from whoever runs the
tests, so those readings are given. What Windows says about this session is real.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import textwrap
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from browserfleet_worker import main as main_module
from browserfleet_worker.environments import windows_desktop
from browserfleet_worker.environments.windows_desktop import (
    DISCONNECTED,
    LOCK_UNKNOWN,
    LOCKED,
    NOT_SHOWN,
    SERVICE_SESSION,
    USABLE,
    DesktopState,
    HeadedWatch,
    hold_headed_session,
    read_desktop,
)
from test_execution import FakeEnvironment

on_windows = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")

_GOOD = windows_desktop._Reading(
    session=4,
    connect_state=0,
    lock_flag=1,
    station_visible=True,
    input_desktop="Default",
)


def _reads(monkeypatch: pytest.MonkeyPatch, **changes: Any) -> DesktopState:
    monkeypatch.setattr(windows_desktop, "_read", lambda: replace(_GOOD, **changes))
    return read_desktop()


def test_an_active_unlocked_desktop_is_usable(monkeypatch: pytest.MonkeyPatch) -> None:
    desktop = _reads(monkeypatch)

    assert desktop is USABLE
    assert desktop.usable and desktop.problem is None


def test_session_0_has_no_desktop(monkeypatch: pytest.MonkeyPatch) -> None:
    # Whatever else it says: the other fields are those of a usable one.
    assert _reads(monkeypatch, session=0) is SERVICE_SESSION


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"connect_state": 4}, DISCONNECTED),  # the Remote Desktop window was closed
        ({"connect_state": 1}, DISCONNECTED),  # connected, and nobody signed in yet
        # A disconnected session says it is locked too, or still has its desktop.
        ({"connect_state": 4, "lock_flag": 0}, DISCONNECTED),
        ({"lock_flag": 0}, LOCKED),
        ({"lock_flag": 0, "input_desktop": None}, LOCKED),
        ({"lock_flag": -1}, LOCK_UNKNOWN),
        ({"lock_flag": 2}, LOCK_UNKNOWN),
        ({"input_desktop": "Winlogon"}, NOT_SHOWN),
        ({"input_desktop": "Screen-saver"}, NOT_SHOWN),
        ({"input_desktop": None}, NOT_SHOWN),
        ({"station_visible": False}, NOT_SHOWN),
    ],
)
def test_each_unusable_state_is_named(
    changes: dict[str, Any], expected: DesktopState, monkeypatch: pytest.MonkeyPatch
) -> None:
    desktop = _reads(monkeypatch, **changes)

    assert desktop is expected
    assert not desktop.usable


def test_a_reading_that_fails_is_not_usable(monkeypatch: pytest.MonkeyPatch) -> None:
    def fails() -> Any:
        raise OSError("WTSQuerySessionInformation: refused (error 5)")

    monkeypatch.setattr(windows_desktop, "_read", fails)

    desktop = read_desktop()

    assert (desktop.name, desktop.usable) == ("unreadable", False)
    assert "WTSQuerySessionInformation: refused (error 5)" in (desktop.problem or "")


@on_windows
def test_windows_answers_every_question_about_this_session() -> None:
    """Not that the desktop is usable: the PC may be locked while this runs."""
    reading = windows_desktop._read()

    assert reading.session >= 0
    assert reading.connect_state in range(10)
    assert reading.lock_flag in (0, 1, -1)
    assert read_desktop().name != "unreadable"


@on_windows
def test_a_process_on_a_window_station_of_its_own_has_no_shown_desktop() -> None:
    """A real unusable state that can be made without touching the user's desktop."""
    assert _on_a_private_station(
        "from browserfleet_worker.environments.windows_desktop import _read\n"
        "print(_read().station_visible)"
    ) == ["False"]


def _on_a_private_station(code: str) -> list[str]:
    """Run ``code`` in a process with a window station, and so a clipboard, of its own."""
    prepare = """
    import ctypes, sys
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateWindowStationW.restype = wintypes.HANDLE
    user32.CreateWindowStationW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p
    ]
    user32.SetProcessWindowStation.argtypes = [wintypes.HANDLE]
    station = user32.CreateWindowStationW(None, 0, 0x10000000, None)
    if not station or not user32.SetProcessWindowStation(station):
        raise ctypes.WinError(ctypes.get_last_error())
    """
    done = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(prepare) + textwrap.dedent(code)],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.split()


# ------------------------------------------------------------------ the clipboard


@on_windows
@pytest.mark.parametrize("held", [False, True])
def test_the_clipboard_is_emptied(held: bool) -> None:
    """On a clipboard of the child's own, never the user's. ``held``: by a
    window that does not let go."""
    said = _on_a_private_station(
        f"""
        import asyncio
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        user32.CreateDesktopW.restype = wintypes.HANDLE
        user32.CreateDesktopW.argtypes = [
            wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        ]
        user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
        user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        user32.SetClipboardData.restype = wintypes.HANDLE
        desktop = user32.CreateDesktopW("own", None, None, 0, 0x10000000, None)
        assert desktop and user32.SetThreadDesktop(desktop), ctypes.get_last_error()
        from browserfleet_worker.environments import windows_desktop
        CF_UNICODETEXT = 13

        def fill():
            assert user32.OpenClipboard(None), ctypes.get_last_error()
            user32.EmptyClipboard()
            text = kernel32.GlobalAlloc(0x42, 64)  # zeroed: an empty string
            assert user32.SetClipboardData(CF_UNICODETEXT, text)
            assert user32.CloseClipboard()

        fill()
        print(user32.IsClipboardFormatAvailable(CF_UNICODETEXT))
        if {held}:
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                *[ctypes.c_int] * 4, *[ctypes.c_void_p] * 4,
            ]
            window = user32.CreateWindowExW(
                0, "STATIC", "", 0, 0, 0, 0, 0, None, None, None, None
            )
            assert window and user32.OpenClipboard(window), ctypes.get_last_error()
        print(asyncio.run(windows_desktop.clear_clipboard()))
        print(user32.IsClipboardFormatAvailable(CF_UNICODETEXT))
        """
    )

    assert said == (["1", "False", "1"] if held else ["1", "True", "0"])


@on_windows
def test_a_clipboard_that_was_filled_again_is_left_alone() -> None:
    """Told by Windows' own count of the changes, on a clipboard of the child's own."""
    said = _on_a_private_station(
        """
        import asyncio
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        user32.CreateDesktopW.restype = wintypes.HANDLE
        user32.CreateDesktopW.argtypes = [
            wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        ]
        user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
        user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        user32.SetClipboardData.restype = wintypes.HANDLE
        user32.GetClipboardData.restype = wintypes.HANDLE
        desktop = user32.CreateDesktopW("own", None, None, 0, 0x10000000, None)
        assert desktop and user32.SetThreadDesktop(desktop), ctypes.get_last_error()
        from browserfleet_worker.environments import windows_desktop as d
        CF_TEXT, CF_UNICODETEXT = 1, 13

        def fill():
            assert user32.OpenClipboard(None), ctypes.get_last_error()
            user32.EmptyClipboard()
            text = kernel32.GlobalAlloc(0x42, 64)  # zeroed: an empty string
            assert user32.SetClipboardData(CF_UNICODETEXT, text)
            assert user32.CloseClipboard()

        def clear(number):
            print(asyncio.run(d.clear_clipboard(unless_changed_from=number)))
            print(user32.IsClipboardFormatAvailable(CF_UNICODETEXT))

        fill()
        first = d.clipboard_number()
        fill()
        clear(first)
        second = d.clipboard_number()
        # Reading it, also as another kind of text, is no change.
        assert user32.OpenClipboard(None) and user32.GetClipboardData(CF_TEXT)
        user32.CloseClipboard()
        clear(second)
        """
    )

    assert said == ["True", "1", "True", "0"]


def test_a_program_that_hangs_on_the_clipboard_does_not_hold_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    released = threading.Event()

    def hangs(unless_changed_from: int | None) -> bool:
        released.wait(30)
        return True  # too late to count

    monkeypatch.setattr(windows_desktop, "_empty_clipboard", hangs)
    monkeypatch.setattr(windows_desktop, "_CLIPBOARD_SECONDS", 0.05)
    try:
        assert asyncio.run(windows_desktop.clear_clipboard()) is False
        assert not released.is_set()
    finally:
        released.set()


# ------------------------------------------------------------ one worker a session


@on_windows
def test_only_one_process_holds_the_headed_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Of this test's own: a headed worker may be running on this machine.
    name = f"Local\\BrowserFleetTest-{id(monkeypatch)}"
    monkeypatch.setattr(windows_desktop, "_SESSION_MUTEX", name)
    code = (
        "from browserfleet_worker.environments import windows_desktop as d\n"
        f"d._SESSION_MUTEX = {name!r}\n"
        "try:\n    d.hold_headed_session()\n    print('held')\n"
        "except RuntimeError as error:\n    print(error)\n"
    )

    def another() -> str:
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=Path(__file__).parents[1],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        ).stdout

    release = hold_headed_session()
    assert "another headed worker already runs" in another()
    release()
    assert another().strip() == "held"


# ------------------------------------------------------------- the running worker


class _Desktop:
    """What the watch reads, set by the test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, state: DesktopState) -> None:
        self.state = state
        self.reads = 0
        monkeypatch.setattr(windows_desktop, "read_desktop", self._read)
        monkeypatch.setattr(windows_desktop, "_POLL_SECONDS", 0.01)

    def _read(self) -> DesktopState:
        self.reads += 1
        return self.state

    async def read_again(self, times: int = 3) -> None:
        """Until the watch has acted on the state as it is now."""
        until = self.reads + times
        await _until(lambda: self.reads >= until)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(20):
        while not condition():
            await asyncio.sleep(0.005)


class _Browser(FakeEnvironment):
    """Each check's environment: counts, and fails or waits as told."""

    supports_headed = True
    made: list[_Browser]
    failure: BaseException | None
    waits: asyncio.Event | None

    def __init__(self) -> None:
        super().__init__()
        self.closed = 0
        type(self).made.append(self)

    async def launch_browser(self, *args: Any, **options: Any) -> Any:
        assert options["headless"] is False
        if self.waits is not None:
            await self.waits.wait()
        if self.failure is not None:
            raise self.failure
        return self.browser

    async def close_browser(self, browser: Any) -> None:
        self.closed += 1


@pytest.fixture
def checks() -> type[_Browser]:
    """The environments that checks have made, in ``made``."""
    return type("_Checks", (_Browser,), {"made": [], "failure": None, "waits": None})


def _watching(
    checks: type[_Browser],
    offers: list[bool],
    test: Callable[[asyncio.Task[None]], Awaitable[None]],
    *,
    offered: bool = True,
    busy: Callable[[], bool] = lambda: False,
) -> None:
    async def run() -> None:
        watch = HeadedWatch(
            offered=offered,
            browsers=["chromium"],
            make_environment=checks,
            busy=busy,
            offer=offers.append,
        )
        task = asyncio.create_task(watch.run())
        try:
            await test(task)
        finally:
            task.cancel()
            await asyncio.wait({task})
        assert task.cancelled(), task.exception()

    asyncio.run(run())


def test_a_flapping_desktop_is_withdrawn_once(
    checks: type[_Browser], monkeypatch: pytest.MonkeyPatch
) -> None:
    offers: list[bool] = []
    desktop = _Desktop(monkeypatch, USABLE)
    # Every reading differs from the one before, so there are never two in a row.
    states = iter([LOCKED, USABLE] * 10)

    def flaps() -> DesktopState:
        desktop.reads += 1
        return next(states, USABLE)

    monkeypatch.setattr(windows_desktop, "read_desktop", flaps)

    async def test(_: asyncio.Task[None]) -> None:
        await _until(lambda: desktop.reads >= 18)
        assert offers == [False]
        assert checks.made == []
        await _until(lambda: offers == [False, True])  # quiet at last
        await desktop.read_again()
        assert offers == [False, True]

    _watching(checks, offers, test)
    [check] = checks.made
    assert check.closed == 1 and check.stopped


def test_a_check_that_fails_leaves_headed_withdrawn_for_a_while(
    checks: type[_Browser],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    offers: list[bool] = []
    desktop = _Desktop(monkeypatch, USABLE)
    checks.failure = RuntimeError("the browser crashed")

    async def test(_: asyncio.Task[None]) -> None:
        await _until(lambda: len(checks.made) == 1 and checks.made[0].stopped)
        await desktop.read_again(20)
        assert len(checks.made) == 1  # not at every reading
        assert offers == []

    _watching(checks, offers, test, offered=False)
    assert "headed jobs stay withdrawn" in caplog.text
    assert "the browser crashed" in caplog.text


def test_a_failed_check_is_repeated_after_the_wait(
    checks: type[_Browser], monkeypatch: pytest.MonkeyPatch
) -> None:
    offers: list[bool] = []
    _Desktop(monkeypatch, USABLE)
    monkeypatch.setattr(windows_desktop, "_RETRY_SECONDS", 0.05)
    checks.failure = RuntimeError("the browser crashed")

    async def test(_: asyncio.Task[None]) -> None:
        await _until(lambda: len(checks.made) == 2)
        checks.failure = None
        await _until(lambda: offers == [True])

    _watching(checks, offers, test, offered=False)


def test_no_check_opens_beside_a_running_job(
    checks: type[_Browser], monkeypatch: pytest.MonkeyPatch
) -> None:
    offers: list[bool] = []
    desktop = _Desktop(monkeypatch, USABLE)
    running = [True]

    async def test(_: asyncio.Task[None]) -> None:
        await desktop.read_again(10)
        assert checks.made == []
        running.clear()
        await _until(lambda: offers == [True])

    _watching(checks, offers, test, offered=False, busy=lambda: bool(running))


def test_a_lock_ends_a_check_that_is_waiting(
    checks: type[_Browser], monkeypatch: pytest.MonkeyPatch
) -> None:
    offers: list[bool] = []
    desktop = _Desktop(monkeypatch, USABLE)

    async def test(_: asyncio.Task[None]) -> None:
        checks.waits = asyncio.Event()  # never set
        await _until(lambda: len(checks.made) == 1)
        desktop.state = LOCKED
        await _until(lambda: checks.made[0].stopped)
        await desktop.read_again()
        assert offers == []
        # Back again: no minute's wait, which is for a check that failed.
        checks.waits = None
        desktop.state = USABLE
        await _until(lambda: offers == [True])

    _watching(checks, offers, test, offered=False)


def test_a_check_that_never_opens_its_page_has_a_limit(
    checks: type[_Browser],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _Desktop(monkeypatch, USABLE)
    monkeypatch.setattr(windows_desktop, "_CHECK_SECONDS", 0.05)

    async def test(_: asyncio.Task[None]) -> None:
        checks.waits = asyncio.Event()  # never set
        await _until(lambda: bool(checks.made) and checks.made[0].stopped)

    _watching(checks, [], test, offered=False)
    assert "no page within" in caplog.text


@pytest.mark.parametrize("cleaning_up", [False, True])
def test_a_stop_ends_the_runtime_of_a_check(
    cleaning_up: bool, checks: type[_Browser], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the command's own stop, with a client that ends at once: while the
    page opens, or while a check that the desktop ended is being cleaned up."""
    desktop = _Desktop(monkeypatch, USABLE)
    closing: list[bool] = []

    class Slow(checks):
        async def launch_browser(self, *args: Any, **options: Any) -> Any:
            try:
                return await super().launch_browser(*args, **options)
            finally:
                closing.append(True)
                await asyncio.sleep(0.1)

        async def stop(self) -> None:
            await asyncio.sleep(0.1)
            await super().stop()

    class Client:
        def __init__(self) -> None:
            self.stopped = asyncio.Event()

        def request_shutdown(self) -> None:
            self.stopped.set()

        async def run(self) -> None:
            await self.stopped.wait()
            await asyncio.sleep(0.02)  # the check's cleanup has begun by now

    async def run() -> None:
        checks.waits = asyncio.Event()  # never set
        watch = HeadedWatch(
            offered=False,
            browsers=["chromium"],
            make_environment=Slow,
            busy=lambda: False,
            offer=lambda headed: None,
        )
        client: Any = Client()
        shutdown = main_module._Shutdown()
        try:
            running = asyncio.create_task(shutdown.run(client, watch.run()))
            await _until(lambda: len(checks.made) == 1)
            await desktop.read_again()
            if cleaning_up:
                desktop.state = LOCKED
                await _until(lambda: bool(closing))
            shutdown.request_stop()
            await running
            # Not after: what is left then is only cancelled.
            assert [check.stopped for check in checks.made] == [True]
        finally:
            shutdown.restore()

    asyncio.run(run())
