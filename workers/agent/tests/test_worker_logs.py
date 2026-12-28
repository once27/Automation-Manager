# pyright: reportPrivateUsage=false
"""The worker's log lines: one JSON object each, the IDs of their own run, and no
secret, job input or page text.

``apps/api/tests/test_log_parity.py`` compares the format with the control plane's.
"""

from __future__ import annotations

import asyncio
import gc
import io
import json
import logging
import os
import signal
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_worker import client as client_module
from browserfleet_worker import main as main_module
from browserfleet_worker import structured_logs
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import WorkerClient
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.environments.windows_native import BrowserCheckError
from browserfleet_worker.protocol import (
    ArtifactUploadSpec,
    JobCancelPayload,
    JobDispatchPayload,
    MessageType,
    RegisteredPayload,
    encode_message,
    make_envelope,
)
from browserfleet_worker.structured_logs import (
    FORMAT_ENV,
    configure_logging,
    log_context,
    set_worker_identity,
)
from browserfleet_worker.workflows.base import WorkflowExecutionError
from browserfleet_worker.workflows.demo import DemoExtractionWorkflow
from browserfleet_worker.workflows.registry import WorkflowRegistry
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright
from server_replies import reply_to
from test_concurrent_jobs import (
    Connections,
    Gated,
    Socket,
    config,
    control,
    drive,
    stop,
    until,
)
from test_config import config_payload
from test_execution import FakeEnvironment, FakePage, dispatch_payload_for
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

SECRET = "zqsecret"
CREDENTIAL = 'zq+credential/with spécial"characters-0001'
AGENT_DIR = Path(__file__).resolve().parents[1]
logger = logging.getLogger("browserfleet_worker.test")


class Lines:
    """What the real handler wrote to standard error."""

    def __init__(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._capsys = capsys
        self._text = ""

    @property
    def text(self) -> str:
        self._text += self._capsys.readouterr().err
        return self._text

    def all(self) -> list[dict[str, Any]]:
        assert self.text.isascii()
        return [json.loads(line) for line in self.text.splitlines()]

    def one(self, **fields: object) -> dict[str, Any]:
        [line] = self.matching(**fields)
        return line

    def matching(self, **fields: object) -> list[dict[str, Any]]:
        return [
            line
            for line in self.all()
            if all(line.get(name) == value for name, value in fields.items())
        ]


@pytest.fixture
def lines(capsys: pytest.CaptureFixture[str]) -> Lines:
    configure_logging(logging.INFO)
    return Lines(capsys)


# ----------------------------------------------------------- the command, for real

# The command in a process of its own, with a fake browser and a workflow that does
# what the job's input says. Only TLS is left out: the endpoint is replaced.
_PROGRAM = """
import asyncio, logging, sys
sys.path[:0] = sys.argv[1:3]
import browserfleet_worker.__main__  # as the shipped command starts
from browserfleet_worker import main as main_module
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.workflows.registry import WorkflowRegistry
from test_execution import FakeEnvironment

class Obeys:
    async def run(self, page, input_payload):
        if "fail" in input_payload:
            raise RuntimeError(input_payload["fail"])
        return {"echo": input_payload}

config = WorkerConfig.model_validate_json(sys.argv[3]).model_copy(
    update={"endpoint": sys.argv[4]}
)
main_module.load_config = lambda path: config
if sys.argv[5] == "fake":
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", Obeys())
    real = main_module.WorkerClient
    main_module.WorkerClient = lambda config: real(
        config, execution_manager=ExecutionManager(FakeEnvironment(), registry)
    )
sys.exit(main_module.main(["--config", "worker.json", *sys.argv[6:]]))
"""


async def _command(
    *jobs: JobDispatchPayload,
    browser: str = "fake",
    flags: tuple[str, ...] = (),
    env: dict[str, str] | None = None,
) -> tuple[str, dict[str, object]]:
    """Run the command against a server that sends it ``jobs``, then shuts it down.

    Returns its standard error and its configuration.
    """
    payload = config_payload() | {"credential": CREDENTIAL}
    worker_id = UUID(str(payload["worker_id"]))
    finished = 0

    async def server(connection: ServerConnection) -> None:
        nonlocal finished
        waiting = list(jobs)

        async def send(message_type: MessageType, body: Any) -> None:
            await connection.send(
                encode_message(
                    make_envelope(
                        message_type=message_type, worker_id=worker_id, payload=body
                    )
                )
            )

        try:
            async for message in connection:
                assert isinstance(message, str)
                if '"worker.register"' in message:
                    await send(MessageType.WORKER_REGISTERED, _registered(worker_id))
                elif (answer := reply_to(message)) is not None:
                    await connection.send(answer)
                    if '"job.accepted"' in message:
                        continue
                    finished += 1
                else:
                    continue
                if waiting:
                    await send(MessageType.JOB_DISPATCH, waiting.pop(0))
                else:
                    await send(MessageType.WORKER_SHUTDOWN, {})
        except ConnectionClosed:
            pass

    async with serve(server, "127.0.0.1", 0) as listening:
        port = next(iter(listening.sockets)).getsockname()[1]
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _PROGRAM,
            str(AGENT_DIR),
            str(AGENT_DIR / "tests"),
            json.dumps(payload),
            f"ws://127.0.0.1:{port}",
            browser,
            *flags,
            env={**os.environ, "NO_PROXY": "127.0.0.1", **(env or {})},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, errors = await asyncio.wait_for(process.communicate(), 90)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    text = errors.decode()
    assert output == b"", output
    assert process.returncode == 0, text
    assert finished == len(jobs), text
    return text, payload


def _registered(
    worker_id: UUID, connection_id: UUID | None = None
) -> RegisteredPayload:
    return RegisteredPayload(
        worker_id=worker_id,
        connection_id=connection_id or uuid4(),
        heartbeat_interval_seconds=60,
        lease_duration_seconds=240,
    )


def test_the_command_writes_json_lines() -> None:
    works, fails = dispatch_payload_for(), dispatch_payload_for()
    works.input["note"] = SECRET
    fails.input["fail"] = SECRET

    text, payload = asyncio.run(_command(works, fails, flags=("--log-level", "DEBUG")))

    assert SECRET not in text
    assert text.isascii()
    lines = [json.loads(line) for line in text.splitlines()]
    for line in lines:
        assert time.strptime(line["timestamp"], "%Y-%m-%dT%H:%M:%S.%fZ")
        assert line["service"] == "worker"
        assert {"level", "logger", "message"} <= set(line)
        # asyncio's first line comes before the configuration is read.
        assert line.get("worker_id", payload["worker_id"]) == payload["worker_id"]
    events = [line for line in lines if "event" in line]
    assert all(line["worker_id"] == payload["worker_id"] for line in events)
    assert [(line["event"], line.get("job_id")) for line in events] == [
        ("worker.connected", None),
        ("run.started", str(works.job_id)),
        ("run.finished", str(works.job_id)),
        ("run.started", str(fails.job_id)),
        ("run.finished", str(fails.job_id)),
    ]
    completed, failed = events[2], events[4]
    assert completed["outcome"] == "completed" and "error_code" not in completed
    assert completed["duration_ms"] >= 0
    assert (failed["outcome"], failed["error_code"]) == ("failed", "EXECUTION_ERROR")


def test_the_text_format_is_for_a_person() -> None:
    fails = dispatch_payload_for()
    fails.input["fail"] = SECRET

    text, _ = asyncio.run(_command(fails, env={FORMAT_ENV: "text"}))

    assert SECRET not in text
    assert " INFO worker browserfleet_worker.client: connected to the API " in text
    assert f"job_id={fails.job_id}" in text


async def _require_chromium() -> None:
    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            if os.environ.get("CI"):
                pytest.fail("Chromium must be installed in CI before the tests run")
            pytest.skip("run `pnpm run browsers:install` to run this test")


class _Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<title>t</title><script>console.log('hi')</script>")

    def log_message(self, format: str, *args: Any) -> None:
        del format, args


@pytest.fixture
def page_url() -> Iterator[str]:
    site = ThreadingHTTPServer(("127.0.0.1", 0), _Page)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{site.server_port}/"
    site.shutdown()
    site.server_close()


def test_debug_switches_of_the_browser_driver_do_not_reach_it(page_url: str) -> None:
    """With them the driver writes each address, token and all, to standard error."""
    job = dispatch_payload_for(url=f"{page_url}?token={SECRET}", timeout_seconds=60)

    async def run() -> str:
        await _require_chromium()
        text, _ = await _command(
            job, browser="real", env={"DEBUG": "pw:*", "DEBUGP": "1"}
        )
        return text

    text = asyncio.run(run())

    assert SECRET not in text
    lines = [json.loads(line) for line in text.splitlines()]  # and nothing else
    [warning] = [line for line in lines if line["level"] == "WARNING"]
    assert "DEBUG, DEBUGP" in warning["message"]
    assert "pw:" not in text


# ------------------------------------------------------------ starting and stopping


def _main(monkeypatch: pytest.MonkeyPatch, error: BaseException | None) -> int:
    """The command, whose start fails with ``error``."""

    async def run(config_path: Path, shutdown: object) -> None:
        if error is not None:
            raise error

    monkeypatch.setattr(main_module, "_run", run)
    return main_module.main(["--config", "worker.json"])


def _broken_config(tmp_path: Path, content: bytes | None) -> list[str]:
    path = tmp_path / "worker.json"
    if content is not None:
        path.write_bytes(content)
    return ["--config", str(path)]


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, "unable to read config file: "),
        (b"{", "config file is not valid JSON: "),
        ("{}".encode("utf-16"), "config file is not UTF-8 text: "),
        (b"{}", "invalid config file "),
        (b"\xef\xbb\xbf{}", "invalid config file "),  # read past the BOM
    ],
    ids=["missing", "broken", "utf-16", "empty", "bom"],
)
def test_a_start_failure_keeps_its_reason(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    content: bytes | None,
    reason: str,
) -> None:
    assert main_module.main(_broken_config(tmp_path, content)) == 1

    line = Lines(capsys).one()
    assert line["message"].startswith(f"worker stopped: {reason}")
    assert "worker.json" in line["message"]


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (BrowserCheckError("chromium: sandboxing failed"), "sandboxing failed"),
        (PermissionError(13, "Permission denied", "worker.ready"), "worker.ready"),
        (ssl.SSLError(1, "no certificate"), "no certificate"),
    ],
    ids=lambda value: type(value).__name__,
)
def test_known_start_failures_are_shown(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: BaseException,
    text: str,
) -> None:
    assert _main(monkeypatch, error) == 1
    assert text in Lines(capsys).one()["message"]


def test_a_librarys_start_failure_is_located_but_not_quoted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(monkeypatch, ValueError(SECRET)) == 1

    lines = Lines(capsys)
    line = lines.one()
    assert line["message"] == "worker stopped: ValueError"
    assert "test_worker_logs.py" in line["exception"][0]["frames"][-1]
    assert SECRET not in lines.text


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_an_uncaught_error_is_one_line_without_its_text(log_format: str) -> None:
    program = f"""
import asyncio, sys
from browserfleet_worker import main as main_module
async def run(config_path, shutdown):
    raise KeyError({SECRET!r})
main_module._run = run
main_module.main(["--config", "worker.json"])
"""
    done = _python(program, **{FORMAT_ENV: log_format})

    assert done.returncode == 1
    assert SECRET not in done.stderr
    assert "KeyError" in done.stderr
    assert "Traceback" not in done.stderr
    if log_format == "json":
        assert json.loads(done.stderr)["level"] == "CRITICAL"


def _python(program: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", program],
        env={**os.environ, "PYTHONPATH": str(AGENT_DIR), **env},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_an_unknown_format_stops_the_worker_without_repeating_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(FORMAT_ENV, SECRET)

    assert _main(monkeypatch, None) == 1

    line = Lines(capsys).one()
    assert line["message"] == f"worker stopped: {FORMAT_ENV} must be json or text"
    assert line["level"] == "ERROR"


def test_the_debug_switches_are_named_but_not_quoted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DEBUGP", SECRET)

    assert _main(monkeypatch, None) == 0

    assert "DEBUGP" not in os.environ
    lines = Lines(capsys)
    assert "DEBUGP" in lines.one(level="WARNING")["message"]
    assert SECRET not in lines.text


# ----------------------------------------------------------- one line, and no harm


class _Unprintable:
    def __str__(self) -> str:
        raise RuntimeError(SECRET)


def test_a_bad_log_call_still_gives_one_line(
    lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without pytest's handler, which raises on such a call.
    ours = [
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, structured_logs._Handler)
    ]
    monkeypatch.setattr(logger, "propagate", False)
    monkeypatch.setattr(logger, "handlers", ours)
    logger.warning("%d jobs", SECRET)
    logger.warning("one %s", *[SECRET, SECRET])
    logger.warning("%s", _Unprintable())
    logger.warning("fine", extra={"duration_ms": float("nan"), "outcome": object()})

    *bad, fine = lines.all()
    assert len(bad) == 3
    assert all("could not be written" in line["message"] for line in bad)
    assert "duration_ms" not in fine and "outcome" not in fine
    assert SECRET not in lines.text


def test_a_closed_stderr_does_not_stop_the_worker(
    lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Closed(io.StringIO):
        def write(self, _text: str) -> int:
            raise OSError("closed")

    for stream in (Closed(), None):
        monkeypatch.setattr(sys, "stderr", stream)
        sent = _run_jobs(Gated(), dispatch_payload_for())
        assert MessageType.JOB_COMPLETED in sent.types()


def test_a_value_cannot_start_a_new_line(lines: Lines) -> None:
    logger.warning("path %s", 'x\n{"level":"INFO"}\r\u2028\x1b[2J')
    assert lines.text.count("\n") == 1
    assert lines.one()["level"] == "WARNING"


# ------------------------------------------------------------------------- secrets


@pytest.mark.parametrize(
    "text",
    [
        "worker credential bfw_zqsecretAbCdEfGhIjKlMnOpQrStUvWxYz",
        f"Authorization: Worker {SECRET}",
        f"Proxy-Authorization: Basic {SECRET}",
        f"Bearer {SECRET}",
        f"Set-Cookie: session={SECRET}; HttpOnly",
        f"http://user:{SECRET}@proxy:3128",
        f"wss://api/connect?token={SECRET}",
        f"http://s3/key.png?X-Amz-Credential=a&X-Amz-Signature={SECRET}",
        f'{{"password": "{SECRET} two words", "n": 1}}',
    ],
)
def test_secrets_are_removed(lines: Lines, text: str) -> None:
    logger.warning(text)
    logger.warning("got %s", text)
    logger.warning("got %r", [text])
    logger.warning("got", extra={"error_code": text})
    logger.warning("got %s", OSError(text), exc_info=OSError(text))
    assert len(lines.all()) == 5
    assert SECRET not in lines.text


def test_the_workers_own_credential_is_removed(lines: Lines) -> None:
    """By value: nothing else about it need look like a secret."""
    set_worker_identity(uuid4(), CREDENTIAL)
    logger.warning("the credential %s", CREDENTIAL)
    logger.warning("Worker %r", CREDENTIAL)
    logger.warning("sent %s", json.dumps({"x": CREDENTIAL}))
    logger.warning("at the cut %s", "a " * 15_990 + CREDENTIAL)
    logger.warning("%s", OSError(CREDENTIAL), exc_info=OSError(CREDENTIAL))
    assert len(lines.all()) == 5
    for part in ("zq+", "credential/with", "characters-0001"):
        assert part not in lines.text


def test_ordinary_lines_are_kept() -> None:
    for text in (
        "worker connection lost; reconnecting in 1.50 seconds",
        "a linux_headed worker needs: set BROWSERFLEET_CHROMIUM_SANDBOX=1",
        "invalid config file C:/x/worker.json: credential (string_too_short)",
        "the proxy rejected the connection with HTTP 407",
        "headed browsers can be opened on a display",
    ):
        assert structured_logs.scrub(text) == text


# ------------------------------------------------------------------ whose text shows


class _Breaks(FakeEnvironment):
    """Every browser call after the workflow fails, and quotes the page."""

    async def close_context(self, context: Any) -> None:
        raise PlaywrightError(f"BrowserContext.close: {SECRET}")

    async def close_browser(self, browser: Any) -> None:
        raise PlaywrightError(f"Browser.close: {SECRET}")

    async def capture_screenshot(self, page: Any) -> bytes | None:
        raise PlaywrightError(f"Page.screenshot: {SECRET}\nCall log:\n  - {SECRET}")


class _Raises:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        raise self._error


@pytest.mark.parametrize("log_format", ["json", "text"])
@pytest.mark.parametrize(
    "error",
    [
        WorkflowExecutionError(SECRET),
        PlaywrightError(f"Page.goto: net::ERR_FAILED at http://h/{SECRET}"),
        OSError(SECRET),
        ValueError(SECRET),
    ],
    ids=lambda error: type(error).__name__,
)
def test_job_input_reaches_no_line(
    lines: Lines, monkeypatch: pytest.MonkeyPatch, error: Exception, log_format: str
) -> None:
    monkeypatch.setenv(FORMAT_ENV, log_format)
    configure_logging(logging.DEBUG)
    job = dispatch_payload_for(url=f"http://h/{SECRET}")

    sent = _run_jobs(_Raises(error), job, environment=_Breaks())

    assert MessageType.JOB_FAILED in sent.types()
    assert "could not capture a screenshot" in lines.text
    assert (
        "could not close the browser context: BrowserContext.close: Error" in lines.text
    )
    assert SECRET not in lines.text


def test_an_error_that_passed_through_a_workflow_is_not_quoted(lines: Lines) -> None:
    """Such as one of a task that a workflow left behind, which asyncio reports."""
    page = FakePage()

    async def goto(url: str, **_: Any) -> None:
        raise ConnectionResetError(f"cannot reach {url}")

    page.goto = goto
    caught: list[BaseException] = []
    try:
        asyncio.run(DemoExtractionWorkflow().run(page, {"url": f"http://h/{SECRET}"}))  # type: ignore[arg-type]
    except Exception as error:  # noqa: BLE001
        caught.append(error)

    logger.error("failed", exc_info=caught[0])
    logger.error("failed: %s", caught[0])
    assert "ConnectionResetError" in lines.text
    assert "browserfleet_worker/workflows/demo.py" in lines.text
    assert SECRET not in lines.text


def _text_too(monkeypatch: pytest.MonkeyPatch, log_format: str) -> None:
    monkeypatch.setenv(FORMAT_ENV, log_format)
    configure_logging(logging.INFO)


def _from_a_workflow(fail: Callable[[str], None]) -> Exception:
    """The error of a workflow whose browser call ends as ``fail`` does."""
    page = FakePage()

    async def goto(url: str, **_: Any) -> None:
        fail(url)

    page.goto = goto
    try:
        asyncio.run(DemoExtractionWorkflow().run(page, {"url": f"http://h/{SECRET}"}))  # type: ignore[arg-type]
    except Exception as error:  # noqa: BLE001
        return error
    raise AssertionError("the workflow did not fail")


def _library_error(url: str) -> None:
    raise LookupError(url) from FileNotFoundError(2, "No such file", url)


def _value_error(url: str) -> None:
    raise ValueError(url) from OSError(f"cannot open {url}")


def _group(url: str) -> None:
    raise ExceptionGroup(url, [OSError(url), ExceptionGroup(url, [OSError(url)])])


def _implicit(url: str) -> None:
    try:
        raise ConnectionResetError(url)
    except ConnectionResetError:
        raise KeyError(url)


def _deep(url: str) -> None:
    try:
        _value_error(url)
    except ValueError as error:
        raise PlaywrightError(f"Page.goto: net::ERR_FAILED at {url}") from error


@pytest.mark.parametrize("log_format", ["json", "text"])
@pytest.mark.parametrize(
    ("fail", "inner"),
    [
        (_library_error, "FileNotFoundError"),
        (_value_error, "OSError"),
        (_group, "OSError"),
        (_implicit, "ConnectionResetError"),
        (_deep, "OSError"),
    ],
)
def test_what_led_to_a_workflows_error_is_not_quoted(
    lines: Lines,
    monkeypatch: pytest.MonkeyPatch,
    fail: Callable[[str], None],
    inner: str,
    log_format: str,
) -> None:
    """The inner errors were raised below the workflow, so their own frames do not
    name it."""
    _text_too(monkeypatch, log_format)

    logger.error("failed", exc_info=_from_a_workflow(fail))

    assert inner in lines.text
    assert "browserfleet_worker/workflows/demo.py" in lines.text
    assert ("net::ERR_FAILED" in lines.text) == (fail is _deep)
    assert SECRET not in lines.text


@pytest.mark.parametrize("log_format", ["json", "text"])
@pytest.mark.parametrize("how", ["cause", "context", "member", "before", "after"])
def test_our_error_about_a_workflows_error_keeps_its_own_text(
    lines: Lines, monkeypatch: pytest.MonkeyPatch, how: str, log_format: str
) -> None:
    _text_too(monkeypatch, log_format)
    inner = _from_a_workflow(_value_error)
    ours = BrowserCheckError("the reason we give")
    outer: Exception = ours
    if how == "context":
        ours.__context__ = inner
    elif how == "member":
        outer = ExceptionGroup("g", [ours, inner])
    elif how in ("before", "after"):  # what led to it is a member too, beside it
        assert inner.__cause__ is not None
        first = inner.__cause__.__cause__
        assert isinstance(first, OSError)
        beside = [first, inner]
        outer = ExceptionGroup("g", [ours, *beside[:: 1 if how == "before" else -1]])
    else:
        ours.__cause__ = inner

    logger.error("failed", exc_info=outer)

    assert "the reason we give" in lines.text
    assert "OSError" in lines.text
    assert SECRET not in lines.text


async def _fetch(url: str) -> None:
    raise ConnectionResetError(f"cannot reach {url}")


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_a_task_that_a_workflow_left_behind_is_not_quoted(
    lines: Lines, monkeypatch: pytest.MonkeyPatch, log_format: str
) -> None:
    """Its frames are the library's alone: nothing says that a workflow started it."""
    _text_too(monkeypatch, log_format)
    page = FakePage()

    async def goto(url: str, **_: Any) -> None:
        asyncio.create_task(_fetch(url))
        await asyncio.sleep(0.01)

    page.goto = goto
    asyncio.run(DemoExtractionWorkflow().run(page, {"url": f"http://h/{SECRET}"}))  # type: ignore[arg-type]
    gc.collect()

    assert "Task exception was never retrieved" in lines.text
    assert "ConnectionResetError" in lines.text
    assert "test_worker_logs.py" in lines.text
    assert SECRET not in lines.text


def test_a_thread_that_a_workflow_left_behind_is_not_quoted(lines: Lines) -> None:
    def fetch() -> None:
        raise ConnectionResetError(SECRET)

    # pytest has a hook of its own, so the worker's is called as Python would.
    thread = threading.Thread(target=fetch)
    before, threading.excepthook = (
        threading.excepthook,
        structured_logs._log_uncaught_in_thread,
    )
    try:
        thread.start()
        thread.join()
    finally:
        threading.excepthook = before

    assert "ConnectionResetError" in lines.text
    assert SECRET not in lines.text


def test_a_lost_task_of_our_own_keeps_its_text(lines: Lines) -> None:
    async def lost() -> None:
        raise OSError("disk full")

    lost.__code__ = lost.__code__.replace(
        co_filename="/x/browserfleet_worker/agent/own.py"
    )

    async def leave() -> None:
        asyncio.create_task(lost())
        await asyncio.sleep(0.01)

    asyncio.run(leave())
    gc.collect()

    [error] = lines.one(logger="asyncio")["exception"]
    assert error["message"] == "disk full"


def test_a_failed_launch_keeps_its_text(lines: Lines) -> None:
    """Only its text says that the sandbox is the reason, and it has seen no input."""

    class NoSandbox(FakeEnvironment):
        async def launch_browser(self, *_: Any, **__: Any) -> Any:
            raise PlaywrightError("BrowserType.launch: Chromium sandboxing failed!")

    _run_jobs(Gated(), dispatch_payload_for(), environment=NoSandbox())

    line = lines.one(level="ERROR")
    assert "sandboxing failed" in line["message"]
    assert "sandboxing" not in json.dumps(line["exception"])


# ----------------------------------------------------------------------------- IDs


class _Steps(Gated):
    """Logs before and after it is released, as code called by a workflow would."""

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        logger.info("before %s", input_payload["url"])
        result = await super().run(page, input_payload)
        logger.info("after %s", input_payload["url"])
        return result


def _message(worker: WorkerConfig, message_type: MessageType, payload: Any) -> str:
    return encode_message(
        make_envelope(
            message_type=message_type, worker_id=worker.worker_id, payload=payload
        )
    )


def _client(
    worker: WorkerConfig,
    connections: Connections,
    workflow: Any,
    environment: Any = None,
) -> WorkerClient:
    async def sleep(delay: float) -> None:
        if delay >= 60:  # the heartbeat interval in these messages
            await asyncio.Event().wait()

    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", workflow)
    return WorkerClient(
        worker,
        connector=connections,
        sleep=sleep,
        execution_manager=ExecutionManager(environment or FakeEnvironment(), registry),
    )


def _run_jobs(
    workflow: Any, *jobs: JobDispatchPayload, environment: Any = None
) -> Socket:
    """Run these jobs side by side on one connection, then stop the client."""
    worker = config(max_concurrency=max(1, len(jobs)))
    socket = Socket(
        _message(worker, MessageType.WORKER_REGISTERED, _registered(worker.worker_id)),
        *(_message(worker, MessageType.JOB_DISPATCH, job) for job in jobs),
    )
    client = _client(worker, Connections(socket), workflow, environment)

    async def steps(running: asyncio.Task[None]) -> None:
        if isinstance(workflow, Gated):
            await until(lambda: workflow.started == len(jobs) or bool(_ended(socket)))
            workflow.release.set()
        await until(lambda: _ended(socket) == len(jobs))
        await until(lambda: client.active_jobs_count == 0)
        await stop(client, running)

    drive(client, steps)
    return socket


def _ended(socket: Socket) -> int:
    return len(socket.messages(MessageType.JOB_COMPLETED, MessageType.JOB_FAILED))


def test_ids_do_not_cross_runs(lines: Lines) -> None:
    jobs = [dispatch_payload_for(url=f"http://h/{n}") for n in range(4)]
    for number, job in enumerate(jobs, 1):
        job.attempt_number = number

    _run_jobs(_Steps(), *jobs)

    executions: set[str] = set()
    for number, job in enumerate(jobs, 1):
        mine = lines.matching(job_id=str(job.job_id))
        assert [line["message"] for line in mine] == [
            f"job {job.job_id} started",
            f"before {job.input['url']}",
            f"after {job.input['url']}",
            f"job {job.job_id} completed",
        ]
        for line in mine:
            assert line["dispatch_id"] == str(job.dispatch_id)
            assert line["attempt_number"] == number
            assert "connection_id" not in line
        [execution] = {line["execution_id"] for line in mine}
        executions.add(execution)
    assert len(executions) == len(jobs)


def test_ids_do_not_cross_runs_after_a_reconnect(lines: Lines) -> None:
    worker = config()
    first_id, second_id = uuid4(), uuid4()
    job, stranger = dispatch_payload_for(), dispatch_payload_for()
    dispatched = _message(worker, MessageType.JOB_DISPATCH, job)
    first, second = (
        Socket(
            _message(
                worker,
                MessageType.WORKER_REGISTERED,
                _registered(worker.worker_id, connection_id),
            ),
            dispatched,  # the second time it is a repeat
        )
        for connection_id in (first_id, second_id)
    )
    second.incoming.put_nowait(
        _message(
            worker,
            MessageType.JOB_CANCEL,
            JobCancelPayload(
                job_id=stranger.job_id,
                dispatch_id=stranger.dispatch_id,
                lease_id=stranger.lease_id,
                reason="test",
            ),
        )
    )
    second.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
    connections = Connections(first)
    workflow = _Steps()
    client = _client(worker, connections, workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        first.drop()
        connections.offer(second)
        await until(lambda: MessageType.WORKER_HEARTBEAT in second.types())
        workflow.release.set()
        await until(lambda: MessageType.JOB_COMPLETED in second.types())
        await stop(client, running)

    drive(client, steps)

    connected = lines.matching(event="worker.connected")
    assert [line["connection_id"] for line in connected] == [
        str(first_id),
        str(second_id),
    ]
    [lost] = [line for line in lines.all() if "reconnecting" in line["message"]]
    assert "connection_id" not in lost and "job_id" not in lost
    [repeat] = [line for line in lines.all() if "repeated dispatch" in line["message"]]
    assert repeat["dispatch_id"] == str(job.dispatch_id)
    assert repeat["connection_id"] == str(second_id)
    [unknown] = [line for line in lines.all() if "not running" in line["message"]]
    assert unknown["job_id"] == str(stranger.job_id)
    after = [line for line in lines.all() if line["message"].startswith("after ")]
    for line in (*after, lines.one(event="run.finished")):
        assert line["job_id"] == str(job.job_id)
        assert "connection_id" not in line


def test_ids_do_not_cross_runs_on_shutdown(lines: Lines) -> None:
    """A signal's handler runs in the context of whatever it interrupted."""

    class Interrupted(Gated):
        async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
            signal.raise_signal(signal.SIGINT)
            return await super().run(page, input_payload)

    worker = config()
    job = dispatch_payload_for()
    socket = Socket(
        _message(worker, MessageType.WORKER_REGISTERED, _registered(worker.worker_id)),
        _message(worker, MessageType.JOB_DISPATCH, job),
    )
    client = _client(worker, Connections(socket), Interrupted())
    shutdown = main_module._Shutdown()
    try:
        asyncio.run(asyncio.wait_for(shutdown.run(client), 7))
    finally:
        shutdown.restore()

    [requested] = [
        line for line in lines.all() if "shutdown requested" in line["message"]
    ]
    assert not {"job_id", "dispatch_id", "execution_id"} & set(requested)
    finished = lines.one(event="run.finished")
    assert finished["job_id"] == str(job.job_id)
    assert finished["error_code"] == "WORKER_SHUTDOWN"


def test_ids_do_not_come_from_the_browser_driver(lines: Lines, page_url: str) -> None:
    """The first job starts the driver, which then serves every job after it."""

    class Listens:
        async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
            heard = asyncio.Event()

            def hear(_: Any) -> None:
                logger.info("page event")
                heard.set()

            page.on("console", hear)
            await page.goto(input_payload["url"])
            await heard.wait()
            logger.info("in the job")
            return {}

    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", Listens())

    async def run() -> None:
        await _require_chromium()
        environment = DockerLinuxEnvironment()
        manager = ExecutionManager(environment, registry)

        async def job(name: str) -> None:
            with log_context(job_id=name):
                result = await manager.execute_job(
                    dispatch_payload_for(url=page_url, timeout_seconds=60)
                )
                assert result.success, result.error_message

        try:
            await asyncio.create_task(job("first"))
            await asyncio.create_task(job("second"))
        finally:
            await manager.close()

    asyncio.run(run())

    events = lines.matching(message="page event")
    assert len(events) == 2
    assert not any("job_id" in line for line in events)
    assert [line["job_id"] for line in lines.matching(message="in the job")] == [
        "first",
        "second",
    ]


def test_the_end_of_a_run_and_its_upload_keep_the_ids(
    lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    def put(url: str, data: bytes) -> None:
        logger.info("uploading")

    async def fail(*_: Any) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(client_module, "_put", put)
    job = dispatch_payload_for()
    job.artifact_policy.screenshots = "always"
    job.screenshot_upload = ArtifactUploadSpec(
        artifact_id=uuid4(), url=f"http://storage/{SECRET}"
    )
    _run_jobs(Gated(), job)
    assert lines.one(message="uploading")["job_id"] == str(job.job_id)

    # Fails past every handler of the task itself, for the callback to report.
    broken = dispatch_payload_for()
    monkeypatch.setattr(WorkerClient, "_run_job", fail)
    worker = config()
    socket = Socket(
        _message(worker, MessageType.WORKER_REGISTERED, _registered(worker.worker_id)),
        _message(worker, MessageType.JOB_DISPATCH, broken),
        control(worker, MessageType.SERVER_PING),
    )
    client = _client(worker, Connections(socket), Gated())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        await until(lambda: client.active_jobs_count == 0)
        await stop(client, running)

    drive(client, steps)
    [line] = [line for line in lines.all() if "was not reported" in line["message"]]
    assert line["job_id"] == str(broken.job_id)
    assert "connection_id" not in line
    assert SECRET not in lines.text


@pytest.mark.parametrize(
    ("result", "error_code"),
    [
        ({"x": "y" * 70_000}, "RESULT_TOO_LARGE"),
        ({"x": object()}, "RESULT_NOT_SERIALIZABLE"),
    ],
    ids=["large", "object"],
)
def test_a_result_that_cannot_be_sent_is_a_failed_run(
    lines: Lines, result: dict[str, Any], error_code: str
) -> None:
    class Returns:
        async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
            return result

    socket = _run_jobs(Returns(), dispatch_payload_for())

    [failed] = socket.messages(MessageType.JOB_FAILED)
    line = lines.one(event="run.finished")
    assert line["error_code"] == failed.payload["error_code"] == error_code
    assert line["outcome"] == "failed"


def test_a_cancelled_run_is_logged_as_cancelled(lines: Lines) -> None:
    worker = config()
    job = dispatch_payload_for()
    socket = Socket(
        _message(worker, MessageType.WORKER_REGISTERED, _registered(worker.worker_id)),
        _message(worker, MessageType.JOB_DISPATCH, job),
    )
    workflow = Gated()
    client = _client(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        cancel = JobCancelPayload(
            job_id=job.job_id,
            dispatch_id=job.dispatch_id,
            lease_id=job.lease_id,
            reason="test",
        )
        socket.incoming.put_nowait(_message(worker, MessageType.JOB_CANCEL, cancel))
        await until(lambda: MessageType.JOB_CANCELLED in socket.types())
        await stop(client, running)

    drive(client, steps)

    line = lines.one(event="run.finished")
    assert (line["outcome"], line["error_code"]) == ("cancelled", "JOB_CANCELLED")
