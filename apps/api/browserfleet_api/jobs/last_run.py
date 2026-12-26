"""How long each job's last run took, and the error code its last attempt ended with."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select, true
from sqlalchemy.orm import Session

from browserfleet_api.db.models import Job, JobAttempt
from browserfleet_api.jobs.leases import REQUEUED_ATTEMPT_STATUSES
from browserfleet_api.jobs.service import DEADLINE_PASSED_CODE, LOST_STATUS
from browserfleet_api.jobs.state_machine import JobState, parse_storage_state

_ENDED = frozenset(
    {JobState.SUCCEEDED, JobState.FAILED, JobState.CANCELLED, JobState.TIMED_OUT}
)
# A job can also time out while it waits, with no attempt for it. Its latest attempt
# is then an older run, whose own code must not be given as the reason.
_TIMED_OUT_CODES = frozenset({"JOB_TIMEOUT", DEADLINE_PASSED_CODE})


@dataclass(frozen=True, slots=True)
class LastRun:
    duration_ms: int | None = None
    error_code: str | None = None


NO_LAST_RUN = LastRun()


def read_last_runs(
    session: Session, *, tenant_id: UUID, jobs: Sequence[Job]
) -> dict[UUID, LastRun]:
    """The last run of each ended job, in one query however many jobs there are.

    Jobs that have not ended are left out, and without an ended one nothing is read.
    """
    states = {job.id: parse_storage_state(job.status) for job in jobs}
    ended = [job_id for job_id, state in states.items() if state in _ENDED]
    if not ended:
        return {}
    # Two short walks down (tenant_id, job_id, attempt_number) for each job: one that
    # was handed back again and again can have thousands of attempts.
    newest_first = (
        select(
            JobAttempt.status,
            JobAttempt.started_at,
            JobAttempt.finished_at,
            JobAttempt.error_code,
        )
        .where(JobAttempt.tenant_id == tenant_id, JobAttempt.job_id == Job.id)
        .order_by(JobAttempt.attempt_number.desc())
        .limit(1)
    )
    latest = newest_first.lateral("latest")
    run = newest_first.where(
        JobAttempt.status.not_in(REQUEUED_ATTEMPT_STATUSES)
    ).lateral("run")
    rows = session.execute(
        select(
            Job.id,
            latest.c.error_code,
            run.c.status,
            run.c.started_at,
            run.c.finished_at,
        )
        .select_from(Job)
        .outerjoin(latest, true())
        .outerjoin(run, true())
        .where(Job.tenant_id == tenant_id, Job.id.in_(ended))
    )
    return {
        job_id: LastRun(
            duration_ms=_duration_ms(status, started_at, finished_at),
            error_code=_error_code(states[job_id], error_code),
        )
        for job_id, error_code, status, started_at, finished_at in rows
    }


def _duration_ms(
    status: str | None, started_at: datetime | None, finished_at: datetime | None
) -> int | None:
    # A lost run has the worker's start and the database's finish: two clocks.
    if status == LOST_STATUS or started_at is None or finished_at is None:
        return None
    if finished_at < started_at:
        return None
    return (finished_at - started_at) // timedelta(milliseconds=1)


def _error_code(state: JobState, code: str | None) -> str | None:
    if state is JobState.FAILED:
        return code
    if state is JobState.TIMED_OUT and code in _TIMED_OUT_CODES:
        return code
    return None
