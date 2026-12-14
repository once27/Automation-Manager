"""A job must never take the worker down or read outside the web."""

import asyncio
import http.client
from typing import Any
from uuid import uuid4

import pytest
from browserfleet_worker import client as client_module
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import WorkerClient, WorkerTransport
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    ArtifactUploadSpec,
    MessageEnvelope,
    MessageType,
    decode_message,
    make_envelope,
)
from browserfleet_worker.workflows.base import WorkflowError
from browserfleet_worker.workflows.registry import WorkflowRegistry
from test_client import FakeTransport, registered
from test_config import config_payload
from test_execution import FakeEnvironment, FakePage, dispatch_payload_for


class _Returns:
    def __init__(self, result: dict[str, Any] | Exception) -> None:
        self.result = result

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _dispatch_message(
    config: WorkerConfig, upload: ArtifactUploadSpec | None = None
) -> str:
    payload = dispatch_payload_for()
    payload.screenshot_upload = upload
    return make_envelope(
        message_type=MessageType.JOB_DISPATCH,
        worker_id=config.worker_id,
        payload=payload,
        correlation_id=uuid4(),
    ).model_dump_json()


def _run_one_job(
    workflow: _Returns, upload: ArtifactUploadSpec | None = None
) -> list[MessageEnvelope]:
    config = WorkerConfig.model_validate(config_payload())
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", workflow)
    transport = FakeTransport(
        [
            registered(config.worker_id),
            _dispatch_message(config, upload),
            make_envelope(
                message_type=MessageType.WORKER_SHUTDOWN,
                worker_id=config.worker_id,
                payload={},
            ).model_dump_json(),
        ]
    )

    async def connector(_: WorkerConfig) -> WorkerTransport:
        return transport

    client = WorkerClient(
        config,
        connector=connector,
        execution_manager=ExecutionManager(FakeEnvironment(), registry),
    )
    asyncio.run(client.run())
    return [decode_message(item) for item in transport.sent]


@pytest.mark.parametrize(
    ("outcome", "error_code"),
    [
        ({"blob": "x" * 100_000}, "RESULT_TOO_LARGE"),
        (RuntimeError("y" * 5_000), "EXECUTION_ERROR"),
        (KeyError("missing"), "EXECUTION_ERROR"),
        (WorkflowError("page says \ud800"), "WORKFLOW_ERROR"),
        ({"v": "a\ud800b"}, "RESULT_NOT_SERIALIZABLE"),
    ],
)
def test_job_that_breaks_protocol_limits_is_still_reported(
    outcome: dict[str, Any] | Exception, error_code: str
) -> None:
    sent = _run_one_job(_Returns(outcome))
    failed = [m for m in sent if m.message_type is MessageType.JOB_FAILED]

    assert [m.payload["error_code"] for m in failed] == [error_code]
    # The message after the dispatch is handled, though not after the job's report.
    assert MessageType.WORKER_DRAINING in [m.message_type for m in sent]


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "FILE:///C:/worker.json",
        "data:text/html,x",
        "chrome://version",
    ],
)
def test_demo_workflow_opens_only_web_urls(url: str) -> None:
    page = FakePage()
    visited: list[str] = []

    async def goto(url: str, **_: Any) -> None:
        visited.append(url)

    page.goto = goto
    manager = ExecutionManager(FakeEnvironment(page=page))

    result = asyncio.run(manager.execute_job(dispatch_payload_for(url=url)))

    assert visited == []
    assert result.error_code == "WORKFLOW_ERROR"


def test_broken_upload_reply_still_reports_the_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(url: str, data: bytes) -> None:
        raise http.client.BadStatusLine("garbage")

    monkeypatch.setattr(client_module, "_put", broken)
    sent = _run_one_job(
        _Returns(WorkflowError("boom")),
        upload=ArtifactUploadSpec(artifact_id=uuid4(), url="http://storage.test/x"),
    )
    [failed] = [m for m in sent if m.message_type is MessageType.JOB_FAILED]

    assert failed.payload["artifact_ids"] == []


class _DropsOn(FakeTransport):
    def __init__(self, incoming: list[str | Exception], drop: MessageType) -> None:
        super().__init__(incoming)
        self.drop = drop

    async def send(self, data: str) -> None:
        if decode_message(data).message_type is self.drop:
            raise ConnectionError("lost")
        await super().send(data)


@pytest.mark.parametrize("drop", [MessageType.JOB_ACCEPTED, MessageType.JOB_STARTED])
def test_lost_connection_while_accepting_frees_the_job_slot(drop: MessageType) -> None:
    config = WorkerConfig.model_validate(config_payload())
    first = _DropsOn([registered(config.worker_id), _dispatch_message(config)], drop)
    transports: list[WorkerTransport] = [first]
    client: WorkerClient

    async def connector(_: WorkerConfig) -> WorkerTransport:
        return transports.pop(0)

    async def sleep(delay: float) -> None:
        if delay >= 60:
            await asyncio.Event().wait()
        client.request_shutdown()

    client = WorkerClient(
        config,
        connector=connector,
        sleep=sleep,
        execution_manager=ExecutionManager(FakeEnvironment()),
    )
    asyncio.run(client.run())

    assert client.active_jobs_count == 0
