"""Worker timestamps stay readable whatever time zone the database session defaults to."""

import hashlib
import json
import os
import time
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from broker_support import delivery_pipeline
from browserfleet_api.db.models import (
    ApiKey,
    Job,
    Tenant,
    Worker,
    WorkerCredential,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.jobs.router import router as jobs_router
from browserfleet_api.scheduler.dispatch import Outcome
from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.router import router as workers_router
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scheduling_support import assign
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
WORKER_CREDENTIAL = "bfw_test_timezone_credential_0001"
CLIENT_KEY = "bf_test_timezone_client_0001"
AUTH = {"Authorization": f"Bearer {CLIENT_KEY}"}


def _seed(engine: Engine) -> tuple[UUID, UUID]:
    """Create one worker and one queued job, returning their IDs."""
    with Session(engine) as session:
        tenant = Tenant(name="Tenant", slug=f"tenant-{uuid4().hex}")
        session.add(tenant)
        session.flush()
        worker = Worker(
            tenant_id=tenant.id,
            name="linux-01",
            platform="linux",
            environment="docker",
            max_concurrency=1,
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
        return worker.id, job.id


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


@pytest.fixture
def schema() -> Iterator[tuple[str, str, Engine]]:
    """A migrated temporary schema and a UTC engine that observes it."""
    database_url = os.environ.get("BROWSERFLEET_TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip(
            "set BROWSERFLEET_TEST_DATABASE_URL to run PostgreSQL integration tests"
        )
    admin_engine = create_engine(database_url)
    name = f"test_{uuid4().hex}"
    with admin_engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{name}"')
    observer = create_engine(
        database_url,
        engine_options={
            "connect_args": {"options": f"-csearch_path={name},public -ctimezone=UTC"}
        },
    )
    config = Config(str(ALEMBIC_INI))
    config.attributes["version_table_schema"] = name
    try:
        with observer.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        yield database_url, name, observer
    finally:
        observer.dispose()
        with admin_engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{name}" CASCADE')
        admin_engine.dispose()


@pytest.mark.parametrize(
    ("options_zone", "pgtz", "timestamp"),
    [
        ("America/New_York", None, "0001-01-01T00:00:00Z"),
        (None, "America/New_York", "0001-01-01T00:00:00Z"),
        ("Asia/Kolkata", None, "9999-12-31T23:59:59Z"),
    ],
    ids=["negative_zone", "negative_zone_from_pgtz", "positive_zone"],
)
def test_extreme_worker_timestamps_are_readable_in_any_session_zone(
    schema: tuple[str, str, Engine],
    monkeypatch: pytest.MonkeyPatch,
    options_zone: str | None,
    pgtz: str | None,
    timestamp: str,
) -> None:
    database_url, name, observer = schema
    worker_id, job_id = _seed(observer)
    # libpq reads PGTZ at each new connection, and it outranks `options`.
    if pgtz is None:
        monkeypatch.delenv("PGTZ", raising=False)
    else:
        monkeypatch.setenv("PGTZ", pgtz)
    options = f"-csearch_path={name},public"
    if options_zone is not None:
        options += f" -ctimezone={options_zone}"
    engine = create_engine(
        database_url, engine_options={"connect_args": {"options": options}}
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
        application.state.session_factory = create_session_factory(engine)
        application.state.worker_connections = WorkerConnectionRegistry()
        async with delivery_pipeline(application, application.state.session_factory):
            yield

    app = FastAPI(lifespan=lifespan)
    app.include_router(jobs_router)
    app.include_router(workers_router)

    try:
        with TestClient(app) as client:
            with client.websocket_connect(
                "/api/v1/workers/connect",
                headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"},
            ) as websocket:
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
                                "execution_modes": ["headless"],
                                "session_modes": ["ephemeral"],
                            },
                            "resources": {"cpu_cores": 2, "memory_mb": 4096},
                            "features": ["job.lease", "job.report.ack"],
                            "workflows": [
                                {"name": "demo_extraction", "version": "1.0.0"}
                            ],
                        },
                    )
                )
                assert websocket.receive_json()["message_type"] == "worker.registered"
                outcome = assign(create_session_factory(engine), job_id)
                assert outcome is Outcome.PLACED, outcome
                dispatch = websocket.receive_json()["payload"]
                execution = {
                    **{k: dispatch[k] for k in ("job_id", "dispatch_id", "lease_id")},
                    "execution_id": str(uuid4()),
                }
                for message_type, payload in (
                    ("job.accepted", execution),
                    ("job.started", {**execution, "started_at": timestamp}),
                    (
                        "job.completed",
                        {
                            **execution,
                            "started_at": timestamp,
                            "finished_at": timestamp,
                            "duration_ms": 1,
                            "result": dict[str, Any](),
                        },
                    ),
                ):
                    websocket.send_text(_envelope(worker_id, message_type, payload))
                # Poll while the socket is open; closing it drops unread messages.
                deadline = time.monotonic() + 5
                status = None
                while status != "SUCCEEDED" and time.monotonic() < deadline:
                    time.sleep(0.05)
                    with Session(observer) as session:
                        status = session.scalar(
                            select(Job.status).where(Job.id == job_id)
                        )
                assert status == "SUCCEEDED"

            job_url = f"/api/v1/jobs/{job_id}"
            for url in (
                "/api/v1/jobs",
                job_url,
                f"{job_url}/attempts",
                f"{job_url}/events",
            ):
                response = client.get(url, headers=AUTH)
                assert response.status_code == 200, f"{url}: {response.text}"
            attempts = client.get(f"{job_url}/attempts", headers=AUTH).json()
            [attempt] = attempts["items"]
            assert (attempt["started_at"], attempt["finished_at"]) == (
                timestamp,
                timestamp,
            )
    finally:
        engine.dispose()
