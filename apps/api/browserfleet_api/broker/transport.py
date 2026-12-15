"""The small broker interface the publisher and the consumer use (D59).

Tests run the real publisher and consumer logic against an in-memory broker that
implements the same interface; the RabbitMQ classes here are exercised against a
real broker in ``test_phase5_broker.py``.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Literal, Protocol

import aio_pika
from aio_pika import DeliveryMode, Message
from aio_pika.abc import (
    AbstractIncomingMessage,
    AbstractRobustConnection,
    AbstractRobustQueue,
)
from aiormq.abc import DeliveredMessage

from browserfleet_api.broker.config import BrokerSettings
from browserfleet_api.broker.topology import (
    Exchanges,
    declare_topology,
    process_queue_arguments,
)

logger = logging.getLogger(__name__)

# The libraries log connection details at INFO; keep them quiet (D17).
for _name in ("aio_pika", "aiormq"):
    logging.getLogger(_name).setLevel(logging.WARNING)

CONNECT_TIMEOUT_SECONDS = 5.0
PUBLISH_TIMEOUT_SECONDS = 10.0
BIND_TIMEOUT_SECONDS = 10.0
PREFETCH = 20

Target = Literal["dispatch", "events"]


class BrokerUnavailable(Exception):
    """The broker could not be reached or did not confirm. Retry later.

    Never carries the library's message: it may name the host and user.
    """


class Publisher(Protocol):
    async def publish(
        self,
        target: Target,
        routing_key: str,
        body: bytes,
        *,
        message_id: str,
        mandatory: bool,
    ) -> bool:
        """Publish and wait for the broker's confirm.

        ``False`` when a mandatory message reached no queue. Raises
        ``BrokerUnavailable`` when there is no confirm.
        """
        ...

    async def close(self) -> None: ...


class Delivery(Protocol):
    @property
    def body(self) -> bytes: ...

    async def ack(self) -> None: ...

    async def reject(self) -> None:
        """Refuse without requeue: the broker dead-letters it."""
        ...

    async def requeue(self) -> None: ...


Handler = Callable[[Delivery], Awaitable[None]]


class ConsumerConnection(Protocol):
    async def bind(self, routing_key: str) -> None: ...

    async def unbind(self, routing_key: str) -> None: ...

    async def close(self) -> None: ...


# connect(handler, on_reconnect) -> a live consumer connection; raises when the
# broker cannot be reached.
ConnectConsumer = Callable[[Handler, Callable[[], None]], Awaitable[ConsumerConnection]]


class AioPikaPublisher:
    """Publishes with confirms on a connection it reopens after any failure."""

    def __init__(self, settings: BrokerSettings) -> None:
        self._settings = settings
        self._connection: aio_pika.abc.AbstractConnection | None = None
        self._exchanges: Exchanges | None = None

    async def _ready(self) -> Exchanges:
        if self._exchanges is None:
            self._connection = await aio_pika.connect(
                self._settings.url,
                timeout=CONNECT_TIMEOUT_SECONDS,
                client_properties={"connection_name": "browserfleet-publisher"},
            )
            channel = await self._connection.channel(publisher_confirms=True)
            self._exchanges = await declare_topology(channel, self._settings.names)
        return self._exchanges

    async def publish(
        self,
        target: Target,
        routing_key: str,
        body: bytes,
        *,
        message_id: str,
        mandatory: bool,
    ) -> bool:
        try:
            exchanges = await self._ready()
            exchange = exchanges.dispatch if target == "dispatch" else exchanges.events
            result = await asyncio.wait_for(
                exchange.publish(
                    Message(
                        body,
                        content_type="application/json",
                        delivery_mode=DeliveryMode.PERSISTENT,
                        message_id=message_id,
                    ),
                    routing_key=routing_key,
                    mandatory=mandatory,
                    timeout=PUBLISH_TIMEOUT_SECONDS,
                ),
                PUBLISH_TIMEOUT_SECONDS + CONNECT_TIMEOUT_SECONDS,
            )
        except Exception as error:  # noqa: BLE001  (any failure means "no confirm")
            await self.close()
            # The type only: the library's text can name the host and the user.
            raise BrokerUnavailable(type(error).__name__) from None
        # A returned (unroutable) message comes back instead of a confirm frame.
        return not isinstance(result, DeliveredMessage)

    async def close(self) -> None:
        connection, self._connection, self._exchanges = self._connection, None, None
        if connection is not None:
            try:
                await asyncio.wait_for(connection.close(), 5)
            except Exception:  # noqa: BLE001  (already broken: nothing left to close)
                logger.debug("closing the broker connection failed", exc_info=False)


class _AioPikaDelivery:
    def __init__(self, message: AbstractIncomingMessage) -> None:
        self._message = message

    @property
    def body(self) -> bytes:
        return self._message.body

    async def ack(self) -> None:
        await self._message.ack()

    async def reject(self) -> None:
        await self._message.reject(requeue=False)

    async def requeue(self) -> None:
        await self._message.nack(requeue=True)


class AioPikaConsumerConnection:
    def __init__(
        self,
        connection: AbstractRobustConnection,
        queue: AbstractRobustQueue,
        exchanges: Exchanges,
    ) -> None:
        self._connection = connection
        self._queue = queue
        self._exchanges = exchanges

    async def bind(self, routing_key: str) -> None:
        await asyncio.wait_for(
            self._queue.bind(self._exchanges.dispatch, routing_key=routing_key),
            BIND_TIMEOUT_SECONDS,
        )

    async def unbind(self, routing_key: str) -> None:
        await asyncio.wait_for(
            self._queue.unbind(self._exchanges.dispatch, routing_key=routing_key),
            BIND_TIMEOUT_SECONDS,
        )

    async def close(self) -> None:
        try:
            await asyncio.wait_for(self._connection.close(), 5)
        except Exception:  # noqa: BLE001  (already broken)
            logger.debug("closing the broker connection failed", exc_info=False)


def aio_pika_consumer(settings: BrokerSettings) -> ConnectConsumer:
    """One robust connection, one exclusive auto-delete queue per API process (D1)."""

    async def connect(
        handler: Handler, on_reconnect: Callable[[], None]
    ) -> ConsumerConnection:
        try:
            connection = await aio_pika.connect_robust(
                settings.url,
                timeout=CONNECT_TIMEOUT_SECONDS,
                client_properties={"connection_name": "browserfleet-api"},
            )
        except Exception as error:  # noqa: BLE001  (any failure to connect)
            raise BrokerUnavailable(type(error).__name__) from None
        try:
            channel = await connection.channel()
            await channel.set_qos(prefetch_count=PREFETCH)
            exchanges = await declare_topology(channel, settings.names)
            queue = await channel.declare_queue(
                "",
                exclusive=True,
                auto_delete=True,
                arguments=process_queue_arguments(settings.names),
            )

            async def on_message(message: AbstractIncomingMessage) -> None:
                await handler(_AioPikaDelivery(message))

            await queue.consume(on_message)

            def after_reconnect(*_args: object, **_kwargs: object) -> None:
                on_reconnect()

            connection.reconnect_callbacks.add(after_reconnect)
        except Exception as error:  # noqa: BLE001  (any failure while setting up)
            await connection.close()
            raise BrokerUnavailable(type(error).__name__) from None
        return AioPikaConsumerConnection(connection, queue, exchanges)

    return connect
