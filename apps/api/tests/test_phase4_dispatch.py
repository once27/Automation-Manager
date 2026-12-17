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
from functools import partial
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from broker_support import delivery_pipeline
from browserfleet_api.artifacts.router import router as artifacts_router
from browserfleet_api.artifacts.storage import StoredObject, load_artifact_store
from browserfleet_api.db.models import (
    ApiKey,
    Artifact,
    Job,
    JobAttempt,
    JobEvent,
    OutboxEvent,
    Tenant,
    Worker,
    WorkerCredential,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.errors import APIError, api_error_handler
from browserfleet_api.jobs.router import router as jobs_router
from browserfleet_api.scheduler.dispatch import Outcome
from browserfleet_api.workers import router as worker_routes
from browserfleet_api.workers import screenshots as worker_screenshots
from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.protocol import (
    JobAcceptedPayload,
    JobCompletedPayload,
    JobFailedPayload,
    JobRejectedPayload,
    JobStartedPayload,
)
from browserfleet_api.workers.router import router as workers_router
from browserfleet_api.workers.service import (
    WorkerPrincipal,
    expire_worker_leases,
    record_uploaded_screenshot,
    record_worker_job_accepted,
    record_worker_job_completed,
    record_worker_job_failed,
    record_worker_job_rejected,
    record_worker_job_started,
)
from browserfleet_api.workflow_locks import lock_family_exclusive
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel
from scheduling_support import assign, full_capabilities, run_dispatch_pass
from sqlalchemy import Engine, create_engine, event, func, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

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
        pytest.skip(
            "set BROWSERFLEET_TEST_DATABASE_URL to run PostgreSQL integration tests"
        )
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
        async with delivery_pipeline(application, application.state.session_factory):
            yield

    test_app = FastAPI(
        exception_handlers={APIError: api_error_handler}, lifespan=lifespan
    )
    test_app.include_router(jobs_router)
    test_app.include_router(artifacts_router)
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
            capabilities={"features": FEATURES},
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


FEATURES = ["job.lease", "job.report.ack"]


def _register(websocket: Any, worker_id: UUID, **extra: Any) -> None:
    websocket.send_text(
        _envelope(
            worker_id,
            "worker.register",
            {
                "worker_name": "linux-01",
                "platform": "linux",
                "environment": "docker",
                "worker_version": "0.1.0",
                "capabilities": {
                    "browsers": ["chromium"],
                    "execution_modes": ["headless", "headed"],
                    "session_modes": ["ephemeral", "persistent"],
                    "workflow_tags": [],
                },
                "resources": {"cpu_cores": 2, "memory_mb": 4096},
                "features": FEATURES,
                "workflows": [{"name": "demo_extraction", "version": "1.0.0"}],
                **extra,
            },
        )
    )
    assert websocket.receive_json()["message_type"] == "worker.registered"


def make_schedulable(engine: Engine, worker_id: UUID) -> None:
    """Make a worker the scheduler may use, with no socket behind it."""
    with Session(engine) as session:
        worker = session.get_one(Worker, worker_id)
        worker.status = "ONLINE"
        worker.connection_id = uuid4()
        worker.lease_expires_at = datetime.now(UTC) + timedelta(hours=1)
        worker.capabilities = full_capabilities()
        worker.resource_capacity = {"cpu_cores": 2, "memory_mb": 4096}
        session.commit()


def _assign(
    api_client: TestClient, job_id: UUID, worker_id: UUID | None = None
) -> None:
    """Place one job through the scheduler's own selection and locked placement."""
    outcome = assign(api_client.app.state.session_factory, job_id, worker_id)  # type: ignore[attr-defined]
    assert outcome is Outcome.PLACED, outcome


def _dispatch(api_client: TestClient, websocket: Any, job_id: UUID) -> dict[str, Any]:
    _assign(api_client, job_id)
    return _next_dispatch(websocket)


def _next_dispatch(websocket: Any) -> dict[str, Any]:
    """The next dispatch, past the answers to reports sent earlier."""
    while True:
        message = websocket.receive_json()
        if message["message_type"] in ("job.lease.renew", "job.report.ack"):
            continue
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
                {
                    "status": "ONLINE",
                    "free_concurrency": 1,
                    "resource_usage": {"cpu": 0.5},
                },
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


@pytest.mark.parametrize("started_was_handled", [True, False])
def test_result_from_a_later_connection_is_accepted(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    started_was_handled: bool,
) -> None:
    """What a worker sends after losing its connection in the middle of a job."""
    now = datetime.now(UTC).isoformat()
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        started = {**execution, "started_at": now}
        websocket.send_text(_envelope(seed.worker_id, "job.accepted", execution))
        if started_was_handled:
            websocket.send_text(_envelope(seed.worker_id, "job.started", started))
        # The grant is what made the job RUNNING; job.started adds only its time.
        _wait_until(
            migrated_engine,
            lambda session: (
                session.get_one(Job, seed.job_id).status == "RUNNING"
                and (session.scalars(select(JobAttempt)).one().started_at is not None)
                == started_was_handled
            ),
        )
        # TestClient cancels the handler on exit, which can skip its disconnect cleanup.
        websocket.close()
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Worker, seed.worker_id).status == "OFFLINE",
        )

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        completed = {
            **started,
            "finished_at": now,
            "duration_ms": 1,
            "result": {"title": "Example"},
        }
        websocket.send_text(_envelope(seed.worker_id, "job.completed", completed))
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Job, seed.job_id).status == "SUCCEEDED",
        )

    with Session(migrated_engine) as session:
        job = session.get_one(Job, seed.job_id)
        assert job.result_payload == {"title": "Example"}
        attempt = session.scalars(select(JobAttempt)).one()
        assert attempt.status == "SUCCEEDED"
        assert attempt.started_at is not None
        # The grant is the only job.started event, whatever the worker sent.
        events = session.scalars(
            select(JobEvent.event_type).where(JobEvent.event_type == "job.started")
        ).all()
        assert len(events) == 1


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
                {
                    "job_id": dispatch["job_id"],
                    "execution_id": str(uuid4()),
                    "percent": 50,
                },
            )
        )
        websocket.send_text(
            _envelope(
                seed.worker_id,
                "worker.heartbeat",
                {
                    "status": "BUSY",
                    "free_concurrency": 1,
                    "resource_usage": {"cpu": 0.7},
                },
            )
        )
        _wait_until(migrated_engine, _heartbeat_applied(seed, 0.7))

    with Session(migrated_engine) as session:
        assert session.get_one(Job, seed.job_id).status == "DISPATCHED"


def test_draining_worker_receives_no_new_jobs(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    make_schedulable(migrated_engine, seed.worker_id)
    with Session(migrated_engine) as session:
        first = session.get_one(Job, seed.job_id)
        second = Job(
            tenant_id=first.tenant_id,
            workflow_id=first.workflow_id,
            workflow_version="1.0.0",
            input_payload={},
        )
        session.add(second)
        session.commit()
        second_id = second.id
    factory = create_session_factory(migrated_engine)

    # Control: the same worker takes a job while it is ONLINE, so the refusals
    # below can only come from the drain.
    assert assign(factory, seed.job_id, seed.worker_id) is Outcome.PLACED

    with Session(migrated_engine) as session:
        session.get_one(Worker, seed.worker_id).status = "DRAINING"
        session.commit()

    assert run_dispatch_pass(factory) == 0
    assert assign(factory, second_id, seed.worker_id) is Outcome.WORKER_UNFIT
    with Session(migrated_engine) as session:
        assert session.get_one(Job, second_id).status == "QUEUED"
        attempts = session.scalars(select(JobAttempt.job_id)).all()
        assert attempts == [seed.job_id]


def test_dispatch_waits_for_a_drain_already_in_progress(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session:
        session.get_one(Worker, seed.worker_id).status = "ONLINE"
        session.commit()
    factory = create_session_factory(migrated_engine)
    outcomes: list[Outcome] = []
    placing = threading.Thread(
        target=lambda: outcomes.append(assign(factory, seed.job_id, seed.worker_id)),
        daemon=True,
    )

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        # Hold the drain open, locked as request_worker_drain locks it.
        with Session(migrated_engine) as drain:
            blocker_pid = drain.execute(text("SELECT pg_backend_pid()")).scalar_one()
            worker = drain.scalars(
                select(Worker).where(Worker.id == seed.worker_id).with_for_update()
            ).one()
            worker.status = "DRAINING"
            drain.flush()
            placing.start()
            deadline = time.monotonic() + 5
            while placing.is_alive() and _lock_waiters(migrated_engine, blocker_pid) < 1:
                assert time.monotonic() < deadline, "placement never reached the worker"
                time.sleep(0.02)
            drain.commit()
        placing.join(5)

    assert outcomes == [Outcome.WORKER_UNFIT]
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
            with Session(migrated_engine) as session:
                worker = session.get_one(Worker, seed.worker_id)
                # The database's time, on which the sweep judges it.
                worker.lease_expires_at = session.scalar(
                    select(func.now() - timedelta(seconds=5))
                )
                session.commit()
            factory = create_session_factory(migrated_engine)
            assert expire_worker_leases(factory) == 1
            assert expire_worker_leases(factory) == 0
        # TestClient cancels the handler on exit, which can skip its disconnect cleanup.
        websocket.close()
        _wait_until(
            migrated_engine,
            lambda session: (
                session.get_one(Worker, seed.worker_id).connection_id is None
            ),
        )

    with Session(migrated_engine) as session:
        worker = session.get_one(Worker, seed.worker_id)
        assert (worker.status, worker.connection_id) == ("DRAINING", None)

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        assert websocket.receive_json()["message_type"] == "worker.drain"
        factory = create_session_factory(migrated_engine)
        assert run_dispatch_pass(factory) == 0
        refused = assign(factory, seed.job_id, seed.worker_id)
        assert refused is Outcome.WORKER_UNFIT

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
        assert (
            api_client.post(f"{worker_url}/drain", headers=operator).status_code == 200
        )
        assert websocket.receive_json()["message_type"] == "worker.drain"
        assert (
            api_client.post(f"{worker_url}/enable", headers=operator).status_code == 204
        )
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


def _job_state(engine: Engine, job_id: UUID) -> tuple[str, int]:
    with Session(engine) as session:
        job = session.get_one(Job, job_id)
        return job.status, job.version


@pytest.mark.parametrize(
    "case", ["duplicate_completed", "completed_before_started", "stale_lease"]
)
def test_out_of_order_job_messages_are_ignored_and_keep_the_connection(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, case: str
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        now = datetime.now(UTC).isoformat()
        started: tuple[str, dict[str, Any]] = (
            "job.started",
            {**execution, "started_at": now},
        )
        completed: tuple[str, dict[str, Any]] = (
            "job.completed",
            {
                **execution,
                "started_at": now,
                "finished_at": now,
                "duration_ms": 1,
                "result": dict[str, Any](),
            },
        )
        stale: tuple[str, dict[str, Any]] = (
            "job.started",
            {**execution, "lease_id": str(uuid4()), "started_at": now},
        )
        accepted = ("job.accepted", execution)
        messages, expected = {
            "duplicate_completed": (
                [accepted, started, completed, completed, started],
                "SUCCEEDED",
            ),
            "completed_before_started": ([completed], "DISPATCHED"),
            "stale_lease": ([stale], "DISPATCHED"),
        }[case]
        for message_type, payload in messages:
            websocket.send_text(_envelope(seed.worker_id, message_type, payload))
        websocket.send_text(
            _envelope(
                seed.worker_id,
                "worker.heartbeat",
                {
                    "status": "ONLINE",
                    "free_concurrency": 1,
                    "resource_usage": {"cpu": 0.9},
                },
            )
        )
        _wait_until(migrated_engine, _heartbeat_applied(seed, 0.9))
        assert _job_state(migrated_engine, seed.job_id)[0] == expected


@pytest.mark.parametrize(
    "execution",
    [
        {"timeout_seconds": 3601},
        {"mode": "sideways"},
        {"browser": "x" * 40},
        {"session": {"mode": "forever"}},
    ],
)
def test_submission_rejects_execution_a_worker_cannot_receive(
    api_client: TestClient, seed: Seed, execution: dict[str, Any]
) -> None:
    response = api_client.post(
        "/api/v1/jobs",
        headers=AUTH,
        json={
            "workflow": {"name": "demo_extraction", "version": "1.0.0"},
            "execution": execution,
            "requirements": {},
            "input": {},
            "retry_policy": {},
        },
    )

    assert response.status_code == 422, response.text


def test_undispatchable_stored_job_is_failed_not_left_queued(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session:
        session.get_one(Job, seed.job_id).timeout_seconds = 7200
        session.commit()
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        placed = run_dispatch_pass(create_session_factory(migrated_engine))

    assert placed == 0
    assert _job_state(migrated_engine, seed.job_id)[0] == "FAILED"
    with Session(migrated_engine) as session:
        assert session.scalars(select(JobAttempt)).all() == []


def test_dispatch_carries_the_submitted_session_mode(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session:
        session.get_one(Job, seed.job_id).execution_config = {
            "session": {"mode": "persistent"}
        }
        session.commit()
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)

    assert dispatch["execution"]["session_mode"] == "persistent"


@pytest.mark.parametrize(
    ("error_code", "status"),
    [("WORKFLOW_ERROR", "FAILED"), ("JOB_TIMEOUT", "TIMED_OUT")],
)
def test_failure_is_reported_with_its_message_and_state(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    error_code: str,
    status: str,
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
                "job.progress",
                {
                    "job_id": dispatch["job_id"],
                    "execution_id": execution["execution_id"],
                    "percent": 50,
                    "message": "running workflow",
                },
            ),
            (
                "job.failed",
                {
                    **execution,
                    "started_at": now,
                    "finished_at": now,
                    "error_code": error_code,
                    "error_message": "the page had no invoices",
                },
            ),
        ):
            websocket.send_text(_envelope(seed.worker_id, message_type, payload))
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Job, seed.job_id).status == status,
        )

    attempt = api_client.get(
        f"/api/v1/jobs/{seed.job_id}/attempts", headers=AUTH
    ).json()["items"][0]
    assert attempt["error_code"] == error_code
    assert attempt["error_message"] == "the page had no invoices"
    events = api_client.get(f"/api/v1/jobs/{seed.job_id}/events", headers=AUTH).json()
    progress = [e for e in events["items"] if e["event_type"] == "job.progress"]
    assert [(e["payload"]["percent"], e["payload"]["message"]) for e in progress] == [
        (50, "running workflow")
    ]


class _FakeStore:
    """Stands in for MinIO; the real one is covered by test_end_to_end.py."""

    def ensure_bucket(self) -> bool:
        return True

    def upload_url(self, key: str, *, expires: timedelta) -> str:
        return f"http://storage.test/{key}"

    def download_url(self, key: str, *, expires: timedelta) -> str:
        return f"http://storage.test/{key}?download"

    def inspect(self, key: str) -> StoredObject:
        return StoredObject(size_bytes=4, checksum="sha256:test")


@pytest.mark.parametrize("claims_offered_upload", [True, False])
def test_only_the_offered_upload_is_recorded_and_stays_tenant_private(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    claims_offered_upload: bool,
) -> None:
    other_key = "bf_test_other_tenant_key_00001"
    with Session(migrated_engine) as session:
        other = Tenant(name="Other", slug=f"other-{uuid4().hex}")
        session.add(other)
        session.flush()
        session.add(
            ApiKey(
                tenant_id=other.id,
                name="other",
                key_prefix=other_key[:16],
                secret_hash=hashlib.sha256(other_key.encode()).hexdigest(),
                scopes=["job:read"],
            )
        )
        session.commit()
    cast(Any, api_client.app).state.artifact_store = _FakeStore()

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        offered = dispatch["screenshot_upload"]
        assert str(seed.job_id) in offered["url"]
        now = datetime.now(UTC).isoformat()
        websocket.send_text(
            _envelope(
                seed.worker_id,
                "job.failed",
                {
                    **_lease(dispatch),
                    "execution_id": str(uuid4()),
                    "finished_at": now,
                    "error_code": "WORKFLOW_ERROR",
                    "error_message": "boom",
                    "artifact_ids": [
                        offered["artifact_id"]
                        if claims_offered_upload
                        else str(uuid4())
                    ],
                },
            )
        )
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Job, seed.job_id).status == "FAILED",
        )
        _settle_screenshot_checks(api_client, websocket, migrated_engine, seed)

    with Session(migrated_engine) as session:
        recorded = session.scalars(select(Artifact)).all()
    listed = api_client.get(
        f"/api/v1/jobs/{seed.job_id}/artifacts", headers=AUTH
    ).json()
    assert len(listed["items"]) == len(recorded) == int(claims_offered_upload)
    foreign = {"Authorization": f"Bearer {other_key}"}
    assert (
        api_client.get(
            f"/api/v1/jobs/{seed.job_id}/artifacts", headers=foreign
        ).status_code
        == 404
    )
    for artifact in recorded:
        url = f"/api/v1/artifacts/{artifact.id}/download-url"
        assert api_client.get(url, headers=foreign).status_code == 404
        assert api_client.get(url, headers=AUTH).status_code == 200


def test_input_too_large_to_send_fails_the_job_without_an_attempt(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session:
        session.get_one(Job, seed.job_id).input_payload = {"blob": "x" * 70_000}
        session.commit()
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        placed = run_dispatch_pass(create_session_factory(migrated_engine))

    assert placed == 0
    assert _job_state(migrated_engine, seed.job_id) == ("FAILED", 2)
    with Session(migrated_engine) as session:
        assert session.scalars(select(JobAttempt)).all() == []


def test_artifact_storage_needs_keys_once_an_endpoint_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BROWSERFLEET_ARTIFACT_ENDPOINT", raising=False)
    assert load_artifact_store() is None
    monkeypatch.setenv("BROWSERFLEET_ARTIFACT_ENDPOINT", "http://127.0.0.1:9000")
    monkeypatch.delenv("BROWSERFLEET_ARTIFACT_ACCESS_KEY", raising=False)
    with pytest.raises(RuntimeError, match="keys"):
        load_artifact_store()


class _SlowStore(_FakeStore):
    def upload_url(self, key: str, *, expires: timedelta) -> str:
        time.sleep(0.5)
        return super().upload_url(key, expires=expires)


def test_concurrent_dispatches_to_one_worker_do_not_block_each_other(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session:
        first = session.get_one(Job, seed.job_id)
        second = Job(
            tenant_id=first.tenant_id,
            workflow_id=first.workflow_id,
            workflow_version=first.workflow_version,
            input_payload={},
        )
        session.add(second)
        session.commit()
        second_id = second.id
    cast(Any, api_client.app).state.artifact_store = _SlowStore()
    responses: list[Outcome] = []
    factory = create_session_factory(migrated_engine)

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)

        def dispatch(job_id: UUID) -> None:
            responses.append(assign(factory, job_id, seed.worker_id))

        threads = [
            threading.Thread(target=dispatch, args=(job_id,), daemon=True)
            for job_id in (seed.job_id, second_id)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(15)

    assert responses == [Outcome.PLACED, Outcome.PLACED]


@pytest.mark.parametrize(
    ("message_type", "error_message", "stored"),
    [
        ("job.completed", "", ""),
        ("job.failed", "a\x00b", "ab"),
        ("job.failed", "\x00\x00", "WORKFLOW_ERROR"),
    ],
)
def test_null_characters_from_a_page_do_not_strand_the_job(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    message_type: str,
    error_message: str,
    stored: str,
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        now = datetime.now(UTC).isoformat()
        outcome: dict[str, Any] = (
            {"duration_ms": 1, "result": {"items": ["a\x00b"], "k\x00": "v"}}
            if message_type == "job.completed"
            else {"error_code": "WORKFLOW_ERROR", "error_message": error_message}
        )
        websocket.send_text(_envelope(seed.worker_id, "job.accepted", execution))
        websocket.send_text(
            _envelope(seed.worker_id, "job.started", {**execution, "started_at": now})
        )
        websocket.send_text(
            _envelope(
                seed.worker_id,
                message_type,
                {**execution, "started_at": now, "finished_at": now, **outcome},
            )
        )
        _wait_until(
            migrated_engine,
            lambda session: (
                session.get_one(Job, seed.job_id).status in ("SUCCEEDED", "FAILED")
            ),
        )

    with Session(migrated_engine) as session:
        if message_type == "job.completed":
            result = session.get_one(Job, seed.job_id).result_payload
            assert result == {"items": ["ab"], "k": "v"}
        else:
            assert session.scalars(select(JobAttempt)).one().error_message == stored


def _lock_waiters(engine: Engine, blocker_pid: int) -> int:
    """Count the sessions queued, directly or indirectly, behind one backend."""
    query = text(
        """
        WITH RECURSIVE waiting(pid) AS (
            SELECT pid FROM pg_stat_activity WHERE :blocker = ANY(pg_blocking_pids(pid))
            UNION
            SELECT activity.pid FROM pg_stat_activity AS activity
            JOIN waiting ON waiting.pid = ANY(pg_blocking_pids(activity.pid))
        )
        SELECT count(*) FROM waiting
        """
    )
    with engine.connect() as connection:
        return connection.execute(query, {"blocker": blocker_pid}).scalar_one()


@pytest.mark.parametrize(
    ("rival", "expected"),
    [
        # A second scheduler skips a job the first holds, without waiting for it.
        ("placement", "SKIPPED"),
        ("cancel", (412, "JOB_VERSION_MISMATCH")),
    ],
)
def test_a_request_racing_a_placement_gets_a_conflict(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    rival: str,
    expected: object,
) -> None:
    outcomes: dict[str, object] = {}
    factory = create_session_factory(migrated_engine)

    def place(name: str) -> None:
        outcomes[name] = assign(
            factory, seed.job_id, seed.worker_id, skip_backoff=False
        ).name

    def cancel(name: str) -> None:
        response = api_client.post(
            f"/api/v1/jobs/{seed.job_id}/cancel", headers={**AUTH, "If-Match": '"1"'}
        )
        outcomes[name] = (response.status_code, response.json()["error"]["code"])

    first = threading.Thread(target=place, args=("first",), daemon=True)
    second = threading.Thread(
        target=place if rival == "placement" else cancel, args=("second",), daemon=True
    )

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        # Holding the worker row stops the first placement after it has locked the job.
        with migrated_engine.connect() as blocker:
            blocker_pid = blocker.execute(text("SELECT pg_backend_pid()")).scalar_one()
            blocker.execute(
                select(Worker.id).where(Worker.id == seed.worker_id).with_for_update()
            )
            first.start()
            deadline = time.monotonic() + 5
            while first.is_alive() and _lock_waiters(migrated_engine, blocker_pid) < 1:
                assert time.monotonic() < deadline, "placement never reached its lock"
                time.sleep(0.02)
            second.start()
            if rival == "cancel":
                deadline = time.monotonic() + 5
                while (
                    second.is_alive()
                    and _lock_waiters(migrated_engine, blocker_pid) < 2
                ):
                    assert time.monotonic() < deadline, "cancel never reached its lock"
                    time.sleep(0.02)
            else:
                second.join(10)  # it does not wait: the job is held
            blocker.rollback()
        first.join(10)
        second.join(10)

    assert outcomes == {"first": "PLACED", "second": expected}
    assert _job_state(migrated_engine, seed.job_id) == ("DISPATCHED", 2)
    with Session(migrated_engine) as session:
        assert session.scalars(select(JobAttempt)).one().attempt_number == 1


@pytest.mark.parametrize("disabled", [Workflow, WorkflowFamily])
def test_dispatch_refuses_a_disabled_workflow(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    disabled: type[Workflow] | type[WorkflowFamily],
) -> None:
    with Session(migrated_engine) as session:
        session.scalars(select(disabled)).one().enabled = False
        session.commit()
    registry = cast(Any, api_client.app).state.worker_connections
    send = registry.send
    sent: list[str] = []

    async def record_send(worker_id: UUID, message: str) -> bool:
        sent.append(message)
        return await send(worker_id, message)

    registry.send = record_send
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        placed = run_dispatch_pass(create_session_factory(migrated_engine))

    assert placed == 0
    assert sent == []
    assert _job_state(migrated_engine, seed.job_id) == ("QUEUED", 1)
    with Session(migrated_engine) as session:
        assert session.scalars(select(JobAttempt)).all() == []
        assert session.scalars(select(JobEvent)).all() == []
        assert session.scalars(select(OutboxEvent)).all() == []


def test_dispatch_waits_for_a_disable_already_in_progress(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session:
        session.get_one(Worker, seed.worker_id).status = "ONLINE"
        session.commit()
    factory = create_session_factory(migrated_engine)
    outcomes: list[Outcome] = []
    placing = threading.Thread(
        target=lambda: outcomes.append(assign(factory, seed.job_id, seed.worker_id)),
        daemon=True,
    )

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        # Hold the disable open, locked as disable_workflow locks it: the family
        # advisory lock first, then the row.
        with Session(migrated_engine) as disable:
            blocker_pid = disable.execute(text("SELECT pg_backend_pid()")).scalar_one()
            family = disable.scalars(select(WorkflowFamily)).one()
            lock_family_exclusive(disable, family.id)
            disable.refresh(family, with_for_update=True)
            family.enabled = False
            disable.flush()
            placing.start()
            deadline = time.monotonic() + 5
            while placing.is_alive() and _lock_waiters(migrated_engine, blocker_pid) < 1:
                assert time.monotonic() < deadline, "placement never reached its lock"
                time.sleep(0.02)
            disable.commit()
        placing.join(5)

    assert outcomes == [Outcome.WORKFLOW_DISABLED]
    assert _job_state(migrated_engine, seed.job_id) == ("QUEUED", 1)


def _running_execution(
    api_client: TestClient, websocket: Any, engine: Engine, seed: Seed, job_id: UUID
) -> dict[str, Any]:
    dispatch = _dispatch(api_client, websocket, job_id)
    execution = {**_lease(dispatch), "execution_id": str(uuid4())}
    started = {**execution, "started_at": datetime.now(UTC).isoformat()}
    websocket.send_text(_envelope(seed.worker_id, "job.accepted", execution))
    websocket.send_text(_envelope(seed.worker_id, "job.started", started))
    _wait_until(engine, lambda session: session.get_one(Job, job_id).status == "RUNNING")
    return execution


def _report(message_type: str, execution: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now(UTC).isoformat()
    reports: dict[str, dict[str, Any]] = {
        "job.accepted": execution,
        "job.started": {**execution, "started_at": now},
        "job.progress": {
            "job_id": execution["job_id"],
            "execution_id": execution["execution_id"],
            "percent": 50,
        },
        "job.rejected": {
            **{key: execution[key] for key in ("job_id", "dispatch_id", "lease_id")},
            "reason": "busy",
        },
        "job.completed": {
            **execution,
            "started_at": now,
            "finished_at": now,
            "duration_ms": 1,
            "result": {},
        },
        "job.failed": {
            **execution,
            "started_at": now,
            "finished_at": now,
            "error_code": "WORKFLOW_ERROR",
            "error_message": "boom",
        },
    }
    return reports[message_type]


def _arm_heartbeat_limit(
    websocket: Any, engine: Engine, seed: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shorten the limit from the next heartbeat on, so that setup is not timed."""
    monkeypatch.setattr(worker_routes, "WORKER_HEARTBEAT_LIMIT_SECONDS", 1.0)
    _send_heartbeat(websocket, seed, 0.1)
    _wait_until(engine, _heartbeat_applied(seed, 0.1))


def _send_heartbeat(websocket: Any, seed: Seed, cpu: float) -> None:
    websocket.send_text(
        _envelope(
            seed.worker_id,
            "worker.heartbeat",
            {"status": "BUSY", "free_concurrency": 0, "resource_usage": {"cpu": cpu}},
        )
    )


def _slowed(
    monkeypatch: pytest.MonkeyPatch, message_type: str, seconds: float
) -> None:
    name = "record_worker_" + message_type.replace(".", "_")
    record = getattr(worker_routes, name)

    def slow(*args: Any) -> Any:
        time.sleep(seconds)
        return record(*args)

    monkeypatch.setattr(worker_routes, name, slow)


def test_slow_reports_do_not_count_against_the_heartbeat_limit(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(migrated_engine) as session:
        first = session.get_one(Job, seed.job_id)
        second = Job(
            tenant_id=first.tenant_id,
            workflow_id=first.workflow_id,
            workflow_version="1.0.0",
            input_payload={},
        )
        session.add(second)
        session.commit()
        job_ids = [seed.job_id, second.id]

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        executions = [
            _running_execution(api_client, websocket, migrated_engine, seed, job_id)
            for job_id in job_ids
        ]
        # Each report alone takes longer than the limit, as a slow database can.
        _slowed(monkeypatch, "job.completed", 1.2)
        _arm_heartbeat_limit(websocket, migrated_engine, seed, monkeypatch)
        for execution in executions:
            websocket.send_text(
                _envelope(
                    seed.worker_id, "job.completed", _report("job.completed", execution)
                )
            )
        _send_heartbeat(websocket, seed, 0.9)

        # Applied only if both reports were handled and the socket stayed open.
        _wait_until(migrated_engine, _heartbeat_applied(seed, 0.9))
        with Session(migrated_engine) as session:
            statuses = [session.get_one(Job, job_id).status for job_id in job_ids]
            assert statuses == ["SUCCEEDED", "SUCCEEDED"]


@pytest.mark.parametrize(
    "message_type",
    [
        "job.accepted",
        "job.started",
        "job.progress",
        "job.rejected",
        "job.completed",
        "job.failed",
    ],
)
def test_reports_that_change_no_job_do_not_extend_the_heartbeat_limit(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    message_type: str,
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        execution = _running_execution(
            api_client, websocket, migrated_engine, seed, seed.job_id
        )
        if message_type in ("job.completed", "job.failed"):
            execution = {**execution, "lease_id": str(uuid4())}  # a stale report
        # Slow enough that counting these as work would hold the socket open.
        _slowed(monkeypatch, message_type, 0.3)
        _arm_heartbeat_limit(websocket, migrated_engine, seed, monkeypatch)
        for _ in range(40):
            websocket.send_text(
                _envelope(
                    seed.worker_id, message_type, _report(message_type, execution)
                )
            )

        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Worker, seed.worker_id).connection_id is None,
        )

    with Session(migrated_engine) as session:
        assert session.get_one(Job, seed.job_id).status == "RUNNING"


def test_each_job_report_says_whether_it_changed_the_job(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    factory = create_session_factory(migrated_engine)
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        with Session(migrated_engine) as session:
            principal = WorkerPrincipal(
                tenant_id=session.get_one(Job, seed.job_id).tenant_id,
                worker_id=seed.worker_id,
                credential_id=session.scalars(select(WorkerCredential.id)).one(),
            )
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}

        def payload[T: BaseModel](model: type[T], message_type: str) -> T:
            return model.model_validate_json(
                json.dumps(_report(message_type, execution))
            )

        accepted = payload(JobAcceptedPayload, "job.accepted")
        started = payload(JobStartedPayload, "job.started")
        completed = payload(JobCompletedPayload, "job.completed")
        failed = payload(JobFailedPayload, "job.failed")
        rejected = payload(JobRejectedPayload, "job.rejected")

        first = record_worker_job_accepted(factory, principal, accepted)
        assert first.granted and first.changed
        repeat = record_worker_job_accepted(factory, principal, accepted)
        assert repeat.granted and not repeat.changed
        assert record_worker_job_started(factory, principal, started) is True
        assert record_worker_job_started(factory, principal, started) is False
        assert record_worker_job_rejected(factory, principal, rejected) is False
        assert record_worker_job_completed(factory, principal, completed) is True
        assert record_worker_job_completed(factory, principal, completed) is False
        assert record_worker_job_failed(factory, principal, failed) is False


def test_rejecting_or_failing_a_dispatched_job_says_it_changed_the_job(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    factory = create_session_factory(migrated_engine)
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        with Session(migrated_engine) as session:
            principal = WorkerPrincipal(
                tenant_id=session.get_one(Job, seed.job_id).tenant_id,
                worker_id=seed.worker_id,
                credential_id=session.scalars(select(WorkerCredential.id)).one(),
            )

        first = _lease(_dispatch(api_client, websocket, seed.job_id))
        rejected = JobRejectedPayload.model_validate({**first, "reason": "busy"})
        assert record_worker_job_rejected(factory, principal, rejected) is True
        assert record_worker_job_rejected(factory, principal, rejected) is False

        second = _lease(_dispatch(api_client, websocket, seed.job_id))
        execution = {**second, "execution_id": str(uuid4())}
        failed = JobFailedPayload.model_validate_json(
            json.dumps(_report("job.failed", execution))
        )
        assert record_worker_job_failed(factory, principal, failed) is True
        assert record_worker_job_failed(factory, principal, failed) is False


class _WatchedStore(_FakeStore):
    """Counts storage reads and can act while one is in progress."""

    def __init__(self, during_read: Callable[[], object] = lambda: None) -> None:
        self.reads = 0
        self._during_read = during_read

    def inspect(self, key: str) -> StoredObject:
        self.reads += 1
        self._during_read()
        return super().inspect(key)


@pytest.mark.parametrize("message_type", ["job.completed", "job.failed"])
def test_report_after_a_cancel_request_records_its_screenshot_once(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    message_type: str,
) -> None:
    """The result counts, so its screenshot does; a repeat reads no storage."""
    store = _WatchedStore()
    cast(Any, api_client.app).state.artifact_store = store

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        websocket.send_text(_envelope(seed.worker_id, "job.accepted", execution))
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Job, seed.job_id).status == "RUNNING",
        )
        _, version = _job_state(migrated_engine, seed.job_id)
        cancelled = api_client.post(
            f"/api/v1/jobs/{seed.job_id}/cancel",
            headers={**AUTH, "If-Match": f'"{version}"'},
        )
        assert cancelled.json()["status"] == "CANCEL_REQUESTED", cancelled.text
        report = {
            **_report(message_type, execution),
            "artifact_ids": [dispatch["screenshot_upload"]["artifact_id"]],
        }
        for _ in range(2):  # the second one changes no job
            websocket.send_text(_envelope(seed.worker_id, message_type, report))
        _settle_screenshot_checks(api_client, websocket, migrated_engine, seed)

    assert store.reads == 1
    assert _artifacts(migrated_engine) == 1
    assert _job_state(migrated_engine, seed.job_id)[0] == (
        "SUCCEEDED" if message_type == "job.completed" else "FAILED"
    )


def _settle_screenshot_checks(
    api_client: TestClient, websocket: Any, engine: Engine, seed: Seed
) -> None:
    """Wait for every check that the messages sent so far have asked for."""
    # Handled after those messages, so their checks have been asked for by then.
    _send_heartbeat(websocket, seed, 0.6)
    _wait_until(engine, _heartbeat_applied(seed, 0.6))
    checks = cast(Any, api_client.app).state.screenshot_checks
    _wait_until(engine, lambda _: checks.pending == 0)


def _complete_with_screenshot(
    websocket: Any, seed: Seed, dispatch: dict[str, Any], execution: dict[str, Any]
) -> None:
    report = {
        **_report("job.completed", execution),
        "artifact_ids": [dispatch["screenshot_upload"]["artifact_id"]],
    }
    websocket.send_text(_envelope(seed.worker_id, "job.completed", report))


def _start_job(
    websocket: Any, seed: Seed, dispatch: dict[str, Any], engine: Engine
) -> dict[str, Any]:
    execution = {**_lease(dispatch), "execution_id": str(uuid4())}
    websocket.send_text(_envelope(seed.worker_id, "job.accepted", execution))
    job_id = UUID(dispatch["job_id"])
    _wait_until(
        engine, lambda session: session.get_one(Job, job_id).status == "RUNNING"
    )
    return execution


def _artifacts(engine: Engine) -> int:
    with Session(engine) as session:
        return len(session.scalars(select(Artifact)).all())


class _HeldStore(_FakeStore):
    """Answers no read until released, and counts the reads that began."""

    def __init__(self) -> None:
        self.reads = 0
        self.released = threading.Event()

    def inspect(self, key: str) -> StoredObject:
        self.reads += 1
        assert self.released.wait(10), "the test never released storage"
        return super().inspect(key)


def test_report_is_applied_before_its_screenshot_is_read(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    store = _HeldStore()
    cast(Any, api_client.app).state.artifact_store = store

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution = _start_job(websocket, seed, dispatch, migrated_engine)
        _complete_with_screenshot(websocket, seed, dispatch, execution)
        # The socket goes on while storage says nothing.
        _send_heartbeat(websocket, seed, 0.7)
        _wait_until(migrated_engine, _heartbeat_applied(seed, 0.7))
        assert _job_state(migrated_engine, seed.job_id)[0] == "SUCCEEDED"
        _wait_until(migrated_engine, lambda _: store.reads == 1)
        assert _artifacts(migrated_engine) == 0
        websocket.close()
        _wait_until(
            migrated_engine,
            lambda session: (
                session.get_one(Worker, seed.worker_id).connection_id is None
            ),
        )

        store.released.set()

        # A check outlives the socket that asked for it.
        _wait_until(migrated_engine, lambda _: _artifacts(migrated_engine) == 1)


def test_ignored_completion_reads_no_storage(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    store = _WatchedStore()
    cast(Any, api_client.app).state.artifact_store = store

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        # Never started, so the completion changes nothing.
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        _complete_with_screenshot(websocket, seed, dispatch, execution)
        _settle_screenshot_checks(api_client, websocket, migrated_engine, seed)

    assert store.reads == 0
    assert _job_state(migrated_engine, seed.job_id)[0] == "DISPATCHED"


def test_failing_screenshot_check_keeps_the_job_and_the_socket(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> None:
        raise RuntimeError("storage client failed")

    cast(Any, api_client.app).state.artifact_store = _WatchedStore(broken)

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution = _start_job(websocket, seed, dispatch, migrated_engine)
        _complete_with_screenshot(websocket, seed, dispatch, execution)
        _settle_screenshot_checks(api_client, websocket, migrated_engine, seed)
        _send_heartbeat(websocket, seed, 0.8)
        _wait_until(migrated_engine, _heartbeat_applied(seed, 0.8))

    assert _job_state(migrated_engine, seed.job_id)[0] == "SUCCEEDED"
    assert _artifacts(migrated_engine) == 0
    assert "could not record the screenshot" in caplog.text


def test_only_a_few_screenshots_are_read_at_once(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_screenshots, "CONCURRENT_SCREENSHOT_CHECKS", 1)
    store = _HeldStore()
    cast(Any, api_client.app).state.artifact_store = store
    with Session(migrated_engine) as session:
        first = session.get_one(Job, seed.job_id)
        second = Job(
            tenant_id=first.tenant_id,
            workflow_id=first.workflow_id,
            workflow_version="1.0.0",
            input_payload={},
        )
        session.add(second)
        session.commit()
        job_ids = [seed.job_id, second.id]

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        for job_id in job_ids:
            dispatch = _dispatch(api_client, websocket, job_id)
            execution = _start_job(websocket, seed, dispatch, migrated_engine)
            _complete_with_screenshot(websocket, seed, dispatch, execution)
        _send_heartbeat(websocket, seed, 0.9)
        _wait_until(migrated_engine, _heartbeat_applied(seed, 0.9))
        checks = cast(Any, api_client.app).state.screenshot_checks
        _wait_until(migrated_engine, lambda _: store.reads == 1)
        time.sleep(0.3)  # long enough for a second read to begin if it could
        assert (store.reads, checks.pending) == (1, 2)

        store.released.set()

        _wait_until(migrated_engine, lambda _: _artifacts(migrated_engine) == 2)


def test_no_database_connection_is_held_while_storage_is_read(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    cast(Any, api_client.app).state.artifact_store = _FakeStore()  # offers an upload
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution = _start_job(websocket, seed, dispatch, migrated_engine)
        websocket.send_text(
            _envelope(
                seed.worker_id, "job.completed", _report("job.completed", execution)
            )
        )
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Job, seed.job_id).status == "SUCCEEDED",
        )
    with Session(migrated_engine) as session:
        principal = WorkerPrincipal(
            tenant_id=session.get_one(Job, seed.job_id).tenant_id,
            worker_id=seed.worker_id,
            credential_id=session.scalars(select(WorkerCredential.id)).one(),
        )
    # Count on a pool of its own: the API still returns connections to the shared
    # pool (socket clean-up, post-report work) and would make the count race.
    with Session(migrated_engine) as session:
        schema = session.execute(text("SELECT current_schema()")).scalar_one()
    own_engine = create_engine(
        migrated_engine.url, connect_args={"options": f"-csearch_path={schema},public"}
    )
    pool = cast(QueuePool, own_engine.pool)
    held: list[int] = []
    store = _WatchedStore(lambda: held.append(pool.checkedout()))

    record = partial(
        record_uploaded_screenshot,
        create_session_factory(own_engine),
        principal,
        cast(Any, store),
        job_id=seed.job_id,
        dispatch_id=UUID(dispatch["dispatch_id"]),
        lease_id=UUID(dispatch["lease_id"]),
        artifact_ids=[UUID(dispatch["screenshot_upload"]["artifact_id"])],
    )
    try:
        record(stopping=lambda: True)  # an API that is stopping does not write
        assert _artifacts(migrated_engine) == 0

        record()

        assert held == [0, 0]
        assert pool.checkedout() == 0
    finally:
        own_engine.dispose()
    assert _artifacts(migrated_engine) == 1


def _race_for_job_and_attempt(
    engine: Engine, *, holder: Callable[[], object], inserter: Callable[[], object]
) -> dict[str, BaseException]:
    """Start ``inserter`` while ``holder`` has the job row and not yet the attempt.

    ``holder`` goes on to lock the attempt only once ``inserter`` is seen waiting
    for it in PostgreSQL. Returns what each of them raised.
    """
    raised: dict[str, BaseException] = {}
    job_is_held = threading.Event()

    def run(name: str, work: Callable[[], object]) -> None:
        try:
            work()
        except BaseException as error:  # noqa: BLE001
            raised[name] = error

    holding = threading.Thread(target=run, args=("holder", holder), daemon=True)
    inserting = threading.Thread(target=run, args=("inserter", inserter), daemon=True)

    def before_execute(
        connection: Any, _cursor: Any, statement: str, *_rest: object
    ) -> None:
        if (
            threading.current_thread() is not holding
            or job_is_held.is_set()
            or "FROM job_attempts" not in statement
            or "FOR UPDATE" not in statement
        ):
            return
        pid = connection.connection.dbapi_connection.info.backend_pid
        job_is_held.set()
        deadline = time.monotonic() + 10
        while _lock_waiters(engine, pid) < 1:
            assert time.monotonic() < deadline, "the insert never waited for the job"
            time.sleep(0.02)

    event.listen(engine, "before_cursor_execute", before_execute)
    try:
        holding.start()
        assert job_is_held.wait(10), f"the job was never held: {raised}"
        inserting.start()
        holding.join(20)
        inserting.join(20)
        assert not holding.is_alive() and not inserting.is_alive()
    finally:
        event.remove(engine, "before_cursor_execute", before_execute)
    return raised


def test_recording_a_screenshot_does_not_deadlock_with_a_repeated_report(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """A report locks the job, then the attempt. The artifact's foreign keys are
    checked in the other order, so the insert must hold the job beforehand."""
    cast(Any, api_client.app).state.artifact_store = _FakeStore()  # offers an upload
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution = _start_job(websocket, seed, dispatch, migrated_engine)
        websocket.close()
    factory = create_session_factory(migrated_engine)
    with factory() as session:
        principal = WorkerPrincipal(
            tenant_id=session.get_one(Job, seed.job_id).tenant_id,
            worker_id=seed.worker_id,
            credential_id=session.scalars(select(WorkerCredential.id)).one(),
        )
    report = JobCompletedPayload.model_validate(_report("job.completed", execution))
    assert record_worker_job_completed(factory, principal, report) is True

    raised = _race_for_job_and_attempt(
        migrated_engine,
        holder=partial(record_worker_job_completed, factory, principal, report),
        inserter=partial(
            record_uploaded_screenshot,
            factory,
            principal,
            cast(Any, _FakeStore()),
            job_id=seed.job_id,
            dispatch_id=report.dispatch_id,
            lease_id=report.lease_id,
            artifact_ids=[UUID(dispatch["screenshot_upload"]["artifact_id"])],
        ),
    )

    assert raised == {}
    assert _artifacts(migrated_engine) == 1
