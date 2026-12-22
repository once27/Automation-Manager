# pyright: reportPrivateUsage=false
"""Nothing that the worker started is left behind, and a driver that hangs at its
start, or dies later, is not for good.

The driver is the real one, and the hung one a real process. The tests that need a
browser are skipped without Chromium (``pnpm run browsers:install``).
"""

from __future__ import annotations

import asyncio
import ctypes
import gc
import os
import signal
import sys
from asyncio.subprocess import Process
from collections.abc import Generator
from contextlib import contextmanager, suppress
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.environments import docker_linux
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.workflows.registry import WorkflowRegistry
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright
from test_concurrent_jobs import Immediate, until
from test_execution import (
    FakeBrowser,
    FakeBrowserContext,
    FakePage,
    dispatch_payload_for,
)


class Drivers:
    """Every driver process started; those asked to hang never say a word."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, hung: int = 0) -> None:
        self.processes: list[Process] = []
        create = asyncio.create_subprocess_exec

        async def start(*command: Any, **options: Any) -> Process:
            if len(self.processes) < hung:
                command = (sys.executable, "-c", "import time; time.sleep(60)")
            process = await create(*command, **options)
            self.processes.append(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", start)

    def running(self) -> int:
        return sum(process.returncode is None for process in self.processes)


class NoBrowser(DockerLinuxEnvironment):
    """The real driver, without needing Chromium."""

    async def launch_browser(self, *args: Any, **options: Any) -> Any:
        assert self._playwright is not None
        return FakeBrowser(FakeBrowserContext(FakePage()))

    async def create_context(self, browser: Any, options: Any = None) -> Any:
        return browser.context


def manager_for(environment: DockerLinuxEnvironment) -> ExecutionManager:
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", Immediate())
    return ExecutionManager(environment, registry)


@pytest.mark.parametrize("ended_by", ["deadline", "cancel"])
def test_a_hung_first_driver_start_does_not_stop_later_jobs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, ended_by: str
) -> None:
    usual_limit = docker_linux._DRIVER_START_SECONDS
    monkeypatch.setattr(docker_linux, "_DRIVER_START_SECONDS", 2)

    async def main() -> None:
        drivers = Drivers(monkeypatch, hung=1)
        manager = manager_for(NoBrowser())
        cancel = asyncio.Event()
        if ended_by == "cancel":
            asyncio.get_running_loop().call_later(0.5, cancel.set)
        loop = asyncio.get_running_loop()
        began = loop.time()
        first = await manager.execute_job(
            dispatch_payload_for(timeout_seconds=1), cancel=cancel
        )
        assert loop.time() - began < 1.5  # on time, whatever the start's own limit
        assert first.error_code == (
            "JOB_TIMEOUT" if ended_by == "deadline" else "JOB_CANCELLED"
        )
        async with asyncio.timeout(5):
            await until(lambda: len(drivers.processes) == 1 and not drivers.running())
        # The short limit is for the hung start. A healthy one can take longer than
        # that on a loaded machine.
        monkeypatch.setattr(docker_linux, "_DRIVER_START_SECONDS", usual_limit)
        later = await manager.execute_job(dispatch_payload_for(timeout_seconds=10))
        assert (later.success, later.error_code) == (True, None)
        assert len(drivers.processes) == 2
        await manager.close()
        assert drivers.running() == 0

    asyncio.run(main())

    assert [r.getMessage() for r in caplog.records if r.name == "asyncio"] == []


def test_a_hung_start_that_ends_after_the_wait_for_it_logs_no_unread_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The killed driver's start ends in an error, maybe later than the wait for it.

    On a loaded machine it does; the wait is made too short to be sure of it here.
    The limit changes while the driver is being killed (as the other test does, once
    the hung driver is gone): the message names the one the start had.
    """
    monkeypatch.setattr(docker_linux, "_DRIVER_START_SECONDS", 1)
    monkeypatch.setattr(docker_linux, "_DRIVER_KILL_SECONDS", 0.0001)
    kill_driver = docker_linux._kill_driver

    async def changing_the_limit(client: Any) -> None:
        monkeypatch.setattr(docker_linux, "_DRIVER_START_SECONDS", 30)
        await kill_driver(client)

    monkeypatch.setattr(docker_linux, "_kill_driver", changing_the_limit)

    async def main() -> None:
        drivers = Drivers(monkeypatch, hung=1)
        environment = NoBrowser()
        with pytest.raises(RuntimeError) as raised:
            await environment.start()
        assert str(raised.value) == "the browser driver did not start in 1 seconds"
        await asyncio.sleep(1)  # for the start to end
        assert (len(drivers.processes), drivers.running()) == (1, 0)

    asyncio.run(main())
    gc.collect()  # when asyncio logs an error that nobody read

    assert [r.getMessage() for r in caplog.records if r.name == "asyncio"] == []


def test_jobs_waiting_for_a_hung_start_fail_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not one after the other, each waiting out the limit again."""
    monkeypatch.setattr(docker_linux, "_DRIVER_START_SECONDS", 1, raising=False)

    async def main() -> None:
        drivers = Drivers(monkeypatch, hung=99)
        manager = manager_for(NoBrowser())
        async with asyncio.timeout(3):
            results = await asyncio.gather(
                *(manager.execute_job(dispatch_payload_for()) for _ in range(4))
            )
        assert {r.error_code for r in results} == {"EXECUTION_ERROR"}
        assert "did not start" in (results[0].error_message or "")
        assert (len(drivers.processes), drivers.running()) == (1, 0)

    asyncio.run(main())


@pytest.mark.parametrize("hung", [0, 1], ids=["healthy", "hung"])
def test_stopping_during_the_first_start_leaves_no_driver(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, hung: int
) -> None:
    async def main() -> None:
        drivers = Drivers(monkeypatch, hung=hung)
        manager = manager_for(NoBrowser())
        shutdown = asyncio.Event()
        job = asyncio.create_task(
            manager.execute_job(dispatch_payload_for(), shutdown=shutdown)
        )
        await until(lambda: len(drivers.processes) == 1)
        shutdown.set()
        assert (await job).error_code == "WORKER_SHUTDOWN"
        async with asyncio.timeout(1):  # what the worker allows
            await manager.close()
        assert drivers.running() == 0

    asyncio.run(main())

    assert [r.getMessage() for r in caplog.records if r.name == "asyncio"] == []


def test_cancelling_during_a_healthy_first_start_leaves_no_extra_driver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def main() -> None:
        drivers = Drivers(monkeypatch)
        manager = manager_for(NoBrowser())
        for _ in range(3):
            cancel = asyncio.Event()
            job = asyncio.create_task(
                manager.execute_job(dispatch_payload_for(), cancel=cancel)
            )
            await until(lambda: len(drivers.processes) == 1)
            cancel.set()
            await job
        assert (await manager.execute_job(dispatch_payload_for())).success
        assert len(drivers.processes) == 1
        await manager.close()
        assert drivers.running() == 0

    asyncio.run(main())


class Stuck:
    """A workflow that waits on the browser until the driver goes."""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        self.started.set()
        await page.evaluate("new Promise(() => {})")
        return {}


@pytest.mark.parametrize("running", [True, False], ids=["during-a-job", "idle"])
def test_a_driver_that_dies_is_replaced(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, running: bool
) -> None:
    async def main() -> None:
        await _require_chromium()
        drivers = Drivers(monkeypatch)
        environment = DockerLinuxEnvironment()
        manager = manager_for(environment)
        stuck = Stuck()
        manager._registry.register("stuck", "1.0.0", stuck)
        try:
            assert (await manager.execute_job(dispatch_payload_for())).success
            assert environment._client is not None
            gone = environment._client._close_promise
            job = None
            if running:
                job = asyncio.create_task(
                    manager.execute_job(dispatch_payload_for("stuck"))
                )
                await stuck.started.wait()
            drivers.processes[0].kill()  # the one this test started
            async with asyncio.timeout(5):
                if job is not None:
                    assert (await job).error_code == "EXECUTION_ERROR"
                await asyncio.shield(gone)  # the client has seen it go

            later = await asyncio.gather(
                *(manager.execute_job(dispatch_payload_for()) for _ in range(2))
            )
            assert [(r.success, r.error_message) for r in later] == [(True, None)] * 2
            assert (len(drivers.processes), drivers.running()) == (2, 1)
        finally:
            async with asyncio.timeout(10):
                await manager.close()
        assert drivers.running() == 0

    asyncio.run(main())
    gc.collect()  # when asyncio logs an error that nobody read

    assert [r.getMessage() for r in caplog.records if r.name == "asyncio"] == []
    assert "the browser driver has stopped" in caplog.text


def test_stopping_after_the_driver_died_logs_no_unread_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def main() -> None:
        drivers = Drivers(monkeypatch)
        environment = DockerLinuxEnvironment()
        await environment.start()
        assert environment._client is not None
        drivers.processes[0].kill()
        async with asyncio.timeout(5):
            await asyncio.shield(environment._client._close_promise)
            await environment.stop()
        assert (len(drivers.processes), drivers.running()) == (1, 0)

    asyncio.run(main())
    gc.collect()

    assert [r.getMessage() for r in caplog.records if r.name == "asyncio"] == []


@pytest.mark.parametrize("name", ["chromium", "firefox", "webkit"])
def test_each_launch_has_its_own_time_limit(name: str) -> None:
    """Not Playwright's three minutes."""
    options: dict[str, Any] = {}

    class Engine:
        async def launch(self, **given: Any) -> None:
            options.update(given)

    environment = DockerLinuxEnvironment()
    environment._playwright = cast(Any, SimpleNamespace(**{name: Engine()}))

    asyncio.run(environment.launch_browser(name))

    assert options["timeout"] == 30_000  # milliseconds


def test_the_driver_ends_a_launch_that_runs_over_its_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a limit no browser can start within."""
    monkeypatch.setattr(docker_linux, "_LAUNCH_SECONDS", 0.001, raising=False)

    async def main() -> None:
        await _require_chromium()
        environment = DockerLinuxEnvironment()
        try:
            with pytest.raises(PlaywrightTimeoutError):
                await environment.launch_browser()
        finally:
            await environment.stop()

    asyncio.run(main())


async def _require_chromium() -> None:
    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("run `pnpm run browsers:install` to run this test")


@contextmanager
def suspended(pid: int) -> Generator[None]:
    """Keep a process from running; resumed on the way out, if it is still there."""
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll")
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        ntdll.NtSuspendProcess.argtypes = [wintypes.HANDLE]
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x0800, False, pid)  # PROCESS_SUSPEND_RESUME
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            assert ntdll.NtSuspendProcess(handle) == 0
            yield
        finally:
            ntdll.NtResumeProcess(handle)  # an error, ignored, if it has ended
            kernel32.CloseHandle(handle)
    else:
        os.kill(pid, signal.SIGSTOP)
        try:
            yield
        finally:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGCONT)


async def _browser_pid(browser: Any) -> int:
    """The id of the browser's main process, as the browser itself reports it."""
    session = await browser.new_browser_cdp_session()
    info = await session.send("SystemInfo.getProcessInfo")
    return next(p["id"] for p in info["processInfo"] if p["type"] == "browser")


def _state_and_parent(pid: int) -> tuple[str, int]:
    fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    return fields[0], int(fields[1])


def test_killing_one_browser_leaves_the_others_and_the_driver() -> None:
    """The one killed is suspended, so it cannot close: only a kill can end it.

    Uses calls internal to Playwright: fails if an upgrade changes them, or turns
    the kill into a normal close.
    """

    async def main() -> None:
        await _require_chromium()
        environment = DockerLinuxEnvironment()
        await environment.start()
        try:
            hung = await environment.launch_browser()
            other = await environment.launch_browser()
            page = await (await environment.create_context(other)).new_page()
            pid = await _browser_pid(hung)
            if sys.platform == "linux":  # ours to suspend: our driver started it
                assert environment._client is not None
                driver = environment._client._transport._proc
                assert _state_and_parent(pid)[1] == driver.pid

            with suspended(pid):
                if sys.platform == "linux":
                    async with asyncio.timeout(5):
                        await until(lambda: _state_and_parent(pid)[0] == "T")
                async with asyncio.timeout(10):
                    await environment.kill_browser(hung)
                    assert not hung.is_connected()
                    await environment.kill_browser(hung)  # already gone: not an error

            await page.goto("data:text/html,<title>still here</title>")
            assert await page.title() == "still here"
            await environment.close_browser(await environment.launch_browser())
            await environment.close_browser(other)
        finally:
            async with asyncio.timeout(10):
                await environment.stop()  # also ends any browser still open

    asyncio.run(main())
