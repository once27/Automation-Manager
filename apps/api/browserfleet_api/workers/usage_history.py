"""CPU, memory and jobs held by each worker over the last 24 hours, one row a minute.

One statement copies the latest reading of every connected worker. It runs beside the
heartbeats and not in them, so nothing here can delay or refuse one. Each API process
runs it: the primary key keeps one row for a worker and a minute, and all of them
insert in the order of the worker ids, so that two cannot wait for each other.

Peaks between two samples are not kept. Times are on the database clock.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import (
    REAL,
    ColumnElement,
    Delete,
    Numeric,
    case,
    cast,
    delete,
    func,
    or_,
    select,
    tuple_,
)
from sqlalchemy.dialects.postgresql import Insert, insert
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.db.models import (
    JobAttempt,
    Tenant,
    Worker,
    WorkerUsageSample,
)
from browserfleet_api.scheduler.capacity import counts_as_active

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 86_400
BUCKET_SECONDS = 600
# Twice a minute, so that a round that comes late does not skip a minute.
INTERVAL_SECONDS = 30.0
# With 1000 workers 500 rows expire in a round. A backlog takes several rounds.
CLEAN_UP_BATCH = 10_000

LOCK_TIMEOUT = "1s"
STATEMENT_TIMEOUT = "5s"

# Buckets start at whole ten minutes.
_BUCKET_ORIGIN = datetime(2000, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class UsageBucket:
    """One stretch of time. A reading the worker did not send is ``None``."""

    start: datetime
    cpu_avg: float | None
    cpu_max: float | None
    memory_avg: float | None
    memory_max: float | None
    active_jobs_max: int


@dataclass(frozen=True, slots=True)
class UsageHistory:
    as_of: datetime
    buckets: list[UsageBucket]


def _this_minute() -> ColumnElement[datetime]:
    return func.date_trunc("minute", func.now())


def _oldest_kept() -> ColumnElement[datetime]:
    return func.now() - timedelta(seconds=WINDOW_SECONDS)


def _reading(name: str) -> ColumnElement[float | None]:
    """A stored reading, or null if it is not a number from 0 to 1.

    One bad value must not end the statement, which is about every worker: the cast
    is tried only on a number, and rounding comes before ``real``, which refuses a
    number that is too small for it.
    """
    stored = func.jsonb_extract_path_text(Worker.resource_usage, name)
    number = cast(stored, Numeric[Decimal]())
    usable = case((number.between(0, 1), cast(func.round(number, 4), REAL[float]())))
    kind = func.jsonb_typeof(func.jsonb_extract_path(Worker.resource_usage, name))
    return case((kind == "number", usable))


def sample_statement() -> Insert:
    """One row for each worker that is connected and has sent a reading."""
    # The rule behind the worker's ``active_jobs`` in the API.
    held = (
        select(
            JobAttempt.tenant_id, JobAttempt.worker_id, func.count().label("active_jobs")
        )
        .where(counts_as_active(), JobAttempt.worker_id.is_not(None))
        .group_by(JobAttempt.tenant_id, JobAttempt.worker_id)
        .subquery()
    )
    cpu, memory = _reading("cpu"), _reading("memory")
    latest = (
        select(
            Worker.tenant_id,
            Worker.id,
            _this_minute(),
            cpu,
            memory,
            func.coalesce(held.c.active_jobs, 0),
        )
        .join(Tenant, Tenant.id == Worker.tenant_id)
        .outerjoin(
            held,
            (held.c.tenant_id == Worker.tenant_id) & (held.c.worker_id == Worker.id),
        )
        .where(
            # The sockets of a suspended tenant close a moment later.
            Tenant.status == "active",
            Worker.connection_id.is_not(None),
            Worker.lease_expires_at > func.now(),
            or_(cpu.is_not(None), memory.is_not(None)),
        )
        .order_by(Worker.id)
    )
    columns = ["tenant_id", "worker_id", "sampled_at", "cpu", "memory", "active_jobs"]
    return (
        insert(WorkerUsageSample)
        .from_select(columns, latest)
        .on_conflict_do_nothing()
        # SQLAlchemy forgets the count of an INSERT otherwise.
        .execution_options(preserve_rowcount=True)
    )


def clean_up_statement(limit: int) -> Delete:
    """The oldest rows out of the window. Rows that another process deletes are left."""
    sample = WorkerUsageSample
    # Not a subquery: PostgreSQL could run that more than once and go over the limit.
    expired = (
        select(sample.worker_id, sample.sampled_at)
        .where(sample.sampled_at < _oldest_kept())
        .order_by(sample.sampled_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .cte("expired")
    )
    return (
        delete(sample)
        .where(
            # Again, so that the rows are found through the index on the time.
            sample.sampled_at < _oldest_kept(),
            tuple_(sample.worker_id, sample.sampled_at).in_(
                select(expired.c.worker_id, expired.c.sampled_at)
            ),
        )
        .execution_options(synchronize_session=False)
    )


def _limit_time(session: Session) -> None:
    session.execute(
        select(
            func.set_config("lock_timeout", LOCK_TIMEOUT, True),
            func.set_config("statement_timeout", STATEMENT_TIMEOUT, True),
        )
    )


def record_samples(session_factory: sessionmaker[Session]) -> int:
    """Store the current minute, unless it is stored already. Returns the new rows."""
    with session_factory.begin() as session:
        _limit_time(session)
        result: Any = session.execute(sample_statement())
        return result.rowcount


def delete_old_samples(
    session_factory: sessionmaker[Session], *, limit: int | None = None
) -> int:
    """Delete up to ``limit`` rows that are out of the window."""
    with session_factory.begin() as session:
        _limit_time(session)
        result: Any = session.execute(
            clean_up_statement(CLEAN_UP_BATCH if limit is None else limit)
        )
        return result.rowcount


def run_round(session_factory: sessionmaker[Session]) -> None:
    """Sample and clean up, each in a transaction of its own and whatever the other does."""
    try:
        record_samples(session_factory)
    finally:
        delete_old_samples(session_factory)


async def run_usage_history(
    round_: Callable[[], object], *, interval_seconds: float = INTERVAL_SECONDS
) -> None:
    """Run a round every interval until cancelled."""
    failing = False
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            # Not the thread pool that applies heartbeats.
            await asyncio.to_thread(round_)
            failing = False
        except Exception:
            if not failing:  # said once per outage
                logger.exception("could not record the usage of the workers; retrying")
            failing = True


def read_usage_history(
    session: Session, *, tenant_id: UUID, worker_id: UUID
) -> UsageHistory | None:
    """The tenant's worker over the last 24 hours, oldest first; ``None``: no such worker.

    A stretch without samples is left out.
    """
    as_of = session.scalar(
        select(func.now()).where(Worker.tenant_id == tenant_id, Worker.id == worker_id)
    )
    if as_of is None:
        return None
    sample = WorkerUsageSample
    # ``now()`` is the start of the transaction: the same moment as above.
    samples = (
        select(
            func.date_bin(
                timedelta(seconds=BUCKET_SECONDS), sample.sampled_at, _BUCKET_ORIGIN
            ).label("start"),
            sample.cpu,
            sample.memory,
            sample.active_jobs,
        )
        .where(
            sample.tenant_id == tenant_id,
            sample.worker_id == worker_id,
            sample.sampled_at >= _oldest_kept(),
        )
        .subquery()
    )
    rows = session.execute(
        select(
            samples.c.start,
            func.avg(samples.c.cpu),
            func.max(samples.c.cpu),
            func.avg(samples.c.memory),
            func.max(samples.c.memory),
            func.max(samples.c.active_jobs),
        )
        .group_by(samples.c.start)
        .order_by(samples.c.start)
    )
    return UsageHistory(
        as_of=as_of,
        buckets=[
            UsageBucket(
                start=start,
                cpu_avg=_rounded(cpu_avg),
                cpu_max=_rounded(cpu_max),
                memory_avg=_rounded(memory_avg),
                memory_max=_rounded(memory_max),
                active_jobs_max=active_jobs,
            )
            for start, cpu_avg, cpu_max, memory_avg, memory_max, active_jobs in rows
        ],
    )


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(float(value), 4)
