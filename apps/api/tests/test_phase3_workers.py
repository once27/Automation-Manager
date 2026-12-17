"""Phase 3 worker connection tests against an isolated PostgreSQL schema."""

import hashlib
import json
import os
import threading
import time
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from broker_support import delivery_pipeline
from browserfleet_api.db.models import ApiKey, Tenant, Worker, WorkerCredential
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.errors import (
    APIError,
    api_error_handler,
    http_exception_handler,
    validation_error_handler,
)
from browserfleet_api.workers import router as worker_routes
from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.router import router as workers_router
from browserfleet_api.workers.service import expire_worker_leases
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.websockets import WebSocketDisconnect

API_ROOT = Path(__file__).parents[1]
ALEMBIC_INI = API_ROOT / "alembic.ini"
WORKER_CREDENTIAL = "bfw_test_worker_credential_0001"
OPERATOR_KEY = "bf_test_worker_operator_0001"
OTHER_OPERATOR_KEY = "bf_test_other_operator_0002"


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
        # Drain and disable reach a socket through the outbox, the publisher and the
        # consumer (ADR-0006); here all three run in memory.
        async with delivery_pipeline(application, application.state.session_factory):
            yield

    test_app = FastAPI(
        exception_handlers={
            APIError: api_error_handler,
            RequestValidationError: validation_error_handler,
            StarletteHTTPException: http_exception_handler,
        },
        lifespan=lifespan,
    )
    test_app.include_router(workers_router)
    with TestClient(test_app) as client:
        yield client


@pytest.fixture
def worker_identity(migrated_engine: Engine) -> tuple[UUID, UUID]:
    with Session(migrated_engine) as session:
        tenant = Tenant(name="Tenant", slug=f"tenant-{uuid4().hex}")
        other_tenant = Tenant(name="Other", slug=f"other-{uuid4().hex}")
        session.add_all([tenant, other_tenant])
        session.flush()
        worker = Worker(
            tenant_id=tenant.id,
            name="linux-01",
            platform="linux",
            environment="docker",
            max_concurrency=2,
        )
        session.add(worker)
        session.flush()
        session.add_all(
            [
                WorkerCredential(
                    tenant_id=tenant.id,
                    worker_id=worker.id,
                    key_prefix=WORKER_CREDENTIAL[:16],
                    secret_hash=hashlib.sha256(
                        WORKER_CREDENTIAL.encode("utf-8")
                    ).hexdigest(),
                ),
                ApiKey(
                    tenant_id=tenant.id,
                    name="operator",
                    key_prefix=OPERATOR_KEY[:16],
                    secret_hash=hashlib.sha256(OPERATOR_KEY.encode("utf-8")).hexdigest(),
                    scopes=["worker:read", "worker:write", "worker:provision"],
                ),
            ]
        )
        session.commit()
        return tenant.id, worker.id


def _envelope(worker_id: UUID, message_type: str, payload: dict[str, object]) -> str:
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


def _registration(worker_id: UUID) -> str:
    return _envelope(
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


def test_worker_registers_heartbeats_and_receives_drain(
    api_client: TestClient, worker_identity: tuple[UUID, UUID], migrated_engine: Engine
) -> None:
    _, worker_id = worker_identity
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"}
    ) as websocket:
        websocket.send_text(_registration(worker_id))
        registered = websocket.receive_json()
        assert registered["message_type"] == "worker.registered"
        assert registered["payload"]["worker_id"] == str(worker_id)

        websocket.send_text(
            _envelope(
                worker_id,
                "worker.heartbeat",
                {"status": "ONLINE", "free_concurrency": 2, "resource_usage": {"cpu": 0.1}},
            )
        )
        drained = api_client.post(
            f"/api/v1/workers/{worker_id}/drain",
            headers={"Authorization": f"Bearer {OPERATOR_KEY}"},
        )
        assert drained.status_code == 200, drained.text
        assert drained.json()["status"] == "DRAINING"
        assert websocket.receive_json()["message_type"] == "worker.drain"
        # TestClient cancels the handler on exit, which can skip its disconnect cleanup.
        websocket.close()
        deadline = time.monotonic() + 5
        while True:
            with Session(migrated_engine) as session:
                if session.get_one(Worker, worker_id).connection_id is None:
                    break
            assert time.monotonic() < deadline, "the disconnect was not recorded"
            time.sleep(0.02)

    with Session(migrated_engine) as session:
        worker = session.scalar(select(Worker).where(Worker.id == worker_id))
        assert worker is not None
        assert worker.status == "DRAINING"
        assert worker.connection_id is None
        assert worker.last_heartbeat_at is not None
        assert worker.resource_usage == {"cpu": 0.1}


def test_revoked_worker_credential_is_rejected(
    api_client: TestClient, worker_identity: tuple[UUID, UUID], migrated_engine: Engine
) -> None:
    _tenant_id, _worker_id = worker_identity
    with Session(migrated_engine) as session:
        credential = session.scalar(select(WorkerCredential))
        assert credential is not None
        credential.revoked_at = datetime.now(UTC)
        session.commit()

    with pytest.raises(WebSocketDisconnect), api_client.websocket_connect(
        "/api/v1/workers/connect",
        headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"},
    ):
        pass


def _suspend_tenant(engine: Engine, tenant_id: UUID) -> None:
    with Session(engine) as session:
        session.get_one(Tenant, tenant_id).status = "suspended"
        session.commit()


def test_suspended_tenant_worker_credential_is_rejected(
    api_client: TestClient, worker_identity: tuple[UUID, UUID], migrated_engine: Engine
) -> None:
    tenant_id, _worker_id = worker_identity
    _suspend_tenant(migrated_engine, tenant_id)

    with pytest.raises(WebSocketDisconnect), api_client.websocket_connect(
        "/api/v1/workers/connect",
        headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"},
    ):
        pass


def test_tenant_suspended_after_the_handshake_cannot_register(
    api_client: TestClient, worker_identity: tuple[UUID, UUID], migrated_engine: Engine
) -> None:
    tenant_id, worker_id = worker_identity
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"}
    ) as websocket:
        _suspend_tenant(migrated_engine, tenant_id)
        websocket.send_text(_registration(worker_id))

        assert _close_code(websocket) == 1008

    with Session(migrated_engine) as session:
        assert session.get_one(Worker, worker_id).connection_id is None


@pytest.mark.parametrize(
    ("message_type", "payload"),
    [
        ("worker.heartbeat", {"status": "ONLINE", "free_concurrency": 2}),
        ("worker.draining", {}),
    ],
)
def test_suspending_a_tenant_drops_its_connected_worker_at_the_next_message(
    api_client: TestClient,
    worker_identity: tuple[UUID, UUID],
    migrated_engine: Engine,
    message_type: str,
    payload: dict[str, object],
) -> None:
    tenant_id, worker_id = worker_identity
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"}
    ) as websocket:
        websocket.send_text(_registration(worker_id))
        assert websocket.receive_json()["message_type"] == "worker.registered"
        _suspend_tenant(migrated_engine, tenant_id)
        websocket.send_text(_envelope(worker_id, message_type, payload))

        assert _close_code(websocket) == 1008
        # The close is sent before the disconnect is recorded.
        deadline = time.monotonic() + 5
        while True:
            with Session(migrated_engine) as session:
                worker = session.get_one(Worker, worker_id)
                if worker.connection_id is None:
                    break
            assert time.monotonic() < deadline, "the disconnect was not recorded"
            time.sleep(0.02)
        assert worker.status == "OFFLINE"


def _is_disconnected(engine: Engine, worker_id: UUID) -> bool:
    with Session(engine) as session:
        return session.get_one(Worker, worker_id).connection_id is None


def test_messages_other_than_heartbeats_do_not_keep_a_socket_open(
    api_client: TestClient,
    worker_identity: tuple[UUID, UUID],
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The idle timeout stays long, so only the heartbeat limit can close this.
    monkeypatch.setattr(worker_routes, "WORKER_HEARTBEAT_LIMIT_SECONDS", 0.5)
    _, worker_id = worker_identity
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"}
    ) as websocket:
        websocket.send_text(_registration(worker_id))
        assert websocket.receive_json()["message_type"] == "worker.registered"

        deadline = time.monotonic() + 5
        while not _is_disconnected(migrated_engine, worker_id):
            assert time.monotonic() < deadline, "the socket was not closed"
            websocket.send_text(_envelope(worker_id, "worker.draining", {}))
            time.sleep(0.05)
        assert _close_code(websocket) == 1008


def test_heartbeats_keep_a_socket_open_past_the_limit(
    api_client: TestClient,
    worker_identity: tuple[UUID, UUID],
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_routes, "WORKER_HEARTBEAT_LIMIT_SECONDS", 1.0)
    _, worker_id = worker_identity
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"}
    ) as websocket:
        websocket.send_text(_registration(worker_id))
        assert websocket.receive_json()["message_type"] == "worker.registered"

        until = time.monotonic() + 2.5
        while time.monotonic() < until:
            websocket.send_text(
                _envelope(
                    worker_id,
                    "worker.heartbeat",
                    {"status": "ONLINE", "free_concurrency": 2},
                )
            )
            time.sleep(0.1)
        assert not _is_disconnected(migrated_engine, worker_id)
        websocket.close()
        deadline = time.monotonic() + 5
        while not _is_disconnected(migrated_engine, worker_id):
            assert time.monotonic() < deadline, "the disconnect was not recorded"
            time.sleep(0.02)


def test_suspended_tenant_cannot_register_a_worker_over_http(
    api_client: TestClient, worker_identity: tuple[UUID, UUID], migrated_engine: Engine
) -> None:
    tenant_id, _worker_id = worker_identity
    _suspend_tenant(migrated_engine, tenant_id)

    response = api_client.post(
        "/api/v1/workers/register",
        headers={"Authorization": f"Bearer {OPERATOR_KEY}"},
        json=_new_worker(),
    )

    assert response.status_code == 401, response.text
    with Session(migrated_engine) as session:
        assert len(session.scalars(select(Worker)).all()) == 1


def test_worker_operator_routes_are_tenant_scoped_and_expiry_is_server_owned(
    api_client: TestClient, worker_identity: tuple[UUID, UUID], migrated_engine: Engine
) -> None:
    _tenant_id, worker_id = worker_identity
    missing = api_client.get(
        f"/api/v1/workers/{uuid4()}",
        headers={"Authorization": f"Bearer {OPERATOR_KEY}"},
    )
    assert missing.status_code == 404

    disabled = api_client.post(
        f"/api/v1/workers/{worker_id}/disable",
        headers={"Authorization": f"Bearer {OPERATOR_KEY}"},
    )
    assert disabled.status_code == 204
    enabled = api_client.post(
        f"/api/v1/workers/{worker_id}/enable",
        headers={"Authorization": f"Bearer {OPERATOR_KEY}"},
    )
    assert enabled.status_code == 204

    with Session(migrated_engine) as session:
        worker = session.scalar(select(Worker).where(Worker.id == worker_id))
        assert worker is not None
        worker.status = "ONLINE"
        # The database's time, on which the sweep judges it.
        worker.lease_expires_at = session.scalar(
            select(func.now() - timedelta(seconds=1))
        )
        session.commit()
    assert expire_worker_leases(create_session_factory(migrated_engine)) == 1
    with Session(migrated_engine) as session:
        worker = session.scalar(select(Worker).where(Worker.id == worker_id))
        assert worker is not None
        assert worker.status == "OFFLINE"


def test_cross_tenant_worker_isolation(
    api_client: TestClient, worker_identity: tuple[UUID, UUID], migrated_engine: Engine
) -> None:
    _tenant_id, worker_id = worker_identity
    other_worker_id = uuid4()
    with Session(migrated_engine) as session:
        other_tenant = Tenant(name="Other Tenant B", slug=f"other-b-{uuid4().hex}")
        session.add(other_tenant)
        session.flush()
        other_worker = Worker(
            id=other_worker_id,
            tenant_id=other_tenant.id,
            name="linux-other-02",
            platform="linux",
            environment="docker",
            max_concurrency=1,
        )
        session.add(other_worker)
        session.add(
            ApiKey(
                tenant_id=other_tenant.id,
                name="other-operator",
                key_prefix=OTHER_OPERATOR_KEY[:16],
                secret_hash=hashlib.sha256(
                    OTHER_OPERATOR_KEY.encode("utf-8")
                ).hexdigest(),
                scopes=["worker:read", "worker:write"],
            )
        )
        session.commit()

    # 1. Connecting with Tenant A's credential but registering with Tenant B's worker ID is rejected.
    with pytest.raises(WebSocketDisconnect), api_client.websocket_connect(
        "/api/v1/workers/connect",
        headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"},
    ) as websocket:
        websocket.send_text(_registration(other_worker_id))
        websocket.receive_json()

    # 2. Connecting with Tenant A's credential, registering properly, but heartbeating with Tenant B's worker ID is rejected.
    with pytest.raises(WebSocketDisconnect), api_client.websocket_connect(
        "/api/v1/workers/connect",
        headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"},
    ) as websocket:
        websocket.send_text(_registration(worker_id))
        registered = websocket.receive_json()
        assert registered["message_type"] == "worker.registered"
        websocket.send_text(
            _envelope(
                other_worker_id,
                "worker.heartbeat",
                {"status": "ONLINE", "free_concurrency": 1},
            )
        )
        websocket.receive_json()

    # 3. Tenant B operator cannot access or mutate Tenant A worker.
    assert (
        api_client.get(
            f"/api/v1/workers/{worker_id}",
            headers={"Authorization": f"Bearer {OTHER_OPERATOR_KEY}"},
        ).status_code
        == 404
    )

    assert (
        api_client.post(
            f"/api/v1/workers/{worker_id}/drain",
            headers={"Authorization": f"Bearer {OTHER_OPERATOR_KEY}"},
        ).status_code
        == 404
    )

    assert (
        api_client.post(
            f"/api/v1/workers/{worker_id}/disable",
            headers={"Authorization": f"Bearer {OTHER_OPERATOR_KEY}"},
        ).status_code
        == 404
    )

    assert (
        api_client.post(
            f"/api/v1/workers/{worker_id}/enable",
            headers={"Authorization": f"Bearer {OTHER_OPERATOR_KEY}"},
        ).status_code
        == 404
    )



def _close_code(websocket: Any) -> int:
    """Wait a bounded time for the server to close the socket."""
    received: list[Any] = []
    reader = threading.Thread(
        target=lambda: received.append(websocket.receive()), daemon=True
    )
    reader.start()
    reader.join(5)
    assert received, "the server did not close the socket within 5 seconds"
    assert received[0]["type"] == "websocket.close", received[0]
    return int(received[0]["code"])


def test_disabling_a_silent_worker_closes_its_socket(
    api_client: TestClient, worker_identity: tuple[UUID, UUID]
) -> None:
    _, worker_id = worker_identity
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"}
    ) as websocket:
        websocket.send_text(_registration(worker_id))
        assert websocket.receive_json()["message_type"] == "worker.registered"

        disabled = api_client.post(
            f"/api/v1/workers/{worker_id}/disable",
            headers={"Authorization": f"Bearer {OPERATOR_KEY}"},
        )
        assert disabled.status_code == 204

        assert _close_code(websocket) == 1008


@pytest.mark.parametrize("registers", [True, False])
def test_silent_socket_is_closed_after_the_idle_timeout(
    api_client: TestClient,
    worker_identity: tuple[UUID, UUID],
    monkeypatch: pytest.MonkeyPatch,
    registers: bool,
) -> None:
    _, worker_id = worker_identity
    monkeypatch.setattr(worker_routes, "WORKER_IDLE_TIMEOUT_SECONDS", 0.5, raising=False)
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"}
    ) as websocket:
        if registers:
            websocket.send_text(_registration(worker_id))
            assert websocket.receive_json()["message_type"] == "worker.registered"

        assert _close_code(websocket) == 1008


def test_worker_list_is_paged_and_tenant_scoped(
    api_client: TestClient, worker_identity: tuple[UUID, UUID], migrated_engine: Engine
) -> None:
    tenant_id, worker_id = worker_identity
    with Session(migrated_engine) as session:
        second = Worker(
            tenant_id=tenant_id,
            name="linux-02",
            platform="linux",
            environment="docker",
            max_concurrency=1,
        )
        other = session.scalar(select(Tenant).where(Tenant.id != tenant_id))
        assert other is not None
        foreign = Worker(
            tenant_id=other.id,
            name="foreign",
            platform="linux",
            environment="docker",
            max_concurrency=1,
        )
        session.add(second)
        session.flush()
        session.add(foreign)
        session.commit()
        expected = [str(worker_id), str(second.id)]
    headers = {"Authorization": f"Bearer {OPERATOR_KEY}"}

    everything = api_client.get("/api/v1/workers", headers=headers)
    page = api_client.get("/api/v1/workers?limit=1&offset=1", headers=headers)

    assert everything.status_code == 200, everything.text
    assert [item["id"] for item in everything.json()["items"]] == expected
    assert [item["id"] for item in page.json()["items"]] == expected[1:]
    assert (page.json()["limit"], page.json()["offset"]) == (1, 1)
    assert api_client.get("/api/v1/workers?limit=0", headers=headers).status_code == 422
    assert api_client.get("/api/v1/workers").status_code == 401


def _new_worker(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "worker_name": "linux-01",
        "platform": "linux",
        "environment": "docker",
        "max_concurrency": 2,
    }
    return {**body, **overrides}


def test_registered_worker_can_connect_with_its_one_time_credential(
    api_client: TestClient, worker_identity: tuple[UUID, UUID], migrated_engine: Engine
) -> None:
    tenant_id, _ = worker_identity
    response = api_client.post(
        "/api/v1/workers/register",
        headers={"Authorization": f"Bearer {OPERATOR_KEY}"},
        json=_new_worker(),
    )

    assert response.status_code == 201, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert set(response.json()) == {"worker", "credential"}
    assert response.json()["worker"]["status"] == "OFFLINE"
    worker_id = UUID(response.json()["worker"]["id"])
    credential = response.json()["credential"]
    with Session(migrated_engine) as session:
        assert session.get_one(Worker, worker_id).tenant_id == tenant_id
        stored = session.scalars(
            select(WorkerCredential).where(WorkerCredential.worker_id == worker_id)
        ).one()
        assert stored.secret_hash == hashlib.sha256(credential.encode()).hexdigest()

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers={"Authorization": f"Worker {credential}"}
    ) as websocket:
        websocket.send_text(_registration(worker_id))
        assert websocket.receive_json()["message_type"] == "worker.registered"


@pytest.mark.parametrize(
    "overrides",
    [
        {"environment": "windows_native"},
        {"platform": "windows"},
        {"max_concurrency": 0},
        {"worker_name": "  "},
        {"tenant_id": str(uuid4())},
    ],
)
def test_worker_registration_rejects_invalid_requests(
    api_client: TestClient,
    worker_identity: tuple[UUID, UUID],
    migrated_engine: Engine,
    overrides: dict[str, object],
) -> None:
    response = api_client.post(
        "/api/v1/workers/register",
        headers={"Authorization": f"Bearer {OPERATOR_KEY}"},
        json=_new_worker(**overrides),
    )

    assert response.status_code == 422, response.text
    with Session(migrated_engine) as session:
        assert len(session.scalars(select(Worker)).all()) == 1


def test_worker_registration_requires_the_provision_scope(
    api_client: TestClient, worker_identity: tuple[UUID, UUID], migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session:
        key = session.scalars(select(ApiKey)).one()
        key.scopes = ["worker:read", "worker:write"]
        session.commit()

    response = api_client.post(
        "/api/v1/workers/register",
        headers={"Authorization": f"Bearer {OPERATOR_KEY}"},
        json=_new_worker(),
    )

    assert response.status_code == 403


def test_api_key_last_used_at_is_recorded_at_most_once_a_minute(
    api_client: TestClient, worker_identity: tuple[UUID, UUID], migrated_engine: Engine
) -> None:
    def last_used() -> datetime | None:
        with Session(migrated_engine) as session:
            return session.scalars(select(ApiKey)).one().last_used_at

    def call() -> None:
        response = api_client.get(
            "/api/v1/workers", headers={"Authorization": f"Bearer {OPERATOR_KEY}"}
        )
        assert response.status_code == 200

    assert last_used() is None
    call()
    first = last_used()
    assert first is not None
    call()
    assert last_used() == first

    with Session(migrated_engine) as session:
        session.scalars(select(ApiKey)).one().last_used_at = first - timedelta(minutes=2)
        session.commit()
    call()
    refreshed = last_used()
    assert refreshed is not None and refreshed >= first
