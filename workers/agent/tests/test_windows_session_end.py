# pyright: reportPrivateUsage=false
"""Stopping when the Windows user signs out, Windows shuts down, or another program
asks the worker to close.

Nothing here signs out or shuts down. Windows' Restart Manager, which closes programs
for an update, sends the same messages to one process, always a child of the test.
"""

from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from browserfleet_worker import session_end
from test_windows_service_stop import _WORKER, _python

# In a service's session the module does nothing, on purpose.
needs_session = pytest.mark.skipif(
    sys.platform != "win32" or session_end._in_session_0(),
    reason="needs Windows, outside Session 0",
)

_WM_CLOSE, _WM_QUERYENDSESSION, _WM_ENDSESSION = 0x10, 0x11, 0x16

# Notes when it is told and when it has cleaned up, then leaves by itself.
_WATCHER = """
import pathlib, os, sys, threading, time
from browserfleet_worker.session_end import watch_session_end

ready, told = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
finished = threading.Event()

def on_end():
    told.write_text("told")
    time.sleep(1.5)
    told.write_text("cleaned up")
    finished.set()
    time.sleep(0.5)
    return True

stop = watch_session_end(on_end)
ready.with_suffix(".tmp").write_text(str(os.getpid()))
os.replace(ready.with_suffix(".tmp"), ready)
finished.wait()
stop()
"""

# Its own shutdown level, then that of a program it starts, as it does the browsers.
_LEVELS = """
import subprocess, sys
from browserfleet_worker.session_end import watch_session_end
show = '''
import ctypes
level, flags = ctypes.c_ulong(), ctypes.c_ulong()
assert ctypes.windll.kernel32.GetProcessShutdownParameters(
    ctypes.byref(level), ctypes.byref(flags)
)
print(hex(level.value), flags.value, flush=True)
'''
stop = watch_session_end(lambda: True)
exec(show)
subprocess.run([sys.executable, "-c", show], check=True)
stop()
"""

if sys.platform == "win32":
    from ctypes import wintypes

    class _UniqueProcess(ctypes.Structure):
        _fields_ = [("pid", wintypes.DWORD), ("started", wintypes.FILETIME)]

    def _windows_of(pid: int) -> list[int]:
        """The module's windows in that process."""
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        found: list[int] = []

        def look(window: int, _: int) -> bool:
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(wintypes.HWND(window), ctypes.byref(owner))
            name = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(wintypes.HWND(window), name, 64)
            if owner.value == pid and name.value.startswith("BrowserFleetSessionEnd"):
                assert not user32.IsWindowVisible(wintypes.HWND(window))
                found.append(window)
            return True

        kind = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        assert user32.EnumWindows(kind(look), 0)
        return found

    def _send(window: int, message: int, wparam: int) -> int:
        """Returns the window's answer; fails if it gives none within 10 s."""
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        send = user32.SendMessageTimeoutW
        send.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        answer = ctypes.c_size_t()
        assert send(window, message, wparam, 0, 0, 10_000, ctypes.byref(answer))
        return answer.value

    def _have_windows_close(process: subprocess.Popen[bytes]) -> float:
        """Has Restart Manager close this child; returns how many seconds it took."""
        manager = ctypes.WinDLL("rstrtmgr")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        times = [wintypes.FILETIME() for _ in range(4)]
        # The child's own handle: its ID cannot have come to mean another process.
        assert kernel32.GetProcessTimes(
            wintypes.HANDLE(int(process._handle)),  # type: ignore[attr-defined]
            *[ctypes.byref(each) for each in times],
        )
        only = _UniqueProcess(process.pid, times[0])
        session, key = wintypes.DWORD(), ctypes.create_unicode_buffer(33)
        assert manager.RmStartSession(ctypes.byref(session), 0, key) == 0
        try:
            registered = manager.RmRegisterResources(
                session, 0, None, 1, ctypes.byref(only), 0, None
            )
            assert registered == 0
            started = time.monotonic()
            # 0: ask only, never end it by force.
            assert manager.RmShutdown(session, 0, None) == 0
            return time.monotonic() - started
        finally:
            manager.RmEndSession(session)


class _Child:
    def __init__(self, folder: Path, source: str) -> None:
        executable, environment = _python()
        self.ready, self.told = folder / "ready", folder / "told"
        self.log = folder / "log"
        flags = 0
        if sys.platform == "win32":
            # A console that is not pytest's: Restart Manager sends Ctrl+C to the
            # console of a program that has no window.
            flags = subprocess.CREATE_NO_WINDOW
        with self.log.open("wb") as log:
            self.process = subprocess.Popen(
                [executable, "-c", source, str(self.ready), str(self.told)],
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                creationflags=flags,
            )

    def wait_until_ready(self) -> None:
        deadline = time.monotonic() + 30
        while not self.ready.exists():
            assert self.process.poll() is None, self.log.read_text()
            assert time.monotonic() < deadline, "the child did not start"
            time.sleep(0.05)
        assert int(self.ready.read_text()) == self.process.pid  # not a launcher


@pytest.fixture
def child(tmp_path: Path) -> Iterator[Callable[[str], _Child]]:
    started: list[_Child] = []

    def start(source: str) -> _Child:
        started.append(_Child(tmp_path, source))
        started[-1].wait_until_ready()
        return started[-1]

    yield start
    for each in started:
        each.process.kill()
        each.process.wait()


@needs_session
def test_windows_own_close_request_stops_the_worker(
    child: Callable[[str], _Child],
) -> None:
    """The command itself: ``main()`` must have called ``watch_session_end``."""
    assert sys.platform == "win32"  # for the type checker
    worker = child(_WORKER)

    _have_windows_close(worker.process)

    assert worker.process.wait(10) == 0, worker.log.read_text()
    assert worker.told.read_text() == "stopped"  # the client's clean end
    # Not by Ctrl+C, which Restart Manager sends a worker without the window.
    assert "Windows is ending the session" in worker.log.read_text()


@needs_session
def test_an_ordinary_taskkill_stops_the_worker(
    child: Callable[[str], _Child],
) -> None:
    worker = child(_WORKER)

    # Without /F, which would end it at once. The ID is the child's own: its handle is
    # open here, so Windows cannot have given the number to another process.
    done = subprocess.run(
        ["taskkill", "/PID", str(worker.process.pid)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert worker.process.wait(10) == 0, worker.log.read_text()
    assert worker.told.read_text() == "stopped"  # the client's clean end
    log = worker.log.read_text()
    assert "another program asked this worker to close" in log
    assert "Windows is ending the session" not in log


@needs_session
def test_a_close_and_what_follows_it_stop_the_worker_once() -> None:
    assert sys.platform == "win32"  # for the type checker
    calls: list[None] = []
    told, leave = threading.Event(), threading.Event()

    def on_end() -> bool:
        calls.append(None)
        told.set()
        return leave.wait(20)

    stop = session_end.watch_session_end(on_end)
    [window] = _windows_of(os.getpid())
    first, repeated, ending = (
        threading.Thread(target=_send, args=(window, message, wparam))
        for message, wparam in [(_WM_CLOSE, 0), (_WM_CLOSE, 0), (_WM_ENDSESSION, 1)]
    )
    try:
        first.start()
        assert told.wait(5)
        repeated.start()
        ending.start()
        ending.join(0.5)
        assert ending.is_alive()  # Windows, too, waits for the stop in progress
    finally:
        leave.set()
        for each in (first, repeated, ending):
            if each.ident is not None:
                each.join(10)
        stop()
    assert not any(each.is_alive() for each in (first, repeated, ending))
    assert len(calls) == 1
    assert _windows_of(os.getpid()) == []


@needs_session
def test_windows_waits_until_the_cleanup_has_ended(
    child: Callable[[str], _Child],
) -> None:
    assert sys.platform == "win32"  # for the type checker
    watcher = child(_WATCHER)

    took = _have_windows_close(watcher.process)

    assert watcher.process.wait(10) == 0, watcher.log.read_text()
    assert watcher.told.read_text() == "cleaned up"
    assert took >= 1.5


@needs_session
def test_a_cancelled_shutdown_changes_nothing(
    child: Callable[[str], _Child],
) -> None:
    assert sys.platform == "win32"  # for the type checker
    watcher = child(_WATCHER)
    [window] = _windows_of(watcher.process.pid)

    # What each program is sent when another one refuses: the question, then "no".
    assert _send(window, _WM_QUERYENDSESSION, 0) == 1
    _send(window, _WM_ENDSESSION, 0)

    with pytest.raises(subprocess.TimeoutExpired):
        watcher.process.wait(1)
    assert not watcher.told.exists()

    # The real one after it still counts.
    _have_windows_close(watcher.process)
    assert watcher.process.wait(10) == 0, watcher.log.read_text()
    assert watcher.told.read_text() == "cleaned up"


@needs_session
def test_the_worker_is_told_before_the_programs_it_starts() -> None:
    assert sys.platform == "win32"  # for the type checker
    executable, environment = _python()
    done = subprocess.run(
        [executable, "-c", _LEVELS],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    # Windows goes from the highest level down; 0x280 is what a program starts with.
    assert done.stdout.split() == ["0x3ff", "0", "0x280", "0"]


@needs_session
def test_stopping_removes_the_window() -> None:
    assert sys.platform == "win32"  # for the type checker
    calls: list[None] = []
    stop = session_end.watch_session_end(lambda: calls.append(None) is None)
    assert len(_windows_of(os.getpid())) == 1

    stop()

    assert _windows_of(os.getpid()) == []
    stop()  # harmless
    assert calls == []


@needs_session
def test_stopping_does_not_wait_for_a_session_end_in_progress() -> None:
    assert sys.platform == "win32"  # for the type checker
    told, leave = threading.Event(), threading.Event()

    def on_end() -> bool:
        told.set()
        return leave.wait(20)

    stop = session_end.watch_session_end(on_end)
    [window] = _windows_of(os.getpid())
    windows = threading.Thread(target=_send, args=(window, _WM_ENDSESSION, 1))
    windows.start()
    try:
        assert told.wait(5)
        started = time.monotonic()
        stop()
        assert time.monotonic() - started < 0.5
        assert windows.is_alive()  # still held back
    finally:
        leave.set()
        windows.join(10)
    assert not windows.is_alive()
    stop()  # now it does wait, until the window is gone
    assert _windows_of(os.getpid()) == []


@needs_session
def test_a_failing_cleanup_does_not_hold_windows(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert sys.platform == "win32"  # for the type checker

    def on_end() -> bool:
        raise RuntimeError("no")

    stop = session_end.watch_session_end(on_end)
    try:
        [window] = _windows_of(os.getpid())
        _send(window, _WM_ENDSESSION, 1)
    finally:
        stop()

    assert "stopping as asked by Windows failed" in caplog.text


@needs_session
def test_a_log_that_nobody_reads_does_not_hold_up_the_stop() -> None:
    assert sys.platform == "win32"  # for the type checker
    told, release = threading.Event(), threading.Event()

    class Full(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            release.wait(30)

    def on_end() -> bool:
        told.set()
        return True

    logger, full = logging.getLogger(session_end.__name__), Full()
    before = logger.level
    logger.addHandler(full)
    logger.setLevel(logging.INFO)
    stop = session_end.watch_session_end(on_end)
    [window] = _windows_of(os.getpid())
    windows = threading.Thread(target=_send, args=(window, _WM_ENDSESSION, 1))
    windows.start()
    try:
        assert told.wait(1)  # Windows gives the whole stop about 5 seconds
    finally:
        release.set()
        windows.join(10)
        stop()
        logger.setLevel(before)
        logger.removeHandler(full)


@needs_session
def test_a_worker_without_a_window_goes_on_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert sys.platform == "win32"  # for the type checker
    real = session_end._user32

    def refusing() -> Any:
        user32: Any = real()

        def refuse(*_: object) -> int:
            ctypes.set_last_error(8)
            return 0

        user32.CreateWindowExW = refuse
        return user32

    monkeypatch.setattr(session_end, "_user32", refusing)

    session_end.watch_session_end(lambda: True)()

    [record] = [each for each in caplog.records if each.name == session_end.__name__]
    assert record.levelno == logging.WARNING
    assert "without a clean stop" in record.getMessage()


def test_nothing_is_watched_in_session_0_or_off_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(session_end, "_in_session_0", lambda: True)

    stop = session_end.watch_session_end(lambda: True)

    if sys.platform == "win32":
        assert _windows_of(os.getpid()) == []
    stop()
