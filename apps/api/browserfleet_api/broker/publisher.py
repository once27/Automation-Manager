"""Publish outbox rows to the broker (arch 9.4, ADR-0002, D30, D53, D54).

A pass claims pending rows with ``FOR UPDATE SKIP LOCKED``, publishes each with a
broker confirm, marks the confirmed ones ``published`` and commits. A crash after a
confirm and before the commit publishes the row again: consumers are idempotent
(ADR-0004). Several publishers may run; they never claim the same row.
"""

import asyncio
import logging
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy import extract, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.broker.messages import classify
from browserfleet_api.broker.transport import BrokerUnavailable, Publisher
from browserfleet_api.db.models import OutboxEvent
from browserfleet_api.structured_logs import as_uuid
from browserfleet_api.tracing import record_span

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


def _log_fields(row: ClaimedRow) -> dict[str, object]:
    """The row's IDs, given to each log call.

    Not a log context: the first publish opens the connection, whose tasks live on
    and would keep this row's IDs for good.
    """
    names = ("tenant_id", "job_id", "worker_id", "dispatch_id")
    return {"outbox_id": row.id, **{n: as_uuid(row.payload.get(n)) for n in names}}


def _record_publish(row: ClaimedRow, kind: str, started: int, *, routed: bool) -> None:
    """The span of a message about one run. Other rows are events nobody waits for."""
    ids = _log_fields(row)
    job_id, dispatch_id = ids["job_id"], ids["dispatch_id"]
    if kind == "event" or not (
        isinstance(job_id, UUID) and isinstance(dispatch_id, UUID)
    ):
        return
    what = "dispatch" if kind == "dispatch" else "cancel"
    record_span(
        "job.publish",
        job_id,
        started=started,
        dispatch_id=dispatch_id,
        failed=not routed,
        event=f"{what}.{'published' if routed else 'unroutable'}",
        outbox_id=row.id,
        tenant_id=ids["tenant_id"],
        worker_id=ids["worker_id"],
    )


class ClaimedBatch:
    """Pending rows locked by one open transaction."""

    def __init__(
        self,
        session: Session,
        rows: list[ClaimedRow],
        unreadable: list[UUID] | None = None,
    ) -> None:
        self._session = session
        self.rows = rows
        # Rows whose payload is not a JSON object: failed, never published.
        self.unreadable = unreadable or []

    def finish(self, decisions: dict[UUID, Decision]) -> None:
        """Record the decisions and commit, which releases the rows."""
        decisions = {**decisions, **{row_id: "failed" for row_id in self.unreadable}}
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
        rows: list[ClaimedRow] = []
        unreadable: list[UUID] = []
        for row, age in found:
            payload: Any = row.payload
            if not isinstance(payload, dict):
                # Only direct SQL can store this. One such row must not stop the
                # publisher, and with it every placement (ADR-0008, back pressure).
                logger.warning(
                    "outbox row %s (%s) has a payload that is not an object; "
                    "marking it failed",
                    row.id,
                    row.event_type,
                    extra={"outbox_id": row.id},
                )
                unreadable.append(row.id)
                continue
            rows.append(
                ClaimedRow(
                    id=row.id,
                    aggregate_type=row.aggregate_type,
                    aggregate_id=row.aggregate_id,
                    event_type=row.event_type,
                    payload=dict(cast(dict[str, Any], payload)),
                    age_seconds=float(age),
                )
            )
    except BaseException:
        session.close()
        raise
    return ClaimedBatch(session, rows, unreadable)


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
        dispatches: list[ClaimedRow] = []
        for row in batch.rows:
            outgoing = classify(
                row_id=row.id,
                aggregate_type=row.aggregate_type,
                aggregate_id=row.aggregate_id,
                event_type=row.event_type,
                payload=row.payload,
            )
            started = time.time_ns()
            routed = await publisher.publish(
                outgoing.target,
                outgoing.routing_key,
                outgoing.body,
                message_id=str(row.id),
                mandatory=outgoing.mandatory,
            )
            if routed:
                decisions[row.id] = "published"
                _record_publish(row, outgoing.kind, started, routed=True)
                if outgoing.kind == "dispatch":
                    dispatches.append(row)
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
                    extra=_log_fields(row),
                )
                decisions[row.id] = "failed"
                _record_publish(row, outgoing.kind, started, routed=False)
            # else: left pending, tried again on the next pass
    except BaseException:
        await asyncio.to_thread(batch.abandon)
        raise
    await asyncio.to_thread(batch.finish, decisions)
    for row in dispatches:
        logger.info(
            "dispatch of job %s published",
            row.payload.get("job_id"),
            extra={"event": "dispatch.published", **_log_fields(row)},
        )
    return len(decisions) + len(batch.unreadable)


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
