# pyright: reportPrivateUsage=false
"""The worker uploads the files of a run once its result is acknowledged."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import tempfile
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from browserfleet_worker.agent import artifact_uploader as uploader_module
from browserfleet_worker.agent import trace_recorder
from browserfleet_worker.agent.artifact_uploader import (
    ArtifactFile,
    RunFile,
    StoredFile,
)
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.capture_folder import CaptureFolders
from browserfleet_worker.client import WorkerClient
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    MessageEnvelope,
    MessageType,
    ServerControlPayload,
    decode_message,
    encode_message,
    make_envelope,
)
from browserfleet_worker.workflows.registry import WorkflowRegistry
from server_replies import ack, grant
from test_cancellation import cancel
from test_client import registered, server_message
from test_concurrent_jobs import (
    Connections,
    Gated,
    Immediate,
    Socket,
    _no_wait,
    client_for,
    config,
    control,
    drive,
    stop,
    until,
)
from test_execution import dispatch_payload_for
from trace_fakes import PASSWORD, RecordingEnvironment

READY = MessageType.JOB_ARTIFACTS_READY
UPLOADED = MessageType.JOB_ARTIFACTS_UPLOADED
LINK = "http://storage.test/uploads/x?signature=not-for-logs"


class Storage:
    """Takes uploads on the worker's upload thread. ``held`` keeps them waiting."""

    def __init__(self) -> None:
        self.urls: list[str] = []
        self.files: list[bytes] = []
        self.failures = 0
        self.free = threading.Event()
        self.free.set()

    def put(self, url: str, file: RunFile) -> None:
        self.urls.append(url)
        with (
            BytesIO(file.data)
            if isinstance(file, ArtifactFile)
            else file.open() as body
        ):
            assert self.free.wait(5)
            if self.failures:
                self.failures -= 1
                raise OSError(f"refused {url}")
            self.files.append(body.read())


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch) -> Storage:
    found = Storage()
    monkeypatch.setattr(uploader_module, "_put", found.put)
    monkeypatch.setattr(uploader_module, "RETRY_SECONDS", 0.01)
    return found


def dispatch(worker: WorkerConfig, kinds: list[str] | None) -> str:
    payload = dispatch_payload_for()
    payload.artifact_kinds = kinds
    return encode_message(
        make_envelope(
            message_type=MessageType.JOB_DISPATCH,
            worker_id=worker.worker_id,
            payload=payload,
        )
    )


def links(request: MessageEnvelope, *kinds: str) -> str:
    """The answer to ``job.artifacts.ready``."""
    return encode_message(
        make_envelope(
            message_type=MessageType.JOB_ARTIFACT_UPLOAD_URL,
            worker_id=request.worker_id,
            payload={
                "message_id": str(request.message_id),
                "job_id": request.payload["job_id"],
                "uploads": [{"kind": kind, "url": LINK} for kind in kinds],
            },
        )
    )


class Server(Socket):
    """A socket whose server gives links and acknowledges uploads, as the API does."""

    def __init__(self, *incoming: str, kinds: tuple[str, ...] = ("log",)) -> None:
        super().__init__(*incoming)
        self.kinds = kinds

    async def send(self, data: str) -> None:
        await super().send(data)
        message = decode_message(data)
        if message.message_type in self.unanswered:
            return
        if message.message_type is READY:
            self.incoming.put_nowait(links(message, *self.kinds))
        elif message.message_type is UPLOADED:
            self.incoming.put_nowait(ack(data))


def idle(client: WorkerClient) -> bool:
    waiting = client._artifacts
    return not waiting._held and not waiting._queue


def events(content: bytes) -> list[str]:
    return [json.loads(line)["event"] for line in content.splitlines()]


def _run(
    socket: Server, worker: WorkerConfig, finished: Callable[[WorkerClient], bool]
) -> None:
    client = client_for(worker, Connections(socket), Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: finished(client))
        await stop(client, running)

    drive(client, steps)


def test_a_run_leaves_its_log(storage: Storage) -> None:
    worker = config()
    offer = dispatch(worker, ["log"])
    socket = Server(registered(worker.worker_id), offer)

    _run(socket, worker, lambda _: UPLOADED in socket.types())

    [content] = storage.files
    assert storage.urls == [LINK]
    [completed] = socket.messages(MessageType.JOB_COMPLETED)
    [ready] = socket.messages(READY)
    [uploaded] = socket.messages(UPLOADED)
    described = {
        "kind": "log",
        "size_bytes": len(content),
        "checksum": f"sha256:{hashlib.sha256(content).hexdigest()}",
    }
    for message in (ready, uploaded):
        assert message.payload == {
            **{
                name: completed.payload[name]
                for name in ("job_id", "dispatch_id", "lease_id", "execution_id")
            },
            "files": [described],
        }
    assert events(content) == [
        "run.accepted",
        "run.granted",
        "browser.started",
        "workflow.started",
        "workflow.finished",
        "run.finished",
    ]
    last = json.loads(content.splitlines()[-1])
    assert last["outcome"] == "completed"
    assert last["worker_id"] == str(worker.worker_id)
    assert last["execution_id"] == completed.payload["execution_id"]


def test_the_result_is_sent_before_a_slow_upload(storage: Storage) -> None:
    """And acknowledged: nothing is asked for until then."""
    storage.free.clear()
    worker = config(max_concurrency=1)
    first = dispatch(worker, ["log"])
    socket = Server(registered(worker.worker_id), first)
    socket.unanswered = {MessageType.JOB_COMPLETED}
    client = client_for(worker, Connections(socket), Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        await asyncio.sleep(0.1)
        assert READY not in socket.types()
        [text] = [
            sent
            for sent in socket.sent
            if decode_message(sent).message_type is MessageType.JOB_COMPLETED
        ]
        socket.unanswered = set()
        socket.incoming.put_nowait(ack(text))
        await until(lambda: len(storage.urls) == 1)
        # The slot is free, and the worker answers, while the upload hangs.
        socket.incoming.put_nowait(dispatch(worker, None))
        socket.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: len(socket.messages(MessageType.JOB_COMPLETED)) == 2)
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        assert UPLOADED not in socket.types()
        storage.free.set()
        await until(lambda: UPLOADED in socket.types())
        await stop(client, running)

    drive(client, steps)


def test_heartbeats_go_on_during_an_upload(storage: Storage) -> None:
    storage.free.clear()
    worker = config()
    socket = Server(registered(worker.worker_id), dispatch(worker, ["log"]))
    ticks = asyncio.Event()

    async def sleep(delay: float) -> None:
        if delay >= 60:  # the heartbeat interval
            await ticks.wait()
            await asyncio.sleep(0.01)

    client = client_for(worker, Connections(socket), Immediate(), sleep)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: len(storage.urls) == 1)
        ticks.set()
        await until(lambda: len(socket.messages(MessageType.WORKER_HEARTBEAT)) > 3)
        assert UPLOADED not in socket.types()
        storage.free.set()
        await stop(client, running)

    drive(client, steps)


@pytest.mark.parametrize("kinds", [None, [], ["trace"]], ids=["older", "none", "newer"])
def test_nothing_new_is_sent_unless_offered(
    storage: Storage, kinds: list[str] | None
) -> None:
    """An API before this change closes the connection on a message it does not know."""
    worker = config()
    socket = Server(registered(worker.worker_id), dispatch(worker, kinds))

    def finished(client: WorkerClient) -> bool:
        return (
            MessageType.JOB_COMPLETED in socket.types()
            and client.unconfirmed_reports_count == 0
        )

    _run(socket, worker, finished)

    assert READY not in socket.types()
    assert storage.urls == []


def test_a_file_without_a_link_is_given_up(
    storage: Storage, caplog: pytest.LogCaptureFixture
) -> None:
    worker = config()
    offer = dispatch(worker, ["log"])
    socket = Server(registered(worker.worker_id), offer, kinds=())

    with caplog.at_level(logging.WARNING):
        _run(socket, worker, lambda client: READY in socket.types() and idle(client))

    assert storage.urls == []
    assert UPLOADED not in socket.types()
    job_id = decode_message(offer).payload["job_id"]
    dropped = f"the files of job {job_id} are dropped: no upload link for log"
    assert caplog.messages.count(dropped) == 1


# -------------------------------------------------------------- which runs have one


def test_a_cancelled_run_leaves_its_log(storage: Storage) -> None:
    worker = config()
    offer = dispatch(worker, ["log"])
    socket = Server(registered(worker.worker_id), offer)
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        socket.incoming.put_nowait(cancel(offer))
        await until(lambda: UPLOADED in socket.types())
        await stop(client, running)

    drive(client, steps)

    assert MessageType.JOB_CANCELLED in socket.types()
    last = json.loads(storage.files[0].splitlines()[-1])
    assert (last["event"], last["outcome"]) == ("run.finished", "cancelled")


def test_a_run_that_breaks_the_worker_leaves_its_log(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = config()
    socket = Server(registered(worker.worker_id), dispatch(worker, ["log"]))
    client = client_for(worker, Connections(socket), Immediate())

    async def broken(*args: Any) -> None:
        raise RuntimeError("secret")

    monkeypatch.setattr(client._execution_manager, "execute_job", broken)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: UPLOADED in socket.types())
        await stop(client, running)

    drive(client, steps)

    [content] = storage.files
    assert json.loads(content.splitlines()[-1])["error_code"] == "EXECUTION_ERROR"
    assert b"secret" not in content


def test_a_run_that_was_not_granted_leaves_nothing(storage: Storage) -> None:
    worker = config()
    offer = dispatch(worker, ["log"])
    socket = Server(registered(worker.worker_id), offer)
    socket.unanswered = {MessageType.JOB_ACCEPTED}
    client = client_for(worker, Connections(socket), Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_ACCEPTED in socket.types())
        [accepted] = [
            sent
            for sent in socket.sent
            if decode_message(sent).message_type is MessageType.JOB_ACCEPTED
        ]
        socket.incoming.put_nowait(grant(accepted, granted=False))
        await until(lambda: client.active_jobs_count == 0)
        assert idle(client)
        await stop(client, running)

    drive(client, steps)

    assert READY not in socket.types()


# ---------------------------------------------------------------- lost connections


@pytest.mark.parametrize(
    "lost_while",
    ["the result waits", "links are asked for", "uploading", "confirming"],
)
def test_an_upload_continues_after_a_reconnect(
    storage: Storage, lost_while: str
) -> None:
    """Files belong to the worker: they survive a new registration on a new socket."""
    worker = config()
    first = Server(registered(worker.worker_id), dispatch(worker, ["log"]))
    unanswered = {
        "the result waits": MessageType.JOB_COMPLETED,
        "links are asked for": READY,
        "confirming": UPLOADED,
    }.get(lost_while)
    if unanswered is None:
        storage.free.clear()
    else:
        first.unanswered = {unanswered}
    second = Server(registered(worker.worker_id))
    connections = Connections(first)
    client = client_for(worker, connections, Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        if unanswered is None:
            await until(lambda: len(storage.urls) == 1)
        else:
            await until(lambda: unanswered in first.types())
        first.drop()
        await until(lambda: connections.attempts == 2)
        connections.offer(second)
        await until(lambda: MessageType.WORKER_REGISTER in second.types())
        storage.free.set()
        await until(lambda: UPLOADED in second.types() and idle(client))
        await stop(client, running)

    drive(client, steps)

    assert len(storage.files) == 1
    [confirmed] = second.messages(UPLOADED)
    [completed] = (
        first if unanswered is not MessageType.JOB_COMPLETED else second
    ).messages(MessageType.JOB_COMPLETED)
    assert confirmed.payload["job_id"] == completed.payload["job_id"]
    for asked in (READY, UPLOADED):
        # The same message again, so that either answer will do.
        assert (
            len(
                {
                    m.message_id
                    for m in [*first.messages(asked), *second.messages(asked)]
                }
            )
            == 1
        )


@pytest.mark.parametrize("connected", [False, True], ids=["before", "just-after"])
def test_an_upload_that_ends_around_a_reconnect_is_confirmed_once(
    storage: Storage, monkeypatch: pytest.MonkeyPatch, connected: bool
) -> None:
    """It waits for a connection, and what it sends on a new one is not lost."""
    storage.free.clear()
    worker = config()
    first = Server(registered(worker.worker_id), dispatch(worker, ["log"]))
    second = Server(registered(worker.worker_id))
    connections = Connections(first)
    client = client_for(worker, connections, Immediate())
    send_held_reports = client._send_held_reports

    async def after_the_upload() -> None:
        if client._transport is second:
            storage.free.set()
            await until(lambda: UPLOADED in second.types())
        await send_held_reports()

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: len(storage.urls) == 1)
        if connected:
            monkeypatch.setattr(client, "_send_held_reports", after_the_upload)
        first.drop()
        await until(lambda: connections.attempts == 2)
        if not connected:
            storage.free.set()
            await until(lambda: bool(client._artifacts._answers))
        connections.offer(second)
        await until(lambda: UPLOADED in second.types() and idle(client))
        await stop(client, running)

    try:
        drive(client, steps)
    finally:
        storage.free.set()

    assert len(second.messages(UPLOADED)) == 1


def test_a_worker_that_keeps_registering_again_does_not_give_up_its_files(
    storage: Storage,
) -> None:
    """As a Windows worker does each time its desktop is locked and unlocked. Its own
    leaving is no sign that the server cannot take the message."""
    worker = config()
    sockets = [
        Server(registered(worker.worker_id), dispatch(worker, ["log"])),
        *(Server(registered(worker.worker_id)) for _ in range(uploader_module.TRIES)),
    ]
    for socket in sockets[:-1]:
        socket.unanswered = {UPLOADED}
    client = client_for(worker, Connections(*sockets), Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        for number, socket in enumerate(sockets[:-1]):
            await until(lambda socket=socket: UPLOADED in socket.types())
            client.renew_registration(["headless"] if number % 2 else [])
        await until(lambda: UPLOADED in sockets[-1].types() and idle(client))
        await stop(client, running)

    drive(client, steps)

    assert len(storage.files) == 1
    assert len({m.message_id for s in sockets for m in s.messages(UPLOADED)}) == 1


def test_files_survive_a_new_socket_while_another_job_runs(storage: Storage) -> None:
    """A worker that registers again on a new socket, with a job that goes on."""
    worker = config()
    going_on, short = dispatch(worker, ["log"]), dispatch(worker, ["log"])
    first = Server(registered(worker.worker_id), going_on)
    first.unanswered = {READY}
    second = Server(registered(worker.worker_id))
    connections = Connections(first)
    workflow = Gated()
    client = client_for(worker, connections, workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        first.incoming.put_nowait(short)
        await until(lambda: workflow.started == 2)
        first.incoming.put_nowait(cancel(short))
        await until(lambda: READY in first.types())
        first.drop()
        await until(lambda: connections.attempts == 2)
        connections.offer(second)
        await until(lambda: UPLOADED in second.types())
        assert client.active_jobs_count == 1
        workflow.release.set()
        await until(lambda: len(second.messages(UPLOADED)) == 2 and idle(client))
        await stop(client, running)

    drive(client, steps)

    jobs = [decode_message(offer).payload["job_id"] for offer in (short, going_on)]
    assert [m.payload["job_id"] for m in second.messages(UPLOADED)] == jobs
    assert [json.loads(f.splitlines()[0])["job_id"] for f in storage.files] == jobs


@pytest.mark.parametrize("renewed", [False, True])
def test_an_api_that_refuses_the_message_costs_only_the_file(
    storage: Storage, caplog: pytest.LogCaptureFixture, renewed: bool
) -> None:
    """An API rolled back meanwhile closes the socket on ``job.artifacts.ready``.

    ``renewed``: the worker first left a connection by itself, which is not counted;
    the refusals after it are.
    """

    class Older(Server):
        async def send(self, data: str) -> None:
            if decode_message(data).message_type is READY:
                asks.append(data)
                self.drop()
                return
            await super().send(data)

    asks: list[str] = []
    worker = config()
    offers = [dispatch(worker, ["log"]) for _ in range(2)]
    first = (Server if renewed else Older)(registered(worker.worker_id), *offers)
    first.unanswered = {READY}
    refusing = [Older(registered(worker.worker_id)) for _ in range(3 + renewed)]
    sockets = [first, *refusing]
    connections = Connections(*sockets)
    client = client_for(worker, connections, Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        if renewed:
            await until(lambda: READY in first.types())
            client.renew_registration(["headless", "headed"])
        await until(lambda: connections.attempts == len(sockets) and idle(client))
        last = sockets[-1]
        last.incoming.put_nowait(dispatch(worker, None))
        await until(lambda: MessageType.JOB_COMPLETED in last.types())
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    with caplog.at_level(logging.WARNING):
        drive(client, steps)

    # Three times, not three times for each run that waits.
    assert len(asks) == 3
    assert len(set(asks)) == 1
    assert connections.attempts == len(sockets)
    assert storage.urls == []


# ------------------------------------------------------------------------ failures


def test_a_failed_upload_is_begun_again(
    storage: Storage, caplog: pytest.LogCaptureFixture
) -> None:
    storage.failures = 2
    worker = config()
    socket = Server(registered(worker.worker_id), dispatch(worker, ["log"]))

    with caplog.at_level(logging.WARNING):
        _run(socket, worker, lambda _: UPLOADED in socket.types())

    # Each time with a new link: the last one may have run out.
    assert len({m.message_id for m in socket.messages(READY)}) == 3
    assert len(storage.files) == 1
    assert "not-for-logs" not in caplog.text


def test_storage_that_stays_down_costs_only_the_file(storage: Storage) -> None:
    storage.failures = 99
    worker = config()
    offers = [dispatch(worker, ["log"]) for _ in range(2)]
    socket = Server(registered(worker.worker_id), *offers)

    _run(socket, worker, lambda client: len(storage.urls) == 6 and idle(client))

    assert len(socket.messages(MessageType.JOB_COMPLETED)) == 2
    assert UPLOADED not in socket.types()


def test_an_unanswered_request_is_repeated_and_then_given_up(
    storage: Storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(uploader_module, "ANSWER_SECONDS", 0.02)
    worker = config()
    offers = [dispatch(worker, ["log"]) for _ in range(2)]
    socket = Server(registered(worker.worker_id), *offers)
    socket.unanswered = {UPLOADED}

    _run(
        socket,
        worker,
        lambda client: len(socket.messages(UPLOADED)) == 6 and idle(client),
    )

    # On a connection that holds, the next run still has its turn.
    assert len({m.message_id for m in socket.messages(UPLOADED)}) == 2


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://storage.test/x"])
def test_only_web_addresses_are_uploaded_to(
    storage: Storage, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setattr(f"{__name__}.LINK", url)
    worker = config()
    socket = Server(registered(worker.worker_id), dispatch(worker, ["log"]))

    _run(
        socket, worker, lambda client: len(socket.messages(READY)) == 3 and idle(client)
    )

    assert storage.urls == []


def test_the_number_of_waiting_runs_is_limited(
    storage: Storage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(uploader_module, "MAX_WAITING_RUNS", 1)
    storage.free.clear()
    worker = config()
    socket = Server(registered(worker.worker_id), dispatch(worker, ["log"]))
    client = client_for(worker, Connections(socket), Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: len(storage.urls) == 1)
        socket.incoming.put_nowait(dispatch(worker, ["log"]))
        await until(lambda: len(socket.messages(MessageType.JOB_COMPLETED)) == 2)
        await until(lambda: client.unconfirmed_reports_count == 0)
        storage.free.set()
        await until(lambda: idle(client))
        await stop(client, running)

    with caplog.at_level(logging.WARNING):
        drive(client, steps)

    assert len(storage.files) == 1
    assert "1 runs wait to upload" in caplog.text


# ------------------------------------------------------------------------- leaving


def test_a_shutdown_does_not_wait_for_an_upload(storage: Storage) -> None:
    storage.free.clear()
    worker = config()
    socket = Server(registered(worker.worker_id), dispatch(worker, ["log"]))
    client = client_for(worker, Connections(socket), Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: len(storage.urls) == 1)
        loop = asyncio.get_running_loop()
        before = loop.time()
        await stop(client, running)
        assert loop.time() - before < 1

    try:
        drive(client, steps)
    finally:
        storage.free.set()

    assert UPLOADED not in socket.types()


def test_a_shutdown_during_a_run_uploads_nothing(storage: Storage) -> None:
    worker = config()
    socket = Server(registered(worker.worker_id), dispatch(worker, ["log"]))
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        await stop(client, running)

    drive(client, steps)

    [failed] = socket.messages(MessageType.JOB_FAILED)
    assert failed.payload["error_code"] == "WORKER_SHUTDOWN"
    assert READY not in socket.types()


@pytest.mark.parametrize("finishes", [True, False])
def test_a_worker_told_to_stop_waits_a_while_for_its_uploads(
    storage: Storage, monkeypatch: pytest.MonkeyPatch, finishes: bool
) -> None:
    monkeypatch.setattr(uploader_module, "LEAVING_SECONDS", 5 if finishes else 0.1)
    storage.free.clear()
    worker = config()
    socket = Server(registered(worker.worker_id), dispatch(worker, ["log"]))
    client = client_for(worker, Connections(socket), Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: len(storage.urls) == 1)
        socket.incoming.put_nowait(
            server_message(
                worker.worker_id, MessageType.WORKER_SHUTDOWN, ServerControlPayload()
            )
        )
        await until(lambda: MessageType.WORKER_DRAINING in socket.types())
        await asyncio.sleep(0.05)
        assert not running.done()
        if finishes:
            storage.free.set()
        await running

    try:
        drive(client, steps)
    finally:
        storage.free.set()

    assert (UPLOADED in socket.types()) is finishes


def test_the_files_do_not_keep_the_input_of_the_job(storage: Storage) -> None:
    worker = config()
    offer = dispatch(worker, ["log"])
    socket = Server(registered(worker.worker_id), offer)
    socket.unanswered = {MessageType.JOB_COMPLETED}
    client = client_for(worker, Connections(socket), Immediate())
    held: list[str] = []

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        held.extend(repr(run) for run in client._artifacts._held.values())
        await stop(client, running)

    drive(client, steps)

    [text] = held
    assert decode_message(offer).payload["input"]["url"] not in text
    assert str(UUID(decode_message(offer).payload["job_id"])) in text


# -------------------------------------------------------------------------- traces


@pytest.fixture
def temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def on_disk(temp: Path) -> list[str]:
    return sorted(path.name for path in temp.rglob("*") if path.is_file())


def traced(worker: WorkerConfig) -> str:
    payload = dispatch_payload_for()
    payload.artifact_kinds = ["log", "trace"]
    payload.artifact_policy.trace = "always"
    return encode_message(
        make_envelope(
            message_type=MessageType.JOB_DISPATCH,
            worker_id=worker.worker_id,
            payload=payload,
        )
    )


def tracing_client(
    worker: WorkerConfig,
    connections: Connections,
    workflow: Gated | None = None,
    environment: RecordingEnvironment | None = None,
    sleep: Callable[[float], Any] = _no_wait,
) -> WorkerClient:
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", workflow or Immediate())
    return WorkerClient(
        worker,
        connector=connections,
        sleep=sleep,
        execution_manager=ExecutionManager(
            environment or RecordingEnvironment(), registry
        ),
    )


def test_a_trace_follows_the_log_and_its_folder_is_removed(
    storage: Storage, temp: Path
) -> None:
    worker = config()
    offer = traced(worker)
    socket = Server(registered(worker.worker_id), offer, kinds=("log", "trace"))
    client = tracing_client(worker, Connections(socket))

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: len(socket.messages(UPLOADED)) == 2 and idle(client))
        # At once, not only when the worker leaves.
        assert on_disk(temp) == []
        await stop(client, running)

    drive(client, steps)

    log, trace = storage.files
    assert "trace.saved" in events(log)
    assert trace == RecordingEnvironment().trace
    # The log is through before the trace is prepared, which can take long.
    asked = [t for t in socket.types() if t in (READY, UPLOADED)]
    assert asked == [READY, UPLOADED, READY, UPLOADED]
    ready = [message.payload["files"] for message in socket.messages(READY)]
    assert [[file["kind"] for file in files] for files in ready] == [["log"], ["trace"]]
    assert ready[1] == [
        {
            "kind": "trace",
            "size_bytes": len(trace),
            "checksum": f"sha256:{hashlib.sha256(trace).hexdigest()}",
        }
    ]
    assert [m.payload["files"] for m in socket.messages(UPLOADED)] == ready
    assert list(temp.iterdir()) == []


class _Bucket(BaseHTTPRequestHandler):
    """Storage that takes a signed upload: it needs the length, and no chunks."""

    received: list[tuple[dict[str, str], int, str]]

    def do_PUT(self) -> None:
        digest, size = hashlib.sha256(), 0
        left = int(self.headers.get("Content-Length", "0"))
        while left and (part := self.rfile.read(min(left, 65536))):
            digest.update(part)
            size += len(part)
            left -= len(part)
        self.received.append((dict(self.headers), size, digest.hexdigest()))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


@contextmanager
def bucket() -> Generator[tuple[str, list[tuple[dict[str, str], int, str]]]]:
    received: list[tuple[dict[str, str], int, str]] = []
    handler = type("Bucket", (_Bucket,), {"received": received})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/x", received
    finally:
        server.shutdown()
        server.server_close()


def test_a_file_from_disk_is_sent_in_pieces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real upload: never whole in memory, and with its length."""
    import tracemalloc

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    path = tmp_path / "trace.zip"
    content = b"0123456789abcdef" * (1024**2)  # 16 MB
    path.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    file = StoredFile("trace", path, len(content), path.unlink)
    del content

    with bucket() as (url, received):
        tracemalloc.start()
        try:
            described = file.describe()
            uploader_module._put(url, file)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    assert described.checksum == f"sha256:{digest}"
    [(headers, size, received_digest)] = received
    assert (size, received_digest) == (file.size_bytes, digest)
    assert headers["Content-Length"] == str(file.size_bytes)
    assert "Transfer-Encoding" not in headers
    assert peak < 4 * 1024**2
    file.discard()
    assert not path.exists()


@pytest.mark.parametrize(
    "how", ["no link", "storage is down", "no answer", "the connection is refused"]
)
def test_a_trace_that_is_given_up_is_removed(
    storage: Storage, temp: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    worker = config()
    offers = [traced(worker), traced(worker)]
    links_for = ("log",) if how == "no link" else ("log", "trace")
    sockets = [Server(registered(worker.worker_id), *offers, kinds=links_for)]
    if how == "storage is down":
        storage.failures = 99
    elif how == "no answer":
        monkeypatch.setattr(uploader_module, "ANSWER_SECONDS", 0.02)
        sockets[0].unanswered = {READY}
    elif how == "the connection is refused":

        class Older(Server):
            async def send(self, data: str) -> None:
                if decode_message(data).message_type is READY:
                    self.drop()
                    return
                await super().send(data)

        sockets = [Older(registered(worker.worker_id), *offers)]
        # Three for each run: the first can be given up before the second has ended.
        sockets += [Older(registered(worker.worker_id)) for _ in range(6)]
    client = tracing_client(worker, Connections(*sockets))

    async def steps(running: asyncio.Task[None]) -> None:
        # Both runs were recorded, and none is left while the worker goes on.
        await until(
            lambda: (
                sum(len(s.messages(MessageType.JOB_COMPLETED)) for s in sockets) >= 2
            )
        )
        await until(lambda: idle(client) and client.unconfirmed_reports_count == 0)
        assert on_disk(temp) == []
        await stop(client, running)

    drive(client, steps)

    assert not any(PASSWORD in content for content in storage.files)


def test_a_trace_waits_on_disk_until_its_result_is_acknowledged(
    storage: Storage, temp: Path
) -> None:
    """And is gone once the uploader gives up on that."""
    worker = config()
    socket = Server(registered(worker.worker_id), traced(worker))
    socket.unanswered = {MessageType.JOB_COMPLETED}
    client = tracing_client(worker, Connections(socket))

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        assert on_disk(temp) == ["trace.zip"]
        client._artifacts.close()
        assert on_disk(temp) == []
        await stop(client, running)

    drive(client, steps)

    assert list(temp.iterdir()) == []


@pytest.mark.parametrize("waits_for", [MessageType.JOB_COMPLETED, READY])
def test_a_trace_that_waits_too_long_is_removed(
    storage: Storage,
    temp: Path,
    monkeypatch: pytest.MonkeyPatch,
    waits_for: MessageType,
) -> None:
    """For the acknowledgement of its result, or for a connection."""
    monkeypatch.setattr(trace_recorder, "MAX_AGE_SECONDS", 0.4)
    worker = config()
    socket = Server(registered(worker.worker_id), traced(worker))
    socket.unanswered = {waits_for}
    client = tracing_client(worker, Connections(socket))

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: waits_for in socket.types())
        assert on_disk(temp) == ["trace.zip"]
        await until(lambda: on_disk(temp) == [])
        assert not idle(client)  # nothing else has given it up
        await stop(client, running)

    drive(client, steps)


def test_the_log_does_not_wait_for_the_trace_to_be_cleaned(
    storage: Storage, temp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nor is it lost if the worker is told to stop meanwhile."""
    monkeypatch.setattr(uploader_module, "LEAVING_SECONDS", 0.1)
    cleaning, go_on = threading.Event(), threading.Event()

    def slow(*_: Any, **__: Any) -> None:
        cleaning.set()
        go_on.wait(10)
        raise TimeoutError

    monkeypatch.setattr(trace_recorder, "clean_trace", slow)
    worker = config()
    socket = Server(
        registered(worker.worker_id), traced(worker), kinds=("log", "trace")
    )
    client = tracing_client(worker, Connections(socket))

    async def steps(running: asyncio.Task[None]) -> None:
        await until(cleaning.is_set)
        socket.incoming.put_nowait(
            server_message(
                worker.worker_id, MessageType.WORKER_SHUTDOWN, ServerControlPayload()
            )
        )
        await running

    try:
        drive(client, steps)
    finally:
        go_on.set()

    [log] = storage.files
    assert "trace.saved" in events(log)
    [uploaded] = socket.messages(UPLOADED)
    assert [file["kind"] for file in uploaded.payload["files"]] == ["log"]
    assert on_disk(temp) == []


def test_a_trace_without_a_link_does_not_cost_the_log(
    storage: Storage, temp: Path
) -> None:
    worker = config()
    socket = Server(registered(worker.worker_id), traced(worker), kinds=("log",))
    client = tracing_client(worker, Connections(socket))

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: len(socket.messages(READY)) == 2 and idle(client))
        assert on_disk(temp) == []
        await stop(client, running)

    drive(client, steps)

    assert len(storage.files) == 1
    [uploaded] = socket.messages(UPLOADED)
    assert [file["kind"] for file in uploaded.payload["files"]] == ["log"]


def test_a_trace_that_cannot_be_cleaned_is_not_sent(
    storage: Storage, temp: Path
) -> None:
    worker = config()
    socket = Server(
        registered(worker.worker_id), traced(worker), kinds=("log", "trace")
    )
    environment = RecordingEnvironment(trace=b"not a zip file")
    client = tracing_client(worker, Connections(socket), environment=environment)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: UPLOADED in socket.types() and idle(client))
        assert on_disk(temp) == []
        await stop(client, running)

    drive(client, steps)

    [ready] = socket.messages(READY)
    assert [file["kind"] for file in ready.payload["files"]] == ["log"]
    assert len(storage.files) == 1


def test_the_log_does_not_call_a_run_with_a_refused_result_a_success(
    storage: Storage, temp: Path
) -> None:
    worker = config()
    offer = decode_message(traced(worker))
    offer.payload["artifact_policy"]["trace"] = "on_failure"
    socket = Server(registered(worker.worker_id), encode_message(offer))

    class TooMuch:
        async def run(self, page: Any, payload: dict[str, Any]) -> dict[str, Any]:
            return {"blob": "x" * 100_000}

    client = tracing_client(worker, Connections(socket), TooMuch())  # type: ignore[arg-type]

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: idle(client) and len(storage.files) == 1)
        await stop(client, running)

    drive(client, steps)

    [failed] = socket.messages(MessageType.JOB_FAILED)
    assert failed.payload["error_code"] == "RESULT_TOO_LARGE"
    said = [json.loads(line) for line in storage.files[0].splitlines()]
    assert [line["message"] for line in said if line["event"] == "trace.dropped"] == [
        "trace not kept: the workflow succeeded"
    ]


def test_traces_that_wait_have_a_limit_together(
    storage: Storage, temp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    size = len(RecordingEnvironment().trace)
    monkeypatch.setattr(uploader_module, "MAX_WAITING_BYTES", size)
    worker = config(max_concurrency=1)
    first = traced(worker)
    socket = Server(registered(worker.worker_id), first, kinds=("log", "trace"))
    storage.free.clear()
    client = tracing_client(worker, Connections(socket))

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: len(storage.urls) == 1)
        socket.incoming.put_nowait(traced(worker))
        await until(lambda: len(socket.messages(MessageType.JOB_COMPLETED)) == 2)
        await until(lambda: client.unconfirmed_reports_count == 0)
        assert on_disk(temp) == ["trace.zip"]
        storage.free.set()
        await until(lambda: idle(client))
        # There is room again.
        socket.incoming.put_nowait(traced(worker))
        await until(lambda: len(socket.messages(MessageType.JOB_COMPLETED)) == 3)
        await until(lambda: client.unconfirmed_reports_count == 0 and idle(client))
        await stop(client, running)

    drive(client, steps)

    first_log, first_trace, second_log, _, third_trace = storage.files
    assert first_trace == third_trace == RecordingEnvironment().trace
    assert "trace.dropped" not in events(first_log)
    said = [json.loads(line) for line in second_log.splitlines()]
    assert [line["message"] for line in said if line["event"] == "trace.dropped"] == [
        "trace not kept: too many files wait for upload"
    ]


def test_heartbeats_and_results_do_not_wait_for_a_trace_to_be_hashed(
    storage: Storage, temp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hashing, go_on = threading.Event(), threading.Event()
    real = StoredFile.describe

    def slow(file: StoredFile) -> Any:
        hashing.set()
        assert go_on.wait(5)
        return real(file)

    monkeypatch.setattr(StoredFile, "describe", slow)
    worker = config()
    socket = Server(
        registered(worker.worker_id), traced(worker), kinds=("log", "trace")
    )
    client = tracing_client(worker, Connections(socket))

    async def steps(running: asyncio.Task[None]) -> None:
        await until(hashing.is_set)
        assert MessageType.JOB_COMPLETED in socket.types()
        socket.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        assert len(socket.messages(READY)) == 1  # for the log
        go_on.set()
        await until(lambda: len(socket.messages(UPLOADED)) == 2)
        await stop(client, running)

    try:
        drive(client, steps)
    finally:
        go_on.set()


def test_an_upload_that_takes_too_long_is_ended_before_the_next(
    temp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One at a time: the thread cannot be stopped, but its file can be closed."""
    monkeypatch.setattr(uploader_module, "UPLOAD_SECONDS", 0.3)
    monkeypatch.setattr(uploader_module, "RETRY_SECONDS", 0.01)
    ended: list[str] = []

    def trickle(url: str, file: RunFile) -> None:
        if isinstance(file, ArtifactFile):
            return
        with file.open() as body:
            try:
                for _ in range(500):
                    body.read(1)
                    body.seek(0)
                    time.sleep(0.01)
            except ValueError as error:
                ended.append(str(error))

    monkeypatch.setattr(uploader_module, "_put", trickle)
    worker = config()
    socket = Server(
        registered(worker.worker_id), traced(worker), kinds=("log", "trace")
    )
    client = tracing_client(worker, Connections(socket))

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: len(ended) == 3 and idle(client))
        assert on_disk(temp) == []
        await stop(client, running)

    drive(client, steps)

    assert len(socket.messages(UPLOADED)) == 1  # the log


def test_a_shutdown_during_an_upload_removes_the_trace(
    storage: Storage, temp: Path
) -> None:
    """Windows does not remove a file that the upload still has open."""
    worker = config()
    socket = Server(
        registered(worker.worker_id), traced(worker), kinds=("log", "trace")
    )
    client = tracing_client(worker, Connections(socket))

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: len(storage.files) == 1)
        storage.free.clear()
        await until(lambda: len(storage.urls) == 2)
        loop = asyncio.get_running_loop()
        before = loop.time()
        await stop(client, running)
        assert loop.time() - before < 1

    # The log is through before the storage is held up.
    real_put = storage.put

    def put(url: str, file: RunFile) -> None:
        if isinstance(file, StoredFile):
            time.sleep(0.2)
        real_put(url, file)

    uploader_module._put = put  # put back by the fixture
    try:
        drive(client, steps)
        assert list(temp.iterdir()) == []
    finally:
        storage.free.set()


def test_a_run_whose_outcome_cannot_be_encoded_leaves_no_trace(
    storage: Storage, temp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = config()
    socket = Server(registered(worker.worker_id), traced(worker))
    client = tracing_client(worker, Connections(socket))

    async def broken(*_: Any) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr(client, "_encode_outcome", broken)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_FAILED in socket.types())
        assert on_disk(temp) == []
        await stop(client, running)

    drive(client, steps)


def test_what_an_uploader_does_not_take_is_removed(
    storage: Storage, temp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(uploader_module, "MAX_WAITING_RUNS", 0)
    worker = config()
    socket = Server(registered(worker.worker_id), traced(worker))
    client = tracing_client(worker, Connections(socket))

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        assert on_disk(temp) == []
        await stop(client, running)

    drive(client, steps)

    assert storage.urls == []


def test_a_trace_that_vanished_does_not_cost_the_log(
    storage: Storage, temp: Path
) -> None:
    worker = config()
    socket = Server(
        registered(worker.worker_id), traced(worker), kinds=("log", "trace")
    )
    socket.unanswered = {MessageType.JOB_COMPLETED}
    client = tracing_client(worker, Connections(socket))

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        CaptureFolders(worker.worker_id).sweep()  # as a second worker would
        [text] = [
            sent
            for sent in socket.sent
            if decode_message(sent).message_type is MessageType.JOB_COMPLETED
        ]
        socket.incoming.put_nowait(ack(text))
        await until(lambda: UPLOADED in socket.types() and idle(client))
        await stop(client, running)

    drive(client, steps)

    [ready] = socket.messages(READY)
    assert [file["kind"] for file in ready.payload["files"]] == ["log"]
