"""How many jobs a tenant has by state, why its queued ones wait, and what ended."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import String, bindparam, func, select
from sqlalchemy.orm import Session

from browserfleet_api.db.models import Job
from browserfleet_api.jobs.state_machine import JobState

# The list in the partial index ``ix_jobs_tenant_ended``, both spellings of cancelled.
ENDED_STATES = ("SUCCEEDED", "FAILED", "CANCELED", "CANCELLED", "TIMED_OUT")
WINDOWS_SECONDS = (3_600, 86_400)


@dataclass(frozen=True, slots=True)
class EndedCounts:
    window_seconds: int
    succeeded: int
    failed: int
    timed_out: int
    cancelled: int


@dataclass(frozen=True, slots=True)
class JobStats:
    as_of: datetime
    by_status: dict[JobState, int]
    # Jobs in a state this version does not know. Its text is never passed on.
    other: int
    queued_by_reason: list[tuple[str | None, int]]
    ended: list[EndedCounts]

    @property
    def total(self) -> int:
        return sum(self.by_status.values()) + self.other


def read_job_stats(session: Session, *, tenant_id: UUID) -> JobStats:
    """Count one tenant's jobs. The session must not have begun a transaction."""
    # One snapshot for the three queries, so that their numbers agree. A read-only
    # transaction at this level never fails on a conflict.
    session.connection(
        execution_options={
            "isolation_level": "REPEATABLE READ",
            "postgresql_readonly": True,
        }
    )
    states: Counter[str] = Counter()
    for status, count in session.execute(
        select(Job.status, func.count())
        .where(Job.tenant_id == tenant_id)
        .group_by(Job.status)
    ):
        # The old spelling is the same state.
        states["CANCELLED" if status == "CANCELED" else status] += count
    by_status = {state: states.pop(state.value, 0) for state in JobState}

    jobs = func.count()
    reasons = session.execute(
        select(Job.scheduling_reason, jobs)
        .where(Job.tenant_id == tenant_id, Job.status == JobState.QUEUED.value)
        .group_by(Job.scheduling_reason)
        .order_by(jobs.desc(), Job.scheduling_reason)
    )
    queued_by_reason = [(reason, count) for reason, count in reasons]

    as_of, ended = _ended(session, tenant_id)
    return JobStats(
        as_of=as_of,
        by_status=by_status,
        other=sum(states.values()),
        queued_by_reason=queued_by_reason,
        ended=ended,
    )


def _ended(session: Session, tenant_id: UUID) -> tuple[datetime, list[EndedCounts]]:
    """The time, and the jobs whose ending was recorded in each window before it.

    By ``updated_at``: it is the database's clock, and nothing changes a job after it
    ended except a manual retry. ``finished_at`` can be the worker's clock.
    """
    outcomes = (
        ("SUCCEEDED",),
        ("FAILED",),
        ("TIMED_OUT",),
        ("CANCELLED", "CANCELED"),
    )
    # Written into the statement, so that the planner can match the partial index.
    ended = bindparam(
        "ended", ENDED_STATES, type_=String(), expanding=True, literal_execute=True
    )
    now = func.now()
    counts = [
        func.count().filter(
            Job.updated_at >= now - timedelta(seconds=seconds),
            Job.status.in_(names),
        )
        for seconds in WINDOWS_SECONDS
        for names in outcomes
    ]
    # No grouping: there is a row, and so a time, for a tenant without jobs too.
    as_of, *found = session.execute(
        select(now, *counts).where(
            Job.tenant_id == tenant_id,
            Job.status.in_(ended),
            Job.updated_at >= now - timedelta(seconds=max(WINDOWS_SECONDS)),
        )
    ).one()
    size = len(outcomes)
    return as_of, [
        EndedCounts(seconds, *found[index * size : (index + 1) * size])
        for index, seconds in enumerate(WINDOWS_SECONDS)
    ]
