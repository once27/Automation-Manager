"""Command-line entry point for the BrowserFleet worker connection agent."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import socket
import sys
import threading
from collections.abc import Coroutine
from contextlib import suppress
from pathlib import Path
from types import FrameType
from typing import Any

from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import WorkerClient
from browserfleet_worker.config import WorkerConfig, load_config
from browserfleet_worker.environments.base import BrowserEnvironment
from browserfleet_worker.environments.headed_check import (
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
from browserfleet_worker.environments.windows_native import (
    WindowsNativeEnvironment,
    check_browsers,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="browserfleet-worker")
    parser.add_argument(
        "--config", required=True, type=Path, help="provisioned worker JSON"
    )
    parser.add_argument(
        "--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR")
    )
    return parser


# Docker sends SIGKILL 10 seconds after SIGTERM, so leave before that.
_SHUTDOWN_DEADLINE_SECONDS = 8
# For stopping the browser runtime of a startup check that is given up. The client
# gives its own the same.
_ENVIRONMENT_STOP_SECONDS = 1


class _Shutdown:
    """Turns SIGTERM, SIGINT and Ctrl+Break into a clean client shutdown.

    ``signal.signal`` rather than ``loop.add_signal_handler``, which Windows
    does not have. As PID 1 in a container, an unhandled SIGTERM is ignored.
    """

    def __init__(self) -> None:
        self._requested = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: WorkerClient | None = None
        self._task: asyncio.Task[Any] | None = None
        self._deadline: threading.Timer | None = None
        self._client_finished = False
        numbers = [signal.SIGTERM, signal.SIGINT]
        if sys.platform == "win32":  # Ctrl+Break, which the console sends apart
            numbers.append(signal.SIGBREAK)
        self._previous = {
            number: signal.signal(number, self._handle) for number in numbers
        }

    def _handle(self, signum: int, frame: FrameType | None) -> None:
        if self._requested:
            return
        self._requested = True
        self._deadline = threading.Timer(_SHUTDOWN_DEADLINE_SECONDS, self._force_exit)
        self._deadline.daemon = True
        self._deadline.start()
        if self._loop is not None:
            with suppress(RuntimeError):  # the loop has already closed
                if self._client is not None:
                    self._loop.call_soon_threadsafe(self._client.request_shutdown)
                if self._task is not None:
                    self._loop.call_soon_threadsafe(self._task.cancel)

    def _force_exit(self) -> None:
        # Something would not stop. Non-zero only if the client was still busy.
        logging.getLogger(__name__).error("shutdown deadline passed; exiting now")
        os._exit(0 if self._client_finished else 1)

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

    async def run(self, client: WorkerClient) -> None:
        self._loop = asyncio.get_running_loop()
        self._client = client
        if self._requested:  # the signal arrived while starting up
            client.request_shutdown()
        await client.run()
        self._client_finished = True

    def restore(self) -> None:
        if self._deadline is not None:
            self._deadline.cancel()
        for number, handler in self._previous.items():
            # None means a handler installed outside Python, which cannot be put back.
            signal.signal(number, signal.SIG_DFL if handler is None else handler)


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


_NO_DISPLAYS_TO_SHOW = (
    "BROWSERFLEET_VIEWER=1 has no effect: only a linux_headed worker that offers "
    '"headed" has displays to show'
)


def _on_windows() -> bool:
    return sys.platform == "win32"


async def _run(config_path: Path, shutdown: _Shutdown) -> None:
    config = load_config(config_path)
    log = logging.getLogger(__name__)
    viewer = os.environ.get("BROWSERFLEET_VIEWER") == "1"
    if config.environment == "windows_native":
        if not _on_windows():
            raise RuntimeError('environment "windows_native" needs a Windows host')
        if viewer:
            log.warning(_NO_DISPLAYS_TO_SHOW)
        await _run_windows(config, shutdown)
        return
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
    environment = WindowsNativeEnvironment()
    # Before the client exists, as for a headed worker. No image guarantees that
    # the browser is installed here, or that this user can start its sandbox.
    check = check_browsers(environment, config.capabilities.browsers)
    if not await _startup_check(check, environment, shutdown):
        return
    logging.getLogger(__name__).info("sandboxed headless Chromium can be opened")
    await shutdown.run(
        WorkerClient(config, execution_manager=ExecutionManager(environment))
    )


def main(argv: list[str] | None = None) -> int:
    """Run until the server, SIGTERM, Ctrl+C or Ctrl+Break asks the worker to stop."""

    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(levelname)s %(name)s: %(message)s",
    )
    # At DEBUG, websockets logs the handshake headers, which carry the worker's
    # credential, and both ends of each message, which can carry a signed upload URL.
    logging.getLogger("websockets").setLevel(
        max(logging.INFO, logging.getLogger().getEffectiveLevel())
    )
    shutdown = _Shutdown()
    try:
        asyncio.run(_run(args.config, shutdown))
    except (OSError, ValueError, RuntimeError) as error:
        logging.getLogger(__name__).error("worker stopped: %s", error)
        return 1
    finally:
        shutdown.restore()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
