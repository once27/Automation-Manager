# pyright: reportPrivateUsage=false
"""The worker reports the checksum of each workflow's code when it registers."""

from __future__ import annotations

import asyncio

import pytest
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import WorkerClient
from browserfleet_worker.protocol import MAX_MESSAGE_BYTES, MessageType
from browserfleet_worker.workflows.checksum import workflow_checksum
from browserfleet_worker.workflows.registry import WorkflowRegistry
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
from test_execution import FakeEnvironment


def _client_with(workflows: int) -> WorkerClient:
    registry = WorkflowRegistry()
    workflow = Immediate()
    for number in range(workflows):
        registry.register(f"workflow_{number:04d}", "1.0.0", workflow)
    return WorkerClient(
        config(), execution_manager=ExecutionManager(FakeEnvironment(), registry)
    )


def test_registration_reports_the_checksum_of_each_workflow() -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id))
    workflow = Immediate()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.WORKER_REGISTER in socket.types())
        await stop(client, running)

    drive(client, steps)

    [registration] = socket.messages(MessageType.WORKER_REGISTER)
    capabilities = registration.payload["capabilities"]
    assert capabilities["workflow_checksums"] == {
        "demo_extraction": {"1.0.0": workflow_checksum(workflow)}
    }
    assert workflow_checksum(workflow) is not None
    # What the configuration says is still there.
    assert capabilities["execution_modes"] == ["headless"]
    assert capabilities["max_concurrency"] == 2


def test_a_worker_whose_registration_cannot_fit_does_not_start() -> None:
    """About 170 bytes for each workflow, in a message of 64 KiB."""
    with pytest.raises(RuntimeError, match="does not fit in one protocol message"):
        _client_with(480)


def test_more_workflows_than_a_registration_lists_stop_it_too() -> None:
    with pytest.raises(RuntimeError, match="501 approved workflows"):
        _client_with(501)


def test_a_hundred_workflows_fit() -> None:
    client = _client_with(100)

    payload = client._registration(["headless"], [])
    encoded = client._encode(MessageType.WORKER_REGISTER, payload)
    assert len(encoded.encode()) < MAX_MESSAGE_BYTES
    assert encoded.count("sha256:") == 100
