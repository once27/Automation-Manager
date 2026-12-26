"""SIGTERM and Ctrl+C: stop taking work, report the running job, exit cleanly."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from browserfleet_worker import client as client_module
from browserfleet_worker import main as main_module
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import WorkerClient, WorkerTransport, connect_websocket
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    ArtifactUploadSpec,
    MessageEnvelope,
    MessageType,
    decode_message,
    make_envelope,
)
from browserfleet_worker.workflows.registry import WorkflowRegistry
from server_replies import reply_to
from test_client import registered
from test_config import config_payload
from test_execution import FakeEnvironment, dispatch_payload_for
from trace_fakes import RecordingContext, RecordingEnvironment

# Docker sends SIGKILL after 10 seconds; every case here must be far inside that.
PROMPT_SECONDS = 3
# For cases that sit out a grace period: still inside the worker's own deadline.
WIND_DOWN_SECONDS = 7


class _OpenTransport:
    """A live socket: recv waits until the server has something to say."""

    def __init__(self, *incoming: str) -> None:
        self.incoming: asyncio.Queue[str] = asyncio.Queue()
        for message in incoming:
            self.incoming.put_nowait(message)
        self.sent: list[str] = []
        self.closed = False

    async def send(self, data: str) -> None:
        self.sent.append(data)
        if (answer := reply_to(data)) is not None:
            self.incoming.put_nowait(answer)

    async def recv(self) -> str:
        return await self.incoming.get()

    async def close(self) -> None:
        self.closed = True

    def messages(self) -> list[MessageEnvelope]:
        return [decode_message(item) for item in self.sent]

    def types(self) -> list[MessageType]:
        return [message.message_type for message in self.messages()]


class _Environment(FakeEnvironment):
    def __init__(self) -> None:
        super().__init__()
        self.contexts: list[Any] = []
        self.browsers_closed = 0
        self.stopped = False

    async def create_context(self, browser: Any, options: Any = None) -> Any:
        context = await super().create_context(browser, options)
        self.contexts.append(context)
        return context

    async def close_browser(self, browser: Any) -> None:
        self.browsers_closed += 1
        await super().close_browser(browser)

    async def stop(self) -> None:
        self.stopped = True


class _Blocks:
    """A workflow that never finishes by itself."""

    def __init__(self) -> None:
        self.running = asyncio.Event()

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        self.running.set()
        await asyncio.Event().wait()
        return {}


class _Succeeds:
    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}


def _dispatch(config: WorkerConfig, upload: ArtifactUploadSpec | None = None) -> str:
    payload = dispatch_payload_for()
    payload.screenshot_upload = upload
    if upload is not None:
        payload.artifact_policy.screenshots = "always"
    return make_envelope(
        message_type=MessageType.JOB_DISPATCH,
        worker_id=config.worker_id,
        payload=payload,
    ).model_dump_json()


def _client(
    config: WorkerConfig,
    transport: _OpenTransport,
    workflow: Any = None,
    environment: _Environment | None = None,
) -> WorkerClient:
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", workflow or _Succeeds())

    async def connector(_: WorkerConfig) -> WorkerTransport:
        return transport

    return WorkerClient(
        config,
        connector=connector,
        execution_manager=ExecutionManager(environment or _Environment(), registry),
    )


async def _shut_down_when(
    client: WorkerClient,
    ready: Callable[[], Awaitable[None]],
    limit: float = PROMPT_SECONDS,
) -> None:
    running = asyncio.create_task(client.run())
    try:
        async with asyncio.timeout(limit):
            await ready()
            client.request_shutdown()
            await running
    finally:
        running.cancel()


async def _until(condition: Callable[[], bool]) -> None:
    while not condition():
        await asyncio.sleep(0.01)


def _config() -> WorkerConfig:
    return WorkerConfig.model_validate(config_payload())


def test_idle_worker_closes_and_returns() -> None:
    config = _config()
    environment = _Environment()

    async def run() -> _OpenTransport:
        transport = _OpenTransport(registered(config.worker_id))
        client = _client(config, transport, environment=environment)
        await _shut_down_when(client, lambda: _until(transport.incoming.empty))
        return transport

    transport = asyncio.run(run())

    # No worker.draining: the API keeps that until an operator enables the worker.
    assert transport.types() == [MessageType.WORKER_REGISTER]
    assert transport.closed is True
    assert environment.stopped is True


def test_running_job_is_reported_failed_and_its_browser_closed() -> None:
    config = _config()
    environment = _Environment()

    async def run() -> _OpenTransport:
        workflow = _Blocks()
        transport = _OpenTransport(registered(config.worker_id), _dispatch(config))
        client = _client(config, transport, workflow, environment)
        await _shut_down_when(client, lambda: _until(workflow.running.is_set))
        assert client.active_jobs_count == 0
        return transport

    transport = asyncio.run(run())
    messages = {
        message.message_type: message.payload for message in transport.messages()
    }
    started = messages[MessageType.JOB_STARTED]
    failed = messages[MessageType.JOB_FAILED]

    assert failed["error_code"] == "WORKER_SHUTDOWN"
    assert failed["error_message"]
    for key in ("job_id", "dispatch_id", "lease_id", "execution_id"):
        assert failed[key] == started[key]
    assert failed["started_at"] is not None
    assert MessageType.JOB_COMPLETED not in transport.types()
    assert MessageType.WORKER_DRAINING not in transport.types()
    assert [context.closed for context in environment.contexts] == [True]
    assert environment.browsers_closed == 1
    assert environment.stopped is True
    assert transport.closed is True


def test_dispatch_arriving_during_wind_down_is_handed_back() -> None:
    config = _config()
    environment = _Pauses("close_context", 0.3)

    async def run() -> _OpenTransport:
        workflow = _Blocks()
        transport = _OpenTransport(registered(config.worker_id), _dispatch(config))
        client = _client(config, transport, workflow, environment)
        running = asyncio.create_task(client.run())
        try:
            async with asyncio.timeout(PROMPT_SECONDS):
                await workflow.running.wait()
                client.request_shutdown()
                await environment.reached.wait()  # the loop has stopped reading
                transport.incoming.put_nowait(_dispatch(config))
                await running
        finally:
            running.cancel()
        return transport

    transport = asyncio.run(run())

    assert transport.types().count(MessageType.JOB_ACCEPTED) == 1
    # Read once the running job has been reported, just before the socket closes.
    last = transport.messages()[-1]
    assert last.message_type is MessageType.JOB_REJECTED
    assert last.payload["reason"] == "worker is shutting down"


def test_finished_job_is_still_reported_when_the_upload_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config()
    uploading = threading.Event()
    release = threading.Event()

    def hangs(url: str, data: bytes) -> None:
        uploading.set()
        release.wait(30)

    monkeypatch.setattr(client_module, "_put", hangs)
    upload = ArtifactUploadSpec(
        artifact_id=dispatch_payload_for().job_id, url="http://storage.test/x"
    )

    async def run() -> _OpenTransport:
        transport = _OpenTransport(
            registered(config.worker_id), _dispatch(config, upload)
        )
        client = _client(config, transport)
        await _shut_down_when(
            client, lambda: _until(uploading.is_set), limit=WIND_DOWN_SECONDS
        )
        return transport

    started = time.monotonic()
    try:
        transport = asyncio.run(run())
        elapsed = time.monotonic() - started
    finally:
        release.set()
    completed = [
        m for m in transport.messages() if m.message_type is MessageType.JOB_COMPLETED
    ]

    assert [m.payload["artifact_ids"] for m in completed] == [[]]
    # asyncio.run must not sit waiting for the upload thread either.
    assert elapsed < WIND_DOWN_SECONDS


class _Pauses(_Environment):
    """Stops inside one step of the job, for a moment or for good."""

    def __init__(self, step: str, seconds: float | None) -> None:
        super().__init__()
        self.step = step
        self.seconds = seconds
        self.reached = asyncio.Event()

    async def _pause(self, step: str) -> None:
        if step != self.step:
            return
        self.reached.set()
        if self.seconds is None:
            await asyncio.Event().wait()
        else:
            await asyncio.sleep(self.seconds)

    async def capture_screenshot(self, page: Any) -> bytes | None:
        await self._pause("screenshot")
        return b"png"

    async def create_context(self, browser: Any, options: Any = None) -> Any:
        await self._pause("create_context")
        return await super().create_context(browser, options)

    async def close_context(self, context: Any) -> None:
        await self._pause("close_context")
        await super().close_context(context)


def _shut_down_during(
    environment: _Pauses, workflow: Any, *, timeout_seconds: int = 60
) -> _OpenTransport:
    config = _config()
    payload = dispatch_payload_for(timeout_seconds=timeout_seconds)
    payload.artifact_policy.screenshots = (
        "always" if timeout_seconds == 60 else "on_failure"
    )
    dispatch = make_envelope(
        message_type=MessageType.JOB_DISPATCH,
        worker_id=config.worker_id,
        payload=payload,
    ).model_dump_json()
    transport = _OpenTransport(registered(config.worker_id), dispatch)

    async def run() -> None:
        client = _client(config, transport, workflow, environment)
        await _shut_down_when(
            client,
            lambda: _until(environment.reached.is_set),
            limit=WIND_DOWN_SECONDS,
        )

    asyncio.run(run())
    return transport


@pytest.mark.parametrize("step", ["screenshot", "close_context"])
@pytest.mark.parametrize("seconds", [0.3, None], ids=["slow", "hung"])
def test_finished_job_keeps_its_result(step: str, seconds: float | None) -> None:
    environment = _Pauses(step, seconds)

    transport = _shut_down_during(environment, _Succeeds())

    assert MessageType.JOB_FAILED not in transport.types()
    [completed] = [
        m for m in transport.messages() if m.message_type is MessageType.JOB_COMPLETED
    ]
    assert completed.payload["result"] == {"ok": True}
    assert environment.browsers_closed == 1
    assert environment.stopped is True


@pytest.mark.parametrize("step", ["screenshot", "close_context"])
def test_timed_out_job_stays_timed_out(step: str) -> None:
    environment = _Pauses(step, 0.3)

    transport = _shut_down_during(environment, _Blocks(), timeout_seconds=1)

    [failed] = [
        m for m in transport.messages() if m.message_type is MessageType.JOB_FAILED
    ]
    assert failed.payload["error_code"] == "JOB_TIMEOUT"
    assert environment.browsers_closed == 1


def test_longest_wind_down_after_a_finished_job_fits_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()

    def hangs(url: str, data: bytes) -> None:
        release.wait(30)

    class _EverythingHangs(_Pauses):
        async def capture_screenshot(self, page: Any) -> bytes | None:
            # Uses almost all of its grace and still succeeds, so that there is
            # an upload to hang as well: the longest way through.
            self.reached.set()
            await asyncio.sleep(1.3)
            return b"png"

        async def close_context(self, context: Any) -> None:
            await asyncio.Event().wait()

        async def close_browser(self, browser: Any) -> None:
            self.browsers_closed += 1
            await asyncio.Event().wait()

        async def stop(self) -> None:
            self.stopped = True
            await asyncio.Event().wait()

    monkeypatch.setattr(client_module, "_put", hangs)
    config = _config()
    environment = _EverythingHangs("", None)
    upload = ArtifactUploadSpec(
        artifact_id=dispatch_payload_for().job_id, url="http://storage.test/x"
    )
    transport = _OpenTransport(registered(config.worker_id), _dispatch(config, upload))

    async def run() -> None:
        client = _client(config, transport, _Succeeds(), environment)
        await _shut_down_when(
            client,
            lambda: _until(environment.reached.is_set),
            limit=main_module._SHUTDOWN_DEADLINE_SECONDS,  # pyright: ignore[reportPrivateUsage]
        )

    try:
        asyncio.run(run())
    finally:
        release.set()

    assert MessageType.JOB_COMPLETED in transport.types()
    assert environment.browsers_closed == 1
    assert environment.stopped is True
    assert transport.closed is True


@pytest.mark.parametrize("when", ["the workflow runs", "the trace is saved"])
def test_a_shutdown_gives_up_a_trace_and_removes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """At once: the wind-down has no time to spare. And no password stays behind."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    config = _config()
    payload = dispatch_payload_for(timeout_seconds=60)
    payload.artifact_kinds = ["log", "trace"]
    payload.artifact_policy.trace = "always"
    transport = _OpenTransport(
        registered(config.worker_id),
        make_envelope(
            message_type=MessageType.JOB_DISPATCH,
            worker_id=config.worker_id,
            payload=payload,
        ).model_dump_json(),
    )
    recorder = RecordingEnvironment()
    environment = _Environment()
    environment.context = RecordingContext(environment.page, recorder)
    environment.launch_browser = recorder.launch_browser
    saving = asyncio.Event()

    async def hangs() -> None:
        saving.set()
        await asyncio.Event().wait()

    recorder.on_stop = hangs
    blocks = _Blocks()
    finished = when == "the trace is saved"

    async def run() -> None:
        workflow = _Succeeds() if finished else blocks
        client = _client(config, transport, workflow, environment)
        ready = saving if finished else blocks.running

        async def recording() -> None:
            await ready.wait()
            assert [path.name for path in tmp_path.rglob("*.trace")] == ["x.trace"]

        await _shut_down_when(client, recording)

    asyncio.run(run())

    outcome = MessageType.JOB_COMPLETED if finished else MessageType.JOB_FAILED
    assert outcome in transport.types()
    assert MessageType.JOB_ARTIFACTS_READY not in transport.types()
    assert len(recorder.stops) == (1 if finished else 0)
    assert list(tmp_path.iterdir()) == []


def test_removing_recordings_does_not_hold_up_a_shutdown(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    release = threading.Event()
    monkeypatch.setattr(client_module, "_REMOVE_UNTIL_SECONDS", 0.5)
    config = _config()
    transport = _OpenTransport(registered(config.worker_id))

    async def run() -> None:
        client = _client(config, transport)
        monkeypatch.setattr(
            client._captures,  # pyright: ignore[reportPrivateUsage]
            "close",
            lambda: release.wait(30),
        )
        await _shut_down_when(client, lambda: _until(transport.incoming.empty))

    started = time.monotonic()
    try:
        asyncio.run(run())
        assert time.monotonic() - started < PROMPT_SECONDS
    finally:
        release.set()

    assert "not all recordings were removed in time" in caplog.text


def test_shutdown_interrupts_browser_startup() -> None:
    environment = _Pauses("create_context", None)

    transport = _shut_down_during(environment, _Succeeds())

    [failed] = [
        m for m in transport.messages() if m.message_type is MessageType.JOB_FAILED
    ]
    assert failed.payload["error_code"] == "WORKER_SHUTDOWN"
    assert environment.browsers_closed == 1


def test_shutdown_while_connecting() -> None:
    cancelled = False

    async def connector(_: WorkerConfig) -> WorkerTransport:
        nonlocal cancelled
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled = True
            raise
        raise AssertionError("unreachable")

    async def run() -> None:
        client = WorkerClient(
            _config(),
            connector=connector,
            execution_manager=ExecutionManager(_Environment()),
        )
        await _shut_down_when(client, lambda: asyncio.sleep(0.05))

    asyncio.run(run())

    assert cancelled is True


def test_shutdown_while_waiting_for_registration() -> None:
    async def run() -> _OpenTransport:
        transport = _OpenTransport()
        await _shut_down_when(
            _client(_config(), transport), lambda: asyncio.sleep(0.05)
        )
        return transport

    assert asyncio.run(run()).closed is True


def test_shutdown_while_backing_off() -> None:
    backing_off = asyncio.Event()
    attempts = 0

    async def connector(_: WorkerConfig) -> WorkerTransport:
        nonlocal attempts
        attempts += 1
        raise OSError("unreachable")

    async def sleep(_: float) -> None:
        backing_off.set()
        await asyncio.Event().wait()

    async def run() -> None:
        client = WorkerClient(
            _config(),
            connector=connector,
            sleep=sleep,
            execution_manager=ExecutionManager(_Environment()),
        )

        async def ready() -> None:
            await backing_off.wait()

        await _shut_down_when(client, ready)

    asyncio.run(run())

    assert attempts == 1


def test_shutdown_during_the_real_opening_handshake() -> None:
    """A server that accepts TCP and then says nothing."""
    with socket.create_server(("127.0.0.1", 0)) as silent:
        endpoint = f"ws://127.0.0.1:{silent.getsockname()[1]}"
        config = _config().model_copy(update={"endpoint": endpoint})

        async def run() -> None:
            client = WorkerClient(
                config,
                connector=connect_websocket,
                execution_manager=ExecutionManager(_Environment()),
            )
            await _shut_down_when(client, lambda: asyncio.sleep(0.2))

        asyncio.run(run())


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_signal_ends_the_command_with_exit_code_zero(
    signum: signal.Signals, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config()
    workflow_state: dict[str, Any] = {}

    def load_config(_: Path) -> WorkerConfig:
        return config

    def build_client(_: WorkerConfig) -> WorkerClient:
        workflow = _Blocks()
        transport = _OpenTransport(registered(config.worker_id), _dispatch(config))
        workflow_state.update(transport=transport)
        client = _client(config, transport, workflow)

        async def raise_when_running() -> None:
            await workflow.running.wait()
            signal.raise_signal(signum)

        run = client.run

        async def run_and_signal() -> None:
            sender = asyncio.create_task(raise_when_running())
            try:
                async with asyncio.timeout(PROMPT_SECONDS):
                    await run()
            finally:
                sender.cancel()

        client.run = run_and_signal  # type: ignore[method-assign]
        return client

    # Stand-ins, so that a missing handler fails the test instead of ending pytest.
    def unhandled(number: int, frame: Any) -> None:
        raise AssertionError(f"signal {number} was not handled by the worker")

    previous = {
        number: signal.signal(number, unhandled)
        for number in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        monkeypatch.setattr(main_module, "load_config", load_config)
        monkeypatch.setattr(main_module, "WorkerClient", build_client)

        assert main_module.main(["--config", "worker.json"]) == 0
        assert signal.getsignal(signal.SIGTERM) is unhandled
        assert signal.getsignal(signal.SIGINT) is unhandled
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)

    assert MessageType.JOB_FAILED in workflow_state["transport"].types()


def test_job_that_breaks_as_shutdown_arrives_is_reported_as_the_shutdown() -> None:
    """Ctrl+C reaches the browser too, which can fail the job before we cancel it."""
    config = _config()
    transport = _OpenTransport(registered(config.worker_id), _dispatch(config))
    clients: list[WorkerClient] = []

    class _DiesWithTheWorker:
        async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
            clients[0].request_shutdown()
            raise RuntimeError("browser has been closed")

    async def run() -> None:
        clients.append(_client(config, transport, _DiesWithTheWorker()))
        async with asyncio.timeout(PROMPT_SECONDS):
            await clients[0].run()

    asyncio.run(run())
    [failed] = [
        m for m in transport.messages() if m.message_type is MessageType.JOB_FAILED
    ]

    assert failed.payload["error_code"] == "WORKER_SHUTDOWN"


@pytest.mark.parametrize("early", [False, True])
def test_a_stop_cancels_what_runs_beside_the_client_once(early: bool) -> None:
    """A second cancel would interrupt its cleanup. ``early``: the signal came just
    before the client starts, and its own call on the loop is still to be made."""
    besides: list[asyncio.Task[Any]] = []
    steps: list[str] = []

    class _EndsAtOnce:
        def __init__(self) -> None:
            self.stopped = asyncio.Event()

        def request_shutdown(self) -> None:
            self.stopped.set()

        async def run(self) -> None:
            besides.extend(
                task
                for task in asyncio.all_tasks()
                if getattr(task.get_coro(), "__name__", "") == "beside"
            )
            await self.stopped.wait()
            await asyncio.sleep(0.02)  # the cleanup beside it has begun by now

    async def beside() -> None:
        steps.append("began")
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.1)
            steps.append("cleaned up")

    async def nothing() -> None:
        pass

    async def run() -> None:
        loop = asyncio.get_running_loop()
        shutdown = main_module._Shutdown()  # pyright: ignore[reportPrivateUsage]
        try:
            # As the startup check does: from here on a signal finds the loop.
            assert await shutdown.until_stopped(nothing())
            if early:
                shutdown.request_stop()
            else:
                loop.call_later(0.05, shutdown.request_stop)
            client: Any = _EndsAtOnce()
            async with asyncio.timeout(PROMPT_SECONDS):
                await shutdown.run(client, beside())
        finally:
            shutdown.restore()

    asyncio.run(run())

    assert [task.cancelling() for task in besides] == [1]
    # One that was cancelled before it began has nothing to clean up.
    assert steps == ([] if early else ["began", "cleaned up"])


# The command line in a child process, with a client that will not stop cleanly.
_STUCK_WORKER = """
import asyncio, logging, os, signal, sys, threading, time
from types import SimpleNamespace
from uuid import uuid4
from pydantic import SecretStr
from browserfleet_worker import main as main_module

main_module._SHUTDOWN_DEADLINE_SECONDS = 1
stuck, cause, stderr = sys.argv[1:]

def leave_nothing_behind():
    time.sleep(60)
    os._exit(9)

threading.Thread(target=leave_nothing_behind, daemon=True).start()

shutdowns = []

class Shutdown(main_module._Shutdown):
    def __init__(self):
        super().__init__()
        shutdowns.append(self)

main_module._Shutdown = Shutdown

async def fill_stderr():
    # Returns once a thread is held in a write, with the log handler's lock.
    written = 0

    def write():
        nonlocal written
        while True:
            # Less than a Windows pipe holds (4096), or the first write never ends.
            logging.getLogger("filler").warning("x" * 400)
            written += 1

    threading.Thread(target=write, daemon=True).start()
    seen = 0
    while written == 0 or seen != written:
        seen = written
        await asyncio.sleep(0.5)

class Client:
    def __init__(self, config):
        pass

    def request_shutdown(self):
        pass

    async def run(self):
        if stderr == "full":
            await fill_stderr()
        print("stopping", flush=True)
        if cause == "signal":
            signal.raise_signal(signal.SIGTERM)
        else:  # on another thread, as the parent watch does
            threading.Thread(target=shutdowns[0]._parent_gone, daemon=True).start()
        if stuck == "client":
            await asyncio.Event().wait()
        # Left running, as a hung DNS lookup would be: asyncio.run waits for it.
        asyncio.get_running_loop().run_in_executor(None, time.sleep, 30)

# Only what the command reads of it: a plain worker, with the client below.
main_module.load_config = lambda path: SimpleNamespace(
    environment="docker", worker_id=uuid4(), credential=SecretStr("c" * 32)
)
main_module.WorkerClient = Client
sys.exit(main_module.main(["--config", "worker.json"]))
"""


@pytest.mark.parametrize(
    ("stuck", "exit_code"), [("client", 1), ("leftover thread", 0)]
)
def test_shutdown_has_a_hard_deadline(stuck: str, exit_code: int) -> None:
    environment = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])}
    done = subprocess.run(
        [sys.executable, "-c", _STUCK_WORKER, stuck, "signal", "read"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )

    assert done.returncode == exit_code, done.stderr
    assert "shutdown deadline passed" in done.stderr


@pytest.mark.parametrize(
    ("stuck", "cause", "exit_code"),
    [
        ("client", "signal", 1),
        ("leftover thread", "signal", 0),
        ("leftover thread", "parent gone", 1),
    ],
)
def test_the_hard_deadline_holds_when_nobody_reads_the_log(
    stuck: str, cause: str, exit_code: int
) -> None:
    """A full pipe holds every log call for ever, also those made while stopping."""
    with subprocess.Popen(
        [sys.executable, "-c", _STUCK_WORKER, stuck, cause, "full"],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,  # not read before the process has ended
    ) as process:
        try:
            # Less than the leftover thread's 30 s, after which it would end anyway.
            code = process.wait(20)
        finally:
            process.kill()
        assert process.stdout is not None and process.stderr is not None
        reached, log = process.stdout.read(), process.stderr.read()

    assert reached.split() == [b"stopping"], log[-2000:]
    assert code == exit_code


# The program itself, told to stop during its startup check with its log stuck.
_STOPPED_AT_STARTUP = (
    _STUCK_WORKER.partition("class Client:")[0]
    + """
import runpy

class Environment:
    async def stop(self):
        pass

async def check(shutdown):
    if stderr == "full":
        await fill_stderr()
    print("stopping", flush=True)
    if cause == "signal":
        signal.raise_signal(signal.SIGTERM)
    elif cause == "parent gone":
        threading.Thread(target=shutdown._parent_gone, daemon=True).start()
    else:  # what a request to close the hidden window comes to
        event = main_module._CTRL_SHUTDOWN_EVENT
        threading.Thread(
            target=shutdown.console_event, args=(event,), daemon=True
        ).start()
    await asyncio.sleep(60)

async def run(path, shutdown):
    await main_module._startup_check(check(shutdown), Environment(), shutdown)

main_module._run = run
sys.argv = ["browserfleet_worker", "--config", "worker.json"]
runpy.run_module("browserfleet_worker", run_name="__main__")
"""
)


@pytest.mark.parametrize("stderr", ["full", "read"])
@pytest.mark.parametrize(
    ("cause", "exit_code"), [("signal", 0), ("close request", 0), ("parent gone", 1)]
)
def test_a_stop_during_startup_ends_the_process(
    cause: str, exit_code: int, stderr: str
) -> None:
    """Python's own exit waits for the log line that nobody lets a thread write."""
    with subprocess.Popen(
        [sys.executable, "-c", _STOPPED_AT_STARTUP, "startup", cause, stderr],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,  # not read before the process has ended
    ) as process:
        try:
            code = process.wait(20)
        finally:
            process.kill()
        assert process.stdout is not None and process.stderr is not None
        reached, log = process.stdout.read(), process.stderr.read()

    assert reached.split() == [b"stopping"], log[-2000:]
    assert code == exit_code
    if cause == "parent gone" and stderr == "read":
        assert b"the parent process has gone" in log


def test_a_caller_of_the_command_is_not_ended_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run(path: Path, shutdown: Any) -> None:
        shutdown.request_stop()

    monkeypatch.setattr(main_module, "_run", run)

    assert main_module.main(["--config", "worker.json"]) == 0

    waiting = [
        thread
        for thread in threading.enumerate()
        if isinstance(thread, threading.Timer) and not thread.finished.is_set()
    ]
    assert waiting == []
