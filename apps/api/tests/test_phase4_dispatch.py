"""Phase 4 dispatch route and worker job message tests against PostgreSQL."""

import hashlib
import json
import os
import threading
import time
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from browserfleet_api.db.models import (
    ApiKey,
    Job,
    JobAttempt,
    Tenant,
    Worker,
    WorkerCredential,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.errors import APIError, api_error_handler
from browserfleet_api.jobs.router import router as jobs_router
from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.router import router as workers_router
from browserfleet_api.workers.service import expire_worker_leases
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

API_ROOT = Path(__file__).parents[1]
ALEMBIC_INI = API_ROOT / "alembic.ini"
WORKER_CREDENTIAL = "bfw_test_dispatch_credential_0001"
CLIENT_KEY = "bf_test_dispatch_client_0001"
AUTH = {"Authorization": f"Bearer {CLIENT_KEY}"}
WORKER_AUTH = {"Authorization": f"Worker {WORKER_CREDENTIAL}"}


@dataclass(frozen=True, slots=True)
class Seed:
    worker_id: UUID
    job_id: UUID


@pytest.fixture
def migrated_engine() -> Iterator[Engine]:
    database_url = os.environ.get("BROWSERFLEET_TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set BROWSERFLEET_TEST_DATABASE_URL to run PostgreSQL integration tests")
    admin_engine = create_engine(database_url)
    schema = f"test_{uuid4().hex}"
    with admin_engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    engine = create_engine(
        database_url, connect_args={"options": f"-csearch_path={schema},public"}
    )
    config = Config(str(ALEMBIC_INI))
    config.attributes["version_table_schema"] = schema
    try:
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            command.check(config)
        yield engine
    finally:
        engine.dispose()
        with admin_engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin_engine.dispose()


@pytest.fixture
def api_client(migrated_engine: Engine) -> Iterator[TestClient]:
    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
        application.state.session_factory = create_session_factory(migrated_engine)
        application.state.worker_connections = WorkerConnectionRegistry()
        yield

    test_app = FastAPI(
        exception_handlers={APIError: api_error_handler}, lifespan=lifespan
    )
    test_app.include_router(jobs_router)
    test_app.include_router(workers_router)
    with TestClient(test_app) as client:
        yield client


@pytest.fixture
def seed(migrated_engine: Engine) -> Seed:
    with Session(migrated_engine) as session:
        tenant = Tenant(name="Tenant", slug=f"tenant-{uuid4().hex}")
        session.add(tenant)
        session.flush()
        worker = Worker(
            tenant_id=tenant.id,
            name="linux-01",
            platform="linux",
            environment="docker",
            max_concurrency=2,
        )
        family = WorkflowFamily(tenant_id=tenant.id, name="demo_extraction")
        session.add_all([worker, family])
        session.flush()
        workflow = Workflow(
            tenant_id=tenant.id,
            workflow_family_id=family.id,
            name="demo_extraction",
            version="1.0.0",
            package_ref="registry.example/demo:1.0.0",
            entrypoint="run",
            checksum="sha256:demo",
        )
        session.add(workflow)
        session.flush()
        job = Job(
            tenant_id=tenant.id,
            workflow_id=workflow.id,
            workflow_version="1.0.0",
            input_payload={"url": "https://example.com"},
        )
        session.add_all(
            [
                job,
                WorkerCredential(
                    tenant_id=tenant.id,
                    worker_id=worker.id,
                    key_prefix=WORKER_CREDENTIAL[:16],
                    secret_hash=hashlib.sha256(WORKER_CREDENTIAL.encode()).hexdigest(),
                ),
                ApiKey(
                    tenant_id=tenant.id,
                    name="client",
                    key_prefix=CLIENT_KEY[:16],
                    secret_hash=hashlib.sha256(CLIENT_KEY.encode()).hexdigest(),
                    scopes=["job:read", "job:write"],
                ),
            ]
        )
        session.commit()
        return Seed(worker_id=worker.id, job_id=job.id)


def _envelope(worker_id: UUID, message_type: str, payload: dict[str, Any]) -> str:
    return json.dumps(
        {
            "protocol_version": "v1",
            "message_id": str(uuid4()),
            "message_type": message_type,
            "timestamp": datetime.now(UTC).isoformat(),
            "worker_id": str(worker_id),
            "payload": payload,
        }
    )


def _wait_until(engine: Engine, condition: Callable[[Session], bool]) -> None:
    """Poll while the socket is open; closing it cancels unprocessed messages."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with Session(engine) as session:
            if condition(session):
                return
        time.sleep(0.05)
    pytest.fail("the worker message was not applied within 5 seconds")


def _heartbeat_applied(seed: Seed, cpu: float) -> Callable[[Session], bool]:
    return lambda session: (
        session.get_one(Worker, seed.worker_id).resource_usage == {"cpu": cpu}
    )


def _register(websocket: Any, worker_id: UUID) -> None:
    websocket.send_text(
        _envelope(
            worker_id,
            "worker.register",
            {
                "worker_name": "linux-01",
                "platform": "linux",
                "environment": "docker",
                "worker_version": "0.1.0",
                "capabilities": {"browsers": ["chromium"]},
                "resources": {"cpu_cores": 2},
            },
        )
    )
    assert websocket.receive_json()["message_type"] == "worker.registered"


def _dispatch(api_client: TestClient, websocket: Any, job_id: UUID) -> dict[str, Any]:
    response = api_client.post(f"/api/v1/jobs/{job_id}/dispatch", headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "DISPATCHED"
    message = websocket.receive_json()
    assert message["message_type"] == "job.dispatch"
    return message["payload"]


def _lease(dispatch: dict[str, Any]) -> dict[str, Any]:
    return {key: dispatch[key] for key in ("job_id", "dispatch_id", "lease_id")}


def test_dispatched_job_runs_to_success(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        now = datetime.now(UTC).isoformat()
        for message_type, payload in (
            ("job.accepted", execution),
            ("job.started", {**execution, "started_at": now}),
            (
                "job.completed",
                {
                    **execution,
                    "started_at": now,
                    "finished_at": now,
                    "duration_ms": 1,
                    "result": {"title": "Example"},
                },
            ),
        ):
            websocket.send_text(_envelope(seed.worker_id, message_type, payload))
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Job, seed.job_id).status == "SUCCEEDED",
        )

    with Session(migrated_engine) as session:
        job = session.get_one(Job, seed.job_id)
        assert job.status == "SUCCEEDED"
        assert job.result_payload == {"title": "Example"}
        assert job.current_lease_id is None


def test_rejected_dispatch_requeues_job_and_keeps_connection(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        websocket.send_text(
            _envelope(
                seed.worker_id,
                "job.rejected",
                {**_lease(dispatch), "reason": "worker max concurrency reached"},
            )
        )
        # Processed only if the socket survived the rejection.
        websocket.send_text(
            _envelope(
                seed.worker_id,
                "worker.heartbeat",
                {"status": "ONLINE", "free_concurrency": 1, "resource_usage": {"cpu": 0.5}},
            )
        )
        _wait_until(migrated_engine, _heartbeat_applied(seed, 0.5))

    with Session(migrated_engine) as session:
        job = session.get_one(Job, seed.job_id)
        assert job.status == "QUEUED"
        assert job.assigned_worker_id is None
        assert job.current_lease_id is None
        attempt = session.scalars(select(JobAttempt)).one()
        assert attempt.status == "REJECTED"
        assert attempt.error_message == "worker max concurrency reached"

    # The requeued job can be dispatched again as a new attempt.
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        assert _dispatch(api_client, websocket, seed.job_id)["attempt_number"] == 2


def test_progress_report_keeps_connection_and_job_state(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        websocket.send_text(
            _envelope(
                seed.worker_id,
                "job.progress",
                {"job_id": dispatch["job_id"], "execution_id": str(uuid4()), "percent": 50},
            )
        )
        websocket.send_text(
            _envelope(
                seed.worker_id,
                "worker.heartbeat",
                {"status": "BUSY", "free_concurrency": 1, "resource_usage": {"cpu": 0.7}},
            )
        )
        _wait_until(migrated_engine, _heartbeat_applied(seed, 0.7))

    with Session(migrated_engine) as session:
        assert session.get_one(Job, seed.job_id).status == "DISPATCHED"


def test_draining_worker_receives_no_new_jobs(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session:
        session.get_one(Worker, seed.worker_id).status = "DRAINING"
        session.commit()

    automatic = api_client.post(f"/api/v1/jobs/{seed.job_id}/dispatch", headers=AUTH)
    chosen = api_client.post(
        f"/api/v1/jobs/{seed.job_id}/dispatch",
        params={"worker_id": str(seed.worker_id)},
        headers=AUTH,
    )

    assert automatic.status_code == 409
    assert automatic.json()["error"]["code"] == "NO_AVAILABLE_WORKER"
    assert chosen.status_code == 409
    assert chosen.json()["error"]["code"] == "WORKER_NOT_AVAILABLE"
    with Session(migrated_engine) as session:
        assert session.get_one(Job, seed.job_id).status == "QUEUED"
        assert session.scalars(select(JobAttempt)).all() == []


def test_dispatch_waits_for_a_drain_already_in_progress(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session:
        session.get_one(Worker, seed.worker_id).status = "ONLINE"
        session.commit()
    responses: list[Any] = []
    dispatch = threading.Thread(
        target=lambda: responses.append(
            api_client.post(f"/api/v1/jobs/{seed.job_id}/dispatch", headers=AUTH)
        ),
        daemon=True,
    )

    # Hold the drain open, locked as request_worker_drain locks it.
    with Session(migrated_engine) as drain:
        worker = drain.scalars(
            select(Worker).where(Worker.id == seed.worker_id).with_for_update()
        ).one()
        worker.status = "DRAINING"
        drain.flush()
        dispatch.start()
        dispatch.join(1)
        drain.commit()
    dispatch.join(5)

    assert responses, "dispatch did not finish"
    assert responses[0].status_code == 409, responses[0].text
    with Session(migrated_engine) as session:
        assert session.get_one(Job, seed.job_id).status == "QUEUED"


@pytest.mark.parametrize("lost_by", ["disconnect", "lease_expiry"])
def test_drain_survives_until_the_worker_is_enabled(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, lost_by: str
) -> None:
    operator = {"Authorization": f"Bearer {CLIENT_KEY}"}
    with Session(migrated_engine) as session:
        key = session.scalars(select(ApiKey)).one()
        key.scopes = ["job:read", "job:write", "worker:write"]
        session.commit()
    drain_url = f"/api/v1/workers/{seed.worker_id}/drain"

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        assert api_client.post(drain_url, headers=operator).status_code == 200
        assert websocket.receive_json()["message_type"] == "worker.drain"
        if lost_by == "lease_expiry":
            later = datetime.now(UTC) + timedelta(hours=1)
            factory = create_session_factory(migrated_engine)
            assert expire_worker_leases(factory, now=later) == 1
            assert expire_worker_leases(factory, now=later) == 0

    with Session(migrated_engine) as session:
        worker = session.get_one(Worker, seed.worker_id)
        assert (worker.status, worker.connection_id) == ("DRAINING", None)

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        assert websocket.receive_json()["message_type"] == "worker.drain"
        refused = api_client.post(f"/api/v1/jobs/{seed.job_id}/dispatch", headers=AUTH)
        assert refused.status_code == 409, refused.text

    enabled = api_client.post(
        f"/api/v1/workers/{seed.worker_id}/enable", headers=operator
    )
    assert enabled.status_code == 204
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        _dispatch(api_client, websocket, seed.job_id)


def test_enabling_a_connected_drained_worker_makes_it_reconnect(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    operator = {"Authorization": f"Bearer {CLIENT_KEY}"}
    with Session(migrated_engine) as session:
        key = session.scalars(select(ApiKey)).one()
        key.scopes = ["job:read", "job:write", "worker:write"]
        session.commit()
    worker_url = f"/api/v1/workers/{seed.worker_id}"

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        assert api_client.post(f"{worker_url}/drain", headers=operator).status_code == 200
        assert websocket.receive_json()["message_type"] == "worker.drain"
        assert api_client.post(f"{worker_url}/enable", headers=operator).status_code == 204
        websocket.send_text(
            _envelope(
                seed.worker_id,
                "worker.heartbeat",
                {"status": "DRAINING", "free_concurrency": 0, "resource_usage": {}},
            )
        )
        closed = websocket.receive()
        assert (closed["type"], closed["code"]) == ("websocket.close", 1008)

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        _dispatch(api_client, websocket, seed.job_id)
