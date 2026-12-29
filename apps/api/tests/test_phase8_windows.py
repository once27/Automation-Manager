# pyright: reportPrivateUsage=false
"""Phase 8: a Windows worker is listed as one, and gets headed jobs only while it
offers them. It says so by registering again, on a connection of its own."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import Job, JobAttempt, Tenant, Worker
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs.service import (
    record_job_accepted,
    record_job_completed,
    record_job_started,
)
from browserfleet_api.scheduler.eligibility import NO_COMPATIBLE_WORKER
from browserfleet_api.workers import protocol as api_protocol
from browserfleet_api.workers.service import (
    WorkerPrincipal,
    disconnect_worker,
    register_worker,
)
from browserfleet_worker import __version__
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    MessageType,
    RegistrationPayload,
    encode_message,
    make_envelope,
)
from fastapi.testclient import TestClient
from scheduling_support import (
    FEATURES,
    credential_of,
    full_capabilities,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    migrated_engine,  # noqa: F401  # pyright: ignore[reportUnusedImport]
    run_dispatch_pass,
)
from sqlalchemy import Engine, select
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
            worker_version=__version__,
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


def _windows_worker(session: Session, tenant: Tenant) -> WorkerPrincipal:
    worker = make_worker(
        session,
        tenant,
        name="windows-01",
        platform="windows",
        environment="windows_native",
        max_concurrency=1,
        capabilities=full_capabilities(execution_modes=["headless", "headed"]),
    )
    return WorkerPrincipal(
        tenant_id=tenant.id,
        worker_id=worker.id,
        credential_id=credential_of(session, worker.id),
    )


def _registers(
    factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    modes: list[str],
    running: list[UUID] | None = None,
) -> UUID:
    """The worker's registration with these modes; the id of its new connection."""
    capabilities = full_capabilities(execution_modes=modes)
    workflows = capabilities.pop("workflows")
    capabilities.pop("features")
    return register_worker(
        factory,
        principal,
        api_protocol.RegistrationPayload(
            worker_name="windows-01",
            platform="windows",
            environment="windows_native",
            worker_version="0.1.0",
            capabilities=capabilities,
            resources={"cpu_cores": 2, "memory_mb": 4096},
            features=FEATURES,
            workflows=workflows,
            active_execution_ids=running or [],
        ),
    ).connection_id


@pytest.mark.parametrize("withdrawn", [["headless"], []])
def test_a_headed_job_waits_while_the_desktop_is_withdrawn(
    factory: sessionmaker[Session], withdrawn: list[str]
) -> None:
    """``[]`` is what a worker registers that offers nothing but headed."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        principal = _windows_worker(session, tenant)
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(
            session, tenant, workflow, execution_config={"mode": "headed"}
        ).id
    first = _registers(factory, principal, ["headless", "headed"])
    _registers(factory, principal, withdrawn)
    disconnect_worker(factory, principal, first)  # the old socket ends after that

    assert run_dispatch_pass(factory) == 0
    with factory() as session:
        waiting = session.get_one(Job, job_id)
        assert (waiting.status, waiting.scheduling_reason) == (
            "QUEUED",
            NO_COMPATIBLE_WORKER,
        )
        assert session.get_one(Worker, principal.worker_id).status == "ONLINE"

    _registers(factory, principal, ["headless", "headed"])

    assert run_dispatch_pass(factory) == 1
    with factory() as session:
        assert session.get_one(Job, job_id).assigned_worker_id == principal.worker_id


def test_a_running_job_survives_the_new_registration(
    factory: sessionmaker[Session],
) -> None:
    """The desktop is locked while a headed job runs: the job keeps its lease, and
    its result is taken from the new connection."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        principal = _windows_worker(session, tenant)
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(
            session, tenant, workflow, execution_config={"mode": "headed"}
        ).id
    first = _registers(factory, principal, ["headless", "headed"])
    assert run_dispatch_pass(factory) == 1
    with factory() as session:
        attempt = session.scalars(
            select(JobAttempt).where(JobAttempt.job_id == job_id)
        ).one()
        dispatch_id, lease_id = attempt.dispatch_id, attempt.lease_id
    assert dispatch_id is not None and lease_id is not None
    execution_id = uuid4()
    now = datetime.now(UTC)
    with factory.begin() as session:
        decision = record_job_accepted(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            credential_id=principal.credential_id,
            job_id=job_id,
            dispatch_id=dispatch_id,
            lease_id=lease_id,
            execution_id=execution_id,
        )
        assert decision.granted
        assert record_job_started(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            job_id=job_id,
            dispatch_id=dispatch_id,
            lease_id=lease_id,
            execution_id=execution_id,
            started_at=now,
        )
    with factory() as session:
        before = session.scalars(
            select(JobAttempt).where(JobAttempt.job_id == job_id)
        ).one()
        assert before.lease_expires_at is not None

    _registers(factory, principal, ["headless"], running=[execution_id])
    disconnect_worker(factory, principal, first)

    with factory() as session:
        after = session.scalars(
            select(JobAttempt).where(JobAttempt.job_id == job_id)
        ).one()
        assert after.status == "RUNNING"
        assert after.lease_expires_at is not None
        assert after.lease_expires_at > before.lease_expires_at
        assert session.get_one(Worker, principal.worker_id).status == "ONLINE"
    with factory.begin() as session:
        record_job_completed(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            job_id=job_id,
            dispatch_id=dispatch_id,
            lease_id=lease_id,
            execution_id=execution_id,
            started_at=now,
            finished_at=datetime.now(UTC),
            result={"ok": True},
            duration_ms=1,
        )
    with factory() as session:
        assert session.get_one(Job, job_id).status == "SUCCEEDED"
