"""Shared helpers for the broker tests: a real-broker fixture and an in-memory broker."""

import asyncio
import contextlib
import os
import socket
import threading
from collections.abc import AsyncGenerator, Callable, Iterator
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import aio_pika
import pytest
from browserfleet_api.broker.config import (
    PREFIX_ENV,
    URL_ENV,
    BrokerSettings,
    load_broker_settings,
)
from browserfleet_api.broker.consumer import DeliveryRuntime
from browserfleet_api.broker.publisher import run_publisher
from browserfleet_api.broker.transport import (
    AioPikaPublisher,
    BrokerUnavailable,
    ConnectConsumer,
    ConsumerConnection,
    Handler,
    Publisher,
    Target,
)
from browserfleet_api.db.session import create_engine, create_session_factory
from fastapi import FastAPI
from sqlalchemy.orm import Session, sessionmaker


def rabbitmq_test_url() -> str | None:
    return os.environ.get("BROWSERFLEET_TEST_RABBITMQ_URL") or None


async def delete_topology(settings: BrokerSettings) -> None:
    connection = await aio_pika.connect(settings.url)
    try:
        channel = await connection.channel()
        names = settings.names
        for queue in (names.dead,):
            with contextlib.suppress(Exception):
                await channel.queue_delete(queue)
        for exchange in (names.dispatch, names.events, names.dlx):
            with contextlib.suppress(Exception):
                await channel.exchange_delete(exchange)
    finally:
        await connection.close()


@pytest.fixture
def broker_settings() -> Iterator[BrokerSettings]:
    """Settings for the real broker under a unique prefix, cleaned up afterwards (D59)."""
    url = rabbitmq_test_url()
    if url is None:
        pytest.skip("set BROWSERFLEET_TEST_RABBITMQ_URL to run the RabbitMQ tests")
    settings = load_broker_settings(
        {URL_ENV: url, PREFIX_ENV: f"bftest{uuid4().hex[:12]}"}
    )
    try:
        yield settings
    finally:
        asyncio.run(delete_topology(settings))


# ------------------------------------------------------------------ in-memory broker


class FakeDelivery:
    def __init__(self, queue: "FakeQueue", body: bytes) -> None:
        self._queue = queue
        self.body = body
        self.outcome: str | None = None
        self.done = threading.Event()

    async def ack(self) -> None:
        self.outcome = "ack"
        self.done.set()

    async def reject(self) -> None:
        self.outcome = "reject"
        self._queue.broker.dead.append(self.body)
        self.done.set()

    async def requeue(self) -> None:
        self.outcome = "requeue"
        self.done.set()
        self._queue.deliver(self.body)


class FakeQueue:
    """One consumer's exclusive queue: bound keys, and the loop its handler runs on."""

    def __init__(
        self, broker: "FakeBroker", handler: Handler, on_reconnect: Callable[[], None]
    ) -> None:
        self.broker = broker
        self.handler = handler
        self.on_reconnect = on_reconnect
        self.keys: set[str] = set()
        self.loop = asyncio.get_running_loop()
        self.deliveries: list[FakeDelivery] = []
        self.closed = False

    def deliver(self, body: bytes) -> FakeDelivery:
        delivery = FakeDelivery(self, body)
        self.deliveries.append(delivery)
        self.loop.call_soon_threadsafe(
            lambda: asyncio.ensure_future(self.handler(delivery))
        )
        return delivery

    # ConsumerConnection
    async def bind(self, routing_key: str) -> None:
        self.broker.require_up()
        self.keys.add(routing_key)

    async def unbind(self, routing_key: str) -> None:
        self.broker.require_up()
        self.keys.discard(routing_key)

    async def close(self) -> None:
        self.closed = True


class FakeBroker:
    """The direct and topic exchanges in memory, with the real interfaces (D59)."""

    def __init__(self) -> None:
        self.up = True
        self.queues: list[FakeQueue] = []
        self.published: list[tuple[str, str, bytes, bool]] = []
        self.dead: list[bytes] = []
        self._lock = threading.Lock()

    def require_up(self) -> None:
        if not self.up:
            raise BrokerUnavailable("ConnectionError")

    # Publisher
    async def publish(
        self,
        target: Target,
        routing_key: str,
        body: bytes,
        *,
        message_id: str,
        mandatory: bool,
    ) -> bool:
        del message_id
        self.require_up()
        with self._lock:
            self.published.append((target, routing_key, body, mandatory))
            if target == "events":
                return True
            queues = [q for q in self.queues if routing_key in q.keys and not q.closed]
        for queue in queues:
            queue.deliver(body)
        return bool(queues) or not mandatory

    async def close(self) -> None:
        return None

    def publisher(self) -> Publisher:
        return self

    def connector(self) -> ConnectConsumer:
        async def connect(
            handler: Handler, on_reconnect: Callable[[], None]
        ) -> ConsumerConnection:
            self.require_up()
            queue = FakeQueue(self, handler, on_reconnect)
            with self._lock:
                self.queues.append(queue)
            return queue

        return connect

    def lose_bindings(self) -> None:
        """What a broker restart does to a queue that was not restored."""
        for queue in self.queues:
            queue.keys.clear()
            queue.loop.call_soon_threadsafe(queue.on_reconnect)


# ----------------------------------------------------- the whole delivery pipeline


@contextlib.asynccontextmanager
async def delivery_pipeline(
    application: FastAPI,
    session_factory: sessionmaker[Session],
    broker: FakeBroker | None = None,
    *,
    publish: bool = True,
    connect: ConnectConsumer | None = None,
    publisher: Publisher | None = None,
    **runtime_options: Any,
) -> AsyncGenerator[DeliveryRuntime]:
    """What the API lifespan and the publisher process do in production, in memory.

    The real publisher loop and the real consumer, against the in-memory broker.
    """
    broker = broker or FakeBroker()
    options: dict[str, Any] = {"retry_seconds": 0.05, "reconcile_seconds": 0.05}
    options.update(runtime_options)
    runtime = DeliveryRuntime(
        connect=connect or broker.connector(),
        session_factory=session_factory,
        registry=application.state.worker_connections,
        store=lambda: getattr(application.state, "artifact_store", None),
        **options,
    )
    application.state.worker_bindings = runtime.bindings
    application.state.fake_broker = broker
    application.state.delivery_runtime = runtime
    runtime.start()
    stop = asyncio.Event()
    publishing = (
        asyncio.create_task(
            run_publisher(session_factory, publisher or broker, stop, interval=0.05)
        )
        if publish
        else None
    )
    try:
        yield runtime
    finally:
        stop.set()
        if publishing is not None:
            await publishing
        await runtime.stop()


# ------------------------------------------------------------------- a TCP proxy


class ThreadedProxy:
    """Forwards TCP to the real broker so a test can cut it and bring it back (D39)."""

    def __init__(self, upstream_host: str, upstream_port: int) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port: int = probe.getsockname()[1]
        self._upstream = (upstream_host, upstream_port)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._server: asyncio.AbstractServer | None = None
        self._writers: list[asyncio.StreamWriter] = []

    def _call(self, coroutine: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(10)

    async def _pipe(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            with contextlib.suppress(Exception):  # a cut connection
                while data := await reader.read(65536):
                    writer.write(data)
                    await writer.drain()
        finally:
            writer.close()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            up_reader, up_writer = await asyncio.open_connection(*self._upstream)
        except OSError:
            writer.close()
            return
        self._writers += [writer, up_writer]
        await asyncio.gather(
            self._pipe(reader, up_writer), self._pipe(up_reader, writer)
        )

    async def _start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)

    async def _stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for writer in self._writers:
            writer.close()
        self._writers = []

    def start(self) -> None:
        self._call(self._start())

    def stop(self) -> None:
        """Refuse new connections and cut the open ones: the broker is unreachable."""
        self._call(self._stop())

    def close(self) -> None:
        self.stop()
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        self._loop.close()

    def url(self, real_url: str) -> str:
        """The broker URL with this proxy's port in place of the broker's."""
        parts = urlsplit(real_url)
        netloc = f"{parts.username}:{parts.password}@127.0.0.1:{self.port}"
        return urlunsplit(parts._replace(netloc=netloc))


# ----------------------------------------------- the publisher process, in a thread


class PublisherThread:
    """The publisher process of production, as a thread, for tests with a real API."""

    def __init__(self, database_url: str, settings: BrokerSettings) -> None:
        self._database_url = database_url
        self._settings = settings
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._ready = threading.Event()

    def _run(self) -> None:
        asyncio.run(self._main())

    async def _main(self) -> None:
        engine = create_engine(self._database_url)
        publisher = AioPikaPublisher(self._settings)
        self._loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        self._ready.set()
        try:
            await run_publisher(
                create_session_factory(engine), publisher, self._stop, interval=0.05
            )
        finally:
            await publisher.close()
            engine.dispose()

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(10)

    def stop(self) -> None:
        if self._loop is not None and self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(15)
