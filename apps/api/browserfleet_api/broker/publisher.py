"""Publish outbox rows to the broker (arch 9.4, ADR-0002, D30, D53, D54).

A pass claims pending rows with ``FOR UPDATE SKIP LOCKED``, publishes each with a
broker confirm, marks the confirmed ones ``published`` and commits. A crash after a
confirm and before the commit publishes the row again: consumers are idempotent
(ADR-0004). Several publishers may run; they never claim the same row.
"""

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import extract, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.broker.messages import classify
from browserfleet_api.broker.transport import BrokerUnavailable, Publisher
from browserfleet_api.db.models import OutboxEvent

logger = logging.getLogger(__name__)

BATCH_SIZE = 100
# A dispatch no queue accepted is retried this long, for a worker that has just
# connected and is not bound yet (D31). Then the row fails; lease expiry requeues.
UNROUTABLE_RETRY_SECONDS = 10.0
_OUTAGE_BACKOFF_SECONDS = 2.0

Decision = Literal["published", "failed"]


@dataclass(frozen=True, slots=True)
class ClaimedRow:
    id: UUID
    aggregate_type: str
    aggregate_id: UUID
    event_type: str
    payload: dict[str, Any]
    age_seconds: float  # on the database clock (D36)


class ClaimedBatch:
    """Pending rows locked by one open transaction."""

    def __init__(self, session: Session, rows: list[ClaimedRow]) -> None:
        self._session = session
        self.rows = rows

    def finish(self, decisions: dict[UUID, Decision]) -> None:
        """Record the decisions and commit, which releases the rows."""
        try:
            for status in ("published", "failed"):
                ids = [row_id for row_id, d in decisions.items() if d == status]
                if not ids:
                    continue
                values: dict[str, Any] = {"status": status}
                if status == "published":
                    values["published_at"] = func.now()
                self._session.execute(
                    update(OutboxEvent).where(OutboxEvent.id.in_(ids)).values(**values)
                )
            self._session.commit()
        finally:
            self._session.close()

    def abandon(self) -> None:
        """Release the rows untouched."""
        with suppress(Exception):
            self._session.rollback()
        self._session.close()


def claim_batch(
    session_factory: sessionmaker[Session], *, limit: int = BATCH_SIZE
) -> ClaimedBatch:
    session = session_factory()
    try:
        found = session.execute(
            select(
                OutboxEvent,
                extract("epoch", func.now() - OutboxEvent.created_at),
            )
            .where(OutboxEvent.status == "pending")
            .order_by(OutboxEvent.created_at, OutboxEvent.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        ).all()
        rows = [
            ClaimedRow(
                id=row.id,
                aggregate_type=row.aggregate_type,
                aggregate_id=row.aggregate_id,
                event_type=row.event_type,
                payload=dict(row.payload),
                age_seconds=float(age),
            )
            for row, age in found
        ]
    except BaseException:
        session.close()
        raise
    return ClaimedBatch(session, rows)


async def publish_pass(
    session_factory: sessionmaker[Session],
    publisher: Publisher,
    *,
    limit: int = BATCH_SIZE,
) -> int:
    """Claim and publish one batch. Returns how many rows were decided.

    Rows left pending (young and unroutable) are not counted: they are not work
    that another pass could finish right away.

    Raises ``BrokerUnavailable``: the batch is released and every row stays pending.
    """
    batch = await asyncio.to_thread(claim_batch, session_factory, limit=limit)
    try:
        decisions: dict[UUID, Decision] = {}
        for row in batch.rows:
            outgoing = classify(
                row_id=row.id,
                aggregate_type=row.aggregate_type,
                aggregate_id=row.aggregate_id,
                event_type=row.event_type,
                payload=row.payload,
            )
            routed = await publisher.publish(
                outgoing.target,
                outgoing.routing_key,
                outgoing.body,
                message_id=str(row.id),
                mandatory=outgoing.mandatory,
            )
            if routed:
                decisions[row.id] = "published"
            elif outgoing.kind == "control":
                # No process holds the socket: the stored state wins when the
                # worker next connects.
                decisions[row.id] = "published"
            elif row.age_seconds >= UNROUTABLE_RETRY_SECONDS:
                logger.warning(
                    "no process holds the socket of worker %s; giving up on a "
                    "dispatch of job %s (the lease will expire)",
                    outgoing.routing_key,
                    row.payload.get("job_id"),
                )
                decisions[row.id] = "failed"
            # else: left pending, tried again on the next pass
    except BaseException:
        await asyncio.to_thread(batch.abandon)
        raise
    await asyncio.to_thread(batch.finish, decisions)
    return len(decisions)


async def run_publisher(
    session_factory: sessionmaker[Session],
    publisher: Publisher,
    stop: asyncio.Event,
    *,
    interval: float,
) -> None:
    """Publish until ``stop`` is set. A failed pass never ends the loop."""
    down = False
    while not stop.is_set():
        wait = interval
        try:
            claimed = await publish_pass(session_factory, publisher)
        except BrokerUnavailable as error:
            if not down:
                logger.warning("broker unavailable (%s); rows stay pending", error)
            down = True
            wait = max(interval, _OUTAGE_BACKOFF_SECONDS)
        except Exception:
            logger.exception("publisher pass failed; retrying")
            wait = max(interval, _OUTAGE_BACKOFF_SECONDS)
        else:
            if down:
                logger.info("broker reachable again")
            down = False
            if claimed > 0:
                continue  # rows were decided; more may be waiting
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), wait)
