"""How many jobs a worker or a tenant holds, counted from attempts (plan D14).

A job counts against a worker while its attempt is ``DISPATCHED`` or ``RUNNING``
and its lease has not run out, on the database clock. An attempt with no lease
(made before leases were stored) counts for nothing, as it is never expired
either (ADR-0007): counting it would take a slot from the worker for good.

The worker's own report of what it is doing is not used here. The scheduler counts
under the worker's row lock, and for a tenant with a limit under the tenant's lock,
so two schedulers cannot both take the last slot.
"""

from collections.abc import Collection
from uuid import UUID

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from browserfleet_api.db.models import JobAttempt

# The most jobs one worker is given at once, whatever it is provisioned for.
MAX_WORKER_CONCURRENCY = 100

ACTIVE_ATTEMPT_STATUSES = ("DISPATCHED", "RUNNING")


def counts_as_active() -> ColumnElement[bool]:
    return (
        JobAttempt.status.in_(ACTIVE_ATTEMPT_STATUSES)
        & JobAttempt.lease_expires_at.is_not(None)
        & (JobAttempt.lease_expires_at > func.now())
    )


def capacity_limit(provisioned: int, capabilities: dict[str, object]) -> int:
    """``min(provisioned, advertised)``, at most ``MAX_WORKER_CONCURRENCY``.

    An advertised value that is missing or not a positive whole number is ignored
    (the provisioned one stands).
    """
    limit = provisioned
    advertised = capabilities.get("max_concurrency")
    if isinstance(advertised, int) and not isinstance(advertised, bool) and advertised >= 1:
        limit = min(limit, advertised)
    return max(0, min(limit, MAX_WORKER_CONCURRENCY))


def count_active(session: Session, *, tenant_id: UUID, worker_id: UUID) -> int:
    return (
        session.scalar(
            select(func.count())
            .select_from(JobAttempt)
            .where(
                JobAttempt.tenant_id == tenant_id,
                JobAttempt.worker_id == worker_id,
                counts_as_active(),
            )
        )
        or 0
    )


def count_tenant_active(session: Session, *, tenant_id: UUID) -> int:
    """Active attempts on all the tenant's workers, for its own limit.

    "Now" is when the transaction began: after a wait for a lock, a lease that ran out
    meanwhile still counts, which can only place too few jobs, never too many.
    """
    return (
        session.scalar(
            select(func.count())
            .select_from(JobAttempt)
            .where(JobAttempt.tenant_id == tenant_id, counts_as_active())
        )
        or 0
    )


def active_counts(
    session: Session, *, tenant_id: UUID | None = None, worker_ids: Collection[UUID] = ()
) -> dict[UUID, int]:
    """Active attempts per worker. With no tenant, every tenant's: the scheduler only."""
    statement = (
        select(JobAttempt.worker_id, func.count())
        .where(counts_as_active(), JobAttempt.worker_id.is_not(None))
        .group_by(JobAttempt.worker_id)
    )
    if tenant_id is not None:
        statement = statement.where(JobAttempt.tenant_id == tenant_id)
    if worker_ids:
        statement = statement.where(JobAttempt.worker_id.in_(worker_ids))
    return {row[0]: row[1] for row in session.execute(statement) if row[0] is not None}
