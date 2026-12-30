"""Which worker ran what, and when: a tenant's runs in the last hours."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from browserfleet_api.db.models import Job, JobAttempt, Workflow
from browserfleet_api.jobs.leases import REQUEUED_ATTEMPT_STATUSES
from browserfleet_api.jobs.state_machine import JobState, parse_storage_state

MAX_HOURS = 24
MAX_RUNS = 5_000
# The code of a run that was cancelled before its workflow began.
_CANCELLED_BEFORE_START = "CANCELLED_BEFORE_START"


@dataclass(frozen=True, slots=True)
class TimelineRun:
    job_id: UUID
    attempt_number: int
    worker_id: UUID | None
    workflow_name: str
    job_status: JobState
    status: str
    error_code: str | None
    started_at: datetime | None
    finished_at: datetime | None
    delivered_at: datetime | None


@dataclass(frozen=True, slots=True)
class Timeline:
    as_of: datetime
    since: datetime
    truncated: bool
    runs: list[TimelineRun]


def read_job_timeline(
    session: Session, *, tenant_id: UUID, hours: int, limit: int
) -> Timeline:
    """One tenant's runs that have not finished, or finished in the last ``hours``.

    Newest start first. With more than ``limit`` the newest are kept.

    An attempt that no worker began is not a run: one that was put back, or cancelled
    before it started. ``started_at`` alone does not tell, because ``job.started`` is
    advisory: a run can be lost, fail or be stopped without it, and those are kept.
    """
    as_of = session.scalar(select(func.now()))
    assert isinstance(as_of, datetime)
    since = as_of - timedelta(hours=hours)
    # The worker's clock, else the database's: when it was handed over, or placed.
    start = func.coalesce(
        JobAttempt.started_at, JobAttempt.delivered_at, JobAttempt.created_at
    )
    # Named columns only: a result or an input can be large, and none of it is shown.
    rows = session.execute(
        select(
            JobAttempt.job_id,
            JobAttempt.attempt_number,
            JobAttempt.worker_id,
            Workflow.name,
            Job.status,
            JobAttempt.status,
            JobAttempt.error_code,
            JobAttempt.started_at,
            JobAttempt.finished_at,
            JobAttempt.delivered_at,
        )
        .join(
            Job,
            (Job.tenant_id == JobAttempt.tenant_id) & (Job.id == JobAttempt.job_id),
        )
        .join(
            Workflow,
            (Workflow.tenant_id == Job.tenant_id) & (Workflow.id == Job.workflow_id),
        )
        .where(
            JobAttempt.tenant_id == tenant_id,
            or_(JobAttempt.finished_at.is_(None), JobAttempt.finished_at >= since),
            JobAttempt.status.not_in(REQUEUED_ATTEMPT_STATUSES),
            or_(
                JobAttempt.started_at.is_not(None),
                # Most runs have no code, and ``!=`` would drop them.
                JobAttempt.error_code.is_distinct_from(_CANCELLED_BEFORE_START),
            ),
        )
        .order_by(start.desc(), JobAttempt.job_id, JobAttempt.attempt_number.desc())
        .limit(limit + 1)
    ).all()
    return Timeline(
        as_of=as_of,
        since=since,
        truncated=len(rows) > limit,
        runs=[
            TimelineRun(
                job_id=job_id,
                attempt_number=attempt_number,
                worker_id=worker_id,
                workflow_name=workflow_name,
                job_status=parse_storage_state(job_status),
                status=status,
                error_code=error_code,
                started_at=started_at,
                finished_at=finished_at,
                delivered_at=delivered_at,
            )
            for (
                job_id,
                attempt_number,
                worker_id,
                workflow_name,
                job_status,
                status,
                error_code,
                started_at,
                finished_at,
                delivered_at,
            ) in rows[:limit]
        ],
    )
