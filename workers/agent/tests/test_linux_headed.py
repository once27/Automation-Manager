# pyright: reportPrivateUsage=false
"""Each headed job draws on a display of its own, and nothing of it is left behind.

The display is a real Xvfb and the browser a real Chromium, so most of these tests
run only on Linux. There, with ``CI=true``, a missing Xvfb or Chromium is a failure.
"""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import signal
import socket
import struct
import sys
import tempfile
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from browserfleet_worker.agent import execution_manager
from browserfleet_worker.agent.execution_manager import (
    ExecutionManager,
    ExecutionResult,
)
from browserfleet_worker.client import _BROWSER_STOP_TIMEOUT_SECONDS
from browserfleet_worker.environments import display as display_module
from browserfleet_worker.environments import docker_linux, linux_headed
from browserfleet_worker.environments.display import DisplayError, VirtualDisplay
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.environments.headed_check import (
    HeadedCheckError,
    check_headed,
)
from browserfleet_worker.environments.linux_headed import LinuxHeadedEnvironment
from browserfleet_worker.protocol import JobDispatchPayload
from browserfleet_worker.workflows.registry import WorkflowRegistry
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright
from test_browser_processes import suspended
from test_concurrent_jobs import Immediate, until
from test_execution import dispatch_payload_for
from test_headed_startup import _command, _config  # pyright: ignore[reportPrivateUsage]


def _unavailable(what: str) -> None:
    # CI also runs these files on Windows, where they can only be skipped.
    if os.environ.get("CI") == "true" and sys.platform == "linux":
        pytest.fail(f"{what}: CI must run these tests, not skip them")
    pytest.skip(what)


@pytest.fixture
def linux() -> None:
    if sys.platform != "linux":
        _unavailable("needs Linux")


@pytest.fixture
def xvfb(linux: None) -> None:
    if shutil.which("Xvfb") is None:
        _unavailable("Xvfb is not installed")


@pytest.fixture
def chromium(xvfb: None) -> None:
    async def installed() -> bool:
        async with async_playwright() as playwright:
            return Path(playwright.chromium.executable_path).exists()

    if not asyncio.run(installed()):
        _unavailable("Chromium is not installed (`pnpm run browsers:install`)")


def _processes() -> dict[int, tuple[str, int, str]]:
    """State, parent and start time of every process, without the zombies."""
    found: dict[int, tuple[str, int, str]] = {}
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = path.read_text().rpartition(")")[2].split()
        except OSError:
            continue  # it has just ended
        if fields[0] != "Z":  # ended; the container's init reaps it
            found[int(path.parent.name)] = (fields[0], int(fields[1]), fields[19])
    return found


class Displays:
    """Every display that was started, and every process seen below this one."""

    def __init__(self) -> None:
        self.all: list[VirtualDisplay] = []
        self._seen: dict[int, tuple[str, str]] = {}  # start time, command

    def note(self) -> None:
        """Remember the processes that run now, to look for them afterwards."""
        processes = _processes()
        for pid, (_, parent, started) in processes.items():
            while parent in processes and parent != os.getpid():
                parent = processes[parent][1]
            if parent == os.getpid():
                try:
                    command = Path(f"/proc/{pid}/cmdline").read_bytes()[:90]
                except OSError:
                    continue
                self._seen[pid] = (started, command.decode(errors="replace"))

    def left(self, *, except_pid: int | None = None) -> list[str]:
        """The processes and folders that outlived what they were started for."""
        now = _processes()
        processes = [
            f"{pid} {command}"
            for pid, (started, command) in self._seen.items()
            if pid != except_pid and pid in now and now[pid][2] == started
        ]
        return processes + self.running()

    def running(self) -> list[str]:
        """The displays that still run, or left their folder."""
        displays = [
            f"display {display.name}"
            for display in self.all
            if display._process is not None and display._process.returncode is None
        ]
        temporary = Path(tempfile.gettempdir())  # and a viewer folder under it
        folders = temporary.glob("**/browserfleet-display-*")
        return displays + [str(folder) for folder in folders]

    async def all_gone(self, worker: LinuxHeadedEnvironment | None = None) -> None:
        """Nothing is left, except the driver of a ``worker`` that goes on."""
        driver = None
        if worker is not None:
            assert worker._client is not None
            driver = worker._client._transport._proc.pid
        try:
            async with asyncio.timeout(5):
                await until(lambda: not self.left(except_pid=driver))
                if worker is not None:  # nor does the worker still hold any
                    await until(lambda: not worker._displays)
                    assert not worker._display_of
        except TimeoutError:
            left = self.left(except_pid=driver)
            raise AssertionError(f"left behind: {left}") from None


@pytest.fixture
def displays(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Displays:
    recorded = Displays()

    class Recorded(VirtualDisplay):
        def __init__(self, **options: Any) -> None:
            super().__init__(**options)
            recorded.all.append(self)

    monkeypatch.setattr(linux_headed, "VirtualDisplay", Recorded)
    # A folder of its own, so that tests running beside this one are not counted.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return recorded


class Work:
    """A workflow made from a function."""

    def __init__(self, run: Callable[[Any], Awaitable[dict[str, Any]]]) -> None:
        self._run = run

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        return await self._run(page)


class Busy:
    """A workflow that waits on its browser until something ends it."""

    def __init__(self) -> None:
        self.started = 0

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        self.started += 1
        await page.evaluate("new Promise(() => {})")
        return {}


def headed(
    workflow: str = "immediate", screenshots: str = "never", timeout_seconds: int = 30
) -> JobDispatchPayload:
    job = dispatch_payload_for(workflow, timeout_seconds=timeout_seconds)
    return job.model_copy(
        update={
            "execution": job.execution.model_copy(update={"mode": "headed"}),
            "artifact_policy": job.artifact_policy.model_copy(
                update={"screenshots": screenshots}
            ),
        }
    )


@asynccontextmanager
async def running(
    environment: LinuxHeadedEnvironment, **workflows: Any
) -> AsyncGenerator[ExecutionManager]:
    registry = WorkflowRegistry()
    for name, workflow in {"immediate": Immediate(), **workflows}.items():
        registry.register(name, "1.0.0", workflow)
    manager = ExecutionManager(environment, registry)
    try:
        yield manager
    finally:
        async with asyncio.timeout(10):
            await manager.close()


def outcome(result: ExecutionResult) -> tuple[bool, str | None, str | None]:
    return result.success, result.error_code, result.error_message


SUCCEEDED = (True, None, None)


# What the browser is given. These tests need neither Linux nor a browser.


def _recording_engine(environment: DockerLinuxEnvironment, name: str) -> dict[str, Any]:
    options: dict[str, Any] = {}

    class Engine:
        async def launch(self, **given: Any) -> object:
            options.update(given)
            return object()

    environment._playwright = cast(Any, SimpleNamespace(**{name: Engine()}))
    return options


@pytest.mark.parametrize(
    "environment", [DockerLinuxEnvironment, LinuxHeadedEnvironment]
)
@pytest.mark.parametrize("name", ["chromium", "firefox", "webkit"])
def test_a_headless_launch_is_what_it_was(
    monkeypatch: pytest.MonkeyPatch,
    environment: type[DockerLinuxEnvironment],
    name: str,
) -> None:
    """No display, and nothing new in what the browser is started with."""
    monkeypatch.setenv("BROWSERFLEET_CHROMIUM_SANDBOX", "1")
    monkeypatch.setattr(linux_headed, "VirtualDisplay", None)  # not to be used
    adapter = environment()
    options = _recording_engine(adapter, name)

    asyncio.run(adapter.launch_browser(name))

    expected: dict[str, Any] = {"headless": True, "timeout": 30_000}
    if name == "chromium":
        expected |= {"args": ["--disable-dev-shm-usage"], "chromium_sandbox": True}
    assert options == expected


@pytest.mark.parametrize("name", ["chromium", "firefox", "webkit"])
def test_a_headed_browser_is_given_only_its_own_display(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Also on a host with a desktop, X11 or Wayland, that others can see."""

    class Ready(VirtualDisplay):
        async def start(self) -> None:
            self.name, self._folder = ":7", Path("private")

    monkeypatch.setattr(linux_headed, "VirtualDisplay", Ready)
    monkeypatch.setenv("BROWSERFLEET_CHROMIUM_SANDBOX", "1")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("XAUTHORITY", "desktop")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setenv("KEPT", "yes")
    adapter = LinuxHeadedEnvironment()
    options = _recording_engine(adapter, name)

    asyncio.run(adapter.launch_browser(name, headless=False))

    assert options["headless"] is False
    if name == "chromium":
        assert options["chromium_sandbox"] is True
        assert "--no-sandbox" not in options["args"]
    given = options["env"]
    assert given["DISPLAY"] == ":7"
    assert given["XAUTHORITY"] == str(Path("private") / "cookie")
    assert given["KEPT"] == "yes"  # Playwright replaces the environment with this one
    assert "WAYLAND_DISPLAY" not in given
    assert given["XDG_SESSION_TYPE"] == "x11"


# The display itself.


def _knock(display: str, cookie: bytes, *, abstract: bool) -> tuple[int, socket.socket]:
    """Open an X11 connection; the answer is 1 if it was let in, 0 if refused."""
    assert sys.platform != "win32"
    name = b"MIT-MAGIC-COOKIE-1" if cookie else b""
    padded = [part + bytes(-len(part) % 4) for part in (name, cookie)]
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(5)
    client.connect(("\0" if abstract else "") + f"/tmp/.X11-unix/X{display[1:]}")
    client.sendall(
        struct.pack("<BxHHHHxx", ord("l"), 11, 0, len(name), len(cookie))
        + b"".join(padded)
    )
    return client.recv(1)[0], client


def _cookie(display: VirtualDisplay) -> bytes:
    return Path(display.browser_environment()["XAUTHORITY"]).read_bytes()[-16:]


def test_display_refuses_a_client_without_its_cookie(
    xvfb: None, displays: Displays
) -> None:
    async def main() -> None:
        display, other = VirtualDisplay(), VirtualDisplay()
        displays.all += [display, other]
        try:
            await asyncio.gather(display.start(), other.start())
            assert display.name != other.name
            sockets = [True]
            if Path(f"/tmp/.X11-unix/X{display.name[1:]}").exists():
                sockets.append(False)  # some hosts have no folder for it
            for abstract in sockets:
                for cookie, answer in (
                    (_cookie(display), 1),
                    (b"", 0),
                    (bytes(16), 0),
                    (_cookie(other), 0),
                ):
                    got, client = _knock(display.name, cookie, abstract=abstract)
                    client.close()
                    assert got == answer

            with socket.socket() as network:
                port = 6000 + int(display.name[1:])
                assert network.connect_ex(("127.0.0.1", port)) == errno.ECONNREFUSED

            assert sys.platform != "win32"
            assert display._process is not None and display._folder is not None
            pid = display._process.pid
            command = Path(f"/proc/{pid}/cmdline").read_bytes()
            assert b"-fbdir" not in command  # it would write the screen to disk
            assert os.getsid(pid) == pid  # Ctrl+C in a terminal does not reach it
            assert display._folder.stat().st_mode & 0o777 == 0o700
            cookie_file = Path(display.browser_environment()["XAUTHORITY"])
            assert cookie_file.stat().st_mode & 0o777 == 0o600
        finally:
            await asyncio.gather(display.stop(), other.stop())
        await displays.all_gone()

    asyncio.run(main())


def test_display_ends_by_itself_only_when_its_clients_stay_away(
    monkeypatch: pytest.MonkeyPatch, xvfb: None, displays: Displays
) -> None:
    """A browser may connect twice while starting; a killed worker never returns."""
    monkeypatch.setattr(display_module, "_ABANDONED_SECONDS", 1)

    async def main() -> None:
        display = VirtualDisplay()
        displays.all.append(display)
        try:
            await display.start()
            assert display._process is not None
            answer, client = _knock(display.name, _cookie(display), abstract=True)
            assert answer == 1
            client.close()
            await asyncio.sleep(0.3)
            answer, client = _knock(display.name, _cookie(display), abstract=True)
            assert answer == 1
            await asyncio.sleep(1.5)
            assert display._process.returncode is None
            client.close()
            async with asyncio.timeout(4):
                assert await display._process.wait() == 0
        finally:
            await display.stop()
        await displays.all_gone()

    asyncio.run(main())


def _put_first_in_path(
    monkeypatch: pytest.MonkeyPatch, folder: Path, script: str
) -> None:
    """Have ``script`` run in place of Xvfb."""
    folder.mkdir()
    fake = folder / "Xvfb"
    fake.write_text(script)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")


@pytest.mark.parametrize("how", ["missing", "exits at once", "never reports"])
def test_display_that_does_not_start(
    monkeypatch: pytest.MonkeyPatch,
    linux: None,
    displays: Displays,
    tmp_path: Path,
    how: str,
) -> None:
    assert display_module._START_SECONDS <= 10
    monkeypatch.setattr(display_module, "_START_SECONDS", 1)
    pid_file = tmp_path / "pid"
    if how == "missing":
        monkeypatch.setenv("PATH", str(tmp_path))
    else:
        does = "exec sleep 60" if "never" in how else "echo no such screen >&2; exit 3"
        _put_first_in_path(
            monkeypatch, tmp_path / "bin", f"#!/bin/sh\necho $$ >{pid_file}\n{does}\n"
        )

    async def main() -> None:
        environment = LinuxHeadedEnvironment()
        launched = _recording_engine(environment, "chromium")
        loop = asyncio.get_running_loop()
        began = loop.time()
        with pytest.raises(DisplayError) as failure:
            await environment.launch_browser(headless=False)
        assert loop.time() - began < 2
        assert {
            "missing": "'Xvfb'",
            "exits at once": "no such screen",
            "never reports": "did not start in 1 seconds",
        }[how] in str(failure.value)
        assert launched == {}
        assert not environment._displays
        if how != "missing":
            assert int(pid_file.read_text()) not in _processes()
        await displays.all_gone()

    asyncio.run(main())


def test_stopping_before_the_display_has_a_process(
    monkeypatch: pytest.MonkeyPatch, linux: None, displays: Displays, tmp_path: Path
) -> None:
    """The stop finds nothing to end, so the start has to notice it."""
    _put_first_in_path(monkeypatch, tmp_path / "bin", "#!/bin/sh\nexec sleep 60\n")

    async def main() -> None:
        environment = LinuxHeadedEnvironment()
        launched = _recording_engine(environment, "chromium")
        launch = asyncio.create_task(environment.launch_browser(headless=False))
        while not environment._displays:
            await asyncio.sleep(0)
        assert displays.all[0]._process is None
        await environment.stop()
        async with asyncio.timeout(2):
            with pytest.raises(DisplayError, match="was stopped"):
                await launch
        assert launched == {}
        assert displays.all[0]._process is not None
        await displays.all_gone()

    asyncio.run(main())


# Jobs, in a real browser.

COLOR = "12a4e8"
COLOR_IN_MEMORY = bytes.fromhex("e8a412")  # blue first


def _painted(display: VirtualDisplay) -> int:
    """How many pixels of the display's own memory have the page's color."""
    assert display.framebuffer is not None
    return display.framebuffer.read_bytes().count(COLOR_IN_MEMORY)


def test_headed_job_runs_on_its_own_display(chromium: None, displays: Displays) -> None:
    """Read from the display: a headless browser takes the same screenshot."""

    async def main() -> None:
        async def paint(page: Any) -> dict[str, Any]:
            [display] = displays.all
            assert _painted(display) == 0
            await page.goto(f"data:text/html,<body style='background:%23{COLOR}'>")
            async with asyncio.timeout(10):
                await until(lambda: _painted(display) > 500_000)
            displays.note()
            return {}

        environment = LinuxHeadedEnvironment(framebuffer_in_file=True)
        async with running(environment, paint=Work(paint)) as manager:
            result = await manager.execute_job(headed("paint", screenshots="always"))
            assert outcome(result) == SUCCEEDED
            assert (result.screenshot or b"").startswith(b"\x89PNG")
            await displays.all_gone(environment)
        await displays.all_gone()

    asyncio.run(main())


def test_jobs_do_not_share_a_clipboard(chromium: None, displays: Displays) -> None:
    async def answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
            b"Connection: close\r\n\r\n<input autofocus>"
        )
        await writer.drain()
        writer.close()

    async def main() -> None:
        # The clipboard is open to a page from localhost, not to a data: URL.
        server = await asyncio.start_server(answer, "127.0.0.1", 0)
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
        environment = LinuxHeadedEnvironment()
        read = "navigator.clipboard.readText()"
        try:
            browsers = await asyncio.gather(
                *(environment.launch_browser(headless=False) for _ in range(2))
            )
            allowed = {"permissions": ["clipboard-read", "clipboard-write"]}
            pages: list[Any] = []
            for browser in browsers:
                context = await environment.create_context(browser, allowed)
                pages.append(await context.new_page())
                await pages[-1].goto(url)
            one, other = pages
            await one.evaluate("navigator.clipboard.writeText('secret-of-one')")
            assert await one.evaluate(read) == "secret-of-one"
            assert await other.evaluate(read) == ""
            await other.click("input")
            await other.keyboard.press("Control+V")
            await asyncio.sleep(0.3)
            assert await other.input_value("input") == ""
            assert len({display.name for display in displays.all}) == 2
            displays.note()
            for browser in browsers:
                await environment.close_browser(browser)
            await displays.all_gone(environment)
        finally:
            server.close()
            await environment.stop()
        await displays.all_gone()

    asyncio.run(main())


def test_failed_launch_stops_its_display(
    monkeypatch: pytest.MonkeyPatch, chromium: None, displays: Displays
) -> None:
    monkeypatch.setattr(docker_linux, "_LAUNCH_SECONDS", 0.001)

    async def main() -> None:
        environment = LinuxHeadedEnvironment()
        try:
            with pytest.raises(PlaywrightTimeoutError):
                await environment.launch_browser(headless=False)
            with pytest.raises(ValueError, match="unsupported browser"):
                await environment.launch_browser("netscape", headless=False)
            assert [bool(display.name) for display in displays.all] == [True, True]
            assert displays.left() == []
            assert not environment._displays
        finally:
            await environment.stop()

    asyncio.run(main())


class Announcing(LinuxHeadedEnvironment):
    """Says when a browser's launch begins, which is once its display has started."""

    def __init__(self) -> None:
        super().__init__()
        self.launching = asyncio.Event()

    async def _launch(self, *args: Any, **options: Any) -> Any:
        self.launching.set()
        return await super()._launch(*args, **options)


@pytest.mark.parametrize("by", ["cancel", "deadline", "shutdown"])
@pytest.mark.parametrize("during", ["display", "browser"])
def test_interrupted_launch_leaves_nothing(
    monkeypatch: pytest.MonkeyPatch,
    chromium: None,
    displays: Displays,
    tmp_path: Path,
    during: str,
    by: str,
) -> None:
    if during == "display" or by == "deadline":
        # The real one, only later: a deadline is whole seconds, and at least one.
        delay = 1.5 if during == "display" else 0.8
        _put_first_in_path(
            monkeypatch,
            tmp_path / "bin",
            f"#!{sys.executable}\nimport os, sys, time\ntime.sleep({delay})\n"
            f"os.execv({shutil.which('Xvfb')!r}, sys.argv)\n",
        )

    async def main() -> None:
        environment = Announcing()
        request = asyncio.Event()
        requests: dict[str, Any] = {} if by == "deadline" else {by: request}
        loop = asyncio.get_running_loop()
        async with running(environment) as manager:
            await environment.start()  # so that it takes none of the deadline
            job = asyncio.create_task(
                manager.execute_job(
                    headed(timeout_seconds=1 if by == "deadline" else 30), **requests
                )
            )
            async with asyncio.timeout(5):
                if during == "display":
                    await until(
                        lambda: (
                            bool(displays.all) and displays.all[0]._process is not None
                        )
                    )
                    assert not environment.launching.is_set()
                else:
                    await environment.launching.wait()
            displays.note()
            assert not job.done()
            request.set()
            began = loop.time()
            result = await job
            # A cancelled job waits 5 seconds for a late browser, in order to close it.
            assert loop.time() - began < 8
            assert (result.error_code, result.workflow_started) == (
                {
                    "cancel": "JOB_CANCELLED",
                    "deadline": "JOB_TIMEOUT",
                    "shutdown": "WORKER_SHUTDOWN",
                }[by],
                False,
            )
            if by == "shutdown":
                async with asyncio.timeout(_BROWSER_STOP_TIMEOUT_SECONDS):
                    await manager.close()
                # Already: the worker's process may end right after this.
                assert displays.running() == []
            else:  # the worker goes on
                await displays.all_gone(environment)
                assert outcome(await manager.execute_job(headed())) == SUCCEEDED
        await displays.all_gone()

    asyncio.run(main())


@pytest.mark.parametrize("driver", ["stops", "fails", "hangs", "is dead"])
def test_displays_outlive_the_driver_but_not_the_stop(
    monkeypatch: pytest.MonkeyPatch, driver: str
) -> None:
    """A browser that loses its display while it starts can hang for 10 seconds."""
    order: list[str] = []

    class Ready(VirtualDisplay):
        async def start(self) -> None:
            self.name, self._folder = ":7", Path("private")

        async def stop(self) -> None:
            await asyncio.sleep(0)
            order.append("display")

    class Client:
        def __init__(self) -> None:
            self._close_promise = asyncio.get_running_loop().create_future()
            self._ended = driver == "is dead"
            if self._ended:
                self._close_promise.set_result(None)
            self._transport = SimpleNamespace(
                _proc=SimpleNamespace(send_signal=self._signal),
                request_stop=lambda: None,
                on_error_future=asyncio.get_running_loop().create_future(),
            )

        def _signal(self, _: int) -> None:
            if self._ended:
                raise ProcessLookupError
            order.append("signal")

        async def stop(self) -> None:
            await asyncio.sleep(0.05)
            if driver != "is dead":  # one more launch, whose display is late
                await environment.launch_browser(headless=False)
            if driver == "hangs":
                await asyncio.sleep(60)
            order.append("driver")
            self._ended = True
            if driver == "fails":
                raise LookupError("not one that stop() expects")

    monkeypatch.setattr(linux_headed, "VirtualDisplay", Ready)
    environment = LinuxHeadedEnvironment()

    async def main() -> None:
        _recording_engine(environment, "chromium")
        await environment.launch_browser(headless=False)
        environment._client = cast(Any, Client())
        if driver == "hangs":
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.3):
                    await environment.stop()
            # The second is for a browser that started after the first.
            assert order == ["signal", "signal", "display", "display"]
        else:
            with pytest.raises(LookupError) if driver == "fails" else nullcontext():
                await environment.stop()
            assert order == (
                ["driver", "display"]
                if driver == "is dead"
                else ["signal", "driver", "display", "display"]
            )
        assert not environment._displays
        assert not environment._display_of

    asyncio.run(main())


def test_stop_does_not_wait_for_a_browser_that_is_starting(
    chromium: None, displays: Displays
) -> None:
    """Suspended, so it cannot answer: on a slow host it may take as long."""

    async def main() -> None:
        environment = Announcing()
        await environment.start()
        assert environment._client is not None
        driver = environment._client._transport._proc.pid
        launch = asyncio.create_task(environment.launch_browser(headless=False))

        def starting() -> list[int]:
            found: list[int] = []
            for pid, (_, parent, _) in _processes().items():
                with suppress(OSError):  # it has just ended
                    command = Path(f"/proc/{pid}/cmdline").read_bytes()
                    if parent == driver and b"--remote-debugging-pipe" in command:
                        found.append(pid)
            return found

        async with asyncio.timeout(10):
            await until(lambda: bool(starting()))
        [browser] = starting()
        with suspended(browser):
            await until(lambda: _processes()[browser][0] == "T")
            displays.note()
            assert not launch.done()
            async with asyncio.timeout(_BROWSER_STOP_TIMEOUT_SECONDS):
                await environment.stop()
            # Already: the worker's process may end right after this.
            assert displays.running() == []
            assert browser not in _processes()
            assert driver not in _processes()
            with pytest.raises(PlaywrightError):
                await launch
            await displays.all_gone()

    asyncio.run(main())


def test_hung_headed_browser_is_killed_with_its_display(
    monkeypatch: pytest.MonkeyPatch, chromium: None, displays: Displays
) -> None:
    """The browser is suspended, so it cannot close: only a kill can end it."""
    monkeypatch.setattr(execution_manager, "_CLOSE_SECONDS", 1)

    async def main() -> None:
        environment = LinuxHeadedEnvironment()
        busy = Busy()
        resumes: list[Any] = []

        async def hang(page: Any) -> dict[str, Any]:
            displays.note()
            session = await page.context.browser.new_browser_cdp_session()
            info = await session.send("SystemInfo.getProcessInfo")
            pid = next(p["id"] for p in info["processInfo"] if p["type"] == "browser")
            resumes.append(suspended(pid))
            resumes[0].__enter__()
            return {"pid": pid}

        async with running(environment, hang=Work(hang), busy=busy) as manager:
            cancel = asyncio.Event()
            neighbor = asyncio.create_task(
                manager.execute_job(headed("busy"), cancel=cancel)
            )
            await until(lambda: busy.started == 1)
            try:
                async with asyncio.timeout(10):
                    result = await manager.execute_job(headed("hang"))
                assert outcome(result) == SUCCEEDED
                assert result.result["pid"] not in _processes()
                assert environment._displays == {displays.all[0]}  # the neighbor's
                assert not neighbor.done()
            finally:
                for resume in resumes:
                    resume.__exit__(None, None, None)
            cancel.set()
            assert (await neighbor).cancelled
            await displays.all_gone(environment)
        await displays.all_gone()

    asyncio.run(main())


def test_lost_display_fails_only_its_job(
    chromium: None, displays: Displays, caplog: pytest.LogCaptureFixture
) -> None:
    async def main() -> None:
        environment = LinuxHeadedEnvironment()
        busy = Busy()
        async with running(environment, busy=busy) as manager:
            cancel = asyncio.Event()
            first = asyncio.create_task(manager.execute_job(headed("busy")))
            await until(lambda: busy.started == 1)
            neighbor = asyncio.create_task(
                manager.execute_job(headed("busy"), cancel=cancel)
            )
            await until(lambda: busy.started == 2)
            displays.note()
            assert displays.all[0]._process is not None
            displays.all[0]._process.kill()
            async with asyncio.timeout(5):
                lost = await first
            assert (lost.success, lost.error_code) == (False, "EXECUTION_ERROR")
            assert f"display {displays.all[0].name} ended by itself" in caplog.text

            assert outcome(await manager.execute_job(headed())) == SUCCEEDED
            assert not neighbor.done()
            cancel.set()
            assert (await neighbor).cancelled
            await displays.all_gone(environment)
        await displays.all_gone()

    asyncio.run(main())


def test_dead_driver_leaves_no_display(chromium: None, displays: Displays) -> None:
    async def main() -> None:
        environment = LinuxHeadedEnvironment()
        busy = Busy()
        async with running(environment, busy=busy) as manager:
            job = asyncio.create_task(manager.execute_job(headed("busy")))
            await until(lambda: busy.started == 1)
            displays.note()
            assert environment._client is not None
            environment._client._transport._proc.kill()
            async with asyncio.timeout(5):
                assert (await job).error_code == "EXECUTION_ERROR"
            await displays.all_gone()
            assert not environment._displays
            assert outcome(await manager.execute_job(headed())) == SUCCEEDED
        await displays.all_gone()

    asyncio.run(main())


@pytest.mark.parametrize("hung", [False, True], ids=["healthy", "hung-displays"])
def test_shutdown_with_two_headed_jobs(
    chromium: None, displays: Displays, hung: bool
) -> None:
    async def main() -> None:
        environment = LinuxHeadedEnvironment()
        busy = Busy()
        shutdown = asyncio.Event()
        async with running(environment, busy=busy) as manager:
            jobs = [
                asyncio.create_task(
                    manager.execute_job(headed("busy"), shutdown=shutdown)
                )
                for _ in range(2)
            ]
            await until(lambda: busy.started == 2)
            displays.note()
            if hung:
                assert sys.platform != "win32"
                for display in displays.all:
                    assert display._process is not None
                    os.kill(display._process.pid, signal.SIGSTOP)
            shutdown.set()
            async with asyncio.timeout(3):  # their share of the worker's 8 seconds
                results = await asyncio.gather(*jobs)
            assert [r.error_code for r in results] == ["WORKER_SHUTDOWN"] * 2
            async with asyncio.timeout(_BROWSER_STOP_TIMEOUT_SECONDS):
                await manager.close()
        await displays.all_gone()

    asyncio.run(main())


# ---------------------------------------------------------------- the startup check


def test_the_startup_check_opens_a_real_headed_browser_and_leaves_nothing(
    chromium: None, displays: Displays
) -> None:
    async def main() -> None:
        environment = LinuxHeadedEnvironment()
        try:
            await check_headed(environment, ["chromium"])
            assert len(displays.all) == 1  # it did use a display
            displays.note()
            await displays.all_gone(environment)
        finally:
            await environment.stop()
        await displays.all_gone()

    asyncio.run(main())


def test_the_startup_check_without_xvfb_says_so(
    linux: None, displays: Displays, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))  # nothing to find

    async def main() -> None:
        environment = LinuxHeadedEnvironment()
        try:
            with pytest.raises(HeadedCheckError, match="chromium.*Xvfb"):
                await check_headed(environment, ["chromium"])
        finally:
            await environment.stop()
        await displays.all_gone()

    asyncio.run(main())


def _descendants() -> dict[int, str]:
    """The live processes below this one, by id and start time."""
    processes = _processes()
    found: dict[int, str] = {}
    for pid, (_, parent, started) in processes.items():
        while parent in processes and parent != os.getpid():
            parent = processes[parent][1]
        if parent == os.getpid():
            found[pid] = started
    return found


@pytest.mark.parametrize("moment", ["launching", "opening a page"])
def test_stop_during_the_startup_check_of_a_real_browser(
    chromium: None,
    displays: Displays,
    monkeypatch: pytest.MonkeyPatch,
    moment: str,
) -> None:
    """SIGTERM while the browser starts, or just after: exit 0, nothing left.

    Not only the display: the driver and every browser process must be gone.
    """

    class Signalled(LinuxHeadedEnvironment):
        async def _launch(self, *args: Any, **options: Any) -> Any:
            if moment == "launching":
                displays.note()  # the display is up
                signal.raise_signal(signal.SIGTERM)
            return await super()._launch(*args, **options)

        async def create_context(self, browser: Any, options: Any = None) -> Any:
            if moment == "opening a page":
                displays.note()  # the browser is up
                signal.raise_signal(signal.SIGTERM)
            return await super().create_context(browser, options)

    before = _descendants()
    started = time.monotonic()
    code, recorder = _command(monkeypatch, _config(), Signalled())
    stopped_in = time.monotonic() - started

    assert code == 0
    assert recorder.order == []  # no client, so nothing registered
    assert stopped_in < 8  # inside the worker's own hard exit
    asyncio.run(displays.all_gone())

    async def nothing_new() -> None:
        async with asyncio.timeout(5):
            await until(lambda: set(_descendants().items()) <= set(before.items()))

    try:
        asyncio.run(nothing_new())
    except TimeoutError:
        left = set(_descendants().items()) - set(before.items())
        raise AssertionError(f"processes left behind: {sorted(left)}") from None
