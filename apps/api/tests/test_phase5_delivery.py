# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 5 slice 3: delivery of dispatch, drain and disable through the broker.

The real publisher loop and the real consumer run against the in-memory broker;
several API processes are several apps sharing one broker and one database. The
RabbitMQ transport itself is tested in ``test_phase5_broker.py``.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from broker_support import FakeBroker, FakeDelivery, FakeQueue, delivery_pipeline
from browserfleet_api.artifacts.router import router as artifacts_router
from browserfleet_api.audit.log import SYSTEM
from browserfleet_api.broker.consumer import DeliveryHandler
from browserfleet_api.broker.publisher import publish_pass
from browserfleet_api.db.models import (
    Job,
    JobAttempt,
    JobEvent,
    Tenant,
    Worker,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.errors import APIError, api_error_handler
from browserfleet_api.jobs.router import router as jobs_router
from browserfleet_api.workers.connections import (
    HeldConnection,
    WorkerConnectionRegistry,
)
from browserfleet_api.workers.router import router as workers_router
from browserfleet_api.workers.service import request_worker_drain, set_worker_enabled
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scheduling_support import run_dispatch_pass
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    AUTH,
    WORKER_AUTH,
    Seed,
    _assign,
    _dispatch,
    _envelope,
    _lease,
    _next_dispatch,
    _register,
    make_schedulable,
    migrated_engine,
    seed,
)


@contextmanager
def api_process(
    engine: Engine,
    broker: FakeBroker,
    *,
    publish: bool = True,
    **runtime_options: Any,
) -> Generator[TestClient]:
    """One API process: its own registry, consumer and bindings, the shared broker."""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
        application.state.session_factory = create_session_factory(engine)
        application.state.worker_connections = WorkerConnectionRegistry()
        async with delivery_pipeline(
            application,
            application.state.session_factory,
            broker,
            publish=publish,
            **runtime_options,
        ):
            yield

    app = FastAPI(exception_handlers={APIError: api_error_handler}, lifespan=lifespan)
    app.include_router(jobs_router)
    app.include_router(artifacts_router)
    app.include_router(workers_router)
    with TestClient(app) as client:
        yield client


def _wait(condition: Any, what: str, *, seconds: float = 8) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    pytest.fail(f"timed out waiting for {what}")


def _attempt(engine: Engine, job_id: UUID) -> JobAttempt:
    with Session(engine) as session:
        return session.scalars(
            select(JobAttempt).where(JobAttempt.job_id == job_id)
        ).one()


def _set_online(engine: Engine, seed: Seed) -> None:
    make_schedulable(engine, seed.worker_id)


def _drain_publisher(engine: Engine, broker: FakeBroker) -> None:
    """One publisher pass, from the test thread, for tests that hold publishing back."""
    asyncio.run(publish_pass(create_session_factory(engine), broker))


def _spy_sends(client: TestClient) -> list[str]:
    registry = cast(Any, client.app).state.worker_connections
    sent: list[str] = []
    original = registry.send_if_current

    async def spy(*args: Any, **kwargs: Any) -> bool:
        sent.append("send")
        return cast(bool, await original(*args, **kwargs))

    registry.send_if_current = spy
    return sent


def _settled(broker: FakeBroker, count: int) -> bool:
    deliveries = [d for q in broker.queues for d in q.deliveries]
    return len(deliveries) >= count and all(d.done.is_set() for d in deliveries)


def test_message_reaches_the_process_holding_the_socket(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker) as first,
        api_process(migrated_engine, broker) as second,
        second.websocket_connect(
            "/api/v1/workers/connect", headers=WORKER_AUTH
        ) as websocket,
    ):
        _register(websocket, seed.worker_id)
        # The route runs in process one; the socket is held by process two.
        _dispatch(first, websocket, seed.job_id)
        _wait(
            lambda: _attempt(migrated_engine, seed.job_id).delivered_at is not None,
            "the delivery stamp",
        )
        first_queue, second_queue = broker.queues
        assert first_queue.keys == set()
        assert second_queue.keys == {str(seed.worker_id)}
    [(target, key, body, mandatory)] = [
        item for item in broker.published if item[0] == "dispatch"
    ]
    assert (target, key, mandatory) == ("dispatch", str(seed.worker_id), True)
    # Identifiers only: no job input and no URL travel through the broker (D2).
    assert b"example.com" not in body
    assert set(json.loads(body)) == {
        "kind",
        "tenant_id",
        "job_id",
        "dispatch_id",
        "lease_id",
        "worker_id",
    }


def test_stale_binding_drops_the_dispatch(migrated_engine: Engine, seed: Seed) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker) as stale,
        api_process(migrated_engine, broker) as current,
        current.websocket_connect(
            "/api/v1/workers/connect", headers=WORKER_AUTH
        ) as websocket,
    ):
        _register(websocket, seed.worker_id)
        stale_queue, _ = broker.queues
        stale_queue.keys.add(str(seed.worker_id))  # the worker used to be here
        stale_sends = _spy_sends(stale)

        dispatch = _dispatch(stale, websocket, seed.job_id)

        _wait(lambda: _settled(broker, 2), "both processes to settle the message")
        assert stale_sends == []
        assert [d.outcome for d in stale_queue.deliveries] == ["ack"]
    assert dispatch["job_id"] == str(seed.job_id)


def test_redelivered_dispatch_message_is_harmless(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker) as client,
        client.websocket_connect("/api/v1/workers/connect", headers=WORKER_AUTH) as ws,
    ):
        _register(ws, seed.worker_id)
        dispatch = _dispatch(client, ws, seed.job_id)
        [(_, key, body, _)] = [i for i in broker.published if i[0] == "dispatch"]

        # The same message again before the worker accepts: sent again, with the same
        # dispatch_id, which the worker ignores (slice 1). Nothing new is stored.
        asyncio.run(
            broker.publish("dispatch", key, body, message_id="again", mandatory=True)
        )
        assert _next_dispatch(ws)["dispatch_id"] == dispatch["dispatch_id"]

        # After the grant the job is RUNNING: a third copy is dropped without a send.
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        from test_phase5_leases import _accept

        _accept(ws, seed, dispatch)
        del execution
        sends = _spy_sends(client)
        asyncio.run(
            broker.publish("dispatch", key, body, message_id="late", mandatory=True)
        )
        _wait(lambda: _settled(broker, 3), "the late copy to settle")
        assert sends == []
    with Session(migrated_engine) as session:
        assert len(session.scalars(select(JobAttempt)).all()) == 1
        job = session.get_one(Job, seed.job_id)
        assert job.attempt_count == 1


def test_dispatch_is_built_from_the_database_at_send_time(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker, publish=False) as client,
        client.websocket_connect("/api/v1/workers/connect", headers=WORKER_AUTH) as ws,
    ):
        _register(ws, seed.worker_id)
        _assign(client, seed.job_id)
        with Session(migrated_engine) as session:
            session.get_one(Job, seed.job_id).input_payload = {"url": "https://changed"}
            session.commit()

        _drain_publisher(migrated_engine, broker)

        dispatch = _next_dispatch(ws)
    assert dispatch["input"] == {"url": "https://changed"}
    assert all(b"changed" not in body for _, _, body, _ in broker.published)


def _make_no_longer_match(engine: Engine, seed: Seed, case: str) -> str:
    """Change the database after assignment; return the reason the consumer logs."""
    with Session(engine) as session, session.begin():
        job = session.get_one(Job, seed.job_id)
        worker = session.get_one(Worker, seed.worker_id)
        if case == "job-cancelled":
            job.status = "CANCELLED"
            return "the job is CANCELLED"
        if case == "lease-replaced":
            job.current_lease_id = uuid4()
            return "no longer holds this lease"
        if case == "lease-expired":
            session.execute(
                text(
                    "UPDATE job_attempts SET lease_expires_at = now() - interval '1 s'"
                )
            )
            return "the lease has expired"
        if case == "worker-draining":
            worker.status = "DRAINING"
            return "the worker is DRAINING"
        if case == "worker-disabled":
            worker.status = "DISABLED"
            return "the worker is DISABLED"
        if case == "other-connection":
            worker.connection_id = uuid4()
            return "connected elsewhere"
        if case == "no-lease-feature":
            worker.capabilities = {"features": []}
            return "does not support job leases"
        if case == "workflow-disabled":
            session.get_one(Workflow, job.workflow_id).enabled = False
            return "the workflow is disabled"
        if case == "family-disabled":
            workflow = session.get_one(Workflow, job.workflow_id)
            session.get_one(WorkflowFamily, workflow.workflow_family_id).enabled = False
            return "the workflow is disabled"
        if case == "tenant-suspended":
            session.get_one(Tenant, job.tenant_id).status = "suspended"
            return "the tenant is not active"
        if case == "attempt-gone":
            session.execute(
                text("UPDATE job_attempts SET dispatch_id = gen_random_uuid()")
            )
            return "no attempt matches"
    raise AssertionError(case)


@pytest.mark.parametrize(
    "case",
    [
        "job-cancelled",
        "lease-replaced",
        "lease-expired",
        "worker-draining",
        "worker-disabled",
        "other-connection",
        "no-lease-feature",
        "workflow-disabled",
        "family-disabled",
        "tenant-suspended",
        "attempt-gone",
    ],
)
def test_consumer_drops_a_dispatch_that_no_longer_matches(
    migrated_engine: Engine,
    seed: Seed,
    case: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker, publish=False) as client,
        client.websocket_connect("/api/v1/workers/connect", headers=WORKER_AUTH) as ws,
    ):
        _register(ws, seed.worker_id)
        _assign(client, seed.job_id)
        reason = _make_no_longer_match(migrated_engine, seed, case)
        sends = _spy_sends(client)
        with caplog.at_level(logging.INFO, logger="browserfleet_api.broker"):
            _drain_publisher(migrated_engine, broker)
            _wait(lambda: _settled(broker, 1), "the message to settle")

        assert sends == []
        [delivery] = [d for q in broker.queues for d in q.deliveries]
        assert delivery.outcome == "ack"  # dropped, not an error, not requeued
        assert reason in caplog.text
        assert broker.dead == []
    assert _attempt(migrated_engine, seed.job_id).delivered_at is None


def test_consumer_never_crosses_tenants(migrated_engine: Engine, seed: Seed) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker, publish=False) as client,
        client.websocket_connect("/api/v1/workers/connect", headers=WORKER_AUTH) as ws,
    ):
        _register(ws, seed.worker_id)
        _assign(client, seed.job_id)
        attempt = _attempt(migrated_engine, seed.job_id)
        sends = _spy_sends(client)
        other_tenant = uuid4()
        body = json.dumps(
            {
                "kind": "dispatch",
                "tenant_id": str(other_tenant),
                "job_id": str(seed.job_id),
                "dispatch_id": str(attempt.dispatch_id),
                "lease_id": str(attempt.lease_id),
                "worker_id": str(seed.worker_id),
            }
        ).encode()
        asyncio.run(
            broker.publish(
                "dispatch", str(seed.worker_id), body, message_id="x", mandatory=True
            )
        )
        _wait(lambda: _settled(broker, 1), "the message to settle")
        assert sends == []
    assert _attempt(migrated_engine, seed.job_id).delivered_at is None


def test_job_that_can_never_be_sent_is_dropped_not_looped(
    migrated_engine: Engine, seed: Seed, caplog: pytest.LogCaptureFixture
) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker, publish=False) as client,
        client.websocket_connect("/api/v1/workers/connect", headers=WORKER_AUTH) as ws,
    ):
        _register(ws, seed.worker_id)
        _assign(client, seed.job_id)
        with Session(migrated_engine) as session:
            session.get_one(Job, seed.job_id).input_payload = {"blob": "x" * 70_000}
            session.commit()
        with caplog.at_level(logging.INFO, logger="browserfleet_api.broker"):
            _drain_publisher(migrated_engine, broker)
            _wait(lambda: _settled(broker, 1), "the message to settle")
        [delivery] = [d for q in broker.queues for d in q.deliveries]
        assert delivery.outcome == "ack"
        assert "cannot be sent" in caplog.text
    # Never delivered, so nothing counts against the job (Q3).
    assert _attempt(migrated_engine, seed.job_id).delivered_at is None
    with Session(migrated_engine) as session:
        assert session.get_one(Job, seed.job_id).dispatch_failures == 0


def test_placement_writes_the_outbox_row_and_sends_nothing(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    _set_online(migrated_engine, seed)
    with api_process(migrated_engine, broker, publish=False) as client:
        sends = _spy_sends(client)
        _assign(client, seed.job_id)

    assert sends == []
    attempt = _attempt(migrated_engine, seed.job_id)
    assert attempt.delivered_at is None
    assert attempt.status == "DISPATCHED"
    with Session(migrated_engine) as session:
        events = session.scalars(select(JobEvent.event_type)).all()
    assert "job.dispatched" in events


def test_a_job_too_large_for_one_message_is_failed_at_assignment(
    migrated_engine: Engine, seed: Seed
) -> None:
    """The room for the upload URL is reserved, so the consumer cannot hit the limit."""
    _set_online(migrated_engine, seed)
    broker = FakeBroker()
    with Session(migrated_engine) as session:
        job = session.get_one(Job, seed.job_id)
        job.artifact_policy = {"screenshots": "always"}
        # Fits alone, but not together with the longest upload URL.
        job.input_payload = {"blob": "x" * (64 * 1024 - 2500)}
        session.commit()
    with api_process(migrated_engine, broker, publish=False):
        placed = run_dispatch_pass(create_session_factory(migrated_engine))
    assert placed == 0
    with Session(migrated_engine) as session:
        assert session.get_one(Job, seed.job_id).status == "FAILED"
        assert session.scalars(select(JobAttempt)).all() == []


def test_malformed_message_is_dead_lettered_once(
    migrated_engine: Engine, seed: Seed
) -> None:
    async def scenario() -> list[str | None]:
        handler = DeliveryHandler(
            session_factory=create_session_factory(migrated_engine),
            registry=WorkerConnectionRegistry(),
            store=lambda: None,
        )
        broker = FakeBroker()
        queue = cast(FakeQueue, await broker.connector()(handler.handle, lambda: None))
        deliveries = [
            queue.deliver(b"not json"),
            queue.deliver(b'{"kind":"dispatch"}'),
            queue.deliver(json.dumps({"kind": "other"}).encode()),
        ]
        for delivery in deliveries:
            await asyncio.to_thread(delivery.done.wait, 5)
        return [d.outcome for d in deliveries]

    assert asyncio.run(scenario()) == ["reject", "reject", "reject"]


class _FlakySessions:
    """A session factory whose first use fails like a database that went away."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        if self.calls == 1:
            raise OperationalError("SELECT 1", {}, Exception("server closed"))
        return self._real()


def test_transient_database_error_requeues_the_message(
    migrated_engine: Engine, seed: Seed
) -> None:
    async def scenario() -> tuple[str | None, int]:
        registry = WorkerConnectionRegistry()
        await registry.register(
            worker_id=seed.worker_id,
            connection_id=uuid4(),
            credential_id=uuid4(),
            send=lambda _m: asyncio.sleep(0),
            disconnect=lambda: None,
        )
        flaky = _FlakySessions(create_session_factory(migrated_engine))
        handler = DeliveryHandler(
            session_factory=cast(Any, flaky),
            registry=registry,
            store=lambda: None,
            transient_retry=0.0,
        )
        broker = FakeBroker()
        queue = cast(
            FakeQueue,
            await broker.connector()(lambda _d: asyncio.sleep(0), lambda: None),
        )
        delivery = FakeDelivery(queue, b"")
        delivery.body = json.dumps(
            {
                "kind": "dispatch",
                "tenant_id": str(uuid4()),
                "job_id": str(uuid4()),
                "dispatch_id": str(uuid4()),
                "lease_id": str(uuid4()),
                "worker_id": str(seed.worker_id),
            }
        ).encode()
        await handler.handle(delivery)
        return delivery.outcome, flaky.calls

    outcome, calls = asyncio.run(scenario())
    assert outcome == "requeue"
    assert calls == 1


def test_failed_send_is_not_stamped_delivered(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker, publish=False) as client,
        client.websocket_connect("/api/v1/workers/connect", headers=WORKER_AUTH) as ws,
    ):
        _register(ws, seed.worker_id)
        _assign(client, seed.job_id)
        registry = cast(Any, client.app).state.worker_connections

        async def hang(*_args: Any, **_kwargs: Any) -> None:
            await asyncio.sleep(60)

        # The socket's send never finishes: the real registry method times out.
        original = registry.send_if_current

        async def with_hanging_socket(
            worker_id: UUID, connection_id: UUID, message: str, *, timeout: float
        ) -> bool:
            registry._connections[worker_id] = HeldConnection(
                connection_id, uuid4(), hang, lambda: None
            )
            return cast(
                bool,
                await original(worker_id, connection_id, message, timeout=0.2),
            )

        registry.send_if_current = with_hanging_socket
        _drain_publisher(migrated_engine, broker)
        _wait(lambda: _settled(broker, 1), "the message to settle")
        [delivery] = [d for q in broker.queues for d in q.deliveries]
        assert delivery.outcome == "ack"
    attempt = _attempt(migrated_engine, seed.job_id)
    assert attempt.delivered_at is None
    with Session(migrated_engine) as session:
        assert session.get_one(Job, seed.job_id).dispatch_failures == 0


def test_a_send_that_hangs_closes_the_socket() -> None:
    async def scenario() -> tuple[bool, bool]:
        registry = WorkerConnectionRegistry()
        closed: list[bool] = []
        connection_id, worker_id = uuid4(), uuid4()

        async def hang(_message: str) -> None:
            await asyncio.sleep(60)

        await registry.register(
            worker_id=worker_id,
            connection_id=connection_id,
            credential_id=uuid4(),
            send=hang,
            disconnect=lambda: closed.append(True),
        )
        result = await registry.send_if_current(
            worker_id, connection_id, "x", timeout=0.1
        )
        wrong = await registry.send_if_current(worker_id, uuid4(), "x", timeout=0.1)
        return result or wrong, bool(closed)

    delivered, closed = asyncio.run(scenario())
    assert delivered is False
    assert closed is True


def test_send_if_current_refuses_another_connection() -> None:
    """A worker that reconnected must not be sent a message meant for its old socket."""

    async def scenario() -> tuple[bool, list[str], bool, list[str]]:
        registry = WorkerConnectionRegistry()
        worker_id, current = uuid4(), uuid4()
        sent: list[str] = []

        async def send(message: str) -> None:
            sent.append(message)

        await registry.register(
            worker_id=worker_id,
            connection_id=current,
            credential_id=uuid4(),
            send=send,
            disconnect=lambda: None,
        )
        stale = await registry.send_if_current(worker_id, uuid4(), "old", timeout=1)
        after_stale = list(sent)
        fresh = await registry.send_if_current(worker_id, current, "new", timeout=1)
        return stale, after_stale, fresh, sent

    stale, after_stale, fresh, sent = asyncio.run(scenario())
    assert stale is False
    assert after_stale == []
    assert fresh is True
    assert sent == ["new"]


def test_reconnect_to_the_same_process_keeps_the_binding(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    with api_process(migrated_engine, broker) as client:
        key = str(seed.worker_id)
        with client.websocket_connect(
            "/api/v1/workers/connect", headers=WORKER_AUTH
        ) as first:
            _register(first, seed.worker_id)
            with client.websocket_connect(
                "/api/v1/workers/connect", headers=WORKER_AUTH
            ) as second:
                _register(second, seed.worker_id)
                # TestClient cancels the handler on exit, which can skip its cleanup.
                second.close()
                # The newer connection is gone; the older one was replaced earlier.
                _wait(
                    lambda: (
                        cast(Any, client.app).state.worker_connections.worker_ids()
                        == []
                    ),
                    "both sockets to be cleaned up",
                )
        _wait(lambda: key not in broker.queues[0].keys, "the unbind")

        with client.websocket_connect(
            "/api/v1/workers/connect", headers=WORKER_AUTH
        ) as third:
            _register(third, seed.worker_id)
            _wait(lambda: key in broker.queues[0].keys, "the bind")
            # An older connection that closes after a newer one registered must not
            # take the binding away (D55).
            with client.websocket_connect(
                "/api/v1/workers/connect", headers=WORKER_AUTH
            ) as fourth:
                _register(fourth, seed.worker_id)
                fourth.close()
                registry = cast(Any, client.app).state.worker_connections
                _wait(lambda: registry.worker_ids() == [], "cleanup")
            third.close()
    assert broker.queues[0].keys == set()


def test_binding_follows_the_registry_when_an_older_connection_leaves() -> None:
    from browserfleet_api.broker.consumer import BindingManager

    async def scenario() -> tuple[set[str], set[str]]:
        registry = WorkerConnectionRegistry()
        broker = FakeBroker()
        queue = await broker.connector()(lambda _d: asyncio.sleep(0), lambda: None)
        manager = BindingManager(registry)
        manager.attach(queue)
        worker, old, new = uuid4(), uuid4(), uuid4()

        async def send(_m: str) -> None: ...

        await registry.register(
            worker_id=worker,
            connection_id=old,
            credential_id=uuid4(),
            send=send,
            disconnect=lambda: None,
        )
        await registry.register(
            worker_id=worker,
            connection_id=new,
            credential_id=uuid4(),
            send=send,
            disconnect=lambda: None,
        )
        await manager.sync()
        await registry.remove(worker_id=worker, connection_id=old)  # the old one leaves
        await manager.sync()
        kept = set(queue.keys)  # type: ignore[attr-defined]
        await registry.remove(worker_id=worker, connection_id=new)
        await manager.sync()
        return kept, set(queue.keys)  # type: ignore[attr-defined]

    kept, after = asyncio.run(scenario())
    assert len(kept) == 1
    assert after == set()


def test_a_failed_sync_does_not_forget_a_binding_that_is_no_longer_wanted() -> None:
    from browserfleet_api.broker.consumer import BindingManager
    from browserfleet_api.broker.transport import BrokerUnavailable

    async def scenario() -> set[str]:
        registry = WorkerConnectionRegistry()
        broker = FakeBroker()
        queue = cast(
            FakeQueue,
            await broker.connector()(lambda _d: asyncio.sleep(0), lambda: None),
        )
        w1, w2, c1, c2 = uuid4(), uuid4(), uuid4(), uuid4()
        real_bind = queue.bind
        failures = [True]

        async def flaky_bind(routing_key: str) -> None:
            if routing_key == str(w2) and failures:
                failures.pop()
                raise BrokerUnavailable("TimeoutError")
            await real_bind(routing_key)

        async def send(_m: str) -> None: ...

        manager = BindingManager(registry, interval=0.02)
        manager.attach(queue)
        await registry.register(
            worker_id=w1,
            connection_id=c1,
            credential_id=uuid4(),
            send=send,
            disconnect=lambda: None,
        )
        await manager.sync()
        assert queue.keys == {str(w1)}

        queue.bind = flaky_bind  # type: ignore[method-assign]
        task = asyncio.create_task(manager.run())
        try:
            await registry.remove(worker_id=w1, connection_id=c1)
            await registry.register(
                worker_id=w2,
                connection_id=c2,
                credential_id=uuid4(),
                send=send,
                disconnect=lambda: None,
            )
            manager.changed()  # the first bind of w2 fails; w1 is no longer wanted
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and str(w2) not in queue.keys:
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.2)  # let the unbind retry run
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert str(w2) in queue.keys
        return {key for key in queue.keys if key != str(w2)}

    assert asyncio.run(scenario()) == set()  # the stale binding of w1 is gone


def test_a_bind_that_keeps_failing_does_not_block_stale_unbinds() -> None:
    from browserfleet_api.broker.consumer import BindingManager
    from browserfleet_api.broker.transport import BrokerUnavailable

    async def scenario() -> set[str]:
        registry = WorkerConnectionRegistry()
        broker = FakeBroker()
        queue = cast(
            FakeQueue,
            await broker.connector()(lambda _d: asyncio.sleep(0), lambda: None),
        )
        w1, w2, c1, c2 = uuid4(), uuid4(), uuid4(), uuid4()
        real_bind = queue.bind

        async def failing_bind(routing_key: str) -> None:
            if routing_key == str(w2):
                raise BrokerUnavailable("TimeoutError")
            await real_bind(routing_key)

        async def send(_m: str) -> None: ...

        manager = BindingManager(registry)
        manager.attach(queue)
        await registry.register(
            worker_id=w1,
            connection_id=c1,
            credential_id=uuid4(),
            send=send,
            disconnect=lambda: None,
        )
        await manager.sync()
        assert queue.keys == {str(w1)}

        queue.bind = failing_bind  # type: ignore[method-assign]
        await registry.remove(worker_id=w1, connection_id=c1)
        await registry.register(
            worker_id=w2,
            connection_id=c2,
            credential_id=uuid4(),
            send=send,
            disconnect=lambda: None,
        )
        with pytest.raises(BrokerUnavailable):
            await manager.sync()
        return set(queue.keys)

    assert asyncio.run(scenario()) == set()  # w1 is unbound although w2 never binds


def test_a_key_whose_unbind_failed_is_bound_again_when_wanted() -> None:
    from browserfleet_api.broker.consumer import BindingManager
    from browserfleet_api.broker.transport import BrokerUnavailable

    async def scenario() -> tuple[set[str], str]:
        registry = WorkerConnectionRegistry()
        broker = FakeBroker()
        queue = cast(
            FakeQueue,
            await broker.connector()(lambda _d: asyncio.sleep(0), lambda: None),
        )
        worker, first, second = uuid4(), uuid4(), uuid4()
        real_unbind = queue.unbind

        async def lost_reply_unbind(routing_key: str) -> None:
            await real_unbind(routing_key)  # the broker applied it ...
            raise BrokerUnavailable("TimeoutError")  # ... but the reply was lost

        async def send(_m: str) -> None: ...

        manager = BindingManager(registry)
        manager.attach(queue)
        await registry.register(
            worker_id=worker,
            connection_id=first,
            credential_id=uuid4(),
            send=send,
            disconnect=lambda: None,
        )
        await manager.sync()
        assert queue.keys == {str(worker)}

        queue.unbind = lost_reply_unbind  # type: ignore[method-assign]
        await registry.remove(worker_id=worker, connection_id=first)
        with pytest.raises(BrokerUnavailable):
            await manager.sync()
        assert queue.keys == set()

        await registry.register(  # the worker is wanted again
            worker_id=worker,
            connection_id=second,
            credential_id=uuid4(),
            send=send,
            disconnect=lambda: None,
        )
        await manager.sync()
        return set(queue.keys), str(worker)

    keys, worker_key = asyncio.run(scenario())
    assert keys == {worker_key}


def test_consumer_rebinds_after_reconnect(migrated_engine: Engine, seed: Seed) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker) as client,
        client.websocket_connect("/api/v1/workers/connect", headers=WORKER_AUTH) as ws,
    ):
        _register(ws, seed.worker_id)
        queue = broker.queues[0]
        _wait(lambda: queue.keys == {str(seed.worker_id)}, "the first bind")

        broker.lose_bindings()
        _wait(lambda: queue.keys == {str(seed.worker_id)}, "the bind after a restore")
        _dispatch(client, ws, seed.job_id)


def test_api_serves_rest_while_the_broker_is_down(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    broker.up = False
    _set_online(migrated_engine, seed)
    with api_process(migrated_engine, broker) as client:
        assert (
            client.get(f"/api/v1/jobs/{seed.job_id}", headers=AUTH).status_code == 200
        )
        _assign(client, seed.job_id)
        time.sleep(0.5)
        with Session(migrated_engine) as session:
            statuses = session.scalars(
                text(
                    "SELECT status FROM outbox_events WHERE event_type = 'job.dispatched'"
                )
            ).all()
        assert statuses == ["pending"]
        assert broker.published == []

        broker.up = True  # the consumer retries and the publisher resumes
        _wait(lambda: len(broker.queues) == 1, "the consumer to connect")
        _wait(
            lambda: any(t == "dispatch" for t, *_ in broker.published),
            "the dispatch to be published",
        )


def test_drain_reaches_the_process_holding_the_socket(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker) as _first,
        api_process(migrated_engine, broker) as second,
        second.websocket_connect(
            "/api/v1/workers/connect", headers=WORKER_AUTH
        ) as websocket,
    ):
        _register(websocket, seed.worker_id)
        with Session(migrated_engine) as session:
            tenant_id = session.get_one(Worker, seed.worker_id).tenant_id
        # What process one's route does: a state change and an outbox row.
        request_worker_drain(
            create_session_factory(migrated_engine),
            tenant_id=tenant_id,
            worker_id=seed.worker_id,
            actor=SYSTEM,
        )
        message = websocket.receive_json()
    assert message["message_type"] == "worker.drain"


def test_disable_closes_the_socket_in_another_process(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker) as _first,
        api_process(migrated_engine, broker) as second,
        second.websocket_connect(
            "/api/v1/workers/connect", headers=WORKER_AUTH
        ) as websocket,
    ):
        _register(websocket, seed.worker_id)
        with Session(migrated_engine) as session:
            tenant_id = session.get_one(Worker, seed.worker_id).tenant_id
        set_worker_enabled(
            create_session_factory(migrated_engine),
            tenant_id=tenant_id,
            worker_id=seed.worker_id,
            enabled=False,
            actor=SYSTEM,
        )
        with pytest.raises(WebSocketDisconnect):
            while True:
                websocket.receive_json()


def test_a_drain_is_dropped_when_the_worker_is_no_longer_draining(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker, publish=False) as client,
        client.websocket_connect("/api/v1/workers/connect", headers=WORKER_AUTH) as ws,
    ):
        _register(ws, seed.worker_id)
        with Session(migrated_engine) as session:
            tenant_id = session.get_one(Worker, seed.worker_id).tenant_id
        factory = create_session_factory(migrated_engine)
        request_worker_drain(
            factory, tenant_id=tenant_id, worker_id=seed.worker_id, actor=SYSTEM
        )
        with Session(migrated_engine) as session, session.begin():
            session.get_one(Worker, seed.worker_id).status = "ONLINE"
        sends = _spy_sends(client)
        _drain_publisher(migrated_engine, broker)
        _wait(lambda: _settled(broker, 1), "the message to settle")
        assert sends == []


def test_disabled_worker_is_dropped_by_its_next_heartbeat(
    migrated_engine: Engine, seed: Seed
) -> None:
    """With nothing delivering the disable, the next heartbeat still ends the socket."""
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker, publish=False) as client,
        client.websocket_connect("/api/v1/workers/connect", headers=WORKER_AUTH) as ws,
    ):
        _register(ws, seed.worker_id)
        with Session(migrated_engine) as session:
            tenant_id = session.get_one(Worker, seed.worker_id).tenant_id
        set_worker_enabled(
            create_session_factory(migrated_engine),
            tenant_id=tenant_id,
            worker_id=seed.worker_id,
            enabled=False,
            actor=SYSTEM,
        )
        ws.send_text(
            _envelope(
                seed.worker_id,
                "worker.heartbeat",
                {"status": "ONLINE", "free_concurrency": 2},
            )
        )
        with pytest.raises(WebSocketDisconnect) as closed:
            while True:
                ws.receive_json()
    assert closed.value.code == 1008


def test_sync_in_flight_across_a_reconnect_records_nothing_for_the_new_connection() -> None:
    """A bind made on the old connection must not make the new one look bound."""
    from browserfleet_api.broker.consumer import BindingManager

    async def scenario() -> tuple[set[str], set[str], set[str], str]:
        registry = WorkerConnectionRegistry()
        broker = FakeBroker()
        old = cast(
            FakeQueue,
            await broker.connector()(lambda _d: asyncio.sleep(0), lambda: None),
        )
        new = cast(
            FakeQueue,
            await broker.connector()(lambda _d: asyncio.sleep(0), lambda: None),
        )
        worker = uuid4()
        in_bind = asyncio.Event()
        release = asyncio.Event()
        real_bind = old.bind

        async def slow_bind(routing_key: str) -> None:
            in_bind.set()
            await release.wait()
            await real_bind(routing_key)

        old.bind = slow_bind  # type: ignore[method-assign]

        async def send(_m: str) -> None: ...

        manager = BindingManager(registry)
        manager.attach(old)
        await registry.register(
            worker_id=worker,
            connection_id=uuid4(),
            credential_id=uuid4(),
            send=send,
            disconnect=lambda: None,
        )
        syncing = asyncio.create_task(manager.sync())
        await in_bind.wait()
        manager.attach(new)  # the broker connection was replaced mid-call
        release.set()
        await syncing
        recorded = (set(manager._bound), set(manager._maybe_bound))  # pyright: ignore[reportPrivateUsage]
        await manager.sync()
        return recorded[0], recorded[1], set(new.keys), str(worker)

    bound, maybe, new_keys, worker_key = asyncio.run(scenario())
    assert bound == set()
    assert maybe == set()
    assert new_keys == {worker_key}  # bound on the new connection by the next sync
