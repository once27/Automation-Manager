"""Command-line entry point for the BrowserFleet worker connection agent."""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import logging
import os
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable, Coroutine
from contextlib import suppress
from contextvars import Context
from pathlib import Path
from types import FrameType
from typing import Any
from uuid import UUID

import psutil

from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.capture_folder import CaptureFolders
from browserfleet_worker.client import WorkerClient
from browserfleet_worker.config import WorkerConfig, load_config
from browserfleet_worker.debug_switches import remove_debug_switches
from browserfleet_worker.environments.base import BrowserEnvironment
from browserfleet_worker.environments.container_limits import missing_limits
from browserfleet_worker.environments.headed_check import (
    HeadedCheckError,
    check_headed,
    process_limit,
    process_limit_warning,
    require_sandbox,
)
from browserfleet_worker.environments.linux_headed import LinuxHeadedEnvironment
from browserfleet_worker.environments.viewer_folder import (
    VIEWER_FOLDER,
    take_viewer_folder,
)
from browserfleet_worker.environments.windows_desktop import (
    SERVICE_SESSION,
    HeadedWatch,
    hold_headed_session,
    open_headed_browsers,
    read_desktop,
)
from browserfleet_worker.environments.windows_native import (
    WindowsNativeEnvironment,
    check_browsers,
)
from browserfleet_worker.job_secrets import load_secret_folder
from browserfleet_worker.session_end import watch_session_end
from browserfleet_worker.single_start import hold_worker_id
from browserfleet_worker.structured_logs import (
    configure_logging,
    set_worker_identity,
    stop_reason,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="browserfleet-worker")
    parser.add_argument(
        "--config", required=True, type=Path, help="provisioned worker JSON"
    )
    parser.add_argument(
        "--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR")
    )
    parser.add_argument(
        "--log-timestamps",
        action="store_true",
        help="has no effect: every line has its time. Accepted so that a service "
        "definition written for an older release still starts the worker",
    )
    return parser


# Docker sends SIGKILL 10 seconds after SIGTERM, so leave before that.
_SHUTDOWN_DEADLINE_SECONDS = 8
# For stopping the browser runtime of a startup check that is given up. The client
# gives its own the same.
_ENVIRONMENT_STOP_SECONDS = 1
# For what runs beside the client. A check's cleanup can take a second more: its page
# has 1 second, then its runtime up to 2.
_BESIDE_STOP_SECONDS = 2
# Windows ends the process about 5 seconds after a window close, so give up sooner.
_CONSOLE_DEADLINE_SECONDS = 4
# After cleanup, how long a console event's handler holds Windows back so that the
# main thread can leave first, with its own exit code.
_CONSOLE_EXIT_SECONDS = 0.5
# How long Python's own exit may take once all is cleaned up, and every line of the
# command itself is written. Less than the time above, so that the exit code is ours.
_EXIT_SECONDS = 0.4
# How long a start waits for a worker with the same ID to leave. One that has been told
# to stop, or whose service wrapper was killed, takes up to the 8 seconds above.
_SAME_WORKER_SECONDS = 10
_SAME_WORKER_POLL_SECONDS = 0.25
# How long a line about stopping may hold the stop up. Added to the deadlines above,
# it must stay inside what Docker and Windows allow.
_LAST_LINE_SECONDS = 0.5
# Console events that no signal handler sees. Ctrl+C and Ctrl+Break are not here.
_CTRL_CLOSE_EVENT = 2
_CTRL_LOGOFF_EVENT = 5
_CTRL_SHUTDOWN_EVENT = 6

if sys.platform == "win32":
    from ctypes import wintypes

    _HandlerRoutine = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    # Never emptied: Windows can still be inside one while the process ends.
    _console_callbacks: list[object] = []

    def _kernel32() -> ctypes.WinDLL:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.SetConsoleCtrlHandler.argtypes = [ctypes.c_void_p, wintypes.BOOL]
        kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
        kernel32.ProcessIdToSessionId.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        return kernel32


def _in_session_0() -> bool:
    """Whether this is a Windows service's session, which nobody signs out of."""
    if sys.platform != "win32":
        return False
    session = wintypes.DWORD()
    found = _kernel32().ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
    return bool(found) and session.value == 0


def _handle_console_events(handle: Callable[[int], bool]) -> Callable[[], None]:
    """Have Windows call ``handle`` for console events; returns how to stop that."""
    if sys.platform != "win32":
        return lambda: None
    kernel32 = _kernel32()
    # A parent may have started us with Ctrl+C ignored, which is inherited.
    kernel32.SetConsoleCtrlHandler(None, False)
    callback = _HandlerRoutine(handle)
    _console_callbacks.append(callback)
    kernel32.SetConsoleCtrlHandler(callback, True)

    def remove() -> None:
        kernel32.SetConsoleCtrlHandler(callback, False)

    return remove


def _log_without_waiting(level: int, message: str) -> None:
    """Log from a thread of its own, and go on if the line cannot be written.

    Standard error may be a full pipe that nobody reads. A write to it never returns,
    and neither does any log call after it, which waits for the handler's lock.
    """
    thread = threading.Thread(
        target=logging.getLogger(__name__).log, args=(level, message), daemon=True
    )
    with suppress(Exception):  # no thread can be started: stopping matters more
        thread.start()
        thread.join(_LAST_LINE_SECONDS)


class _Shutdown:
    """Turns SIGTERM, SIGINT and Ctrl+Break into a clean client shutdown.

    ``signal.signal`` rather than ``loop.add_signal_handler``, which Windows
    does not have. As PID 1 in a container, an unhandled SIGTERM is ignored.

    On Windows also a window close, sign-out and shutdown, and if asked to, the
    death of the parent process. Those arrive on other threads.
    """

    def __init__(self) -> None:
        self._requested = False
        # The stop was for a parent that has gone, which nobody asked for.
        self.parent_lost = False
        # Reentrant: a second signal can interrupt the handling of the first.
        self._lock = threading.RLock()
        self._finished = threading.Event()  # cleanup has ended
        self._console_event_held = False  # a handler is waiting for the process
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: WorkerClient | None = None
        self._task: asyncio.Task[Any] | None = None  # what a stop has to cancel
        self._deadline: threading.Timer | None = None
        self._client_finished = False
        numbers = [signal.SIGTERM, signal.SIGINT]
        if sys.platform == "win32":  # Ctrl+Break, which the console sends apart
            numbers.append(signal.SIGBREAK)
        self._previous = {
            number: signal.signal(number, self._handle) for number in numbers
        }
        # After the signal handlers: Windows calls the last one added first.
        self._remove_console_handler = _handle_console_events(self.console_event)
        # A sign-out, shutdown or plain taskkill outside a service's session: none
        # of them comes as a console event there.
        self._stop_watching_session = watch_session_end(
            lambda: self.console_event(_CTRL_SHUTDOWN_EVENT)
        )

    def _handle(self, signum: int, frame: FrameType | None) -> None:
        self.request_stop()

    def request_stop(self, *, parent_lost: bool = False) -> None:
        """Ask for a clean stop, once. Safe from any thread."""
        with self._lock:
            if self._requested:
                return
            self._requested = True
            self.parent_lost = parent_lost
        self._deadline = threading.Timer(_SHUTDOWN_DEADLINE_SECONDS, self._force_exit)
        self._deadline.daemon = True
        self._deadline.start()
        if self._loop is not None:
            with suppress(RuntimeError):  # the loop has already closed
                # Of its own: a signal arrives in the middle of any job, and what is
                # called here would otherwise be logged with that job's IDs.
                self._loop.call_soon_threadsafe(self._stop_on_loop, context=Context())

    def _stop_on_loop(self) -> None:
        # Read here, on the loop: another thread could miss a task just being made.
        if self._client is not None:
            self._client.request_shutdown()
        self._cancel_task()

    def _cancel_task(self) -> None:
        # Once: a second cancel would interrupt the cleanup that the first began.
        task, self._task = self._task, None
        if task is not None:
            task.cancel()

    def console_event(self, event: int) -> bool:
        """For a window close, sign-out or shutdown. True means handled.

        Windows ends the process once this returns, so it waits for cleanup.
        """
        if event not in (_CTRL_CLOSE_EVENT, _CTRL_LOGOFF_EVENT, _CTRL_SHUTDOWN_EVENT):
            return False  # the signal handlers have Ctrl+C and Ctrl+Break
        if event == _CTRL_LOGOFF_EVENT and _in_session_0():
            return True  # someone else's sign-out: a service stays
        self._console_event_held = True
        self.request_stop()
        # Its own limit: an earlier stop may still have the longer one running.
        if self._finished.wait(_CONSOLE_DEADLINE_SECONDS):
            time.sleep(_CONSOLE_EXIT_SECONDS)
        else:
            self._force_exit()
        return True

    def stop_with_parent(self) -> None:
        """Stop when the process that started this one dies. Windows only.

        A service wrapper that is killed would otherwise leave this worker
        running beside the one that replaces it.
        """
        if sys.platform != "win32":
            return
        parent = os.getppid()
        kernel32 = _kernel32()
        # SYNCHRONIZE. The handle, unlike the ID, cannot come to mean another process.
        handle = kernel32.OpenProcess(0x00100000, False, parent)
        if not handle:
            error = ctypes.get_last_error()
            if error != 87:  # ERROR_INVALID_PARAMETER: there is no such process
                reason = ctypes.FormatError(error)
                raise OSError(f"cannot watch parent process {parent}: {reason}")
        else:
            with suppress(psutil.Error):
                # A process made after this one has only taken the parent's ID.
                if (
                    psutil.Process(parent).create_time()
                    > psutil.Process().create_time()
                ):
                    kernel32.CloseHandle(handle)
                    handle = None
        if not handle:
            self._parent_gone()
            return

        def watch() -> None:
            # 0 is WAIT_OBJECT_0 and 0xFFFFFFFF is INFINITE: returns when it ends.
            if kernel32.WaitForSingleObject(handle, 0xFFFFFFFF) == 0:
                self._parent_gone()

        threading.Thread(target=watch, name="parent-watch", daemon=True).start()

    def _parent_gone(self) -> None:
        # Before the deadline is running, so this must not block.
        _log_without_waiting(logging.WARNING, "the parent process has gone; stopping")
        self.request_stop(parent_lost=True)

    def _force_exit(self) -> None:
        # Something would not stop. 0 only for a stop that was asked for, with the
        # client no longer busy.
        _log_without_waiting(logging.ERROR, "shutdown deadline passed; exiting now")
        os._exit(0 if self._client_finished and not self.parent_lost else 1)

    async def until_stopped(self, work: Coroutine[Any, Any, None]) -> bool:
        """Run ``work``. False if a stop was requested before it finished: it is then
        cancelled, and nothing is left for the caller but to clean up."""
        self._loop = asyncio.get_running_loop()
        if self._requested:  # the signal arrived while starting up
            work.close()
            return False
        self._task = asyncio.ensure_future(work)
        try:
            await self._task
        except asyncio.CancelledError:
            if not self._requested:
                raise  # not ours
            return False
        except Exception as error:
            # The signal can reach what the work was using, such as a browser, and
            # fail the work before it is cancelled.
            if not self._requested:
                raise
            logging.getLogger(__name__).warning(
                "stopping; not treating this error as a failure: %s", error
            )
            return False
        finally:
            self._task = None
        return True

    async def run(
        self, client: WorkerClient, beside: Coroutine[Any, Any, None] | None = None
    ) -> None:
        """Run ``client``, and ``beside`` with it, which is cancelled with the stop."""
        self._loop = asyncio.get_running_loop()
        self._client = client
        task = None if beside is None else asyncio.create_task(beside)
        self._task = task
        try:
            if self._requested:  # the signal arrived while starting up
                self._stop_on_loop()
            await client.run()
        finally:
            self._cancel_task()  # unless the stop has done so
            if task is not None:
                await asyncio.wait({task}, timeout=_BESIDE_STOP_SECONDS)
        self._client_finished = True

    def restore(self) -> None:
        # First: a console event's handler is waiting for this.
        self._finished.set()
        # Removing it would block until it returns, and Windows ends the process
        # when it does: keep it, and leave by ourselves.
        if not self._console_event_held:
            self._remove_console_handler()
        self._stop_watching_session()  # does not wait for a call in progress
        if self._deadline is not None:
            self._deadline.cancel()
        for number, handler in self._previous.items():
            # None means a handler installed outside Python, which cannot be put back.
            signal.signal(number, signal.SIG_DFL if handler is None else handler)


def _exit_soon(code: int) -> None:
    """End the process with ``code`` if Python's own exit does not do so in time.

    That exit waits for a log line that a thread is still writing, which is for ever
    if standard error is a full pipe that nobody reads.
    """
    last_resort = threading.Timer(_EXIT_SECONDS, os._exit, (code,))
    last_resort.daemon = True
    last_resort.start()


def _tell_systemd_started() -> None:
    """For a unit of Type=notify: the worker has started, its startup check passed.

    Does nothing where systemd did not ask, as in a container.
    """
    address = os.environ.get("NOTIFY_SOCKET")
    if sys.platform == "win32" or not address:
        return
    if address.startswith("@"):  # a name in Linux's abstract namespace
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as systemd:
        systemd.sendto(b"READY=1", address)


def _write_ready_file() -> None:
    """For the Windows installer: the worker has started, its browser check passed.

    Does nothing unless BROWSERFLEET_READY_FILE names a file.
    """
    path = os.environ.get("BROWSERFLEET_READY_FILE")
    if not path:
        return
    # Moved into place, so that a reader never sees a part of the number.
    staging = Path(f"{path}.tmp")
    staging.write_text(str(os.getpid()), encoding="ascii")
    os.replace(staging, path)


_NO_DISPLAYS_TO_SHOW = (
    "BROWSERFLEET_VIEWER=1 has no effect: only a linux_headed worker that offers "
    '"headed" has displays to show'
)


def _on_windows() -> bool:
    return sys.platform == "win32"


async def _run(config_path: Path, shutdown: _Shutdown) -> None:
    config = load_config(config_path)
    set_worker_identity(config.worker_id, config.credential.get_secret_value())
    # Before anything is touched that a running worker with this ID uses.
    release = await _hold_worker_id(config.worker_id, shutdown)
    if release is None:
        return
    try:
        # Before anything can fail: they can hold passwords.
        CaptureFolders(config.worker_id).sweep()
        await _run_worker(config, shutdown)
    finally:
        release()


async def _hold_worker_id(
    worker_id: UUID, shutdown: _Shutdown
) -> Callable[[], None] | None:
    """How to let go of the ID, or None if the worker was told to stop meanwhile.

    Raises RuntimeError if another worker keeps it.
    """
    log = logging.getLogger(__name__)
    release: Callable[[], None] | None = None

    async def hold() -> None:
        nonlocal release
        end = time.monotonic() + _SAME_WORKER_SECONDS
        waiting = False
        while (release := hold_worker_id(worker_id)) is None:
            if time.monotonic() >= end:
                raise RuntimeError(
                    "a worker with this worker ID already runs on this machine, so "
                    "this one does not start: stop the other one first"
                )
            if not waiting:
                waiting = True
                log.warning(
                    "a worker with this worker ID already runs on this machine; "
                    "waiting up to %d seconds for it to end",
                    _SAME_WORKER_SECONDS,
                )
            await asyncio.sleep(_SAME_WORKER_POLL_SECONDS)

    try:
        await shutdown.until_stopped(hold())
    except OSError as error:
        log.warning(
            "starting without knowing whether this worker already runs here: %s", error
        )
        return lambda: None
    return release


async def _run_worker(config: WorkerConfig, shutdown: _Shutdown) -> None:
    log = logging.getLogger(__name__)
    # A folder of secrets that cannot be used stops the worker here, before it says
    # that it has started. ``ExecutionManager`` reads it again.
    load_secret_folder(os.environ)
    viewer = os.environ.get("BROWSERFLEET_VIEWER") == "1"
    if config.environment == "windows_native":
        if not _on_windows():
            raise RuntimeError('environment "windows_native" needs a Windows host')
        if viewer:
            log.warning(_NO_DISPLAYS_TO_SHOW)
        await _run_windows(config, shutdown)
        return
    if missing := missing_limits():
        log.warning(
            "this container has no %s limit: one job page can use up the machine. "
            "Start the worker with workers/docker/run.py, or pass --memory and "
            "--pids-limit to docker run",
            " and no ".join(missing),
        )
    if config.environment != "linux_headed":
        if viewer:
            log.warning(_NO_DISPLAYS_TO_SHOW)
        _tell_systemd_started()
        await shutdown.run(WorkerClient(config))
        return
    require_sandbox()  # also for one that offers only headless
    offers_headed = "headed" in config.capabilities.execution_modes
    if viewer and not offers_headed:
        log.warning(_NO_DISPLAYS_TO_SHOW)
    # Held until the worker ends, and taken before any display is made.
    lock = take_viewer_folder(VIEWER_FOLDER) if viewer and offers_headed else None
    try:
        environment = LinuxHeadedEnvironment(
            display_parent=None if lock is None else VIEWER_FOLDER
        )
        # Before the client exists, so that nothing is registered, and no job is
        # accepted, by a worker that cannot do what it offers.
        if offers_headed and not await _check_headed(config, environment, shutdown):
            return
        _tell_systemd_started()
        await shutdown.run(
            WorkerClient(config, execution_manager=ExecutionManager(environment))
        )
    finally:
        if lock is not None:
            os.close(lock)


async def _check_headed(
    config: WorkerConfig, environment: LinuxHeadedEnvironment, shutdown: _Shutdown
) -> bool:
    """False if the worker was told to stop meanwhile; raises if the check fails."""
    log = logging.getLogger(__name__)
    capabilities = config.capabilities
    warning = process_limit_warning(capabilities.max_concurrency, process_limit())
    if warning is not None:
        log.warning(warning)
    passed = await _startup_check(
        check_headed(environment, capabilities.browsers), environment, shutdown
    )
    if passed:
        log.info("headed browsers can be opened on a display")
    return passed


async def _startup_check(
    check: Coroutine[Any, Any, None],
    environment: BrowserEnvironment,
    shutdown: _Shutdown,
) -> bool:
    """Run ``check``; unless it passed, stop the runtime it started."""
    passed = False
    try:
        passed = await shutdown.until_stopped(check)
    finally:
        if not passed:
            try:
                async with asyncio.timeout(_ENVIRONMENT_STOP_SECONDS):
                    await environment.stop()
            except Exception as error:  # noqa: BLE001
                logging.getLogger(__name__).warning(
                    "the browser runtime did not stop cleanly: %r", error
                )
    return passed


async def _run_windows(config: WorkerConfig, shutdown: _Shutdown) -> None:
    if "headed" not in config.capabilities.execution_modes:
        await _run_on_windows(config, shutdown)
        return
    if read_desktop() == SERVICE_SESSION:
        raise RuntimeError(
            "a Windows service cannot run headed jobs, because its session has no "
            "desktop: run this worker as a signed-in user, or take 'headed' out of "
            "worker.json"
        )
    release = hold_headed_session()  # before any window, until the worker ends
    try:
        await _run_on_windows(config, shutdown)
    finally:
        release()


async def _run_on_windows(config: WorkerConfig, shutdown: _Shutdown) -> None:
    log = logging.getLogger(__name__)
    capabilities = config.capabilities
    modes = capabilities.execution_modes
    offers_headed = "headed" in modes
    environment = WindowsNativeEnvironment()
    if not offers_headed:
        environment.supports_headed = False
    headed_now = False

    # Before the client exists, as for a headed worker. No image guarantees that
    # the browser is installed here, or that this user can start its sandbox.
    async def check() -> None:
        nonlocal headed_now
        if "headless" in modes:
            await check_browsers(environment, capabilities.browsers)
        if offers_headed:
            headed_now = await _check_desktop(environment, capabilities.browsers)
        # Inside the check: if it cannot be written, the runtime is stopped too.
        _write_ready_file()

    if not await _startup_check(check(), environment, shutdown):
        return
    if "headless" in modes:
        log.info("sandboxed headless Chromium can be opened")
    client = WorkerClient(config, execution_manager=ExecutionManager(environment))
    if not offers_headed:
        await shutdown.run(client)
        return

    def offer(headed: bool) -> None:
        client.renew_registration(
            [mode for mode in modes if headed or mode != "headed"]
        )

    offer(headed_now)
    watch = HeadedWatch(
        offered=headed_now,
        browsers=capabilities.browsers,
        make_environment=WindowsNativeEnvironment,
        busy=lambda: client.active_jobs_count > 0,
        offer=offer,
    )
    await shutdown.run(client, watch.run())


async def _check_desktop(environment: BrowserEnvironment, browsers: list[str]) -> bool:
    """Whether headed jobs can be offered from the start.

    Without a usable desktop the worker starts all the same, and offers them once it
    has one: after a restart, the session may lock before the worker is up. Raises
    HeadedCheckError if the desktop is usable and a headed browser does not open.
    """
    log = logging.getLogger(__name__)
    desktop = read_desktop()
    if desktop.usable:
        try:
            await open_headed_browsers(environment, browsers)
        except HeadedCheckError:
            desktop = read_desktop()
            if desktop.usable:
                raise
        else:
            log.info("headed browsers can be opened on the desktop")
            return True
    log.warning("starting without headed jobs: %s", desktop.problem)
    return False


def main(argv: list[str] | None = None, *, own_process: bool = False) -> int:
    """Run until the server, a signal or a Windows console event stops the worker.

    ``own_process`` is for a caller that does nothing but exit with the result: the
    process then ends soon after this returns, whatever still holds its exit up.
    """

    args = _parser().parse_args(argv)
    log = logging.getLogger(__name__)
    try:
        configure_logging(getattr(logging, args.log_level))
    except ValueError as error:
        log.error("worker stopped: %s", stop_reason(error))
        return 1
    # At DEBUG, websockets logs the handshake headers, which carry the worker's
    # credential, and both ends of each message, which can carry a signed upload URL.
    logging.getLogger("websockets").setLevel(
        max(logging.INFO, logging.getLogger().getEffectiveLevel())
    )
    # ``__main__`` has done this already; here for another way in, and to say so.
    if removed := remove_debug_switches():
        log.warning(
            "ignoring the environment variable(s) %s: Playwright would write page "
            "addresses to this log",
            ", ".join(removed),
        )
    shutdown = _Shutdown()
    failed = True
    try:
        # Set by the Windows service definition only.
        if os.environ.get("BROWSERFLEET_STOP_WITH_PARENT") == "1":
            shutdown.stop_with_parent()
        asyncio.run(_run(args.config, shutdown))
        failed = False
    except (OSError, ValueError, RuntimeError) as error:
        reason = stop_reason(error)
        if reason is None:  # a library's, which may quote a setting: say where
            log.error("worker stopped: %s", type(error).__name__, exc_info=error)
        else:
            log.error("worker stopped: %s", reason or type(error).__name__)
    finally:
        shutdown.restore()
        # A failure to a service wrapper that is still there, which then restarts us:
        # a live parent can be judged gone, by a clock step. Exit 0 would stay stopped.
        code = 1 if failed or shutdown.parent_lost else 0
        if own_process:
            _exit_soon(code)
    return code


if __name__ == "__main__":
    raise SystemExit(main(own_process=True))
