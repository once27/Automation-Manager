# pyright: reportPrivateUsage=false
"""The client's part of a persistent run: what it offers, the moving of the sealed
state to and from storage, and ending session jobs when it is cut off."""

from __future__ import annotations

import asyncio
import base64
import logging
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import uuid4

import pytest
from browserfleet_worker import client as client_module
from browserfleet_worker import session_snapshot
from browserfleet_worker.agent.execution_manager import (
    ExecutionManager,
    ExecutionResult,
    ProgressReporter,
    SessionLoader,
)
from browserfleet_worker.capture_folder import CaptureFolders
from browserfleet_worker.client import WorkerClient, connect_websocket
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    ExecutionSpec,
    JobDispatchPayload,
    JobLeaseRenewPayload,
    MessageType,
    SessionBinding,
    SessionGrant,
    SessionRestore,
    SessionSave,
    decode_message,
    encode_message,
    make_envelope,
)
from browserfleet_worker.workflows.registry import WorkflowRegistry
from pydantic import SecretStr
from test_client import registered
from test_concurrent_jobs import (
    Connections,
    Immediate,
    Socket,
    drive,
    stop,
    until,
)
from test_config import config_payload
from test_execution import FakeEnvironment, dispatch_payload_for

KEY_TEXT = base64.b64encode(b"k" * 32).decode()
SIGNATURE = "signature-canary-0123456789"
SAVED_STATE = b"BFS1-the-old-state"
NEW_STATE = b"BFS1-the-new-state"


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BROWSERFLEET_CHROMIUM_SANDBOX", "1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(client_module, "_STATE_RETRY_SECONDS", 0)


class Storage:
    """Stands in for object storage behind the signed links."""

    def __init__(self) -> None:
        self.gets = 0
        self.puts: list[bytes] = []
        self.get_status = 200
        self.put_status = 200
        self.body = SAVED_STATE
        self.claimed_length: int | None = None
        storage = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                storage.gets += 1
                length = storage.claimed_length
                self.send_response(storage.get_status)
                self.send_header(
                    "Content-Length",
                    str(len(storage.body) if length is None else length),
                )
                self.end_headers()
                self.wfile.write(storage.body)

            def do_PUT(self) -> None:
                size = int(self.headers["Content-Length"])
                storage.puts.append(self.rfile.read(size))
                self.send_response(storage.put_status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)

    def url(self, name: str) -> str:
        port = self.server.server_address[1]
        return f"http://127.0.0.1:{port}/{name}?X-Amz-Signature={SIGNATURE}"


@pytest.fixture
def storage() -> Iterator[Storage]:
    served = Storage()
    thread = threading.Thread(target=served.server.serve_forever, daemon=True)
    thread.start()
    yield served
    served.server.shutdown()
    served.server.server_close()


class Execution(ExecutionManager):
    """Stands in for the browser half of a run."""

    def __init__(self, *, gated: bool = False) -> None:
        registry = WorkflowRegistry()
        registry.register("demo_extraction", "1.0.0", Immediate())
        super().__init__(FakeEnvironment(), registry)
        self.release = asyncio.Event()
        if not gated:
            self.release.set()
        self.started = 0
        self.ended = 0
        self.loaded: list[bytes] = []

    async def execute_job(
        self,
        dispatch: JobDispatchPayload,
        report: ProgressReporter | None = None,
        shutdown: asyncio.Event | None = None,
        cancel: asyncio.Event | None = None,
        captures: CaptureFolders | None = None,
        session: SessionGrant | None = None,
        load_state: SessionLoader | None = None,
    ) -> ExecutionResult:
        assert shutdown is not None
        self.started += 1
        if load_state is not None:
            self.loaded.append(await load_state())
        released = asyncio.create_task(self.release.wait())
        stopped = asyncio.create_task(shutdown.wait())
        await asyncio.wait({released, stopped}, return_when=asyncio.FIRST_COMPLETED)
        released.cancel()
        stopped.cancel()
        self.ended += 1
        ok = self.release.is_set()
        now = datetime.now(UTC)
        return ExecutionResult(
            success=ok,
            result={},
            error_code=None if ok else "WORKER_SHUTDOWN",
            error_message=None if ok else "the worker was shut down",
            screenshot=None,
            started_at=now,
            finished_at=now,
            duration_ms=1,
            session_sealed=NEW_STATE if ok and session is not None else None,
        )


def session_config() -> WorkerConfig:
    payload = config_payload()
    payload["capabilities"] = {
        "browsers": ["chromium"],
        "execution_modes": ["headless"],
        "session_modes": ["ephemeral", "persistent"],
        "max_concurrency": 2,
    }
    return WorkerConfig.model_validate(payload)


def persistent_dispatch(worker: WorkerConfig) -> str:
    payload = dispatch_payload_for().model_copy(
        update={"execution": ExecutionSpec(session_mode="persistent")}
    )
    return encode_message(
        make_envelope(
            message_type=MessageType.JOB_DISPATCH,
            worker_id=worker.worker_id,
            payload=payload,
        )
    )


class SessionSocket(Socket):
    """Grants a run with a session."""

    def __init__(self, storage: Storage, *incoming: str) -> None:
        super().__init__(*incoming)
        self.unanswered = {MessageType.JOB_ACCEPTED}
        key = SecretStr(KEY_TEXT)
        self.session = SessionGrant(
            session_id=uuid4(),
            associated=SessionBinding(tenant_id=uuid4(), generation=1),
            browser="chromium",
            origins=["https://example.com"],
            restore=SessionRestore(url=storage.url("old"), key=key, version=1),
            save=SessionSave(url=storage.url("new"), key=key, version=2),
        )
        self.puts_at_report: int | None = None
        self.storage = storage

    async def send(self, data: str) -> None:
        await super().send(data)
        message = decode_message(data)
        if message.message_type is MessageType.JOB_COMPLETED:
            self.puts_at_report = len(self.storage.puts)
        if message.message_type is MessageType.JOB_ACCEPTED:
            ids = {
                name: message.payload[name]
                for name in ("job_id", "dispatch_id", "lease_id")
            }
            grant = JobLeaseRenewPayload(granted=True, session=self.session, **ids)
            self.incoming.put_nowait(
                encode_message(
                    make_envelope(
                        message_type=MessageType.JOB_LEASE_RENEW,
                        worker_id=message.worker_id,
                        payload=grant,
                    )
                )
            )


def client_of(
    worker: WorkerConfig, connections: Connections, execution: Execution
) -> WorkerClient:
    async def no_wait(delay: float) -> None:
        if delay >= 60:  # the heartbeat interval of these messages
            await asyncio.Event().wait()

    return WorkerClient(
        worker, connector=connections, sleep=no_wait, execution_manager=execution
    )


def run_one(storage: Storage) -> SessionSocket:
    """One persistent run from dispatch to its acknowledged report."""
    worker = session_config()
    socket = SessionSocket(
        storage, registered(worker.worker_id), persistent_dispatch(worker)
    )
    client = client_of(worker, Connections(socket), Execution())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    drive(client, steps)
    return socket


def test_only_a_worker_configured_for_sessions_offers_them() -> None:
    worker = session_config()
    socket = Socket(registered(worker.worker_id))
    client = client_of(worker, Connections(socket), Execution())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.WORKER_REGISTER in socket.types())
        await stop(client, running)

    drive(client, steps)

    [registration] = socket.messages(MessageType.WORKER_REGISTER)
    features = registration.payload["features"]
    assert "session.state" in features and "job.context" in features


def test_a_persistent_dispatch_to_a_worker_without_sessions_goes_back() -> None:
    worker = WorkerConfig.model_validate(config_payload())
    socket = Socket(registered(worker.worker_id), persistent_dispatch(worker))
    execution = Execution()
    client = client_of(worker, Connections(socket), execution)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_REJECTED in socket.types())
        await stop(client, running)

    drive(client, steps)

    [registration] = socket.messages(MessageType.WORKER_REGISTER)
    assert "session.state" not in registration.payload["features"]
    assert execution.started == 0


def test_the_state_is_fetched_and_the_new_one_uploaded_before_the_report(
    storage: Storage, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    socket = run_one(storage)

    assert storage.gets == 1
    assert storage.puts == [NEW_STATE]
    assert socket.puts_at_report == 1
    [completed] = socket.messages(MessageType.JOB_COMPLETED)
    assert completed.payload["session_state"] == {
        "saved": True,
        "version": 2,
        "size_bytes": len(NEW_STATE),
        "checksum": session_snapshot.checksum(NEW_STATE),
    }
    for secret in (KEY_TEXT, SIGNATURE):
        assert secret not in caplog.text
        assert not any(secret in message for message in socket.sent)


def test_a_failed_upload_keeps_the_result_and_says_not_saved(
    storage: Storage, caplog: pytest.LogCaptureFixture
) -> None:
    storage.put_status = 500
    caplog.set_level(logging.DEBUG)

    socket = run_one(storage)

    [completed] = socket.messages(MessageType.JOB_COMPLETED)
    assert completed.payload["session_state"] == {
        "saved": False,
        "reason": "upload_failed",
    }
    assert SIGNATURE not in caplog.text and KEY_TEXT not in caplog.text


def test_a_resent_report_uploads_nothing_again(storage: Storage) -> None:
    worker = session_config()
    first = SessionSocket(
        storage, registered(worker.worker_id), persistent_dispatch(worker)
    )
    first.unanswered |= {MessageType.JOB_COMPLETED}
    second = Socket(registered(worker.worker_id))
    connections = Connections(first)
    client = client_of(worker, connections, Execution())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_COMPLETED in first.types())
        first.drop()
        await until(lambda: connections.attempts == 2)
        connections.offer(second)
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    drive(client, steps)

    [before] = [text for text in first.sent if '"job.completed"' in text]
    assert before in second.sent
    assert storage.puts == [NEW_STATE]


def test_a_shutdown_after_the_result_uploads_nothing(storage: Storage) -> None:
    worker = session_config()
    socket = SessionSocket(
        storage, registered(worker.worker_id), persistent_dispatch(worker)
    )

    class StoppedWithAResult(Execution):
        async def execute_job(self, *args: Any, **kwargs: Any) -> ExecutionResult:
            result = await super().execute_job(*args, **kwargs)
            client.request_shutdown()
            return result

    client = client_of(worker, Connections(socket), StoppedWithAResult())

    async def steps(running: asyncio.Task[None]) -> None:
        await running

    drive(client, steps)

    assert storage.puts == []
    [completed] = socket.messages(MessageType.JOB_COMPLETED)
    assert completed.payload["session_state"] == {
        "saved": False,
        "reason": "shutdown",
    }


def test_a_cut_off_worker_ends_its_session_jobs(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "_cut_off_after", lambda *_: 0.1)  # pyright: ignore[reportUnknownArgumentType, reportUnknownLambdaType]
    worker = session_config()
    first = SessionSocket(
        storage, registered(worker.worker_id), persistent_dispatch(worker)
    )
    second = Socket(registered(worker.worker_id))
    connections = Connections(first)
    execution = Execution(gated=True)
    client = client_of(worker, connections, execution)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: execution.started == 1)
        first.drop()
        await until(lambda: execution.ended == 1)  # with no connection
        connections.offer(second)
        await until(lambda: MessageType.JOB_FAILED in second.types())
        await stop(client, running)

    drive(client, steps)

    [failed] = second.messages(MessageType.JOB_FAILED)
    assert failed.payload["error_code"] == "WORKER_SHUTDOWN"
    assert "lost its connection" in failed.payload["error_message"]
    assert storage.puts == []


def test_a_reconnect_in_time_keeps_the_session_job(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "_cut_off_after", lambda *_: 0.3)  # pyright: ignore[reportUnknownArgumentType, reportUnknownLambdaType]
    worker = session_config()
    first = SessionSocket(
        storage, registered(worker.worker_id), persistent_dispatch(worker)
    )
    second = Socket(registered(worker.worker_id))
    connections = Connections(first)
    execution = Execution(gated=True)
    client = client_of(worker, connections, execution)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: execution.started == 1)
        first.drop()
        connections.offer(second)
        await until(lambda: connections.attempts == 2)
        await asyncio.sleep(0.5)  # past the time the first loss gave it
        assert execution.ended == 0
        execution.release.set()
        await until(lambda: MessageType.JOB_COMPLETED in second.types())
        await stop(client, running)

    drive(client, steps)

    assert storage.puts == [NEW_STATE]


def test_a_job_without_a_session_goes_on_while_cut_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "_cut_off_after", lambda *_: 0.1)  # pyright: ignore[reportUnknownArgumentType, reportUnknownLambdaType]
    worker = session_config()
    dispatch = make_envelope(
        message_type=MessageType.JOB_DISPATCH,
        worker_id=worker.worker_id,
        payload=dispatch_payload_for(),
    )
    first = Socket(registered(worker.worker_id), encode_message(dispatch))
    connections = Connections(first)
    execution = Execution(gated=True)
    client = client_of(worker, connections, execution)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: execution.started == 1)
        first.drop()
        await until(lambda: connections.attempts == 2)
        await asyncio.sleep(0.3)
        assert execution.ended == 0
        execution.release.set()
        await until(lambda: execution.ended == 1)
        await stop(client, running)

    drive(client, steps)


def test_a_session_job_ends_before_the_server_can_give_the_session_away() -> None:
    # 60 s of lease, 15 s between heartbeats, at most 20 s to notice the cut.
    assert client_module._cut_off_after(60, 15) == 25
    assert client_module._cut_off_after(20, 15) == client_module._MIN_CUT_OFF_SECONDS


@pytest.mark.parametrize(("persistent", "ping"), [(True, 10), (False, 20)])
def test_a_session_worker_notices_a_cut_connection_sooner(
    monkeypatch: pytest.MonkeyPatch, persistent: bool, ping: int
) -> None:
    given: dict[str, Any] = {}

    async def connect(uri: str, **kwargs: Any) -> object:
        given.update(kwargs)
        return object()

    monkeypatch.setattr("websockets.asyncio.client.connect", connect)
    worker = (
        session_config()
        if persistent
        else WorkerConfig.model_validate(config_payload())
    )

    asyncio.run(connect_websocket(worker))

    assert (given["ping_interval"], given["ping_timeout"]) == (ping, ping)


# ------------------------------------------------------------------- the download


def test_a_download_is_tried_three_times(
    storage: Storage, caplog: pytest.LogCaptureFixture
) -> None:
    storage.get_status = 503

    with pytest.raises(OSError):
        asyncio.run(client_module._load_state(storage.url("old")))

    assert storage.gets == 3
    assert SIGNATURE not in caplog.text


def test_a_download_that_is_cut_short_is_not_taken(storage: Storage) -> None:
    storage.claimed_length = len(storage.body) + 1

    with pytest.raises(ConnectionError):
        asyncio.run(client_module._load_state(storage.url("old")))


def test_a_state_over_the_limit_is_refused_not_cut(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_snapshot, "MAX_SEALED_BYTES", len(SAVED_STATE) - 1)

    with pytest.raises(session_snapshot.SessionSnapshotError) as refused:
        asyncio.run(client_module._load_state(storage.url("old")))

    assert refused.value.reason == "too_large"
    assert storage.gets == 1
