# pyright: reportPrivateUsage=false
"""The worker uploads the files of a run once its result is acknowledged."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
from collections.abc import Callable
from typing import Any
from uuid import UUID

import pytest
from browserfleet_worker.agent import artifact_uploader as uploader_module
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
from server_replies import ack, grant
from test_cancellation import cancel
from test_client import registered, server_message
from test_concurrent_jobs import (
    Connections,
    Gated,
    Immediate,
    Socket,
    client_for,
    config,
    control,
    drive,
    stop,
    until,
)
from test_execution import dispatch_payload_for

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

    def put(self, url: str, data: bytes) -> None:
        self.urls.append(url)
        assert self.free.wait(5)
        if self.failures:
            self.failures -= 1
            raise OSError(f"refused {url}")
        self.files.append(data)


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


def test_an_api_that_refuses_the_message_costs_only_the_file(
    storage: Storage, caplog: pytest.LogCaptureFixture
) -> None:
    """An API rolled back meanwhile closes the socket on ``job.artifacts.ready``."""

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
    sockets = [
        Older(registered(worker.worker_id), *offers),
        *(Older(registered(worker.worker_id)) for _ in range(3)),
    ]
    connections = Connections(*sockets)
    client = client_for(worker, connections, Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: connections.attempts == 4 and idle(client))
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
    assert connections.attempts == 4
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
