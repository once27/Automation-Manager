# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 5 slice 3: the broker against a real RabbitMQ (R1, R3, R8 to R10, R12)."""

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import aio_pika
import pytest
from aio_pika import Message
from broker_support import (
    ThreadedProxy,
    broker_settings,  # noqa: F401  (fixture)
    delivery_pipeline,
)
from browserfleet_api.broker.config import (
    PREFIX_ENV,
    URL_ENV,
    BrokerSettings,
    load_broker_settings,
)
from browserfleet_api.broker.topology import declare_topology
from browserfleet_api.broker.transport import (
    AioPikaPublisher,
    BrokerUnavailable,
    aio_pika_consumer,
)
from browserfleet_api.db.models import Job, JobAttempt, OutboxEvent
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.errors import APIError, api_error_handler
from browserfleet_api.jobs.router import router as jobs_router
from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.router import router as workers_router
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    AUTH,
    WORKER_AUTH,
    Seed,
    _dispatch,
    _next_dispatch,
    _register,
    migrated_engine,
    seed,
)


def test_topology_is_declared_and_poison_messages_are_dead_lettered(
    broker_settings: BrokerSettings,
) -> None:
    names = broker_settings.names

    async def scenario() -> tuple[bool, int, list[bytes]]:
        connection = await aio_pika.connect(broker_settings.url)
        async with connection:
            channel = await connection.channel(publisher_confirms=True)
            exchanges = await declare_topology(channel, names)
            # Declaring twice, as the publisher and the API both do, is harmless.
            await declare_topology(channel, names)
            queue = await channel.declare_queue(
                "",
                exclusive=True,
                auto_delete=True,
                arguments={"x-dead-letter-exchange": names.dlx},
            )
            key = str(uuid4())
            await queue.bind(exchanges.dispatch, routing_key=key)
            received: list[bytes] = []

            async def poison(message: aio_pika.abc.AbstractIncomingMessage) -> None:
                received.append(message.body)
                await message.reject(requeue=False)

            await queue.consume(poison)
            await exchanges.dispatch.publish(
                Message(b"not json"), routing_key=key, mandatory=True
            )
            for _ in range(50):
                dead = await channel.declare_queue(names.dead, passive=True)
                if dead.declaration_result.message_count:
                    break
                await asyncio.sleep(0.1)
            dead = await channel.declare_queue(names.dead, passive=True)
            # Rejected once, not looped.
            await asyncio.sleep(0.3)
            return (
                dead.declaration_result.message_count == 1,
                len(received),
                received,
            )

    in_dead_queue, delivered, _ = asyncio.run(scenario())
    assert in_dead_queue
    assert delivered == 1


# ---------------------------------------------------------------- the publisher class


def test_publisher_reports_routed_unroutable_and_unavailable(
    broker_settings: BrokerSettings,
) -> None:
    names = broker_settings.names

    async def scenario() -> list[bool]:
        publisher = AioPikaPublisher(broker_settings)
        connection = await aio_pika.connect(broker_settings.url)
        results: list[bool] = []
        try:
            key = str(uuid4())
            # No queue is bound to this key: a mandatory message comes back.
            results.append(
                await publisher.publish(
                    "dispatch", key, b"{}", message_id="a", mandatory=True
                )
            )
            channel = await connection.channel()
            exchanges = await declare_topology(channel, names)
            queue = await channel.declare_queue("", exclusive=True, auto_delete=True)
            await queue.bind(exchanges.dispatch, routing_key=key)
            results.append(
                await publisher.publish(
                    "dispatch", key, b"{}", message_id="b", mandatory=True
                )
            )
            # The events exchange has no queue: confirmed, then discarded (D48).
            results.append(
                await publisher.publish(
                    "events", "job.completed", b"{}", message_id="c", mandatory=False
                )
            )
        finally:
            await publisher.close()
            await connection.close()
        return results

    assert asyncio.run(scenario()) == [False, True, True]


def test_unreachable_broker_raises_unavailable_without_the_url(
    caplog: pytest.LogCaptureFixture,
) -> None:
    password = "hunter2-do-not-log"
    settings = load_broker_settings(
        {URL_ENV: f"amqp://someone:{password}@127.0.0.1:1/"}
    )

    async def scenario() -> None:
        publisher = AioPikaPublisher(settings)
        with pytest.raises(BrokerUnavailable) as raised:
            await publisher.publish(
                "dispatch", "k", b"{}", message_id="a", mandatory=True
            )
        assert password not in str(raised.value)
        assert password not in repr(raised.value)
        with pytest.raises(BrokerUnavailable):
            await aio_pika_consumer(settings)(lambda _d: asyncio.sleep(0), lambda: None)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())
    assert password not in caplog.text
    assert "someone" not in caplog.text


# --------------------------------------------- the whole path through a real RabbitMQ


@contextmanager
def real_api_process(
    engine: Engine, settings: BrokerSettings, **runtime_options: Any
) -> Generator[TestClient]:
    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
        application.state.session_factory = create_session_factory(engine)
        application.state.worker_connections = WorkerConnectionRegistry()
        publisher = AioPikaPublisher(settings)
        try:
            async with delivery_pipeline(
                application,
                application.state.session_factory,
                connect=aio_pika_consumer(settings),
                publisher=publisher,
                **runtime_options,
            ):
                yield
        finally:
            await publisher.close()

    app = FastAPI(exception_handlers={APIError: api_error_handler}, lifespan=lifespan)
    app.include_router(jobs_router)
    app.include_router(workers_router)
    with TestClient(app) as client:
        yield client


def _outbox_statuses(engine: Engine, event_type: str) -> list[str]:
    with Session(engine) as session:
        return list(
            session.scalars(
                select(OutboxEvent.status).where(OutboxEvent.event_type == event_type)
            )
        )


def _second_job(engine: Engine, seed: Seed) -> UUID:
    with Session(engine) as session:
        first = session.get_one(Job, seed.job_id)
        job = Job(
            tenant_id=first.tenant_id,
            workflow_id=first.workflow_id,
            workflow_version=first.workflow_version,
            input_payload={"url": "https://example.com/two"},
        )
        session.add(job)
        session.commit()
        return job.id


def test_rows_stay_pending_while_the_broker_is_unreachable_then_publish(
    broker_settings: BrokerSettings, migrated_engine: Engine, seed: Seed
) -> None:
    """The API and its REST routes work with the broker down; delivery resumes after.

    Also: a worker's socket is bound by the consumer, the dispatch crosses the real
    broker to it, and the consumer re-binds after the connection was cut (R8, R9, R12).
    """
    real_url = broker_settings.url
    proxy = ThreadedProxy("127.0.0.1", urlsplit(real_url).port or 5672)
    settings = load_broker_settings(
        {URL_ENV: proxy.url(real_url), PREFIX_ENV: broker_settings.names.dispatch[:-9]}
    )
    try:
        # The proxy is not started: the broker is unreachable.
        with (
            real_api_process(migrated_engine, settings) as client,
            client.websocket_connect(
                "/api/v1/workers/connect", headers=WORKER_AUTH
            ) as websocket,
        ):
            _register(websocket, seed.worker_id)
            assert (
                client.get(f"/api/v1/jobs/{seed.job_id}", headers=AUTH).status_code
                == 200
            )
            response = client.post(f"/api/v1/jobs/{seed.job_id}/dispatch", headers=AUTH)
            assert response.status_code == 200
            time.sleep(1.0)
            assert _outbox_statuses(migrated_engine, "job.dispatched") == ["pending"]

            proxy.start()  # the broker is reachable again
            dispatch = _next_dispatch(websocket)
            assert dispatch["job_id"] == str(seed.job_id)
            _wait_for(
                lambda: (
                    _outbox_statuses(migrated_engine, "job.dispatched") == ["published"]
                ),
                "the row to be marked published",
            )

            # Cut every connection: the consumer reconnects and binds again.
            proxy.stop()
            time.sleep(0.5)
            second = _second_job(migrated_engine, seed)
            proxy.start()
            assert (
                client.post(f"/api/v1/jobs/{second}/dispatch", headers=AUTH).status_code
                == 200
            )
            assert _next_dispatch(websocket)["job_id"] == str(second)
    finally:
        proxy.close()


def _wait_for(condition: Callable[[], bool], what: str, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.1)
    pytest.fail(f"timed out waiting for {what}")


def test_dispatch_crosses_the_real_broker_to_the_process_holding_the_socket(
    broker_settings: BrokerSettings, migrated_engine: Engine, seed: Seed
) -> None:
    with (
        real_api_process(migrated_engine, broker_settings) as route_process,
        real_api_process(migrated_engine, broker_settings) as socket_process,
        socket_process.websocket_connect(
            "/api/v1/workers/connect", headers=WORKER_AUTH
        ) as websocket,
    ):
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(route_process, websocket, seed.job_id)
        assert dispatch["input"] == {"url": "https://example.com"}
        _wait_for(
            lambda: (
                _outbox_statuses(migrated_engine, "job.dispatched") == ["published"]
            ),
            "the row to be published",
        )
        with Session(migrated_engine) as session:
            attempt = session.scalars(select(JobAttempt)).one()
        _wait_for(
            lambda: _stamped(migrated_engine),
            "the delivery stamp",
        )
        assert attempt.status == "DISPATCHED"


def _stamped(engine: Engine) -> bool:
    with Session(engine) as session:
        return session.scalars(select(JobAttempt)).one().delivered_at is not None
