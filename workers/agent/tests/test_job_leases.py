# pyright: reportPrivateUsage=false
"""The worker waits for the server's grant before it runs a job, and holds each
report until the server has acknowledged it."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import uuid4

import pytest
from browserfleet_worker import client as client_module
from browserfleet_worker.protocol import MessageType, decode_message
from server_replies import ack, grant
from test_client import registered
from test_concurrent_jobs import (
    Connections,
    Gated,
    Immediate,
    Socket,
    client_for,
    config,
    control,
    dispatch,
    drive,
    stop,
    until,
)


@pytest.fixture(autouse=True)
def short_grant_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "_GRANT_WAIT_SECONDS", 0.3)


def test_registration_offers_features_and_approved_workflows() -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id))
    client = client_for(worker, Connections(socket), Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.WORKER_REGISTER in socket.types())
        await stop(client, running)

    drive(client, steps)

    [registration] = socket.messages(MessageType.WORKER_REGISTER)
    assert registration.payload["features"] == [
        "job.lease",
        "job.report.ack",
        "job.cancel",
        "artifact.checksum",
        "job.artifacts",
        "job.context",
    ]
    assert registration.payload["workflows"] == [
        {"name": "demo_extraction", "version": "1.0.0"}
    ]
    assert registration.payload["active_execution_ids"] == []


def test_job_waits_for_the_grant_before_it_starts() -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    socket.unanswered = {MessageType.JOB_ACCEPTED}
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_ACCEPTED in socket.types())
        await asyncio.sleep(0.1)  # inside the wait
        assert workflow.started == 0
        assert MessageType.JOB_STARTED not in socket.types()
        socket.incoming.put_nowait(grant(socket.sent[-1]))
        await until(lambda: workflow.started == 1)
        workflow.release.set()
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    drive(client, steps)

    assert [
        t
        for t in socket.types()
        if t.value.startswith("job.") and t is not MessageType.JOB_PROGRESS
    ] == [
        MessageType.JOB_ACCEPTED,
        MessageType.JOB_STARTED,
        MessageType.JOB_COMPLETED,
    ]


def test_job_does_not_execute_without_a_grant() -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    socket.unanswered = {MessageType.JOB_ACCEPTED}
    workflow = Immediate()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_REJECTED in socket.types())
        await until(lambda: client.unconfirmed_reports_count == 0)
        assert client.active_jobs_count == 0
        await stop(client, running)

    drive(client, steps)

    assert workflow.started == 0
    [rejected] = socket.messages(MessageType.JOB_REJECTED)
    assert "no grant" in rejected.payload["reason"]


def test_a_grant_that_arrives_after_the_job_was_handed_back_starts_nothing() -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    socket.unanswered = {MessageType.JOB_ACCEPTED}
    workflow = Immediate()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_REJECTED in socket.types())
        socket.incoming.put_nowait(grant(_accepted(socket)))
        socket.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        await stop(client, running)

    drive(client, steps)

    assert workflow.started == 0
    assert socket.messages(MessageType.JOB_STARTED) == []


def _accepted(socket: Socket) -> str:
    return next(
        text
        for text in socket.sent
        if decode_message(text).message_type is MessageType.JOB_ACCEPTED
    )


def test_a_refused_grant_runs_nothing_and_reports_nothing() -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    socket.unanswered = {MessageType.JOB_ACCEPTED}
    workflow = Immediate()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_ACCEPTED in socket.types())
        socket.incoming.put_nowait(grant(_accepted(socket), granted=False))
        await until(lambda: client.active_jobs_count == 0)
        await stop(client, running)

    drive(client, steps)

    assert workflow.started == 0
    assert socket.messages(MessageType.JOB_REJECTED, MessageType.JOB_FAILED) == []
    assert client.unconfirmed_reports_count == 0


def test_shutdown_while_waiting_for_a_grant_hands_the_job_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "_GRANT_WAIT_SECONDS", 30)
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    socket.unanswered = {MessageType.JOB_ACCEPTED}
    workflow = Immediate()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_ACCEPTED in socket.types())
        await stop(client, running)

    drive(client, steps)

    assert workflow.started == 0
    [rejected] = socket.messages(MessageType.JOB_REJECTED)
    assert rejected.payload["job_id"] == decode_message(_accepted(socket)).payload["job_id"]


# ----------------------------------------------------------------- acknowledgements


def test_unacknowledged_report_is_sent_again_after_a_disconnect() -> None:
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    first.unanswered = {MessageType.JOB_COMPLETED}
    second = Socket(registered(worker.worker_id))
    connections = Connections(first)
    client = client_for(worker, connections, Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_COMPLETED in first.types())
        assert client.unconfirmed_reports_count == 1
        first.drop()
        await until(lambda: connections.attempts == 2)
        connections.offer(second)
        await until(lambda: MessageType.JOB_COMPLETED in second.types())
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    drive(client, steps)

    [sent] = first.messages(MessageType.JOB_COMPLETED)
    [again] = second.messages(MessageType.JOB_COMPLETED)
    assert again.message_id == sent.message_id  # the same message, so the same ack
    assert again.payload == sent.payload


def test_a_report_is_held_until_its_own_acknowledgement_arrives() -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    socket.unanswered = {MessageType.JOB_COMPLETED}
    client = client_for(worker, Connections(socket), Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        completed = socket.sent[-1]
        # The acknowledgement of some other message changes nothing.
        elsewhere = json.loads(ack(completed))
        elsewhere["payload"]["message_id"] = str(uuid4())
        socket.incoming.put_nowait(json.dumps(elsewhere))
        socket.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        assert client.unconfirmed_reports_count == 1
        socket.incoming.put_nowait(ack(completed))
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    drive(client, steps)


def test_the_handed_back_job_is_sent_again_until_acknowledged() -> None:
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    first.unanswered = {MessageType.JOB_ACCEPTED, MessageType.JOB_REJECTED}
    second = Socket(registered(worker.worker_id))
    connections = Connections(first)
    client = client_for(worker, connections, Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_REJECTED in first.types())
        first.drop()
        await until(lambda: connections.attempts == 2)
        connections.offer(second)
        await until(lambda: MessageType.JOB_REJECTED in second.types())
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    drive(client, steps)

    [sent] = first.messages(MessageType.JOB_REJECTED)
    [again] = second.messages(MessageType.JOB_REJECTED)
    assert again.message_id == sent.message_id


def test_a_worker_on_its_way_out_waits_for_its_reports_to_be_acknowledged() -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    socket.unanswered = {MessageType.JOB_COMPLETED}
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        socket.incoming.put_nowait(control(worker, MessageType.WORKER_SHUTDOWN))
        workflow.release.set()
        await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        await asyncio.sleep(0.1)
        assert not running.done()  # nothing confirmed yet
        socket.incoming.put_nowait(ack(socket.sent[-1]))
        await running

    drive(client, steps)

    assert client.unconfirmed_reports_count == 0


def test_registration_after_a_reconnect_lists_the_execution_still_running() -> None:
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    second = Socket(registered(worker.worker_id))
    connections = Connections(first)
    workflow = Gated()
    client = client_for(worker, connections, workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        first.drop()
        await until(lambda: connections.attempts == 2)
        connections.offer(second)
        await until(lambda: MessageType.WORKER_REGISTER in second.types())
        workflow.release.set()
        await until(lambda: client.unconfirmed_reports_count == 0 and workflow.finished > 0)
        await stop(client, running)

    drive(client, steps)

    [started] = first.messages(MessageType.JOB_STARTED)
    [registration] = second.messages(MessageType.WORKER_REGISTER)
    assert registration.payload["active_execution_ids"] == [
        started.payload["execution_id"]
    ]


# ----------------------------------------------------------- an error inside the task


def test_unexpected_error_in_a_job_is_reported_and_the_worker_carries_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker), dispatch(worker))
    workflow = Immediate()
    client = client_for(worker, Connections(socket), workflow)
    manager: Any = client._execution_manager
    real = manager.execute_job
    calls = 0

    secret = "secret page text"  # not on the raising line, which the log quotes

    async def breaks_once(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError(secret)
        return await real(*args, **kwargs)

    manager.execute_job = breaks_once

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    drive(client, steps)

    [failed] = socket.messages(MessageType.JOB_FAILED)
    assert failed.payload["error_code"] == "EXECUTION_ERROR"
    assert secret not in failed.payload["error_message"]
    assert secret not in caplog.text  # tracebacks included
    assert len(socket.messages(MessageType.JOB_COMPLETED)) == 1  # the second job ran


def test_a_failed_job_report_is_held_like_any_other() -> None:
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    first.unanswered = {MessageType.JOB_FAILED}
    second = Socket(registered(worker.worker_id))
    connections = Connections(first)
    client = client_for(worker, connections, Immediate())
    manager: Any = client._execution_manager

    async def breaks(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    manager.execute_job = breaks

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_FAILED in first.types())
        first.drop()
        await until(lambda: connections.attempts == 2)
        connections.offer(second)
        await until(lambda: MessageType.JOB_FAILED in second.types())
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    drive(client, steps)
