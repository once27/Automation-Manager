# pyright: reportPrivateUsage=false
"""Phase 8: a Windows worker is listed as one, and gets headless jobs only."""

from uuid import UUID

import pytest
from browserfleet_api.db.models import Job
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.scheduler.eligibility import NO_COMPATIBLE_WORKER
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    MessageType,
    RegistrationPayload,
    encode_message,
    make_envelope,
)
from fastapi.testclient import TestClient
from scheduling_support import (
    full_capabilities,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    migrated_engine,  # noqa: F401  # pyright: ignore[reportUnusedImport]
    run_dispatch_pass,
)
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker
from test_phase3_workers import (
    OPERATOR_KEY,
    api_client,  # noqa: F401  # pyright: ignore[reportUnusedImport]
    worker_identity,  # noqa: F401  # pyright: ignore[reportUnusedImport]
)


def test_windows_worker_registers_and_is_listed_as_windows(
    api_client: TestClient,  # noqa: F811
    worker_identity: tuple[UUID, UUID],  # noqa: F811
) -> None:
    operator = {"Authorization": f"Bearer {OPERATOR_KEY}"}
    created = api_client.post(
        "/api/v1/workers/register",
        headers=operator,
        json={
            "worker_name": "windows-01",
            "platform": "windows",
            "environment": "windows_native",
            "max_concurrency": 1,
        },
    )
    assert created.status_code == 201, created.text
    # The worker's own configuration and message, so that both sides agree.
    config = WorkerConfig.model_validate(
        {
            "endpoint": "wss://control.example/api/v1/workers/connect",
            "credential": created.json()["credential"],
            "worker_id": created.json()["worker"]["id"],
            "worker_name": "windows-01",
            "platform": "windows",
            "environment": "windows_native",
            "worker_version": "0.1.0",
            "capabilities": {
                "browsers": ["chromium"],
                "execution_modes": ["headless"],
                "session_modes": ["ephemeral"],
                "max_concurrency": 1,
            },
            "resources": {"cpu_cores": 2, "memory_mb": 4096},
        }
    )
    registration = make_envelope(
        message_type=MessageType.WORKER_REGISTER,
        worker_id=config.worker_id,
        payload=RegistrationPayload(
            worker_name=config.worker_name,
            platform=config.platform,
            environment=config.environment,
            worker_version=config.worker_version,
            capabilities=config.capabilities,
            resources=config.resources,
        ),
    )

    with api_client.websocket_connect(
        "/api/v1/workers/connect",
        headers={"Authorization": f"Worker {config.credential.get_secret_value()}"},
    ) as websocket:
        websocket.send_text(encode_message(registration))
        assert websocket.receive_json()["message_type"] == "worker.registered"
        listed = api_client.get("/api/v1/workers", headers=operator).json()["items"]
        websocket.close()

    [worker] = [item for item in listed if item["id"] == str(config.worker_id)]
    assert (worker["platform"], worker["environment"]) == ("windows", "windows_native")
    assert worker["status"] == "ONLINE"


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:  # noqa: F811
    return create_session_factory(migrated_engine)


def test_a_headed_job_stays_queued_when_only_a_windows_worker_is_online(
    factory: sessionmaker[Session],
) -> None:
    """A headless job beside it is placed there, so the worker itself is usable."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        windows = make_worker(
            session,
            tenant,
            platform="windows",
            environment="windows_native",
            capabilities=full_capabilities(execution_modes=["headless"]),
        )
        _, workflow = make_workflow(session, tenant)
        headed = make_job(
            session, tenant, workflow, execution_config={"mode": "headed"}
        ).id
        headless = make_job(session, tenant, workflow).id
        windows_id = windows.id

    assert run_dispatch_pass(factory) == 1

    with factory() as session:
        waiting = session.get_one(Job, headed)
        assert (waiting.status, waiting.assigned_worker_id) == ("QUEUED", None)
        assert waiting.scheduling_reason == NO_COMPATIBLE_WORKER
        assert session.get_one(Job, headless).assigned_worker_id == windows_id
