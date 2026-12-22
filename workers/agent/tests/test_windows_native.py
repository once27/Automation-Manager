# pyright: reportPrivateUsage=false
"""A worker installed directly on Windows: headless Chromium, always sandboxed.

Tests that need a real Windows host, and its Chromium, are skipped elsewhere. On
Windows with ``CI=true`` a missing Chromium is a failure.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import sys
import textwrap
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import Any

import psutil
import pytest
from browserfleet_worker import main as main_module
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.environments import headed_check, windows_native
from browserfleet_worker.environments.base import (
    BrowserEnvironment,
    DisplayUnavailable,
)
from browserfleet_worker.environments.windows_native import (
    BrowserCheckError,
    WindowsNativeEnvironment,
    check_browsers,
)
from browserfleet_worker.protocol import (
    MessageEnvelope,
    MessageType,
    decode_message,
    encode_message,
    make_envelope,
)
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright
from pydantic import ValidationError
from server_replies import reply_to
from test_client import registered
from test_config import config_payload
from test_execution import FakeEnvironment, dispatch_payload_for
from websockets.exceptions import ConnectionClosed

# The signal a console sends for Ctrl+Break; elsewhere the one docker stop sends.
if sys.platform == "win32":
    BREAK = signal.SIGBREAK
    SEND_BREAK = signal.CTRL_BREAK_EVENT
else:
    BREAK = SEND_BREAK = signal.SIGTERM


def _unavailable(what: str) -> None:
    if os.environ.get("CI") == "true":
        pytest.fail(f"{what}: CI must run these tests, not skip them")
    pytest.skip(what)


@pytest.fixture
def windows_chromium() -> None:
    if sys.platform != "win32":
        pytest.skip("needs Windows")

    async def installed() -> bool:
        async with async_playwright() as playwright:
            return Path(playwright.chromium.executable_path).exists()

    if not asyncio.run(installed()):
        _unavailable("Chromium is not installed (`pnpm run browsers:install`)")


def _payload(
    *,
    platform: str = "windows",
    environment: str = "windows_native",
    modes: list[str] | None = None,
    browsers: list[str] | None = None,
) -> dict[str, object]:
    payload = config_payload()
    payload["platform"] = platform
    payload["environment"] = environment
    payload["capabilities"] = {
        "browsers": browsers or ["chromium"],
        "execution_modes": modes or ["headless"],
        "session_modes": ["ephemeral"],
        "max_concurrency": 1,
    }
    return payload


def _config(**changes: Any) -> WorkerConfig:
    return WorkerConfig.model_validate(_payload(**changes))


# ------------------------------------------------------------------ configuration


@pytest.mark.parametrize(
    ("platform", "environment"),
    [
        ("linux", "windows_native"),
        ("windows", "docker"),
        ("windows", "linux_headed"),
    ],
)
def test_config_refuses_a_mismatched_platform_and_environment(
    platform: str, environment: str
) -> None:
    with pytest.raises(ValidationError, match="cannot run on platform"):
        _config(platform=platform, environment=environment)


def test_config_refuses_headed_for_windows_native() -> None:
    with pytest.raises(ValidationError, match="headed"):
        _config(modes=["headless", "headed"])


@pytest.mark.parametrize("browsers", [["firefox"], ["chromium", "webkit"]])
def test_config_refuses_other_browsers_for_windows_native(browsers: list[str]) -> None:
    with pytest.raises(ValidationError, match="chromium"):
        _config(browsers=browsers)


def test_config_accepts_a_windows_native_worker() -> None:
    assert _config().environment == "windows_native"


# -------------------------------------------------------------------- the adapter


class _Launches:
    """Stands in for Playwright: records what a browser was launched with."""

    def __init__(self) -> None:
        self.options: list[dict[str, Any]] = []
        self.chromium = self

    async def launch(self, **options: Any) -> object:
        self.options.append(options)
        return object()


@pytest.mark.parametrize("variable", [None, "0", "1"])
def test_windows_environment_always_uses_the_sandbox(
    variable: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    if variable is None:
        monkeypatch.delenv("BROWSERFLEET_CHROMIUM_SANDBOX", raising=False)
    else:
        monkeypatch.setenv("BROWSERFLEET_CHROMIUM_SANDBOX", variable)
    environment = WindowsNativeEnvironment()
    launches = _Launches()
    environment._playwright = launches  # type: ignore[assignment]

    asyncio.run(environment.launch_browser())

    [options] = launches.options
    assert options["chromium_sandbox"] is True
    assert "--no-sandbox" not in options["args"]
    assert "--disable-setuid-sandbox" not in options["args"]


def test_windows_environment_refuses_a_headed_launch() -> None:
    environment = WindowsNativeEnvironment()

    with pytest.raises(DisplayUnavailable, match="windows_native"):
        asyncio.run(environment.launch_browser(headless=False))

    # Not even the driver: there is no quiet headless run instead.
    assert environment._playwright is None
    assert environment._starting is None
    assert environment.supports_headed is False


def test_windows_environment_refuses_another_browser() -> None:
    environment = WindowsNativeEnvironment()

    with pytest.raises(ValueError, match="chromium"):
        asyncio.run(environment.launch_browser("firefox"))

    assert environment._starting is None


@pytest.mark.parametrize(
    "argument",
    [
        "--no-sandbox",
        "--no-sandbox=1",
        "-no-sandbox",
        "--No-Sandbox",
        "--disable-setuid-sandbox",
        "--disable-gpu-sandbox",
        "--single-process",
        "--single-process ",
    ],
)
def test_windows_environment_refuses_to_launch_without_the_sandbox(
    argument: str,
) -> None:
    environment = WindowsNativeEnvironment()
    launches = _Launches()
    environment._playwright = launches  # type: ignore[assignment]

    with pytest.raises(ValueError, match="sandbox"):
        asyncio.run(environment.launch_browser(extra_args=["--mute-audio", argument]))

    assert launches.options == []


def test_windows_environment_passes_a_harmless_argument_on() -> None:
    environment = WindowsNativeEnvironment()
    launches = _Launches()
    environment._playwright = launches  # type: ignore[assignment]

    asyncio.run(environment.launch_browser(extra_args=["--mute-audio"]))

    [options] = launches.options
    assert "--mute-audio" in options["args"]


def test_a_headed_dispatch_fails_without_a_browser() -> None:
    environment = WindowsNativeEnvironment()
    dispatch = dispatch_payload_for()
    dispatch.execution.mode = "headed"

    result = asyncio.run(ExecutionManager(environment).execute_job(dispatch))

    assert result.error_code == "DISPLAY_UNAVAILABLE"
    assert environment._playwright is None


# -------------------------------------------------------------- the startup check


class _Probe(FakeEnvironment):
    """Records what the check did, and fails or waits as told."""

    def __init__(
        self, fail: BaseException | None = None, on_launch: Any = None
    ) -> None:
        super().__init__()
        self.fail = fail
        self.on_launch = on_launch
        self.calls: list[tuple[str, Any]] = []

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
    ) -> Any:
        self.calls.append(("launch", (browser_name, headless)))
        if self.on_launch is not None:
            await self.on_launch()
        if self.fail is not None:
            raise self.fail
        return self.browser

    async def create_context(self, browser: Any, options: Any = None) -> Any:
        self.calls.append(("context", None))
        return self.context

    async def close_browser(self, browser: Any) -> None:
        self.calls.append(("close", None))

    async def stop(self) -> None:
        self.calls.append(("stop", None))


def test_the_check_opens_a_page_in_every_advertised_browser() -> None:
    environment = _Probe()

    asyncio.run(check_browsers(environment, ["chromium"]))

    assert environment.calls == [
        ("launch", ("chromium", True)),
        ("context", None),
        ("close", None),
    ]


def test_the_check_names_the_browser_and_why_it_failed() -> None:
    environment = _Probe(fail=PlaywrightError("Executable doesn't exist"))

    with pytest.raises(BrowserCheckError, match="chromium.*Executable doesn't exist"):
        asyncio.run(check_browsers(environment, ["chromium"]))


async def _never() -> None:
    await asyncio.Event().wait()


class _Stuck(_Probe):
    """A browser, or a driver, that stops answering after the launch."""

    def __init__(self, *, page: bool, kill: bool) -> None:
        super().__init__()
        self.hang_page = page
        self.hang_kill = kill

    async def create_context(self, browser: Any, options: Any = None) -> Any:
        if self.hang_page:
            await _never()
        return await super().create_context(browser, options)

    async def close_browser(self, browser: Any) -> None:
        self.calls.append(("close", None))
        await _never()

    async def kill_browser(self, browser: Any) -> None:
        self.calls.append(("kill", None))
        if self.hang_kill:
            await _never()


@pytest.mark.parametrize("kill_hangs", [False, True])
@pytest.mark.parametrize("page_hangs", [False, True])
def test_the_check_ends_when_the_browser_will_not_close(
    page_hangs: bool,
    kill_hangs: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(windows_native, "_CHECK_SECONDS", 0.2)
    monkeypatch.setattr(headed_check, "_CLOSE_SECONDS", 0.2)
    environment = _Stuck(page=page_hangs, kill=kill_hangs)

    async def run() -> str:
        check = asyncio.ensure_future(check_browsers(environment, ["chromium"]))
        # Not wait_for: its cancel would be a second one, which ends a hung close.
        done, _ = await asyncio.wait({check}, timeout=5)
        if not done:
            check.cancel()
            await asyncio.wait({check})
            return "hung"
        error = check.exception()
        return "passed" if error is None else type(error).__name__

    # A page that opened is a passed check, as for a headed worker.
    assert asyncio.run(run()) == ("BrowserCheckError" if page_hangs else "passed")
    assert ("kill", None) in environment.calls
    assert ("could not kill" in caplog.text) == kill_hangs


class _Recorder:
    """Stands in for WorkerClient: records that it was built and run."""

    def __init__(self) -> None:
        self.built: list[dict[str, Any]] = []
        self.ran = False

    def __call__(self, config: WorkerConfig, **options: Any) -> _Recorder:
        self.built.append(options)
        return self

    def request_shutdown(self) -> None:
        pass

    async def run(self) -> None:
        self.ran = True


def _command(
    monkeypatch: pytest.MonkeyPatch,
    environment: BrowserEnvironment | None = None,
    *,
    on_windows: bool = True,
) -> tuple[int, _Recorder]:
    """Run the command for a windows_native worker, with these stand-ins."""
    recorder = _Recorder()
    config = _config()

    def load_config(path: Path) -> WorkerConfig:
        return config

    monkeypatch.setattr(main_module, "load_config", load_config)
    monkeypatch.setattr(main_module, "WorkerClient", recorder)
    monkeypatch.setattr(main_module, "_on_windows", lambda: on_windows)
    if environment is not None:
        monkeypatch.setattr(
            main_module, "WindowsNativeEnvironment", lambda: environment
        )
    numbers = [signal.SIGTERM, signal.SIGINT, BREAK]
    previous = {n: signal.getsignal(n) for n in numbers}

    # So that a missing handler fails the test instead of ending pytest.
    def unhandled(number: int, frame: Any) -> None:
        raise AssertionError(f"signal {number} was not handled by the worker")

    for number in numbers:
        signal.signal(number, unhandled)
    try:
        code = main_module.main(["--config", "worker.json"])
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    return code, recorder


def test_main_runs_a_windows_native_worker_in_the_windows_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked: list[Any] = []

    async def check(environment: Any, browsers: list[str]) -> None:
        checked.append((environment, browsers))

    monkeypatch.setattr(main_module, "check_browsers", check)

    code, recorder = _command(monkeypatch)

    assert code == 0 and recorder.ran
    [options] = recorder.built
    environment = options["execution_manager"]._environment
    assert isinstance(environment, WindowsNativeEnvironment)
    assert checked == [(environment, ["chromium"])]


def test_windows_native_refuses_to_start_off_windows(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    environment = _Probe()

    with caplog.at_level(logging.ERROR):
        code, recorder = _command(monkeypatch, environment, on_windows=False)

    assert code == 1
    assert recorder.built == [] and environment.calls == []
    assert "Windows" in caplog.text


def test_startup_check_failure_never_connects(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    environment = _Probe(fail=PlaywrightError("Executable doesn't exist"))

    with caplog.at_level(logging.ERROR):
        code, recorder = _command(monkeypatch, environment)

    assert code == 1
    assert recorder.built == []
    assert ("stop", None) in environment.calls  # the driver is not left running
    assert "Executable doesn't exist" in caplog.text


def test_a_driver_that_exits_during_start_stops_the_worker_with_a_reason(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # What Playwright raises then: not one of its own errors, a plain Exception.
    environment = _Probe(
        fail=Exception("Connection closed while reading from the driver")
    )

    with caplog.at_level(logging.ERROR):
        code, recorder = _command(monkeypatch, environment)

    assert code == 1
    assert recorder.built == []
    assert ("stop", None) in environment.calls
    assert "worker stopped: chromium cannot be used on this host" in caplog.text
    assert "Connection closed while reading from the driver" in caplog.text


@pytest.mark.parametrize("signum", [signal.SIGINT, BREAK])
def test_stop_during_the_windows_startup_check(
    signum: signal.Signals, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stopped_while_launching() -> None:
        asyncio.get_running_loop().call_later(0.05, signal.raise_signal, signum)
        await asyncio.sleep(5)

    environment = _Probe(on_launch=stopped_while_launching)

    code, recorder = _command(monkeypatch, environment)

    assert code == 0
    assert recorder.built == []
    assert ("stop", None) in environment.calls


def test_a_browser_that_dies_with_the_stop_is_not_a_failed_check(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Ctrl+Break reaches the driver and the browser too, which can fail the launch
    before the cancel lands."""

    async def stopped() -> None:
        signal.raise_signal(BREAK)

    environment = _Probe(
        fail=PlaywrightError("browser has been closed"), on_launch=stopped
    )

    with caplog.at_level(logging.WARNING):
        code, recorder = _command(monkeypatch, environment)

    assert code == 0
    assert recorder.built == []
    # Not silently: the same error could have been a real one.
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "browser has been closed" in warning.getMessage()


# ---------------------------------------------------- the real browser, on Windows


class _Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<title>windows</title><p data-item>one</p>")

    def log_message(self, format: str, *args: Any) -> None:
        pass


def test_headless_job_runs_in_the_windows_environment(windows_chromium: None) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Page)
    Thread(target=server.serve_forever, daemon=True).start()
    dispatch = dispatch_payload_for(
        url=f"http://127.0.0.1:{server.server_port}/", timeout_seconds=60
    )
    dispatch.artifact_policy.screenshots = "always"

    async def run() -> Any:
        environment = WindowsNativeEnvironment()
        try:
            await check_browsers(environment, ["chromium"])
            return await ExecutionManager(environment).execute_job(dispatch)
        finally:
            await environment.stop()

    try:
        result = asyncio.run(run())
    finally:
        server.shutdown()
        server.server_close()

    assert result.success, result.error_message
    assert result.result["items"] == ["one"]
    assert (result.screenshot or b"").startswith(b"\x89PNG")


# The command itself in a child process, with the real client and the real
# Chromium, and a workflow that says when it runs and then never ends.
_WORKER = """
import asyncio, sys
from browserfleet_worker import main as main_module
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.workflows.registry import WorkflowRegistry

class Blocks:
    async def run(self, page, input_payload):
        await page.goto("data:text/html,<p>running</p>")
        print("running", flush=True)
        await asyncio.Event().wait()

registry = WorkflowRegistry()
registry.register("demo_extraction", "1.0.0", Blocks())
config = WorkerConfig.model_validate_json(sys.argv[1]).model_copy(
    update={"endpoint": sys.argv[2]}  # plain ws:, to the test's own server
)
main_module.load_config = lambda path: config
main_module.ExecutionManager = lambda environment: ExecutionManager(
    environment, registry
)
sys.exit(main_module.main(["--config", "worker.json"]))
"""


@asynccontextmanager
async def _running_worker() -> AsyncGenerator[
    tuple[asyncio.subprocess.Process, list[MessageEnvelope]]
]:
    """A worker process with one job in its workflow, and what its server got."""
    from websockets.asyncio.server import ServerConnection, serve

    config = _config()
    received: list[MessageEnvelope] = []

    async def server(connection: ServerConnection) -> None:
        # A worker that is killed, or gone before its acknowledgement, resets this.
        with suppress(ConnectionClosed):
            async for message in connection:
                assert isinstance(message, str)
                received.append(decode_message(message))
                if received[-1].message_type is MessageType.WORKER_REGISTER:
                    await connection.send(registered(config.worker_id))
                    await connection.send(
                        encode_message(
                            make_envelope(
                                message_type=MessageType.JOB_DISPATCH,
                                worker_id=config.worker_id,
                                payload=dispatch_payload_for(timeout_seconds=60),
                            )
                        )
                    )
                elif (answer := reply_to(message)) is not None:
                    await connection.send(answer)

    async with serve(server, "127.0.0.1", 0) as listening:
        port = next(iter(listening.sockets)).getsockname()[1]
        flags = 0
        if sys.platform == "win32":  # so that Ctrl+Break reaches it and no other
            flags = subprocess.CREATE_NEW_PROCESS_GROUP
        worker = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            textwrap.dedent(_WORKER),
            config.model_dump_json(exclude={"credential"})[:-1]
            + f',"credential":"{"a" * 32}"}}',
            f"ws://127.0.0.1:{port}",
            env={
                **os.environ,
                "PYTHONPATH": str(Path(__file__).parents[1]),
                "NO_PROXY": "127.0.0.1",
            },
            stdout=asyncio.subprocess.PIPE,
            creationflags=flags,
        )
        try:
            assert worker.stdout is not None
            async with asyncio.timeout(60):
                assert (await worker.stdout.readline()).strip() == b"running"
            yield worker, received
        finally:
            if worker.returncode is None:
                worker.kill()
                await worker.wait()


def _left(processes: list[psutil.Process]) -> list[str]:
    # Long, because a busy machine can take many seconds to end a killed process.
    _, alive = psutil.wait_procs(processes, timeout=60)
    return [f"{process.pid} {process.name()}" for process in alive]


def test_ctrl_break_fails_the_running_job_and_exits_0(windows_chromium: None) -> None:
    async def run() -> SimpleNamespace:
        async with _running_worker() as (worker, received):
            started = psutil.Process(worker.pid).children(recursive=True)
            worker.send_signal(SEND_BREAK)
            async with asyncio.timeout(20):
                code = await worker.wait()
        return SimpleNamespace(code=code, received=received, started=started)

    done = asyncio.run(run())

    assert done.code == 0
    failed = [m for m in done.received if m.message_type is MessageType.JOB_FAILED]
    assert [m.payload["error_code"] for m in failed] == ["WORKER_SHUTDOWN"]
    assert len(done.started) > 2  # the driver and the browser's processes
    assert _left(done.started) == []


def test_a_killed_worker_leaves_no_browser(windows_chromium: None) -> None:
    async def run() -> list[psutil.Process]:
        async with _running_worker() as (worker, _):
            started = psutil.Process(worker.pid).children(recursive=True)
            worker.kill()
            await worker.wait()
        return started

    started = asyncio.run(run())

    assert len(started) > 2
    assert _left(started) == []
