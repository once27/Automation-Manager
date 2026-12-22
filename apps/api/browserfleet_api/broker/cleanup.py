"""Delete outbox rows that are finished and old (ADR-0006, ADR-0011).

A row is finished once it is ``published`` or ``failed``. Nothing sends it again, and
only the metrics exporter still reads it, for the counters of the current day. A
``pending`` row is never deleted, however old: it has not been sent.

Ages are measured by the database clock, from when the row was created and, if it was
published, also from then: after a long broker outage a row can be old and only just
sent. Several publishers may clean up at once; each takes rows the others have not
locked.
"""

import asyncio
import logging
import os
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Select, delete, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.db.models import OutboxEvent

logger = logging.getLogger(__name__)

RETENTION_ENV = "BROWSERFLEET_OUTBOX_RETENTION_DAYS"
DEFAULT_DAYS = 7
# The exporter counts today's rows; ADR-0011 asks for at least 48 hours.
MIN_DAYS = 2
MAX_DAYS = 3650

FINISHED = ("published", "failed")

BATCH_SIZE = 1000
# Between two batches, and between the end of one pass and the next.
PAUSE_SECONDS = 1.0
INTERVAL_SECONDS = 300.0
# For each statement: a slow disk, or a table that a migration has locked.
STATEMENT_SECONDS = 5.0
_LOGGED_EVERY = 100_000


def outbox_retention_days() -> int | None:
    """How many days finished rows are kept, or ``None`` to keep them forever."""
    raw = os.environ.get(RETENTION_ENV, "").strip()
    if not raw:
        return DEFAULT_DAYS
    try:
        days = int(raw)
    except ValueError:
        days = -1
    if days == 0:
        return None
    if not MIN_DAYS <= days <= MAX_DAYS:
        raise ValueError(
            f"{RETENTION_ENV} must be a whole number of days from {MIN_DAYS} to "
            f"{MAX_DAYS}, or 0 to keep finished outbox rows forever"
        )
    return days


@dataclass(frozen=True, slots=True)
class Batch:
    found: int  # rows created before the period, on this page
    deleted: int
    last: datetime | None  # when the page's newest row was created


def _expired(status: str, days: int) -> tuple[ColumnElement[bool], ...]:
    """What every deleted row must meet. The one place that decides it."""
    if status not in FINISHED:
        raise ValueError(f"outbox rows that are {status} are never deleted")
    if not MIN_DAYS <= days <= MAX_DAYS:
        raise ValueError(f"the period must be {MIN_DAYS} to {MAX_DAYS} days")
    cutoff = func.now() - timedelta(days=days)
    return (
        OutboxEvent.status == status,
        OutboxEvent.created_at < cutoff,
        or_(OutboxEvent.published_at.is_(None), OutboxEvent.published_at < cutoff),
    )


def _page(
    status: str, *, days: int, after: datetime | None, limit: int
) -> Select[tuple[UUID, datetime, bool]]:
    """The oldest rows of a status, and whether each may go.

    Rows published too recently are returned as well: leaving them out in the query
    would read past all of them at every pass.
    """
    of_status, created_before, published_before = _expired(status, days)
    page = (
        select(OutboxEvent.id, OutboxEvent.created_at, published_before)
        .where(of_status, created_before)
        .order_by(OutboxEvent.created_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    if after is not None:
        # Deleted rows stay in the index until a vacuum; do not walk over them again.
        page = page.where(OutboxEvent.created_at >= after)
    return page


def _delete_page(
    session: Session, status: str, *, days: int, after: datetime | None, limit: int
) -> Batch:
    session.execute(
        select(
            func.set_config(
                "statement_timeout", f"{int(STATEMENT_SECONDS * 1000)}ms", True
            )
        )
    )
    rows = session.execute(_page(status, days=days, after=after, limit=limit)).all()
    ids = [row_id for row_id, _, may_go in rows if may_go]
    # Without statistics PostgreSQL may look for the ids among all old rows; the page's
    # own times keep that short.
    deleted = 0
    if ids:
        result: Any = session.execute(
            delete(OutboxEvent)
            # Checked again by the statement that deletes, though the rows are locked.
            .where(
                OutboxEvent.id.in_(ids),
                OutboxEvent.created_at.between(rows[0][1], rows[-1][1]),
                *_expired(status, days),
            )
            .execution_options(synchronize_session=False)
        )
        deleted = result.rowcount
    return Batch(len(rows), deleted, rows[-1][1] if rows else None)


def delete_batch(
    session_factory: sessionmaker[Session],
    status: str,
    *,
    days: int,
    after: datetime | None = None,
    limit: int = BATCH_SIZE,
) -> Batch:
    """Delete up to ``limit`` old rows of one finished status, in one transaction."""
    with session_factory.begin() as session:
        return _delete_page(session, status, days=days, after=after, limit=limit)


async def _clean_up_once(
    session_factory: sessionmaker[Session],
    stop: asyncio.Event,
    *,
    days: int,
    pause: float,
    limit: int,
) -> None:
    deleted = logged = 0
    try:
        for status in FINISHED:
            after: datetime | None = None
            while not stop.is_set():
                batch = await asyncio.to_thread(
                    delete_batch,
                    session_factory,
                    status,
                    days=days,
                    after=after,
                    limit=limit,
                )
                deleted += batch.deleted
                after = batch.last
                # Rows are published oldest first: when none of a page may go yet,
                # neither may the ones after it.
                if batch.found < limit or batch.deleted == 0:
                    break
                if deleted - logged >= _LOGGED_EVERY:
                    logger.info("%d old outbox rows deleted so far", deleted)
                    logged = deleted
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), pause)
    finally:
        if deleted:
            logger.info("deleted %d outbox row(s) older than %d day(s)", deleted, days)


async def run_clean_up(
    session_factory: sessionmaker[Session],
    stop: asyncio.Event,
    *,
    days: int,
    interval: float = INTERVAL_SECONDS,
    pause: float = PAUSE_SECONDS,
    limit: int = BATCH_SIZE,
) -> None:
    """Clean up now and then every ``interval`` until ``stop`` is set.

    A failed pass never ends the loop. Each batch runs in a thread with a connection of
    its own, so publishing never waits for it.
    """
    failing = False
    while not stop.is_set():
        try:
            await _clean_up_once(
                session_factory, stop, days=days, pause=pause, limit=limit
            )
        except Exception:
            if not failing:  # said once per outage
                logger.exception(
                    "outbox clean-up failed; publishing goes on, retrying every %g s",
                    interval,
                )
            failing = True
        else:
            if failing:
                logger.info("outbox clean-up works again")
            failing = False
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), interval)
