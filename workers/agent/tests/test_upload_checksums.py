# pyright: reportPrivateUsage=false
"""The worker declares the SHA-256 of its screenshot, if the server asked for it."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any, Literal
from uuid import uuid4

import pytest
from browserfleet_worker import client as client_module
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    MAX_MESSAGE_BYTES,
    ArtifactUploadSpec,
    MessageEnvelope,
    MessageType,
    encode_message,
    make_envelope,
)
from browserfleet_worker.workflows.base import WorkflowExecutionError
from test_cancellation import OUTCOMES, client_with, reported
from test_client import registered
from test_concurrent_jobs import (
    Connections,
    Immediate,
    Socket,
    client_for,
    config,
    drive,
    stop,
    until,
)
from test_execution import FakeEnvironment, dispatch_payload_for

UPLOAD_ID = uuid4()
PICTURE = b"what the browser drew"
CHECKSUM = f"sha256:{hashlib.sha256(PICTURE).hexdigest()}"


class Returns:
    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        return self.result


class Fails:
    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        raise WorkflowExecutionError("no such button")


@pytest.fixture
def uploaded(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """What reached storage, which takes everything."""
    sent: list[bytes] = []

    def put(url: str, data: bytes) -> None:
        sent.append(data)

    monkeypatch.setattr(client_module, "_put", put)
    return sent


def _dispatch(worker: WorkerConfig, asked: Literal["sha256"] | None) -> str:
    payload = dispatch_payload_for()
    payload.artifact_policy.screenshots = "always"
    payload.screenshot_upload = ArtifactUploadSpec(
        artifact_id=UPLOAD_ID, url="http://storage.test/x", checksum=asked
    )
    return encode_message(
        make_envelope(
            message_type=MessageType.JOB_DISPATCH,
            worker_id=worker.worker_id,
            payload=payload,
        )
    )


def _outcome(workflow: Any, asked: Literal["sha256"] | None) -> MessageEnvelope:
    """The report of one run that made a screenshot."""
    worker = config()
    socket = Socket(registered(worker.worker_id), _dispatch(worker, asked))
    environment = FakeEnvironment(screenshot_bytes=PICTURE)
    client = client_with(worker, socket, workflow, environment)
    found: list[MessageEnvelope] = []

    async def steps(running: asyncio.Task[None]) -> None:
        found.append(await reported(client, socket))
        await stop(client, running)

    drive(client, steps)
    return found[0]


@pytest.mark.parametrize(
    "workflow", [Returns({"ok": True}), Fails()], ids=["ok", "bad"]
)
def test_the_report_declares_what_was_uploaded(
    uploaded: list[bytes], workflow: Any
) -> None:
    report = _outcome(workflow, "sha256")

    assert uploaded == [PICTURE]
    assert report.payload["artifact_ids"] == [str(UPLOAD_ID)]
    assert report.payload["artifact_checksums"] == {str(UPLOAD_ID): CHECKSUM}


@pytest.mark.parametrize(
    ("workflow", "own"),
    [
        (Returns({"ok": True}), {"duration_ms", "result"}),
        (Fails(), {"error_code", "error_message", "workflow_started"}),
    ],
    ids=["ok", "bad"],
)
def test_without_the_offer_the_report_has_no_new_key(
    uploaded: list[bytes], workflow: Any, own: set[str]
) -> None:
    """An older API refuses a report with a name it does not know."""
    report = _outcome(workflow, None)

    assert uploaded == [PICTURE]
    assert report.payload["artifact_ids"] == [str(UPLOAD_ID)]
    assert set(report.payload) == own | {
        "job_id",
        "dispatch_id",
        "lease_id",
        "execution_id",
        "started_at",
        "finished_at",
        "artifact_ids",
    }


def test_a_failed_upload_declares_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def put(url: str, data: bytes) -> None:
        raise OSError("storage is down")

    monkeypatch.setattr(client_module, "_put", put)

    report = _outcome(Returns({"ok": True}), "sha256")

    assert report.message_type is MessageType.JOB_COMPLETED
    assert report.payload["artifact_ids"] == []
    assert "artifact_checksums" not in report.payload


def test_an_upload_given_up_at_shutdown_declares_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploading = asyncio.Event()

    def put(url: str, data: bytes) -> asyncio.Future[None]:
        uploading.set()
        return asyncio.get_running_loop().create_future()  # never done

    monkeypatch.setattr(client_module, "_put_in_background", put)
    monkeypatch.setattr(client_module, "_UPLOAD_GRACE_SECONDS", 0.05)
    worker = config()
    socket = Socket(registered(worker.worker_id), _dispatch(worker, "sha256"))
    client = client_for(worker, Connections(socket), Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await uploading.wait()
        await stop(client, running)

    drive(client, steps)

    [report] = socket.messages(*OUTCOMES)
    assert report.message_type is MessageType.JOB_COMPLETED
    assert report.payload["artifact_ids"] == []
    assert "artifact_checksums" not in report.payload


@pytest.mark.parametrize(
    ("room", "declared"), [(60, False), (400, True)], ids=["at-the-limit", "below"]
)
def test_a_result_at_the_limit_keeps_its_success(
    uploaded: list[bytes], room: int, declared: bool
) -> None:
    """The checksum is left out when only that makes the result fit."""
    plain = len(encode_message(_outcome(Returns({"x": ""}), None)).encode())
    result = {"x": "y" * (MAX_MESSAGE_BYTES - plain - room)}

    report = _outcome(Returns(result), "sha256")

    assert report.message_type is MessageType.JOB_COMPLETED
    assert report.payload["result"] == result
    assert report.payload["artifact_ids"] == [str(UPLOAD_ID)]
    assert ("artifact_checksums" in report.payload) is declared
    assert len(uploaded) == 2


def test_a_held_report_keeps_its_checksum_after_a_reconnect(
    uploaded: list[bytes],
) -> None:
    worker = config()
    first = Socket(registered(worker.worker_id), _dispatch(worker, "sha256"))
    first.unanswered = {MessageType.JOB_COMPLETED}
    second = Socket(registered(worker.worker_id))
    connections = Connections(first)
    client = client_for(worker, connections, Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_COMPLETED in first.types())
        first.drop()
        await until(lambda: connections.attempts == 2)
        connections.offer(second)
        await until(lambda: MessageType.JOB_COMPLETED in second.types())
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    drive(client, steps)

    [sent] = first.messages(MessageType.JOB_COMPLETED)
    [again] = second.messages(MessageType.JOB_COMPLETED)
    assert again == sent
    assert str(UPLOAD_ID) in again.payload["artifact_checksums"]
    assert len(uploaded) == 1
