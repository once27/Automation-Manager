"""Names of the exchanges and queues, and how to declare them (D1, D33, D45, D49).

``<prefix>.dispatch``  direct, routing key ``worker_id``: dispatch, drain, disable.
``<prefix>.events``    topic, routing key the event type: every other outbox row.
``<prefix>.dlx``       fanout: where a rejected message goes, into ``<prefix>.dead``.
Each API process also owns one exclusive, auto-delete queue (server-named) bound to
the ``worker_id`` of each worker whose socket it holds.
"""

from dataclasses import dataclass
from typing import Any

from aio_pika import ExchangeType
from aio_pika.abc import AbstractChannel, AbstractExchange

# The dead queue must not fill the broker (D49).
DEAD_MAX_LENGTH = 10_000
DEAD_TTL_MILLISECONDS = 7 * 24 * 3600 * 1000


@dataclass(frozen=True, slots=True)
class Names:
    dispatch: str
    events: str
    dlx: str
    dead: str

    @classmethod
    def for_prefix(cls, prefix: str) -> "Names":
        return cls(
            dispatch=f"{prefix}.dispatch",
            events=f"{prefix}.events",
            dlx=f"{prefix}.dlx",
            dead=f"{prefix}.dead",
        )


def dead_queue_arguments() -> dict[str, Any]:
    return {"x-max-length": DEAD_MAX_LENGTH, "x-message-ttl": DEAD_TTL_MILLISECONDS}


def process_queue_arguments(names: Names) -> dict[str, Any]:
    return {"x-dead-letter-exchange": names.dlx}


@dataclass(frozen=True, slots=True)
class Exchanges:
    dispatch: AbstractExchange
    events: AbstractExchange


async def declare_topology(channel: AbstractChannel, names: Names) -> Exchanges:
    """Declare everything that outlives a process. Idempotent, with fixed arguments.

    The publisher and every API process call this, so the start order does not
    matter. A redeclaration with other arguments is refused by the broker.
    """
    dlx = await channel.declare_exchange(names.dlx, ExchangeType.FANOUT, durable=True)
    dead = await channel.declare_queue(
        names.dead, durable=True, arguments=dead_queue_arguments()
    )
    await dead.bind(dlx)
    dispatch = await channel.declare_exchange(
        names.dispatch, ExchangeType.DIRECT, durable=True
    )
    events = await channel.declare_exchange(
        names.events, ExchangeType.TOPIC, durable=True
    )
    return Exchanges(dispatch=dispatch, events=events)
