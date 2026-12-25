# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""One job's lines can be found and joined, and carry nobody else's IDs."""

import asyncio
import hashlib
import json
import logging
import os
import sys
import time
from collections.abc import AsyncGenerator, Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from broker_support import FakeBroker, delivery_pipeline
from browserfleet_api.audit.log import SYSTEM
from browserfleet_api.broker.consumer import DeliveryHandler
from browserfleet_api.broker.publisher import publish_pass
from browserfleet_api.db.models import (
    ApiInstance,
    ApiKey,
    Job,
    JobAttempt,
    JobEvent,
    OutboxEvent,
    Workflow,
)
from browserfleet_api.db.session import create_session_factory, run_after_commit
from browserfleet_api.errors import APIError, api_error_handler
from browserfleet_api.jobs import service
from browserfleet_api.jobs.router import router as jobs_router
from browserfleet_api.jobs.service import create_queued_job
from browserfleet_api.request_id import RequestIdMiddleware
from browserfleet_api.scheduler import deadline, dispatch, expiry, loss, promotion
from browserfleet_api.structured_logs import log_context
from browserfleet_api.workers import router as workers
from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.provisioning import create_worker
from browserfleet_api.workers.router import router as workers_router
from browserfleet_api.workers.screenshots import ScreenshotChecks
from browserfleet_api.workers.service import WorkerConnectionError, set_worker_enabled
from database_support import fresh_migrated_engine  # noqa: F401  (fixture)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from log_support import (
    SECRET,
    Lines,
    clean_logging,  # noqa: F401  (fixture)
    lines,  # noqa: F401  (fixture)
    real_server,
)
from scheduling_support import (
    full_capabilities,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    migrated_engine,  # noqa: F401  (fixture)
    run_dispatch_pass,
)
from sqlalchemy import (
    Engine,
    Uuid,
    bindparam,
    create_engine,
    make_url,
    select,
    text,
    update,
)
from sqlalchemy.orm import Session, sessionmaker
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect
from websockets.sync.connection import Connection

JOBS = "/api/v1/jobs"
Factory = sessionmaker[Session]
Run = dict[str, str]


@dataclass(frozen=True, slots=True)
class Tenant:
    id: UUID
    auth: dict[str, str]
    workflow_id: UUID
    worker_id: UUID
    worker_auth: dict[str, str]


def _tenant(factory: Factory, *, retry_safe: bool = False) -> Tenant:
    key = f"bf_{uuid4().hex}"
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        workflow.retry_safe = retry_safe
        worker, credential = create_worker(
            session,
            tenant_id=tenant.id,
            worker_name="linux-01",
            platform="linux",
            environment="docker",
            hostname=None,
            max_concurrency=50,
        )
        session.add(
            ApiKey(
                tenant_id=tenant.id,
                name="client",
                key_prefix=key[:16],
                secret_hash=hashlib.sha256(key.encode()).hexdigest(),
                scopes=["job:read", "job:write"],
            )
        )
        return Tenant(
            id=tenant.id,
            auth={"Authorization": f"Bearer {key}"},
            workflow_id=workflow.id,
            worker_id=worker.id,
            worker_auth={"Authorization": f"Worker {credential}"},
        )


@pytest.fixture
def factory(migrated_engine: Engine) -> Factory:
    return create_session_factory(migrated_engine)


@pytest.fixture
def own_factory(fresh_migrated_engine: Engine) -> Factory:
    """For a test that changes the schema, which the others share."""
    return create_session_factory(fresh_migrated_engine)


@pytest.fixture
def client(factory: Factory, lines: Lines) -> Iterator[TestClient]:
    with _api(factory) as client:
        yield client


@contextmanager
def _api(factory: Factory) -> Generator[TestClient]:
    """The API, its consumer and the publisher loop, on the in-memory broker."""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None]:
        application.state.session_factory = factory
        application.state.worker_connections = WorkerConnectionRegistry()
        async with delivery_pipeline(application, factory):
            yield

    app = FastAPI(exception_handlers={APIError: api_error_handler}, lifespan=lifespan)
    app.add_middleware(RequestIdMiddleware)
    app.include_router(jobs_router)
    app.include_router(workers_router)
    with TestClient(app) as client:
        yield client


def _submit(client: TestClient, tenant: Tenant, **headers: str) -> tuple[UUID, str]:
    """Returns the job and the request that made it."""
    reply = client.post(
        JOBS,
        json={
            "workflow": {"name": "demo_extraction", "version": "1.0.0"},
            "execution": {},
            "requirements": {},
            "input": {"password": SECRET},
            "retry_policy": {},
        },
        headers={**tenant.auth, **headers},
    )
    assert reply.status_code == 202, reply.text
    return UUID(reply.json()["id"]), reply.headers["X-Request-ID"]


def _wait(condition: Callable[[], bool], what: str) -> None:
    ends = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < ends, f"timed out waiting for {what}"
        time.sleep(0.02)


class Worker:
    """The worker's side of one socket."""

    def __init__(self, socket: Any, tenant: Tenant, name: str = "linux-01") -> None:
        self._socket = socket
        self._name = name
        self._tenant = tenant
        self._early: list[dict[str, Any]] = []
        self.dispatch: dict[str, Any] = {}  # the last one it accepted

    def send(self, message_type: str, payload: dict[str, Any]) -> None:
        self._socket.send_text(
            json.dumps(
                {
                    "protocol_version": "v1",
                    "message_id": str(uuid4()),
                    "message_type": message_type,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "worker_id": str(self._tenant.worker_id),
                    "payload": payload,
                }
            )
        )

    def register(self, *more_features: str) -> None:
        capabilities = full_capabilities()
        self.send(
            "worker.register",
            {
                "worker_name": self._name,
                "platform": "linux",
                "environment": "docker",
                "worker_version": "0.1.0",
                "capabilities": {
                    name: capabilities[name]
                    for name in (
                        "browsers",
                        "execution_modes",
                        "session_modes",
                        "workflow_tags",
                    )
                },
                "resources": {"cpu_cores": 2, "memory_mb": 4096},
                "features": ["job.lease", "job.report.ack", *more_features],
                "workflows": capabilities["workflows"],
            },
        )
        self.next("worker.registered")

    def next(self, message_type: str) -> dict[str, Any]:
        """The next message of this type; others are kept for a later call."""
        for message in self._early:
            if message["message_type"] == message_type:
                self._early.remove(message)
                return message["payload"]
        while True:
            message = self._socket.receive_json()
            if message["message_type"] == message_type:
                return message["payload"]
            self._early.append(message)

    def accept(self) -> dict[str, Any]:
        sent = self.dispatch = self.next("job.dispatch")
        run = {name: sent[name] for name in ("job_id", "dispatch_id", "lease_id")}
        run["execution_id"] = str(uuid4())
        self.send("job.accepted", run)
        self.next("job.lease.renew")
        return run

    def steps(self, run: dict[str, Any], *steps: tuple[str, int, int, bool]) -> None:
        names = ("name", "start_ms", "duration_ms", "ok")
        self.send(
            "job.steps",
            {**run, "steps": [dict(zip(names, step, strict=True)) for step in steps]},
        )

    def still_connected(self) -> None:
        """Wait for the answer to a report about nothing, which has no effect."""
        ids = {name: str(uuid4()) for name in ("job_id", "dispatch_id", "lease_id")}
        self.send("job.rejected", {**ids, "reason": "none"})
        assert self.next("job.report.ack")["job_id"] == ids["job_id"]

    def complete(self, run: dict[str, Any], **more: Any) -> None:
        now = datetime.now(UTC).isoformat()
        self.send("job.started", {**run, "started_at": now})
        self.send(
            "job.completed",
            {
                **run,
                "started_at": now,
                "finished_at": now,
                "duration_ms": 1,
                "result": {"page": SECRET},
                **more,
            },
        )
        self.next("job.report.ack")


def _connect(client: TestClient, tenant: Tenant) -> Any:
    return client.websocket_connect(
        "/api/v1/workers/connect", headers=tenant.worker_auth
    )


# ------------------------------------------------------------- request, job and run


def test_submission_links_request_and_job(
    client: TestClient, factory: Factory, lines: Lines
) -> None:
    tenant = _tenant(factory)
    job_id, request_id = _submit(client, tenant)

    [queued] = [line for line in lines.all() if line.get("event") == "job.queued"]
    assert queued["request_id"] == request_id
    assert queued["job_id"] == str(job_id)
    assert queued["tenant_id"] == str(tenant.id)
    assert queued["to_status"] == "QUEUED" and "from_status" not in queued
    [request] = [line for line in lines.all() if "status=202" in line["message"]]
    assert request["request_id"] == request_id
    assert request["job_id"] == str(job_id)
    assert request["tenant_id"] == str(tenant.id)
    assert request["api_key_id"] and request["route"] == JOBS

    # Stored with the job too (the owner's answer to Q2), and shown to no client.
    with factory() as session:
        [event] = session.scalars(select(JobEvent).where(JobEvent.job_id == job_id))
        [row] = session.scalars(
            select(OutboxEvent).where(OutboxEvent.aggregate_id == job_id)
        )
    assert event.payload["request_id"] == request_id
    assert row.payload["request_id"] == request_id
    for path in ("", "/events", "/attempts"):
        reply = client.get(f"{JOBS}/{job_id}{path}", headers=tenant.auth)
        assert reply.status_code == 200
        assert request_id not in reply.text
        assert "request_id" not in reply.text
    assert SECRET not in lines.text


def test_a_replayed_submission_names_the_existing_job(
    client: TestClient, factory: Factory, lines: Lines
) -> None:
    tenant = _tenant(factory)
    job_id, first = _submit(client, tenant, **{"Idempotency-Key": "once"})
    again, second = _submit(client, tenant, **{"Idempotency-Key": "once"})

    assert again == job_id and first != second
    found = {line["request_id"]: line for line in lines.all() if "status_code" in line}
    assert found[first]["job_id"] == found[second]["job_id"] == str(job_id)
    assert [line.get("event") for line in lines.all()].count("job.queued") == 1
    with factory() as session:
        [event] = session.scalars(select(JobEvent).where(JobEvent.job_id == job_id))
    assert event.payload["request_id"] == first


def test_only_the_first_event_stores_the_request(
    client: TestClient, factory: Factory, lines: Lines
) -> None:
    tenant = _tenant(factory)
    job_id, first = _submit(client, tenant)
    with factory.begin() as session:
        session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(status="RETRY_PENDING", available_at=datetime.now(UTC))
        )
    assert promotion.promote_due_retries(factory) == 1
    path = f"{JOBS}/{job_id}"

    cancelled = client.post(
        f"{path}/cancel", headers={**tenant.auth, "If-Match": '"2"'}
    )
    assert cancelled.status_code == 202, cancelled.text
    with factory.begin() as session:
        session.execute(update(Job).where(Job.id == job_id).values(status="FAILED"))
    retried = client.post(f"{path}/retry", headers={**tenant.auth, "If-Match": '"3"'})
    assert retried.status_code == 202, retried.text

    with factory() as session:
        events = session.scalars(
            select(JobEvent).where(JobEvent.job_id == job_id)
        ).all()
        rows = session.scalars(
            select(OutboxEvent).where(OutboxEvent.aggregate_id == job_id)
        ).all()
    stored = {event.event_type: event.payload.get("request_id") for event in events}
    assert stored == {
        "job.queued": first,
        "job.retry_ready": None,
        "job.cancelled": None,
        "job.retry_requested": None,
    }
    assert {row.event_type: row.payload.get("request_id") for row in rows} == stored
    # The log says who cancelled and who retried.
    logged = {line["event"]: line for line in lines.all() if "event" in line}
    assert logged["job.cancelled"]["request_id"] == cancelled.headers["X-Request-ID"]
    assert (
        logged["job.retry_requested"]["request_id"] == retried.headers["X-Request-ID"]
    )
    assert "request_id" not in logged["job.retry_ready"]


def test_a_job_made_without_a_request_stores_none(
    factory: Factory, lines: Lines
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        job = Job(
            tenant_id=tenant.id,
            workflow_id=workflow.id,
            workflow_version=workflow.version,
            requirements={},
            execution_config={},
            input_payload={},
        )
        with log_context(request_id="only for the log"):
            create_queued_job(session, job)
    with factory() as session:
        [event] = session.scalars(select(JobEvent).where(JobEvent.job_id == job.id))
    assert "request_id" not in event.payload


def test_one_job_can_be_followed_through_every_process(
    client: TestClient, factory: Factory, lines: Lines
) -> None:
    tenant = _tenant(factory)
    job_id, _ = _submit(client, tenant)
    with _connect(client, tenant) as socket:
        worker = Worker(socket, tenant)
        worker.register()
        assert run_dispatch_pass(factory) == 1
        run = worker.accept()
        # The same dispatch again: the broker may deliver twice.
        broker = cast(Any, client.app).state.fake_broker
        queue = cast(FakeBroker, broker).queues[0]
        queue.deliver(queue.deliveries[-1].body)
        worker.complete(run)
        _wait(lambda: "dropping dispatch" in lines.text, "the second delivery")
        # Inside the block: leaving it cancels the handler, even while it cleans up.
        socket.close()
        _wait(lambda: "worker.disconnected" in lines.text, "the socket to end")

    with factory() as session:
        attempt = session.scalars(select(JobAttempt)).one()
    mine = [line for line in lines.all() if line.get("job_id") == str(job_id)]
    assert {line["tenant_id"] for line in mine} == {str(tenant.id)}
    steps = {line["event"]: line for line in mine if "event" in line}
    assert set(steps) == {
        "job.queued",
        "job.dispatched",
        "dispatch.published",
        "dispatch.sent",
        "job.started",
        "job.completed",
    }
    for name, step in steps.items():
        if name == "job.queued":
            continue
        assert step["worker_id"] == str(tenant.worker_id), name
        assert step["dispatch_id"] == str(attempt.dispatch_id), name
        if name != "dispatch.published":
            assert step["attempt_id"] == str(attempt.id), name
    assert steps["job.completed"]["execution_id"] == run["execution_id"]
    assert steps["job.completed"]["connection_id"]
    assert steps["job.completed"]["from_status"] == "RUNNING"
    assert steps["job.completed"]["to_status"] == "SUCCEEDED"
    [dropped] = [line for line in mine if "dropping dispatch" in line["message"]]
    assert dropped["dispatch_id"] == str(attempt.dispatch_id)
    ends = [line for line in lines.all() if line.get("event", "").startswith("worker.")]
    assert [line["event"] for line in ends] == [
        "worker.connected",
        "worker.disconnected",
    ]
    assert all("job_id" not in line for line in ends)
    assert SECRET not in lines.text


def test_a_heartbeat_after_a_report_has_no_job_id(
    client: TestClient, factory: Factory, lines: Lines
) -> None:
    tenant = _tenant(factory)
    _submit(client, tenant)
    with _connect(client, tenant) as socket:
        worker = Worker(socket, tenant)
        worker.register()
        run_dispatch_pass(factory)
        worker.complete(worker.accept())
        worker.send(
            "worker.heartbeat",
            {
                "status": "ONLINE",
                "active_lease_ids": [],
                "free_concurrency": 1,
                "resource_usage": {"cpu": 7, "note": SECRET},
            },
        )
        _wait(lambda: "CPU or memory reading" in lines.text, "the warning")
    [warning] = [line for line in lines.all() if "CPU or memory" in line["message"]]
    assert warning["worker_id"] == str(tenant.worker_id)
    assert not {"job_id", "dispatch_id", "execution_id"} & set(warning)
    assert SECRET not in lines.text


class _RealSocket:
    """A client's socket with the two methods that ``Worker`` uses."""

    def __init__(self, socket: Connection) -> None:
        self._socket = socket

    def send_text(self, text: str) -> None:
        self._socket.send(text)

    def receive_json(self) -> Any:
        return json.loads(self._socket.recv(10))


def _run_of_a_job() -> Run:
    names = ("job_id", "dispatch_id", "lease_id", "execution_id")
    return {name: str(uuid4()) for name in names}


@pytest.mark.parametrize(
    ("report", "clean_up"),
    [("raises", "works"), ("raises", "raises"), ("refused", "raises")],
)
def test_the_error_of_a_report_names_its_job(
    factory: Factory,
    lines: Lines,
    monkeypatch: pytest.MonkeyPatch,
    report: str,
    clean_up: str,
) -> None:
    """On a real server, which logs the error after the socket's handler has ended."""

    def fail(*_: object) -> bool:
        if report == "refused":
            raise WorkerConnectionError
        raise RuntimeError(SECRET)

    def fail_too(*_: object) -> None:
        raise LookupError(SECRET)

    monkeypatch.setattr(workers, "record_worker_job_started", fail)
    if clean_up == "raises":
        monkeypatch.setattr(workers, "disconnect_worker", fail_too)
    tenant = _tenant(factory)
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    app.include_router(workers_router)
    app.state.session_factory = factory
    app.state.worker_connections = WorkerConnectionRegistry()
    run = _run_of_a_job()
    with real_server(app) as port:
        address = f"ws://127.0.0.1:{port}/api/v1/workers/connect"
        with connect(address, additional_headers=tenant.worker_auth) as socket:
            worker = Worker(_RealSocket(socket), tenant)
            worker.register()
            now = datetime.now(UTC).isoformat()
            worker.send("job.started", {**run, "started_at": now})
            with pytest.raises(ConnectionClosed):
                socket.recv(10)

    of_run = {"job_id", "dispatch_id", "execution_id"}
    [error] = [line for line in lines.all() if line["level"] == "ERROR"]
    assert error["logger"] == "uvicorn.error"
    assert error["tenant_id"] == str(tenant.id)
    assert error["worker_id"] == str(tenant.worker_id)
    assert error["connection_id"]
    if report == "raises":
        assert {name: error[name] for name in of_run} == {
            name: run[name] for name in of_run
        }
    else:  # the clean-up is not about the job
        assert not of_run & set(error)
    ends = [line for line in lines.all() if line.get("event") == "worker.disconnected"]
    assert len(ends) == (clean_up == "works")
    assert not any(of_run & set(line) for line in ends)
    assert SECRET not in lines.text


# Raw text, or a message type and its payload; then the reason in the log.
BAD_MESSAGES: dict[
    str, tuple[Callable[[Run], str | tuple[str, dict[str, Any]]], str]
] = {
    "not-json": (lambda run: SECRET, "message does not match the protocol"),
    "type": (lambda run: (SECRET, {}), "message type is not supported"),
    "payload": (
        lambda run: ("job.started", {**run, "started_at": SECRET}),
        "message payload does not match the protocol",
    ),
    "field": (
        lambda run: ("worker.heartbeat", {SECRET: SECRET}),
        "message payload does not match the protocol",
    ),
    "too-long": (
        lambda run: SECRET * 10_000,
        "message exceeds the maximum allowed size",
    ),
    "refused": (
        lambda run: (
            "worker.heartbeat",
            {
                "status": "ONLINE",
                "active_lease_ids": [],
                "free_concurrency": 99,
                "resource_usage": {"note": SECRET},
            },
        ),
        "WorkerConnectionError",
    ),
}


def _closed(lines: Lines, tenant: Tenant) -> dict[str, Any]:
    """The one line that says why the server closed the worker's socket."""
    [line] = [x for x in lines.all() if "closing the socket" in x["message"]]
    assert line["level"] == "WARNING"
    assert line["tenant_id"] == str(tenant.id)
    assert line["worker_id"] == str(tenant.worker_id)
    assert SECRET not in lines.text
    return line


@pytest.mark.parametrize("name", BAD_MESSAGES)
def test_a_socket_closed_for_its_message_says_why(
    client: TestClient, factory: Factory, lines: Lines, name: str
) -> None:
    make, reason = BAD_MESSAGES[name]
    tenant = _tenant(factory)
    with _connect(client, tenant) as socket:
        worker = Worker(socket, tenant)
        worker.register()
        message = make(_run_of_a_job())
        if isinstance(message, str):
            socket.send_text(message)
        else:
            worker.send(*message)
        assert socket.receive()["code"] == 1008
    line = _closed(lines, tenant)
    assert line["message"].endswith(f": {reason}")
    assert line["connection_id"]


def test_a_socket_that_does_not_register_says_why(
    client: TestClient, factory: Factory, lines: Lines
) -> None:
    tenant = _tenant(factory)
    with _connect(client, tenant) as socket:
        Worker(socket, tenant).send("worker.draining", {})
        assert socket.receive()["code"] == 1008
    assert _closed(lines, tenant)["message"].endswith(
        ": registration is required before heartbeats"
    )


@pytest.mark.parametrize("registered", [False, True])
def test_a_silent_socket_says_why(
    client: TestClient,
    factory: Factory,
    lines: Lines,
    monkeypatch: pytest.MonkeyPatch,
    registered: bool,
) -> None:
    tenant = _tenant(factory)
    if not registered:
        monkeypatch.setattr(workers, "WORKER_IDLE_TIMEOUT_SECONDS", 0.2)
    with _connect(client, tenant) as socket:
        if registered:
            monkeypatch.setattr(workers, "WORKER_HEARTBEAT_LIMIT_SECONDS", 0.2)
            Worker(socket, tenant).register()
        assert socket.receive()["code"] == 1008
    assert _closed(lines, tenant)["message"].endswith(
        ": no heartbeat in time" if registered else ": no registration in time"
    )


def test_a_socket_that_only_reports_says_why(
    client: TestClient,
    factory: Factory,
    lines: Lines,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limit is reached while a message is applied, not while waiting for one."""

    def slow(*_: object) -> bool:
        time.sleep(0.6)
        return False

    monkeypatch.setattr(workers, "record_worker_job_started", slow)
    monkeypatch.setattr(workers, "WORKER_HEARTBEAT_LIMIT_SECONDS", 0.5)
    tenant = _tenant(factory)
    with _connect(client, tenant) as socket:
        worker = Worker(socket, tenant)
        worker.register()
        now = datetime.now(UTC).isoformat()
        worker.send("job.started", {**_run_of_a_job(), "started_at": now})
        assert socket.receive()["code"] == 1008
    assert _closed(lines, tenant)["message"].endswith(": no heartbeat in time")


def test_the_socket_of_a_disabled_worker_says_why(
    client: TestClient, factory: Factory, lines: Lines
) -> None:
    tenant = _tenant(factory)
    application = cast(FastAPI, client.app)
    with _connect(client, tenant) as socket:
        Worker(socket, tenant).register()
        set_worker_enabled(
            factory,
            tenant_id=tenant.id,
            worker_id=tenant.worker_id,
            enabled=False,
            actor=SYSTEM,
        )
        assert client.portal is not None
        client.portal.call(
            application.state.worker_connections.disconnect, tenant.worker_id
        )
        assert socket.receive()["code"] == 1008
    assert _closed(lines, tenant)["message"].endswith(
        ": this server ended the connection"
    )


def test_a_lost_run_and_its_late_report_are_logged(
    client: TestClient, factory: Factory, lines: Lines
) -> None:
    tenant = _tenant(factory)
    job_id, _ = _submit(client, tenant)
    with _connect(client, tenant) as socket:
        worker = Worker(socket, tenant)
        worker.register()
        run_dispatch_pass(factory)
        run = worker.accept()
        with factory.begin() as session:
            now = datetime.now(UTC)
            session.execute(
                update(JobAttempt).values(lease_expires_at=now - timedelta(seconds=5))
            )
            session.add(
                ApiInstance(
                    instance_id=uuid4(),
                    alive_since=now - timedelta(hours=1),
                    last_seen_at=now + timedelta(minutes=1),
                )
            )
        assert loss.LossPass()(factory) == 1
        worker.complete(run)
        _wait(lambda: "job.late_result" in lines.text, "the late report")
    steps = {line["event"]: line for line in lines.all() if "event" in line}
    for name in ("job.failed", "job.late_result"):
        assert steps[name]["job_id"] == str(job_id)
        assert steps[name]["tenant_id"] == str(tenant.id)
        assert steps[name]["worker_id"] == str(tenant.worker_id)
        assert steps[name]["execution_id"] == run["execution_id"]
    assert steps["job.failed"]["error_code"] == "WORKER_LOST"


# ------------------------------------------------------------------ nobody else's IDs


def test_tenants_at_work_together_keep_their_ids(
    client: TestClient, factory: Factory, lines: Lines
) -> None:
    tenants = [_tenant(factory) for _ in range(2)]

    def submit(number: int) -> tuple[Tenant, tuple[UUID, str]]:
        return tenants[number % 2], _submit(client, tenants[number % 2])

    with ThreadPoolExecutor(6) as pool:
        made = list(pool.map(submit, range(24)))
    owner = {str(job_id): tenant for tenant, (job_id, _) in made}
    request = {str(job_id): request_id for _, (job_id, request_id) in made}
    with _connect(client, tenants[0]) as one, _connect(client, tenants[1]) as two:
        workers = [Worker(one, tenants[0]), Worker(two, tenants[1])]
        for worker in workers:
            worker.register()
        assert run_dispatch_pass(factory) == 24

        def work(worker: Worker) -> None:
            for _ in range(12):
                worker.complete(worker.accept())

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(work, workers))

    events: dict[str, list[str]] = {}
    for line in lines.all():
        job_id = line.get("job_id")
        if job_id is None:
            continue
        tenant = owner[job_id]
        assert line["tenant_id"] == str(tenant.id)
        if "worker_id" in line:
            assert line["worker_id"] == str(tenant.worker_id)
        if "request_id" in line:
            assert line["request_id"] == request[job_id]
        named = [other for other in owner if other in line["message"]]
        assert named in ([], [job_id])
        if "event" in line:
            events.setdefault(job_id, []).append(line["event"])
    assert len(events) == 24
    assert {len(names) for names in events.values()} == {6}


@pytest.mark.parametrize(
    ("module", "find", "work", "run", "row"),
    [
        (
            expiry,
            "find_expired_dispatches",
            "expire_dispatch",
            expiry.expire_dispatches,
            4,
        ),
        (loss, "find_lost_runs", "record_run_lost", loss.LossPass(), 4),
        (
            promotion,
            "find_due_retries",
            "promote_retry",
            promotion.promote_due_retries,
            3,
        ),
        (
            deadline,
            "find_overdue_jobs",
            "expire_deadline",
            deadline.time_out_overdue_jobs,
            3,
        ),
    ],
    ids=["expiry", "loss", "promotion", "deadline"],
)
def test_each_scheduler_row_has_its_own_ids(
    migrated_engine: Engine,
    lines: Lines,
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    find: str,
    work: str,
    run: Callable[[Factory], int],
    row: int,
) -> None:
    rows = [(uuid4(), uuid4(), uuid4(), datetime.now(UTC)) for _ in range(3)]

    def due(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [found if row == 4 else (*found[:2], found[3]) for found in rows]

    def fail(_session: Session, **_ids: Any) -> bool:
        raise RuntimeError(SECRET)

    def alive(_session: Session) -> bool:
        return True

    monkeypatch.setattr(module, find, due)
    monkeypatch.setattr(module, work, fail)
    if module is loss:
        monkeypatch.setattr(module, "an_api_has_been_alive", alive)

    assert run(create_session_factory(migrated_engine)) == 0
    logging.getLogger("browserfleet_api.scheduler").warning("after")

    *failed, after = lines.all()
    assert len(failed) == 3
    for line, (tenant_id, job_id, attempt_id, _) in zip(failed, rows, strict=True):
        assert str(job_id) in line["message"]
        assert line["tenant_id"] == str(tenant_id)
        assert line["job_id"] == str(job_id)
        assert line.get("attempt_id") == (str(attempt_id) if row == 4 else None)
    assert "job_id" not in after
    assert SECRET not in lines.text


def test_a_placement_that_fails_names_its_job(
    factory: Factory, lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    with factory.begin() as session:
        jobs: dict[str, str] = {}
        for _ in range(2):
            tenant = make_tenant(session)
            _, workflow = make_workflow(session, tenant)
            make_worker(session, tenant)
            jobs[str(make_job(session, tenant, workflow).id)] = str(tenant.id)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError(SECRET)

    monkeypatch.setattr(dispatch, "attempt_placement", fail)
    assert run_dispatch_pass(factory) == 0
    found = lines.all()
    assert {line["job_id"]: line["tenant_id"] for line in found} == jobs
    assert all(line["job_id"] in line["message"] for line in found)
    assert SECRET not in lines.text


def test_broker_messages_handled_together_keep_their_ids(lines: Lines) -> None:
    ids = [{n: str(uuid4()) for n in _MESSAGE_IDS} for _ in range(20)]

    class Delivery:
        def __init__(self, body: bytes) -> None:
            self.body = body

        async def ack(self) -> None:
            await asyncio.sleep(0)

        reject = requeue = ack

    async def scenario() -> None:
        handler = DeliveryHandler(
            session_factory=sessionmaker(),
            registry=WorkerConnectionRegistry(),
            store=lambda: None,
        )
        bodies = [json.dumps({"kind": "dispatch", **found}).encode() for found in ids]
        await asyncio.gather(*(handler.handle(Delivery(body)) for body in bodies))
        for body in bodies:  # one after another in one task
            await handler.handle(Delivery(body))
        await handler.handle(Delivery(b"not json"))

    asyncio.run(scenario())
    *dropped, malformed = lines.all()
    assert len(dropped) == 40
    known = {found["dispatch_id"]: found for found in ids}
    for line in dropped:
        found = known[line["dispatch_id"]]
        assert found["dispatch_id"] in line["message"]
        for name in ("tenant_id", "job_id", "worker_id"):
            assert line[name] == found[name]
    assert "malformed" in malformed["message"] and "job_id" not in malformed


_MESSAGE_IDS = ("tenant_id", "job_id", "dispatch_id", "lease_id", "worker_id")


def test_the_broker_connection_does_not_keep_the_ids_of_a_row(
    factory: Factory, lines: Lines
) -> None:
    ids = {name: str(uuid4()) for name in _MESSAGE_IDS}
    with factory.begin() as session:
        session.add(
            OutboxEvent(
                aggregate_type="job",
                aggregate_id=uuid4(),
                event_type="job.dispatched",
                payload={**ids, "note": SECRET},
                status="pending",
            )
        )

    class Broker(FakeBroker):
        """The first publish opens the connection, whose reader task lives on."""

        reader: asyncio.Task[None] | None = None

        def __init__(self) -> None:
            super().__init__()
            self.closed = asyncio.Event()

        async def publish(self, *args: Any, **kwargs: Any) -> bool:
            async def read() -> None:
                await self.closed.wait()
                lines.logger.warning("the connection was closed")

            self.reader = asyncio.create_task(read())
            return True

    async def scenario() -> None:
        broker = Broker()
        assert await publish_pass(factory, broker) == 1
        assert broker.reader is not None
        broker.closed.set()  # after the pass, however long its commit took
        await broker.reader

    asyncio.run(scenario())
    published, closed = lines.all()
    assert published["event"] == "dispatch.published"
    assert published["outbox_id"]
    for name in ("tenant_id", "job_id", "dispatch_id", "worker_id"):
        assert published[name] == ids[name]
    assert not {"job_id", "outbox_id", "tenant_id"} & set(closed)
    assert "lease_id" not in lines.text and SECRET not in lines.text


def test_a_screenshot_check_keeps_the_ids_of_its_report(lines: Lines) -> None:
    async def scenario() -> None:
        checks = ScreenshotChecks()

        def check(_stopping: Callable[[], bool]) -> None:
            lines.logger.info("checking")
            raise RuntimeError(SECRET)

        job_id = uuid4()
        with log_context(job_id=job_id):
            checks.start(check, job_id=job_id)
        while checks.pending:
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    inside, failed = lines.all()
    assert inside["job_id"] == failed["job_id"]
    assert failed["job_id"] in failed["message"]
    assert SECRET not in lines.text


# -------------------------------------------------------- after the commit, or never


def _queued_job(session: Session, tenant_id: UUID, workflow_id: UUID) -> Job:
    return create_queued_job(
        session,
        Job(
            tenant_id=tenant_id,
            workflow_id=workflow_id,
            workflow_version="1.0.0",
            requirements={},
            execution_config={},
            input_payload={"password": SECRET},
        ),
    )


def test_a_change_is_logged_after_its_commit(factory: Factory, lines: Lines) -> None:
    tenant = _tenant(factory)
    with factory() as session:
        with session.begin():
            job = _queued_job(session, tenant.id, tenant.workflow_id)
            assert lines.text == ""
        assert lines.one()["job_id"] == str(job.id)


def test_a_rolled_back_change_is_not_logged(factory: Factory, lines: Lines) -> None:
    tenant = _tenant(factory)
    with factory() as session:
        with pytest.raises(RuntimeError), session.begin():
            _queued_job(session, tenant.id, tenant.workflow_id)
            raise RuntimeError
        # The same session again, as a route that retries does.
        with session.begin():
            second = _queued_job(session, tenant.id, tenant.workflow_id)
        session.begin()
        _queued_job(session, tenant.id, tenant.workflow_id)
        session.close()  # neither committed nor rolled back
        with session.begin():
            session.execute(text("SELECT 1"))
    assert lines.one()["job_id"] == str(second.id)


def test_a_savepoint_is_not_a_commit(factory: Factory, lines: Lines) -> None:
    done: list[str] = []
    with factory() as session:
        with session.begin():
            with session.begin_nested():
                run_after_commit(session, lambda: done.append("one"))
            assert done == []
        assert done == ["one"]
        with session.begin():
            undone = session.begin_nested()
            run_after_commit(session, lambda: done.append("two"))
            undone.rollback()
        assert done == ["one"]


def test_a_failed_commit_is_not_logged(own_factory: Factory, lines: Lines) -> None:
    factory = own_factory
    tenant = _tenant(factory)
    with factory.begin() as session:
        session.execute(
            text(
                "ALTER TABLE job_events ADD CONSTRAINT late FOREIGN KEY (attempt_id) "
                "REFERENCES tenants (id) DEFERRABLE INITIALLY DEFERRED"
            )
        )
    with pytest.raises(Exception, match="late"), factory.begin() as session:
        job = _queued_job(session, tenant.id, tenant.workflow_id)
        session.execute(
            update(JobEvent).where(JobEvent.job_id == job.id).values(attempt_id=uuid4())
        )
    assert lines.text == ""


def test_a_failing_log_line_does_not_fail_the_commit(
    factory: Factory, lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = _tenant(factory)

    class Broken:
        def info(self, *_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("no logging")

    monkeypatch.setattr(service, "logger", Broken())
    with factory.begin() as session:
        job = _queued_job(session, tenant.id, tenant.workflow_id)
    with factory() as session:
        assert session.get_one(Job, job.id).status == "QUEUED"


def test_a_broken_log_stream_fails_no_request_and_no_pass(
    client: TestClient, factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        def write(self, _text: str) -> int:
            raise OSError("the disk is full")

        flush = write

    tenant = _tenant(factory)
    with factory.begin() as session:
        make_worker_ready(session, tenant)
    monkeypatch.setattr(sys, "stderr", Broken())
    job_id, _ = _submit(client, tenant)
    assert run_dispatch_pass(factory) == 1
    monkeypatch.undo()
    with factory() as session:
        assert session.get_one(Job, job_id).status == "DISPATCHED"


def make_worker_ready(session: Session, tenant: Tenant) -> None:
    from browserfleet_api.db.models import Worker as WorkerRow

    worker = session.get_one(WorkerRow, tenant.worker_id)
    worker.status = "ONLINE"
    worker.connection_id = uuid4()
    worker.lease_expires_at = datetime.now(UTC) + timedelta(hours=1)
    worker.capabilities = full_capabilities()
    worker.resource_capacity = {"cpu_cores": 2, "memory_mb": 4096}


# ------------------------------------------------------------- what the database says


def test_database_errors_show_no_values(
    fresh_migrated_engine: Engine, lines: Lines
) -> None:
    """Real errors, from an engine that shows parameters: the log must not need it."""
    migrated_engine = fresh_migrated_engine
    assert not migrated_engine.hide_parameters
    factory = sessionmaker(bind=migrated_engine)
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        job = make_job(session, tenant, workflow, input_payload={"password": SECRET})
        session.execute(
            text("CREATE TABLE odd (id int PRIMARY KEY, name text UNIQUE NOT NULL)")
        )
        session.execute(text(f"INSERT INTO odd VALUES (1, '{SECRET}')"))
        ids = {"job": job.id, "secret": SECRET}
    broken = json.dumps({"password": f"{SECRET}\x00"})
    statements: list[tuple[Any, dict[str, Any], str]] = [
        (text("UPDATE jobs SET max_attempts = -1 WHERE id = :job"), ids, "23514"),
        (text("UPDATE jobs SET workflow_id = NULL WHERE id = :job"), ids, "23502"),
        (text("INSERT INTO odd VALUES (2, :secret)"), ids, "23505"),
        (text("SELECT CAST(:secret AS uuid)"), ids, "22P02"),
        (text("SELECT CAST(:secret AS integer)"), ids, "22P02"),
        (text("SELECT CAST(:broken AS jsonb)"), {"broken": broken}, "22P05"),
        (
            text("SELECT CAST(:broken AS jsonb)"),
            {"broken": f'{{"a": {SECRET}'},
            "22P02",
        ),
        (text("SELECT :secret"), {"secret": f"{SECRET}\x00"}, ""),
        (
            text("SELECT :secret").bindparams(bindparam("secret", type_=Uuid())),
            ids,
            "",
        ),
        (text(f"SELECT {SECRET}"), {}, "42703"),
    ]
    for statement, values, state in statements:
        with factory() as session:
            try:
                session.execute(statement, values)
            except Exception as error:
                assert SECRET in str(error), statement  # it is there to be leaked
                lines.logger.exception("could not do it")
                lines.logger.error("could not do it: %s", error)
                lines.logger.error("could not do it: %r", getattr(error, "orig", None))
            else:
                pytest.fail(f"no error from {statement}")
        if state:
            logged = lines.all()[-3]["exception"][0]
            assert logged["sqlstate"] == state
            assert state in lines.all()[-2]["message"]
    assert len(lines.all()) == 3 * len(statements)
    refused = next(line for line in lines.all() if "23514" in line["message"])
    assert "constraint" in refused["message"] and "table jobs" in refused["message"]
    assert SECRET not in lines.text


def test_a_failed_connection_says_why(lines: Lines) -> None:
    address = os.environ.get("BROWSERFLEET_TEST_DATABASE_URL")
    if address is None:
        pytest.skip("set BROWSERFLEET_TEST_DATABASE_URL")
    engine = create_engine(make_url(address).set(username="someone", password=SECRET))
    try:
        engine.connect()
    except Exception as error:
        lines.logger.error("no database", exc_info=error)
    engine.dispose()
    entry = lines.one()["exception"][1]
    assert entry["type"] == "psycopg.OperationalError"
    assert "authentication failed" in entry["message"]
    assert SECRET not in lines.text


def test_a_refused_request_logs_no_input(own_factory: Factory, lines: Lines) -> None:
    """An error the route does not expect, with the job's input in its text."""
    factory = own_factory
    tenant = _tenant(factory)
    with factory.begin() as session:
        session.execute(
            text("ALTER TABLE jobs ADD CONSTRAINT refuse CHECK (input_payload = '{}')")
        )
    with _api(factory) as client, pytest.raises(Exception, match="refuse"):
        _submit(client, tenant)
    [request] = [line for line in lines.all() if "status_code" in line]
    assert request["status_code"] == 500
    assert request["tenant_id"] == str(tenant.id)
    assert "job_id" not in request
    assert "job.queued" not in lines.text and SECRET not in lines.text
    with factory() as session:
        assert session.scalars(select(Workflow)).one().tenant_id == tenant.id
