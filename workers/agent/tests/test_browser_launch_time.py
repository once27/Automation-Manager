"""The worker sends how long the browser took to start, if the server can take it."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from uuid import uuid4

import pytest
from browserfleet_worker.protocol import (
    MAX_MESSAGE_BYTES,
    JobDispatchPayload,
    MessageEnvelope,
    MessageType,
    encode_message,
    make_envelope,
)
from browserfleet_worker.workflows.base import WorkflowExecutionError
from test_cancellation import OUTCOMES, cancel, client_with
from test_client import registered
from test_concurrent_jobs import Socket, config, drive, stop, until
from test_execution import FakeEnvironment, dispatch_payload_for

LAUNCH_SECONDS = 0.05


async def take(seconds: float) -> None:
    """Take at least this long: ``asyncio.sleep`` alone can end 31 ms early on Windows."""
    ends = time.perf_counter() + seconds
    while time.perf_counter() < ends:
        await asyncio.sleep(0.001)


class SlowStart(FakeEnvironment):
    async def launch_browser(self, *arguments: Any, **options: Any) -> Any:
        await take(LAUNCH_SECONDS)
        return await super().launch_browser(*arguments, **options)


class Broken(FakeEnvironment):
    async def launch_browser(self, *arguments: Any, **options: Any) -> Any:
        raise RuntimeError("no browser")


class Workflow:
    def __init__(self, result: dict[str, Any] | None = None) -> None:
        self.result = result
        self.running = asyncio.Event()

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        self.running.set()
        if self.result is None:
            await asyncio.Event().wait()
        assert self.result is not None
        if self.result.get("fail"):
            raise WorkflowExecutionError("no such button")
        return self.result


def _outcome(
    workflow: Workflow,
    environment: FakeEnvironment | None = None,
    *,
    knows: bool = True,
) -> MessageEnvelope:
    """The report of one run, which is stopped on request if it does not end."""
    worker = config()
    payload: JobDispatchPayload = dispatch_payload_for()
    payload.artifact_kinds = ["log"]  # says nothing about the field
    payload.attempt_id = uuid4() if knows else None
    offer = encode_message(
        make_envelope(
            message_type=MessageType.JOB_DISPATCH,
            worker_id=worker.worker_id,
            payload=payload,
        )
    )
    socket = Socket(registered(worker.worker_id), offer)
    client = client_with(worker, socket, workflow, environment or SlowStart())

    async def steps(running: asyncio.Task[None]) -> None:
        if workflow.result is None:
            await workflow.running.wait()
            socket.incoming.put_nowait(cancel(offer))
        await until(lambda: bool(socket.messages(*OUTCOMES)))
        await stop(client, running)

    drive(client, steps)
    [report] = socket.messages(*OUTCOMES)
    return report


ENDINGS = {
    MessageType.JOB_COMPLETED: {"ok": True},
    MessageType.JOB_FAILED: {"fail": True},
    MessageType.JOB_CANCELLED: None,
}


@pytest.mark.parametrize("ending", ENDINGS)
def test_each_outcome_carries_the_time_of_the_launch(ending: MessageType) -> None:
    report = _outcome(Workflow(ENDINGS[ending]))

    assert report.message_type is ending
    assert LAUNCH_SECONDS * 1000 <= report.payload["browser_launch_ms"] < 5000


@pytest.mark.parametrize("ending", ENDINGS)
def test_a_server_that_did_not_name_the_attempt_is_not_told(ending: MessageType) -> None:
    """An older one refuses the whole outcome over a name it does not know."""
    report = _outcome(Workflow(ENDINGS[ending]), knows=False)

    assert report.message_type is ending
    assert "browser_launch_ms" not in report.payload


def test_a_launch_that_failed_has_no_time() -> None:
    report = _outcome(Workflow({}), Broken())

    assert report.message_type is MessageType.JOB_FAILED
    assert "browser_launch_ms" not in report.payload


@pytest.mark.parametrize(
    ("room", "sent"), [(10, False), (60, True)], ids=["at-the-limit", "below"]
)
def test_a_result_at_the_limit_keeps_its_success(room: int, sent: bool) -> None:
    """The time is left out when only that makes the result fit."""
    empty = _outcome(Workflow({"x": ""}))
    del empty.payload["browser_launch_ms"]
    plain = len(encode_message(empty))
    result = {"x": "y" * (MAX_MESSAGE_BYTES - plain - room)}

    report = _outcome(Workflow(result))

    assert report.message_type is MessageType.JOB_COMPLETED
    assert report.payload["result"] == result
    assert ("browser_launch_ms" in report.payload) is sent
