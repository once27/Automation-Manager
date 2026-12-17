"""Job lease settings, redispatch delay and lease renewal (ADR-0007).

A dispatch carries a lease, kept on the attempt and measured on the database
clock. The worker has until the lease ends to be granted the run. Once granted,
only the worker's heartbeats keep the lease going.
"""

import os
from collections.abc import Sequence
from datetime import timedelta
from uuid import UUID

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from browserfleet_api.db.models import Job, JobAttempt

JOB_LEASE_ENV = "BROWSERFLEET_JOB_LEASE_SECONDS"
DEFAULT_JOB_LEASE_SECONDS = 60
# Heartbeats come every 15 seconds: a shorter lease would run out between two.
MIN_JOB_LEASE_SECONDS = 30
MAX_JOB_LEASE_SECONDS = 3600
# Dispatches that reached a worker and were never accepted, before the job fails.
MAX_DISPATCH_FAILURES = 5
REQUEUE_DELAY_FIRST_SECONDS = 2
REQUEUE_DELAY_MAX_SECONDS = 60
# Attempt statuses that mean "put back without running", for the delay.
REQUEUED_ATTEMPT_STATUSES = ("REJECTED", "EXPIRED")


def job_lease_seconds() -> int:
    """How long a dispatch, or a grant not renewed, lasts. Read from the environment."""
    raw = os.environ.get(JOB_LEASE_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_JOB_LEASE_SECONDS
    try:
        seconds = int(raw)
    except ValueError:
        seconds = 0
    if not MIN_JOB_LEASE_SECONDS <= seconds <= MAX_JOB_LEASE_SECONDS:
        raise ValueError(
            f"{JOB_LEASE_ENV} must be a whole number of seconds from "
            f"{MIN_JOB_LEASE_SECONDS} to {MAX_JOB_LEASE_SECONDS}"
        )
    return seconds


def lease_length() -> timedelta:
    return timedelta(seconds=job_lease_seconds())


def requeue_delay(consecutive_requeues: int) -> timedelta:
    """2 s after the first requeue in a row, doubling each time, up to 60 s."""
    exponent = max(0, min(consecutive_requeues - 1, 10))
    seconds = min(REQUEUE_DELAY_MAX_SECONDS, REQUEUE_DELAY_FIRST_SECONDS * 2**exponent)
    return timedelta(seconds=seconds)


def renew_running_leases(
    session: Session,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    lease_ids: Sequence[UUID] = (),
    execution_ids: Sequence[UUID] = (),
) -> int:
    """Extend the lease of each granted attempt the worker says it still runs.

    Only attempts that are ``RUNNING`` and still the job's current lease count,
    whether or not their lease has already run out: a worker that was cut off
    and came back keeps its job (D43). Neither a job row nor a worker row is
    locked here, so this cannot deadlock with a report being applied.
    """
    if not lease_ids and not execution_ids:
        return 0
    listed: list[ColumnElement[bool]] = []
    if lease_ids:
        listed.append(JobAttempt.lease_id.in_(lease_ids))
    if execution_ids:
        listed.append(JobAttempt.execution_id.in_(execution_ids))
    # Held before the clock is read, with the lock the update takes anyway. An update
    # that waits for a row may keep the time it worked out before the wait, and the
    # lease would be short by it.
    held = session.scalars(
        select(JobAttempt.id)
        .where(
            JobAttempt.tenant_id == tenant_id,
            JobAttempt.worker_id == worker_id,
            JobAttempt.status == "RUNNING",
            or_(*listed),
            exists().where(
                Job.tenant_id == JobAttempt.tenant_id,
                Job.id == JobAttempt.job_id,
                Job.current_lease_id == JobAttempt.lease_id,
            ),
        )
        .order_by(JobAttempt.id)
        .with_for_update(key_share=True)
    ).all()
    if not held:
        return 0
    # Not now(): that is when the transaction began, before any wait for a row.
    result = session.execute(
        update(JobAttempt)
        .where(JobAttempt.tenant_id == tenant_id, JobAttempt.id.in_(held))
        .values(lease_expires_at=func.clock_timestamp() + lease_length())
        .execution_options(synchronize_session=False)
    )
    assert isinstance(result, CursorResult)
    return result.rowcount
