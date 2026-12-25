"""Unit tests for Phase 4 execution manager, workflow registry, and worker client execution."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import WorkerClient
from browserfleet_worker.config import WorkerCapabilities, WorkerConfig, WorkerResources
from browserfleet_worker.environments.base import BrowserEnvironment
from browserfleet_worker.protocol import (
    ArtifactPolicySpec,
    ExecutionSpec,
    JobDispatchPayload,
    MessageType,
    WorkflowRef,
    decode_message,
    make_envelope,
)
from browserfleet_worker.workflows.base import WorkflowNotFoundError
from browserfleet_worker.workflows.demo import DemoExtractionWorkflow
from browserfleet_worker.workflows.registry import WorkflowRegistry
from pydantic import SecretStr
from server_replies import reply_to


class FakePage:
    def __init__(
        self, title_text: str = "Test Title", should_fail: bool = False
    ) -> None:
        self.title_text = title_text
        self.should_fail = should_fail
        self.closed = False

    async def goto(self, url: str, **kwargs: Any) -> Any:
        if self.should_fail:
            raise RuntimeError("Navigation failed")
        return type("Response", (), {"status": 200})()

    async def title(self) -> str:
        return self.title_text

    def locator(self, selector: str) -> Any:
        class FakeLocator:
            async def count(self) -> int:
                return 1

            @property
            def first(self) -> Any:
                return self

            async def inner_text(self) -> str:
                return "Mock Extracted Content"

            def nth(self, n: int) -> Any:
                return self

        return FakeLocator()

    async def close(self) -> None:
        self.closed = True


class FakeBrowserContext:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.closed = False

    async def new_page(self) -> FakePage:
        return self.page

    async def close(self) -> None:
        self.closed = True


class FakeBrowser:
    def __init__(self, context: FakeBrowserContext) -> None:
        self.context = context
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeEnvironment(BrowserEnvironment):
    def __init__(
        self,
        page: FakePage | None = None,
        screenshot_bytes: bytes = b"fake-png-screenshot",
    ) -> None:
        self.page = page or FakePage()
        self.context = FakeBrowserContext(self.page)
        self.browser = FakeBrowser(self.context)
        self.screenshot_bytes = screenshot_bytes
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Any:
        return self.browser

    async def create_context(
        self, browser: Any, options: dict[str, Any] | None = None
    ) -> Any:
        return self.context

    async def close_context(self, context: Any) -> None:
        await context.close()

    async def close_browser(self, browser: Any) -> None:
        await browser.close()

    async def capture_screenshot(self, page: Any) -> bytes | None:
        return self.screenshot_bytes


def dispatch_payload_for(
    workflow_name: str = "demo_extraction",
    workflow_version: str = "1.0.0",
    url: str = "https://example.com/test",
    timeout_seconds: int = 10,
) -> JobDispatchPayload:
    return JobDispatchPayload(
        job_id=uuid4(),
        attempt_number=1,
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        lease_expires_at=datetime.now(UTC) + timedelta(seconds=60),
        workflow=WorkflowRef(name=workflow_name, version=workflow_version),
        execution=ExecutionSpec(
            browser="chromium",
            mode="headless",
            session_mode="ephemeral",
            timeout_seconds=timeout_seconds,
        ),
        input={"url": url},
        artifact_policy=ArtifactPolicySpec(screenshots="on_failure"),
    )


def test_workflow_registry_approval() -> None:
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", DemoExtractionWorkflow())

    assert registry.is_approved("demo_extraction", "1.0.0")
    assert not registry.is_approved("unapproved_script", "1.0.0")

    wf = registry.get("demo_extraction", "1.0.0")
    assert isinstance(wf, DemoExtractionWorkflow)

    with pytest.raises(WorkflowNotFoundError, match="not approved"):
        registry.get("malicious_code", "1.0.0")


def test_execution_manager_runs_approved_workflow() -> None:
    async def run_test() -> None:
        env = FakeEnvironment()
        registry = WorkflowRegistry()
        registry.register("demo_extraction", "1.0.0", DemoExtractionWorkflow())

        manager = ExecutionManager(environment=env, registry=registry)
        payload = dispatch_payload_for()

        result = await manager.execute_job(payload)

        assert result.success is True
        assert result.result["title"] == "Test Title"
        assert result.result["content_preview"] == "Mock Extracted Content"
        assert env.context.closed is True
        assert env.browser.closed is True

    asyncio.run(run_test())


def test_execution_manager_rejects_unapproved_workflow() -> None:
    async def run_test() -> None:
        env = FakeEnvironment()
        registry = WorkflowRegistry()
        manager = ExecutionManager(environment=env, registry=registry)
        payload = dispatch_payload_for(workflow_name="arbitrary_python_job")

        result = await manager.execute_job(payload)

        assert result.success is False
        assert result.error_code == "WORKFLOW_NOT_APPROVED"
        assert env.context.closed is False  # Browser was never launched

    asyncio.run(run_test())


def test_execution_manager_captures_screenshot_on_failure() -> None:
    async def run_test() -> None:
        page = FakePage(should_fail=True)
        env = FakeEnvironment(page=page, screenshot_bytes=b"\x89PNG\r\n\x1a\nfake")
        registry = WorkflowRegistry()
        registry.register("demo_extraction", "1.0.0", DemoExtractionWorkflow())

        manager = ExecutionManager(environment=env, registry=registry)
        payload = dispatch_payload_for()

        result = await manager.execute_job(payload)

        assert result.success is False
        assert result.error_code in ("WORKFLOW_ERROR", "EXECUTION_ERROR")
        assert result.screenshot == b"\x89PNG\r\n\x1a\nfake"
        assert env.context.closed is True
        assert env.browser.closed is True

    asyncio.run(run_test())


class FakeTransport:
    def __init__(self, incoming: list[str]) -> None:
        self.incoming = deque(incoming)
        self.sent: list[str] = []

    async def send(self, data: str) -> None:
        self.sent.append(data)
        if (answer := reply_to(data)) is not None:
            self.incoming.append(answer)

    async def recv(self) -> str:
        if not self.incoming:  # a quiet socket, not a broken one
            # Bounded, so that a worker which never moves on fails the test.
            await asyncio.sleep(10)
            raise AssertionError("the worker is still reading an exhausted script")
        return self.incoming.popleft()

    async def close(self) -> None:
        pass


def test_worker_client_handles_job_dispatch() -> None:
    worker_id = uuid4()
    dispatch_payload = dispatch_payload_for()

    reg_envelope = make_envelope(
        message_type=MessageType.WORKER_REGISTERED,
        worker_id=worker_id,
        payload={
            "worker_id": str(worker_id),
            "connection_id": str(uuid4()),
            "heartbeat_interval_seconds": 15,
            "lease_duration_seconds": 60,
            "protocol_version": "v1",
        },
    )

    dispatch_envelope = make_envelope(
        message_type=MessageType.JOB_DISPATCH,
        worker_id=worker_id,
        payload=dispatch_payload.model_dump(mode="json"),
        correlation_id=dispatch_payload.job_id,
    )

    shutdown_envelope = make_envelope(
        message_type=MessageType.WORKER_SHUTDOWN,
        worker_id=worker_id,
        payload={},
    )

    transport = FakeTransport(
        [
            reg_envelope.model_dump_json(),
            dispatch_envelope.model_dump_json(),
            shutdown_envelope.model_dump_json(),
        ]
    )

    env = FakeEnvironment()
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", DemoExtractionWorkflow())
    manager = ExecutionManager(environment=env, registry=registry)

    config = WorkerConfig(
        endpoint="wss://fleet.local/api/v1/workers/connect",
        credential=SecretStr("a" * 20),
        worker_id=worker_id,
        worker_name="test-worker",
        platform="linux",
        environment="docker",
        worker_version="0.1.0",
        protocol_version="v1",
        capabilities=WorkerCapabilities(
            browsers=["chromium"],
            execution_modes=["headless"],
            session_modes=["ephemeral"],
            max_concurrency=2,
            workflow_tags=["test"],
        ),
        resources=WorkerResources(cpu_cores=2, memory_mb=2048),
    )

    client = WorkerClient(
        config,
        connector=lambda _: asyncio.sleep(0, result=transport),
        execution_manager=manager,
    )

    asyncio.run(client.run())

    # Verify messages sent by client: register, job.accepted, job.started, job.completed, draining
    sent_types = [decode_message(msg).message_type for msg in transport.sent]
    assert MessageType.WORKER_REGISTER in sent_types
    assert MessageType.JOB_ACCEPTED in sent_types
    assert MessageType.JOB_STARTED in sent_types
    assert MessageType.JOB_COMPLETED in sent_types
    assert MessageType.WORKER_DRAINING in sent_types
