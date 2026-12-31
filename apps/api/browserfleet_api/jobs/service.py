"""Transactional persistence operations for job state and event records."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, NoReturn, cast
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.util import identity_key
from sqlalchemy.sql.elements import ColumnElement

from browserfleet_api.db.models import (
    BrowserSession,
    Job,
    JobAttempt,
    JobEvent,
    OutboxEvent,
    SessionSnapshot,
    Tenant,
    Worker,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.db.session import run_after_commit
from browserfleet_api.jobs.leases import (
    MAX_DISPATCH_FAILURES,
    REQUEUED_ATTEMPT_STATUSES,
    lease_length,
    requeue_delay,
)
from browserfleet_api.jobs.retry import retry_delay
from browserfleet_api.jobs.state_machine import (
    DeadlinePassedError,
    InvalidJobTransitionError,
    JobDomainError,
    JobNotFoundError,
    JobState,
    JobVersionConflictError,
    OutcomeUnknownError,
    RetryLimitExceededError,
    StateTransition,
    WorkflowDisabledError,
    cancel_stopped_transition,
    cancel_unstarted_transition,
    cancellation_transition,
    complete_transition,
    deadline_transition,
    dispatch_transition,
    exhaust_transition,
    expire_transition,
    fail_transition,
    manual_retry_transition,
    promote_retry_transition,
    reject_transition,
    schedule_retry_transition,
    start_transition,
    timeout_transition,
)
from browserfleet_api.liveness import an_api_has_been_alive
from browserfleet_api.sessions.leases import (
    LeaseOutcome,
    SessionRefusal,
    active_lease,
    end_lease,
    lease_of_attempt,
    lock_session,
    mark_restore_failed,
    settle_completed_run,
    unusable_reason,
)
from browserfleet_api.structured_logs import current_log_context
from browserfleet_api.tracing import is_traced, record_span
from browserfleet_api.workers.protocol import (
    ERROR_SESSION_RESTORE_FAILED,
    ERROR_SESSION_UNAVAILABLE,
    SessionStateReport,
)
from browserfleet_api.workers.provisioning import credential_works
from browserfleet_api.workflow_locks import lock_family_shared

logger = logging.getLogger(__name__)


def create_queued_job(
    session: Session, job: Job, *, request_id: str | None = None
) -> Job:
    """Stage a new queued job, its initial event, and its pending outbox row.

    The caller must wrap this operation in a transaction. No input, execution,
    result, or credential payload is copied into event or outbox records.
    ``request_id`` is the server's own ID of the HTTP request, kept in both; the API
    does not show it to clients.
    """
    _require_transaction(session)
    job.status = "QUEUED"
    job.version = 1
    job.attempt_count = 0
    job.assigned_worker_id = None
    job.current_lease_id = None
    job.started_at = None
    job.finished_at = None
    job.result_payload = None
    session.add(job)
    session.flush()

    _append_event_and_outbox(
        session,
        job,
        event_type="job.queued",
        from_status=None,
        to_status="QUEUED",
        extra=None if request_id is None else {"request_id": request_id},
    )
    return job


def dispatch_queued_job(
    session: Session,
    *,
    tenant_id: UUID,
    job_id: UUID,
    worker_id: UUID,
    dispatch_id: UUID,
    lease_id: UUID,
    lease_expires_at: datetime,
    delivered_at: datetime | None = None,
) -> tuple[Job, JobAttempt]:
    """Assign a queued job to an eligible worker and create an initial attempt record.

    ``lease_expires_at`` is on the database clock. ``delivered_at`` stays unset: the
    consumer that sends the dispatch to the worker stamps it afterwards, which is what
    makes a lost one count against the job (``dispatch_failures``).

    The outbox row, written in this transaction, names the worker, dispatch and lease
    so the publisher can route it. They are not added to the job event, which an API
    client reads.
    """
    _require_transaction(session)
    job = session.scalar(
        select(Job)
        .where(Job.tenant_id == tenant_id, Job.id == job_id)
        .with_for_update()
    )
    if job is None:
        raise JobNotFoundError("The job was not found.")

    transition = dispatch_transition(job.status)
    # A shared lock waits out a disable without serializing dispatches of a workflow.
    _require_workflow_enabled(session, tenant_id=tenant_id, job=job, shared=True)
    new_attempt_number = job.attempt_count + 1

    attempt = JobAttempt(
        tenant_id=tenant_id,
        job_id=job.id,
        attempt_number=new_attempt_number,
        worker_id=worker_id,
        dispatch_id=dispatch_id,
        lease_id=lease_id,
        status="DISPATCHED",
        lease_expires_at=lease_expires_at,
        delivered_at=delivered_at,
    )
    session.add(attempt)
    session.flush()

    _apply_transition(
        session,
        job,
        transition=transition,
        expected_version=job.version,
        values={
            "assigned_worker_id": worker_id,
            "current_lease_id": lease_id,
            "attempt_count": new_attempt_number,
        },
        attempt_id=attempt.id,
        outbox_extra={
            "worker_id": str(worker_id),
            "dispatch_id": str(dispatch_id),
            "lease_id": str(lease_id),
        },
    )
    return job, attempt


NOT_DISPATCHABLE_CODE = "JOB_NOT_DISPATCHABLE"
# The reason on an attempt the server itself put back: it had granted the run and
# then could not give it its session.
SESSION_NOT_GIVEN = "The server could not give the run its browser session."


def fail_undispatchable(session: Session, *, job: Job) -> None:
    """Fail a queued job that could never be sent to a worker.

    Its settings are not supported, or its input does not fit in one protocol
    message. It has no attempt, so the event carries the code instead. The same
    transition is used for a job dispatched and lost too many times (D8).
    """
    _require_transaction(session)
    _apply_transition(
        session,
        job,
        transition=exhaust_transition(job.status),
        expected_version=job.version,
        values={"finished_at": database_now(session), "available_at": None},
        source="scheduler",
        event_extra={"error_code": NOT_DISPATCHABLE_CODE},
    )


class SessionUnavailableError(JobDomainError):
    """The job's session is revoked, expired or waits for a reset."""

    code = ERROR_SESSION_UNAVAILABLE


def fail_unusable_session(session: Session, *, job: Job) -> None:
    """Fail a queued job whose session no run may be given.

    The caller holds the job row. It has no attempt, so the event carries the code.
    """
    _require_transaction(session)
    _apply_transition(
        session,
        job,
        transition=exhaust_transition(job.status),
        expected_version=job.version,
        values={"finished_at": database_now(session), "available_at": None},
        source="scheduler",
        event_extra={"error_code": ERROR_SESSION_UNAVAILABLE},
    )


def session_refusal(
    session: Session, browser_session: BrowserSession, now: datetime
) -> SessionRefusal | None:
    """Why no new run may be given the session, or None.

    As ``unusable_reason``, but a session with a run under way is not idle: a job that
    waits for it must not be turned away because the run began long ago.
    """
    reason = unusable_reason(browser_session, now)
    if reason != "expired" or browser_session.status != "available":
        return reason
    ends = browser_session.expires_at
    if ends is not None and now >= ends:
        return reason
    if active_lease(session, browser_session.tenant_id, browser_session.id) is None:
        return reason
    return None if browser_session.restore_failed_at is None else "restore_failed"


def _attempt_may_use(
    session: Session, browser_session: BrowserSession, attempt: JobAttempt, now: datetime
) -> bool:
    """Whether the dispatched attempt may still be given the session's state.

    Asked with the session row held. Idle time does not count against its holder.
    """
    lease = lease_of_attempt(session, attempt.tenant_id, attempt.job_id, attempt.id)
    ends = browser_session.expires_at
    return (
        lease is not None
        and lease.status == "active"
        and lease.session_id == browser_session.id
        and browser_session.status == "available"
        and browser_session.restore_failed_at is None
        and (ends is None or now < ends)
    )


def _flag_failed_restore(
    session: Session, job: Job, attempt: JobAttempt, *, lost: bool = False
) -> None:
    """Flag the session of a granted run that could not open or read the state.

    Not after a reset: the state that could not be read is then already gone. A run
    that was ``lost`` reports late, when another may have saved a state since: it
    flags only if the state it was given is still the session's, which cannot be
    told once its upload row has been cleaned away.
    """
    if job.session_id is None:
        return
    browser_session = lock_session(session, job.tenant_id, job.session_id)
    if browser_session is None:
        return
    generation = session.scalar(
        select(SessionSnapshot.generation)
        .where(
            SessionSnapshot.tenant_id == job.tenant_id,
            SessionSnapshot.session_id == browser_session.id,
            SessionSnapshot.attempt_id == attempt.id,
        )
        .limit(1)
    )
    if generation is not None and generation != browser_session.generation:
        return
    if lost:
        lease = lease_of_attempt(session, job.tenant_id, job.id, attempt.id)
        version = browser_session.storage_version
        if (
            generation is None
            or lease is None
            or lease.base_version != (None if version is None else int(version))
        ):
            return
    mark_restore_failed(session, job.tenant_id, browser_session.id)


def require_workflow_enabled(
    session: Session, *, tenant_id: UUID, job: Job
) -> None:
    """Hold the job's workflow and family rows shared, or raise if either is disabled."""
    _require_workflow_enabled(session, tenant_id=tenant_id, job=job, shared=True)


@dataclass(frozen=True, slots=True)
class GrantDecision:
    """The server's answer to ``job.accepted``."""

    granted: bool
    lease_expires_at: datetime | None
    # Whether the job itself changed, which is what the heartbeat limit looks at.
    changed: bool
    reason: str


def _refused(reason: str, *, changed: bool = False) -> GrantDecision:
    return GrantDecision(
        granted=False, lease_expires_at=None, changed=changed, reason=reason
    )


def _lock_job(session: Session, tenant_id: UUID, job_id: UUID) -> Job | None:
    return session.scalar(
        select(Job)
        .where(Job.tenant_id == tenant_id, Job.id == job_id)
        .with_for_update()
    )


def _lock_attempt(
    session: Session, tenant_id: UUID, job_id: UUID, dispatch_id: UUID
) -> JobAttempt | None:
    return session.scalar(
        select(JobAttempt)
        .where(
            JobAttempt.tenant_id == tenant_id,
            JobAttempt.job_id == job_id,
            JobAttempt.dispatch_id == dispatch_id,
        )
        .with_for_update()
    )


def _lock_lost_attempt(
    session: Session,
    job: Job,
    *,
    worker_id: UUID,
    dispatch_id: UUID,
    lease_id: UUID,
    execution_id: UUID | None = None,
) -> JobAttempt | None:
    """The attempt a late report is about, if it was declared lost and not yet told.

    The one exception to refusing a stale lease (ADR-0004, ADR-0009): the report
    must come from the attempt's own worker and name its dispatch, lease and
    execution, and it never changes the job. The job row is already locked.
    """
    attempt = _lock_attempt(session, job.tenant_id, job.id, dispatch_id)
    if (
        attempt is None
        or attempt.status != LOST_STATUS
        or attempt.worker_id != worker_id
        or attempt.lease_id != lease_id
        or (execution_id is not None and attempt.execution_id != execution_id)
    ):
        return None
    return attempt


def _record_late_report(
    session: Session,
    attempt: JobAttempt,
    *,
    status: str,
    finished_at: datetime,
    outcome_unknown: bool,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    """Put what really happened on a lost attempt. Its status leaving ``LOST`` is
    what makes a repeat of the report do nothing."""
    attempt.status = status
    attempt.finished_at = finished_at
    attempt.outcome_unknown = outcome_unknown
    attempt.error_code = error_code
    attempt.error_message = error_message
    # No status change and nothing from the worker: clients read the attempt.
    session.add(
        JobEvent(
            tenant_id=attempt.tenant_id,
            job_id=attempt.job_id,
            attempt_id=attempt.id,
            event_type="job.late_result",
            source="worker",
            payload={},
            created_at=_event_time(),
        )
    )
    session.flush()
    _log_after_commit(
        session,
        "a late report settled the lost run of job %s",
        event="job.late_result",
        tenant_id=attempt.tenant_id,
        job_id=attempt.job_id,
        attempt_id=attempt.id,
    )


def record_job_accepted(
    session: Session,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    credential_id: UUID,
    job_id: UUID,
    dispatch_id: UUID,
    lease_id: UUID,
    execution_id: UUID,
) -> GrantDecision:
    """Decide whether a worker that accepted a dispatch may run it.

    Granted only when the dispatch is still the job's current one, its lease has
    not run out, the job's deadline has not passed, its tenant is active, the worker
    is not disabled, the credential its connection was opened with still works, and
    the workflow is enabled. A job with a session also needs the attempt's lease of it,
    and a session that is not revoked, past its lifetime or waiting for a reset
    (ADR-0020). A grant makes the job ``RUNNING`` and renews the lease.
    A repeat of a granted accept gets the same answer, whatever ended since. A refusal
    changes nothing, except that a job with a cancel request, which provably never
    ran, is cancelled.
    Lock order is job, attempt, workflow, then session, as everywhere else.
    """
    _require_transaction(session)
    job = _lock_job(session, tenant_id, job_id)
    if (
        job is None
        or job.assigned_worker_id != worker_id
        or job.current_lease_id != lease_id
    ):
        return _refused("the dispatch is no longer current")
    attempt = _lock_attempt(session, tenant_id, job_id, dispatch_id)
    if attempt is None or attempt.lease_id != lease_id or attempt.worker_id != worker_id:
        return _refused("no attempt matches the dispatch")

    if (
        attempt.status == "RUNNING"
        and job.status == "RUNNING"
        and attempt.execution_id == execution_id
    ):
        # A repeat of an accept that was already granted: say so again.
        return GrantDecision(
            granted=True,
            lease_expires_at=attempt.lease_expires_at,
            changed=False,
            reason="repeat",
        )
    if attempt.status != "DISPATCHED" or job.status not in (
        JobState.DISPATCHED.value,
        JobState.CANCEL_REQUESTED.value,
    ):
        return _refused(f"the job is {job.status} and the attempt {attempt.status}")

    if job.status == JobState.CANCEL_REQUESTED.value:
        _cancel_unstarted(
            session, job, attempt, now=database_now(session), source="worker"
        )
        return _refused("cancellation was requested", changed=True)
    try:
        _require_workflow_enabled(session, tenant_id=tenant_id, job=job, shared=True)
    except WorkflowDisabledError:
        return _refused("the workflow is disabled")
    # Held until the commit, so that a reset or a revocation comes before or after.
    browser_session = (
        None
        if job.session_id is None
        else lock_session(session, tenant_id, job.session_id)
    )
    # After the last wait for a lock, so that a change committed meanwhile is seen,
    # and without locks of their own: whoever disables the worker or ends the
    # credential holds the worker row, which comes after the job (ADR-0008).
    if not _tenant_is_active(session, tenant_id):
        return _refused("the tenant is not active")
    if _worker_is_disabled(session, tenant_id, worker_id):
        return _refused("the worker is disabled")
    if not credential_works(
        session, tenant_id=tenant_id, worker_id=worker_id, credential_id=credential_id
    ):
        return _refused("the worker's credential has ended")

    # Every lock is held: no wait can be taken off the lease, or hide that it ran out.
    now = database_clock(session)
    if attempt.lease_expires_at is not None and attempt.lease_expires_at <= now:
        return _refused("the lease has run out")
    if job.deadline_at is not None and job.deadline_at <= now:
        return _refused("the job's deadline has passed")
    if job.session_id is not None and (
        browser_session is None
        or not _attempt_may_use(session, browser_session, attempt, now)
    ):
        return _refused("the session cannot be used")
    expires = now + lease_length()
    attempt.status = "RUNNING"
    attempt.execution_id = execution_id
    attempt.lease_expires_at = expires
    session.add(
        JobEvent(
            tenant_id=tenant_id,
            job_id=job.id,
            attempt_id=attempt.id,
            event_type="job.accepted",
            source="worker",
            payload={"execution_id": str(execution_id)},
            created_at=_event_time(),
        )
    )
    session.flush()  # so that the next event is later than this one
    _apply_transition(
        session,
        job,
        transition=start_transition(job.status),
        expected_version=job.version,
        values={"started_at": now, "dispatch_failures": 0},
        attempt_id=attempt.id,
    )
    return GrantDecision(
        granted=True, lease_expires_at=expires, changed=True, reason="granted"
    )


def record_job_rejected(
    session: Session,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    job_id: UUID,
    dispatch_id: UUID,
    lease_id: UUID,
    reason: str,
    session_not_given: bool = False,
) -> bool:
    """Return a declined job to the queue; False for a stale or repeated rejection.

    Also what a worker says when the grant never reached it: the attempt is then
    ``RUNNING`` but was never started. A job with a cancel request is cancelled
    instead, since it never ran. A refusal never counts against the job, except
    that with ``session_not_given`` (the server's own refusal of a grant) the job
    fails after ``MAX_DISPATCH_FAILURES`` of those in a row.
    """
    _require_transaction(session)
    job = _lock_job(session, tenant_id, job_id)
    if job is None:
        return False
    lost = _lock_lost_attempt(
        session, job, worker_id=worker_id, dispatch_id=dispatch_id, lease_id=lease_id
    )
    if lost is not None:
        if lost.started_at is not None:
            return False
        _record_late_report(
            session,
            lost,
            status="REJECTED",
            finished_at=database_now(session),
            outcome_unknown=False,
            error_code="DISPATCH_REJECTED",
            error_message=reason,
        )
        return True
    if (
        job.assigned_worker_id != worker_id
        or job.current_lease_id != lease_id
    ):
        return False
    attempt = _lock_attempt(session, tenant_id, job_id, dispatch_id)
    if attempt is None or attempt.lease_id != lease_id or attempt.worker_id != worker_id:
        return False
    never_ran = attempt.status == "DISPATCHED" or (
        attempt.status == "RUNNING" and attempt.started_at is None
    )
    if not never_ran:
        return False

    # Read with the rows held: a wait must not shorten the delay before another try.
    now = database_clock(session)
    if job.status == JobState.CANCEL_REQUESTED.value:
        _cancel_unstarted(session, job, attempt, now=now, source="worker")
        return True
    if job.status not in (JobState.DISPATCHED.value, JobState.RUNNING.value):
        return False
    _requeue(
        session,
        job,
        attempt,
        transition=reject_transition(job.status),
        attempt_status="REJECTED",
        error_code="DISPATCH_REJECTED",
        error_message=reason,
        now=now,
        source="worker",
        counts_against_job=False,
    )
    if session_not_given:
        _fail_if_session_never_given(session, job, attempt, now=now)
    return True


def _fail_if_session_never_given(
    session: Session, job: Job, attempt: JobAttempt, *, now: datetime
) -> None:
    """Fail the requeued job once its session could not be given too often in a row.

    Each grant resets ``dispatch_failures``, so the attempts are counted. The
    session is not flagged: its state may well be good.
    """
    latest = session.execute(
        select(JobAttempt.status, JobAttempt.error_code, JobAttempt.error_message)
        .where(JobAttempt.tenant_id == job.tenant_id, JobAttempt.job_id == job.id)
        .order_by(JobAttempt.attempt_number.desc())
        .limit(MAX_DISPATCH_FAILURES)
    ).all()
    refusal = ("REJECTED", "DISPATCH_REJECTED", SESSION_NOT_GIVEN)
    if len(latest) < MAX_DISPATCH_FAILURES or any(
        tuple(row) != refusal for row in latest
    ):
        return
    # Another code than the ones counted, so a retry by hand starts from nothing.
    attempt.error_code = ERROR_SESSION_UNAVAILABLE
    _apply_transition(
        session,
        job,
        transition=exhaust_transition(job.status),
        expected_version=job.version,
        values={"finished_at": now, "available_at": None},
        attempt_id=attempt.id,
        source="api",
        event_extra={"error_code": ERROR_SESSION_UNAVAILABLE},
    )


def record_job_progress(
    session: Session,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    job_id: UUID,
    execution_id: UUID,
    percent: int,
    message: str | None,
) -> None:
    """Add a progress event for the running execution; ignore anything else."""
    _require_transaction(session)
    attempt_id = session.scalar(
        select(JobAttempt.id)
        .join(
            Job,
            (Job.tenant_id == JobAttempt.tenant_id) & (Job.id == JobAttempt.job_id),
        )
        .where(
            Job.tenant_id == tenant_id,
            Job.id == job_id,
            Job.status == "RUNNING",
            Job.assigned_worker_id == worker_id,
            JobAttempt.worker_id == worker_id,
            JobAttempt.execution_id == execution_id,
        )
        # The job before the attempt, as everywhere else: the insert checks its
        # foreign keys in the other order and would deadlock with the loss pass.
        .with_for_update(read=True, key_share=True, of=Job)
    )
    if attempt_id is None:
        return
    session.add(
        JobEvent(
            tenant_id=tenant_id,
            job_id=job_id,
            attempt_id=attempt_id,
            event_type="job.progress",
            source="worker",
            payload={"percent": percent, "message": message},
        )
    )


def record_job_started(
    session: Session,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    job_id: UUID,
    dispatch_id: UUID,
    lease_id: UUID,
    execution_id: UUID,
    started_at: datetime,
) -> bool:
    """Note that the granted execution began; True the first time only.

    The grant already made the job ``RUNNING``. This only records when the worker
    began, and marks the attempt as one that can no longer be handed back. A
    dispatch made before leases were stored (``lease_expires_at`` null) was never
    granted: for that one, this still makes the job ``RUNNING``, as it used to.
    """
    _require_transaction(session)
    job = _lock_job(session, tenant_id, job_id)
    if job is None:
        raise JobNotFoundError("The job was not found.")
    if job.assigned_worker_id != worker_id or job.current_lease_id != lease_id:
        raise InvalidJobTransitionError("Worker or lease does not match assigned job.")
    attempt = _lock_attempt(session, tenant_id, job_id, dispatch_id)
    if attempt is None or attempt.lease_id != lease_id:
        raise InvalidJobTransitionError("No attempt matches this dispatch.")

    if (
        job.status == JobState.DISPATCHED.value
        and attempt.status == "DISPATCHED"
        and attempt.lease_expires_at is None
    ):
        attempt.status = "RUNNING"
        attempt.started_at = started_at
        attempt.execution_id = execution_id
        _apply_transition(
            session,
            job,
            transition=start_transition(job.status),
            expected_version=job.version,
            values={"started_at": started_at},
            attempt_id=attempt.id,
            source="worker",
        )
        return True
    if (
        job.status not in (JobState.RUNNING.value, JobState.CANCEL_REQUESTED.value)
        or attempt.status != "RUNNING"
        or attempt.execution_id != execution_id
    ):
        raise InvalidJobTransitionError("The execution was not granted.")
    if attempt.started_at is not None:
        return False
    attempt.started_at = started_at
    session.flush()
    return True


def _run_metrics(browser_launch_ms: int | None, **known: int) -> dict[str, Any]:
    """What the worker measured of a run. The exporter reads the launch (ADR-0011)."""
    if browser_launch_ms is None:
        return {**known}
    return {**known, "browser_launch_ms": browser_launch_ms}


def record_job_completed(
    session: Session,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    job_id: UUID,
    dispatch_id: UUID,
    lease_id: UUID,
    execution_id: UUID,
    started_at: datetime,
    finished_at: datetime,
    result: dict[str, Any],
    duration_ms: int,
    browser_launch_ms: int | None = None,
    session_state: SessionStateReport | None = None,
) -> Job:
    """Transition a running job to succeeded and record structured results.

    A cancel request that came first does not undo the work: the result is kept
    (ADR-0009). It must still come from a run that was granted.

    ``session_state`` counts only for a job with a session, and not in a report of a
    run that was declared lost, whose lease has ended (ADR-0020).
    """
    _require_transaction(session)
    job = _lock_job(session, tenant_id, job_id)
    if job is None:
        raise JobNotFoundError("The job was not found.")
    lost = _lock_lost_attempt(
        session,
        job,
        worker_id=worker_id,
        dispatch_id=dispatch_id,
        lease_id=lease_id,
        execution_id=execution_id,
    )
    if lost is not None:
        lost.started_at = lost.started_at or started_at
        lost.metrics = _run_metrics(browser_launch_ms, duration_ms=duration_ms)
        lost.result_payload = result
        _record_late_report(
            session,
            lost,
            status="SUCCEEDED",
            finished_at=finished_at,
            outcome_unknown=False,
        )
        return job
    if job.assigned_worker_id != worker_id or job.current_lease_id != lease_id:
        raise InvalidJobTransitionError("Worker or lease does not match assigned job.")

    transition = complete_transition(job.status)

    attempt = _lock_attempt(session, tenant_id, job_id, dispatch_id)
    if attempt is None or attempt.lease_id != lease_id:
        raise InvalidJobTransitionError("No attempt matches this dispatch.")
    if job.status == JobState.CANCEL_REQUESTED.value and attempt.status != "RUNNING":
        raise InvalidJobTransitionError("The execution was not granted.")
    attempt.status = "SUCCEEDED"
    attempt.started_at = attempt.started_at or started_at
    attempt.finished_at = finished_at
    attempt.execution_id = execution_id
    attempt.metrics = _run_metrics(browser_launch_ms, duration_ms=duration_ms)
    _attempt_ended(session, attempt)
    if job.session_id is not None:
        settle_completed_run(
            session,
            tenant_id=tenant_id,
            job_id=job_id,
            attempt_id=attempt.id,
            report=session_state,
        )

    _apply_transition(
        session,
        job,
        transition=transition,
        expected_version=job.version,
        values={
            "finished_at": finished_at,
            "result_payload": result,
            "current_lease_id": None,
        },
        attempt_id=attempt.id,
        source="worker",
    )
    return job


# Failures that can cut a run short, so that what its workflow had done by then is
# not known. A workflow that reports its own failure saw it through.
_INTERRUPTING_CODES = frozenset({"JOB_TIMEOUT", "WORKER_SHUTDOWN", "EXECUTION_ERROR"})


def _interrupted_unknown(error_code: str, workflow_started: bool | None) -> bool:
    """Only for a granted run. A report that does not say is taken to have begun."""
    return error_code in _INTERRUPTING_CODES and workflow_started is not False


def record_job_failed(
    session: Session,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    job_id: UUID,
    dispatch_id: UUID,
    lease_id: UUID,
    execution_id: UUID,
    started_at: datetime | None,
    finished_at: datetime,
    error_code: str,
    error_message: str,
    workflow_started: bool | None = None,
    browser_launch_ms: int | None = None,
) -> Job:
    """Transition an active job to failed upon execution error.

    With a cancel request pending, a run that was never granted is cancelled
    instead: it did nothing that could have failed (ADR-0009). A run of a version
    that is safe to repeat may leave the job waiting for a retry (ADR-0010).
    """
    _require_transaction(session)
    job = _lock_job(session, tenant_id, job_id)
    if job is None:
        raise JobNotFoundError("The job was not found.")
    timed_out = error_code == "JOB_TIMEOUT"
    lost = _lock_lost_attempt(
        session,
        job,
        worker_id=worker_id,
        dispatch_id=dispatch_id,
        lease_id=lease_id,
        execution_id=execution_id,
    )
    if lost is not None:
        lost.started_at = lost.started_at or started_at
        lost.metrics = _run_metrics(browser_launch_ms)
        if error_code == ERROR_SESSION_RESTORE_FAILED:
            _flag_failed_restore(session, job, lost, lost=True)
        _record_late_report(
            session,
            lost,
            status="TIMED_OUT" if timed_out else "FAILED",
            finished_at=finished_at,
            outcome_unknown=_interrupted_unknown(error_code, workflow_started),
            error_code=error_code,
            error_message=error_message,
        )
        return job
    if job.assigned_worker_id != worker_id or job.current_lease_id != lease_id:
        raise InvalidJobTransitionError("Worker or lease does not match assigned job.")

    transition = (
        timeout_transition(job.status) if timed_out else fail_transition(job.status)
    )

    attempt = _lock_attempt(session, tenant_id, job_id, dispatch_id)
    if attempt is None or attempt.lease_id != lease_id:
        raise InvalidJobTransitionError("No attempt matches this dispatch.")
    if (
        job.status == JobState.CANCEL_REQUESTED.value
        and attempt.status == "DISPATCHED"
    ):
        logger.warning("job %s failed before its run was granted", job_id)
        _cancel_unstarted(
            session, job, attempt, now=database_now(session), source="worker"
        )
        return job
    # Only a granted run was given a state to restore.
    if error_code == ERROR_SESSION_RESTORE_FAILED and attempt.status == "RUNNING":
        _flag_failed_restore(session, job, attempt)
    # A run that was never granted did nothing, whatever cut it short.
    attempt.outcome_unknown = attempt.status == "RUNNING" and _interrupted_unknown(
        error_code, workflow_started
    )
    attempt.status = "TIMED_OUT" if timed_out else "FAILED"
    attempt.started_at = attempt.started_at or started_at
    attempt.finished_at = finished_at
    attempt.execution_id = execution_id
    attempt.error_code = error_code
    attempt.error_message = error_message
    attempt.metrics = _run_metrics(browser_launch_ms)
    _attempt_ended(session, attempt)

    delay = _automatic_retry_delay(session, job, error_code)
    if delay is not None:
        _schedule_retry(session, job, attempt, delay=delay, source="worker")
        return job
    _apply_transition(
        session,
        job,
        transition=transition,
        expected_version=job.version,
        values={
            "finished_at": finished_at,
            "current_lease_id": None,
        },
        attempt_id=attempt.id,
        source="worker",
    )
    return job


def record_job_cancelled(
    session: Session,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    job_id: UUID,
    dispatch_id: UUID,
    lease_id: UUID,
    execution_id: UUID,
    finished_at: datetime,
    workflow_started: bool,
    browser_launch_ms: int | None = None,
) -> Job:
    """Finish a cancel request: the worker stopped the run it was granted.

    A workflow that had begun may have been half way through something, so the
    attempt's outcome is then unknown (ADR-0009).
    """
    _require_transaction(session)
    job = _lock_job(session, tenant_id, job_id)
    if job is None:
        raise JobNotFoundError("The job was not found.")
    lost = _lock_lost_attempt(
        session,
        job,
        worker_id=worker_id,
        dispatch_id=dispatch_id,
        lease_id=lease_id,
        execution_id=execution_id,
    )
    if lost is not None:
        lost.metrics = _run_metrics(browser_launch_ms)
        _record_late_report(
            session,
            lost,
            status="CANCELLED",
            finished_at=finished_at,
            outcome_unknown=workflow_started,
            error_code=(
                "CANCELLED_DURING_RUN" if workflow_started else "CANCELLED_BEFORE_START"
            ),
            error_message=(
                "The worker reported late that it stopped the workflow. What it had "
                "already done is not known."
                if workflow_started
                else "The worker reported late that it stopped the run before the "
                "workflow started."
            ),
        )
        return job
    if job.assigned_worker_id != worker_id or job.current_lease_id != lease_id:
        raise InvalidJobTransitionError("Worker or lease does not match assigned job.")

    transition = cancel_stopped_transition(job.status)

    attempt = _lock_attempt(session, tenant_id, job_id, dispatch_id)
    if attempt is None or attempt.lease_id != lease_id:
        raise InvalidJobTransitionError("No attempt matches this dispatch.")
    if attempt.status != "RUNNING" or attempt.execution_id != execution_id:
        raise InvalidJobTransitionError("The execution was not granted.")
    attempt.status = "CANCELLED"
    attempt.finished_at = finished_at
    attempt.outcome_unknown = workflow_started
    attempt.metrics = _run_metrics(browser_launch_ms)
    if workflow_started:
        attempt.error_code = "CANCELLED_DURING_RUN"
        attempt.error_message = (
            "Cancellation was requested and the worker stopped the workflow. "
            "What it had already done is not known."
        )
    else:
        attempt.error_code = "CANCELLED_BEFORE_START"
        attempt.error_message = "Cancellation was requested before the workflow started."
    _attempt_ended(session, attempt)

    _apply_transition(
        session,
        job,
        transition=transition,
        expected_version=job.version,
        values={"finished_at": finished_at, "current_lease_id": None},
        attempt_id=attempt.id,
        source="worker",
    )
    return job


def find_expired_dispatches(
    session: Session,
    *,
    limit: int = 100,
    after: tuple[datetime, UUID] | None = None,
) -> list[tuple[UUID, UUID, UUID, datetime]]:
    """``(tenant_id, job_id, attempt_id, lease_expires_at)`` of lapsed dispatches.

    With ``find_lost_runs``, a query that reads across tenants: the process that
    expires dispatches serves all of them. Reads only; ``expire_dispatch`` does the locking. Pages by
    ``(lease_expires_at, id)``: pass the last row's pair as ``after`` to continue.
    An attempt with no lease is never due (ADR-0007).
    """
    statement = select(
        JobAttempt.tenant_id,
        JobAttempt.job_id,
        JobAttempt.id,
        JobAttempt.lease_expires_at,
    ).where(
        JobAttempt.status == "DISPATCHED",
        JobAttempt.lease_expires_at <= func.now(),
    )
    if after is not None:
        statement = statement.where(
            or_(
                JobAttempt.lease_expires_at > after[0],
                and_(JobAttempt.lease_expires_at == after[0], JobAttempt.id > after[1]),
            )
        )
    rows = session.execute(
        statement.order_by(JobAttempt.lease_expires_at, JobAttempt.id).limit(limit)
    )
    return [(row[0], row[1], row[2], row[3]) for row in rows]


def expire_dispatch(
    session: Session, *, tenant_id: UUID, job_id: UUID, attempt_id: UUID
) -> bool:
    """Put back a dispatch that was never granted, once its lease has run out.

    A granted (``RUNNING``) attempt is left alone, whatever its lease (D7). Locks
    the job, then the attempt, and tests status and lease only after both are held.
    A grant that commits first makes the attempt ``RUNNING``, so the status recheck
    makes this do nothing; the lease test is defence in depth.
    """
    _require_transaction(session)
    job = _lock_job(session, tenant_id, job_id)
    if job is None:
        return False
    attempt = session.scalar(
        select(JobAttempt)
        .where(
            JobAttempt.tenant_id == tenant_id,
            JobAttempt.id == attempt_id,
            JobAttempt.status == "DISPATCHED",
            JobAttempt.lease_expires_at <= func.now(),
        )
        .with_for_update()
    )
    if attempt is None:
        return False
    # Not the time the lease was tested against: see record_job_rejected.
    now = database_clock(session)
    current = job.current_lease_id == attempt.lease_id
    if current and job.status == JobState.CANCEL_REQUESTED.value:
        _cancel_unstarted(session, job, attempt, now=now, source="api")
        return True
    if current and job.status == JobState.DISPATCHED.value:
        _requeue(
            session,
            job,
            attempt,
            transition=expire_transition(job.status),
            attempt_status="EXPIRED",
            error_code="DISPATCH_EXPIRED",
            error_message="The worker did not accept the dispatch in time.",
            now=now,
            source="api",
            counts_against_job=attempt.delivered_at is not None,
        )
        return True
    # The job has moved on without this attempt: close the attempt, touch no job.
    logger.warning("closing attempt %s of job %s, which is not current", attempt.id, job_id)
    attempt.status = "EXPIRED"
    attempt.finished_at = now
    attempt.error_code = "DISPATCH_EXPIRED"
    attempt.error_message = "The dispatch was no longer current."
    _attempt_ended(session, attempt)
    return True


WORKER_LOST_CODE = "WORKER_LOST"
# The attempt status of a run whose worker went silent. A later report from that
# worker moves it to what really happened.
LOST_STATUS = "LOST"


def find_lost_runs(
    session: Session,
    *,
    limit: int = 100,
    after: tuple[datetime, UUID] | None = None,
) -> list[tuple[UUID, UUID, UUID, datetime]]:
    """``(tenant_id, job_id, attempt_id, lease_expires_at)`` of silent granted runs.

    Across all tenants, for the scheduler. Reads only; ``record_run_lost`` does the
    locking. Pages like ``find_expired_dispatches``. An attempt with no lease is
    never due (ADR-0007).
    """
    statement = select(
        JobAttempt.tenant_id,
        JobAttempt.job_id,
        JobAttempt.id,
        JobAttempt.lease_expires_at,
    ).where(
        JobAttempt.status == "RUNNING",
        JobAttempt.lease_expires_at <= func.now(),
    )
    if after is not None:
        statement = statement.where(
            or_(
                JobAttempt.lease_expires_at > after[0],
                and_(JobAttempt.lease_expires_at == after[0], JobAttempt.id > after[1]),
            )
        )
    rows = session.execute(
        statement.order_by(JobAttempt.lease_expires_at, JobAttempt.id).limit(limit)
    )
    return [(row[0], row[1], row[2], row[3]) for row in rows]


def record_run_lost(
    session: Session, *, tenant_id: UUID, job_id: UUID, attempt_id: UUID
) -> bool:
    """End one granted run whose lease has run out; False if it is no longer due.

    Locks the job, then the attempt, and tests status, lease and the liveness guard
    only after both are held: a renewal or a report that commits first wins. Neither
    the tenant's status nor the workflow's is asked: a silent run of a suspended
    tenant or a disabled workflow must end too.
    """
    _require_transaction(session)
    job = _lock_job(session, tenant_id, job_id)
    if job is None:
        return False
    attempt = session.scalar(
        select(JobAttempt)
        .where(
            JobAttempt.tenant_id == tenant_id,
            JobAttempt.id == attempt_id,
            JobAttempt.status == "RUNNING",
            JobAttempt.lease_expires_at <= func.now(),
        )
        .with_for_update()
    )
    if attempt is None or not an_api_has_been_alive(session):
        return False
    now = database_now(session)
    current = job.current_lease_id == attempt.lease_id and job.status in (
        JobState.RUNNING.value,
        JobState.CANCEL_REQUESTED.value,
    )
    attempt.status = LOST_STATUS
    attempt.finished_at = now
    attempt.error_code = WORKER_LOST_CODE
    attempt.error_message = (
        "The worker stopped renewing the job's lease. What the run had done is "
        "not known."
    )
    attempt.outcome_unknown = True
    session.flush()
    _attempt_ended(session, attempt)
    if not current:
        logger.warning(
            "closing attempt %s of job %s, which is not current", attempt.id, job_id
        )
        return True
    delay = _automatic_retry_delay(session, job, WORKER_LOST_CODE)
    if delay is not None:
        _schedule_retry(
            session,
            job,
            attempt,
            delay=delay,
            source="scheduler",
            event_extra={"error_code": WORKER_LOST_CODE},
        )
        return True
    transition = (
        cancel_stopped_transition(job.status)
        if job.status == JobState.CANCEL_REQUESTED.value
        else fail_transition(job.status)
    )
    _apply_transition(
        session,
        job,
        transition=transition,
        expected_version=job.version,
        values={"finished_at": now, "current_lease_id": None},
        attempt_id=attempt.id,
        source="scheduler",
        event_extra={"error_code": WORKER_LOST_CODE},
    )
    return True


def _automatic_retry_delay(
    session: Session, job: Job, error_code: str
) -> timedelta | None:
    """Whether the run that just failed is run again, and after how long.

    The job and attempt rows are held, and the failed attempt carries its new status.
    No family lock is taken (it comes before the job's in ADR-0008's order): whether
    the workflow is still enabled is asked when the retry is queued, and a version's
    ``retry_safe`` never changes, so it is read without one.
    """
    retry_safe = session.scalar(
        select(Workflow.retry_safe).where(
            Workflow.tenant_id == job.tenant_id, Workflow.id == job.workflow_id
        )
    )
    session.flush()
    # A dispatch that was put back or cancelled before it started was not a run.
    runs = session.scalar(
        select(func.count())
        .select_from(JobAttempt)
        .where(
            JobAttempt.tenant_id == job.tenant_id,
            JobAttempt.job_id == job.id,
            JobAttempt.status.not_in(REQUEUED_ATTEMPT_STATUSES),
            JobAttempt.error_code.is_distinct_from("CANCELLED_BEFORE_START"),
            _was_granted(),
        )
    )
    seconds = retry_delay(
        retry_safe=retry_safe is True,
        error_code=error_code,
        running=job.status == JobState.RUNNING.value,
        runs=runs or 0,
        max_attempts=job.max_attempts,
        retry_policy=job.retry_policy,
        seconds_left=seconds_until_deadline(session, job),
    )
    return None if seconds is None else timedelta(seconds=seconds)


def _was_granted() -> ColumnElement[bool]:
    """An attempt the server let run.

    Both ways of granting write this event with the attempt's id. A failure reported
    for a dispatch never granted leaves a FAILED or TIMED_OUT attempt without it.
    """
    return exists().where(
        JobEvent.tenant_id == JobAttempt.tenant_id,
        JobEvent.job_id == JobAttempt.job_id,
        JobEvent.attempt_id == JobAttempt.id,
        JobEvent.event_type == start_transition(JobState.DISPATCHED.value).event_type,
    )


def _schedule_retry(
    session: Session,
    job: Job,
    attempt: JobAttempt,
    *,
    delay: timedelta,
    source: str,
    event_extra: dict[str, str | int | None] | None = None,
) -> None:
    """Leave the job waiting. In the transaction that records the failed run."""
    _apply_transition(
        session,
        job,
        transition=schedule_retry_transition(job.status),
        expected_version=job.version,
        values={
            "assigned_worker_id": None,
            "current_lease_id": None,
            # The row locks are held: no wait is taken off the delay.
            "available_at": database_clock(session) + delay,
        },
        attempt_id=attempt.id,
        source=source,
        event_extra=event_extra,
    )


def find_due_retries(
    session: Session,
    *,
    limit: int = 100,
    after: tuple[datetime, UUID] | None = None,
) -> list[tuple[UUID, UUID, datetime]]:
    """``(tenant_id, job_id, available_at)`` of retries that may be queued now.

    Across all tenants, for the scheduler. Reads only; ``promote_retry`` does the
    locking and asks everything again. Retries of a disabled workflow or an inactive
    tenant are left out, so that they never fill a page. Pages by
    ``(available_at, id)``.
    """
    statement = (
        select(Job.tenant_id, Job.id, Job.available_at)
        .join(
            Workflow,
            (Workflow.tenant_id == Job.tenant_id) & (Workflow.id == Job.workflow_id),
        )
        .join(
            WorkflowFamily,
            (WorkflowFamily.tenant_id == Workflow.tenant_id)
            & (WorkflowFamily.id == Workflow.workflow_family_id),
        )
        .join(Tenant, Tenant.id == Job.tenant_id)
        .where(
            Job.status == "RETRY_PENDING",
            Job.available_at <= func.now(),
            _deadline_ahead(),
            Tenant.status == "active",
            Workflow.enabled.is_(True),
            WorkflowFamily.enabled.is_(True),
        )
    )
    if after is not None:
        statement = statement.where(
            or_(
                Job.available_at > after[0],
                and_(Job.available_at == after[0], Job.id > after[1]),
            )
        )
    rows = session.execute(statement.order_by(Job.available_at, Job.id).limit(limit))
    return [(row[0], row[1], cast(datetime, row[2])) for row in rows]


def promote_retry(session: Session, *, tenant_id: UUID, job_id: UUID) -> bool:
    """Queue one job whose retry delay has passed; False if it may not be.

    Lock order (ADR-0008): family advisory lock, job, workflow. A job someone else
    holds is skipped. One whose workflow or family is disabled, or whose tenant is
    not active, stays ``RETRY_PENDING``.
    """
    _require_transaction(session)
    family_id = session.scalar(
        select(Workflow.workflow_family_id)
        .join(
            Job,
            (Job.tenant_id == Workflow.tenant_id) & (Job.workflow_id == Workflow.id),
        )
        .where(Job.tenant_id == tenant_id, Job.id == job_id)
    )
    if family_id is None:
        return False
    lock_family_shared(session, family_id)
    job = session.scalar(
        select(Job)
        .where(
            Job.tenant_id == tenant_id,
            Job.id == job_id,
            Job.status == "RETRY_PENDING",
            Job.available_at <= func.now(),
            _deadline_ahead(),
        )
        .with_for_update(skip_locked=True)
    )
    if job is None or not _tenant_is_active(session, tenant_id):
        return False
    try:
        _require_workflow_enabled(session, tenant_id=tenant_id, job=job, shared=True)
    except WorkflowDisabledError:
        return False
    _apply_transition(
        session,
        job,
        transition=promote_retry_transition(job.status),
        expected_version=job.version,
        values={"available_at": None},
        source="scheduler",
    )
    return True


DEADLINE_PASSED_CODE = "DEADLINE_PASSED"
# The states in which a job has no run under way, so its deadline can end it.
_WAITING_STATES = ("QUEUED", "RETRY_PENDING", "DISPATCHED")


def _deadline_ahead() -> ColumnElement[bool]:
    """A job that may still be given a run."""
    return or_(Job.deadline_at.is_(None), Job.deadline_at > func.clock_timestamp())


def seconds_until_deadline(session: Session, job: Job) -> float | None:
    """What is left before the job's deadline, on the database clock."""
    if job.deadline_at is None:
        return None
    return (job.deadline_at - database_clock(session)).total_seconds()


def find_overdue_jobs(
    session: Session,
    *,
    limit: int = 100,
    after: tuple[datetime, UUID] | None = None,
) -> list[tuple[UUID, UUID, datetime]]:
    """``(tenant_id, job_id, deadline_at)`` of waiting jobs past their deadline.

    Across all tenants, for the scheduler, whatever the state of their tenant or
    workflow. Reads only; ``expire_deadline`` does the locking. A dispatch with no
    lease (made before leases were stored) is left out. Pages by
    ``(deadline_at, id)``.
    """
    leased = exists().where(
        JobAttempt.tenant_id == Job.tenant_id,
        JobAttempt.job_id == Job.id,
        JobAttempt.lease_id == Job.current_lease_id,
        JobAttempt.lease_expires_at.is_not(None),
    )
    statement = select(Job.tenant_id, Job.id, Job.deadline_at).where(
        Job.status.in_(_WAITING_STATES),
        Job.deadline_at <= func.now(),
        or_(Job.status != "DISPATCHED", leased),
    )
    if after is not None:
        statement = statement.where(
            or_(
                Job.deadline_at > after[0],
                and_(Job.deadline_at == after[0], Job.id > after[1]),
            )
        )
    rows = session.execute(statement.order_by(Job.deadline_at, Job.id).limit(limit))
    return [(row[0], row[1], cast(datetime, row[2])) for row in rows]


def expire_deadline(session: Session, *, tenant_id: UUID, job_id: UUID) -> bool:
    """End one waiting job whose deadline has passed; False if it is not due.

    Locks the job, then the attempt, and asks only after they are held: a grant that
    commits first makes the job ``RUNNING``, which is left alone (its time limit was
    shortened when it was dispatched), as is one being cancelled. Neither the
    tenant's status nor the workflow's is asked.
    """
    _require_transaction(session)
    job = _lock_job(session, tenant_id, job_id)
    if job is None or job.status not in _WAITING_STATES or job.deadline_at is None:
        return False
    attempt: JobAttempt | None = None
    if job.status == JobState.DISPATCHED.value:
        attempt = session.scalar(
            select(JobAttempt)
            .where(
                JobAttempt.tenant_id == tenant_id,
                JobAttempt.job_id == job_id,
                JobAttempt.lease_id == job.current_lease_id,
                JobAttempt.status == "DISPATCHED",
                JobAttempt.lease_expires_at.is_not(None),
            )
            .with_for_update()
        )
        if attempt is None:
            return False
    now = database_clock(session)
    if job.deadline_at > now:
        return False
    if attempt is not None:
        attempt.status = "EXPIRED"
        attempt.finished_at = now
        attempt.error_code = DEADLINE_PASSED_CODE
        attempt.error_message = "The job's deadline passed before the run started."
        session.flush()
        _attempt_ended(session, attempt)
    _apply_transition(
        session,
        job,
        transition=deadline_transition(job.status),
        expected_version=job.version,
        values={"finished_at": now, "available_at": None, "current_lease_id": None},
        attempt_id=None if attempt is None else attempt.id,
        source="scheduler",
        event_extra={"error_code": DEADLINE_PASSED_CODE},
    )
    return True


def _event_time() -> datetime:
    """The moment of the insert, not of the transaction.

    One transaction can now write two events, such as an accept and the start it
    grants. Both would get the transaction's time, and the timeline sorts equal
    times by random ID.
    """
    return cast(datetime, func.clock_timestamp())


def database_now(session: Session) -> datetime:
    """The database clock (D36): several hosts must agree on when a lease ends.

    This is when the transaction began, before any wait for a lock. A lease and a
    requeue delay are counted from ``database_clock`` instead.
    """
    now = session.scalar(select(func.now()))
    assert isinstance(now, datetime)
    return now


def database_clock(session: Session) -> datetime:
    """This moment on the database clock. Read it once the locks are held."""
    now = session.scalar(select(func.clock_timestamp()))
    assert isinstance(now, datetime)
    return now


def _tenant_is_active(session: Session, tenant_id: UUID) -> bool:
    return session.scalar(select(Tenant.status).where(Tenant.id == tenant_id)) == "active"


def _worker_is_disabled(session: Session, tenant_id: UUID, worker_id: UUID) -> bool:
    # Read without a lock: a heartbeat may hold the worker row while it waits for
    # an attempt row this transaction holds.
    return (
        session.scalar(
            select(Worker.status).where(
                Worker.tenant_id == tenant_id, Worker.id == worker_id
            )
        )
        == "DISABLED"
    )


def _requeue(
    session: Session,
    job: Job,
    attempt: JobAttempt,
    *,
    transition: StateTransition,
    attempt_status: str,
    error_code: str,
    error_message: str,
    now: datetime,
    source: str,
    counts_against_job: bool,
) -> None:
    """Close the attempt without a run and queue the job again, after a delay.

    The attempt stays in history, so its number is not reused. With
    ``counts_against_job`` the job's ``dispatch_failures`` goes up, and at
    ``MAX_DISPATCH_FAILURES`` the job fails instead of waiting for another try.
    """
    attempt.status = attempt_status
    attempt.finished_at = now
    attempt.error_code = error_code
    attempt.error_message = error_message
    session.flush()

    failures = job.dispatch_failures + (1 if counts_against_job else 0)
    exhausted = failures >= MAX_DISPATCH_FAILURES
    in_a_row = _consecutive_requeues(session, job)
    _apply_transition(
        session,
        job,
        transition=transition,
        expected_version=job.version,
        values={
            "assigned_worker_id": None,
            "current_lease_id": None,
            "started_at": None,  # a granted job that is rejected never ran
            "available_at": now + requeue_delay(in_a_row),
            "dispatch_failures": failures,
        },
        attempt_id=attempt.id,
        source=source,
    )
    if exhausted:
        attempt.error_code = "DISPATCH_EXHAUSTED"
        attempt.error_message = (
            f"The job was dispatched {failures} times and never accepted."
        )
        _apply_transition(
            session,
            job,
            transition=exhaust_transition(job.status),
            expected_version=job.version,
            values={"finished_at": now, "available_at": None},
            attempt_id=attempt.id,
            source=source,
            event_extra={
                "error_code": "DISPATCH_EXHAUSTED",
                "dispatch_failures": failures,
            },
        )
    _attempt_ended(session, attempt)


def _consecutive_requeues(session: Session, job: Job) -> int:
    """How many of the job's latest attempts in a row were put back unrun."""
    statuses = session.scalars(
        select(JobAttempt.status)
        .where(JobAttempt.tenant_id == job.tenant_id, JobAttempt.job_id == job.id)
        .order_by(JobAttempt.attempt_number.desc())
        .limit(8)
    )
    count = 0
    for status in statuses:
        if status not in REQUEUED_ATTEMPT_STATUSES:
            break
        count += 1
    return count


def _cancel_unstarted(
    session: Session,
    job: Job,
    attempt: JobAttempt,
    *,
    now: datetime,
    source: str,
) -> None:
    """A cancel was requested and the worker never ran the job: it is cancelled."""
    attempt.status = "CANCELLED"
    attempt.finished_at = now
    attempt.error_code = "CANCELLED_BEFORE_START"
    attempt.error_message = "Cancellation was requested before the job started."
    session.flush()
    _attempt_ended(session, attempt)
    _apply_transition(
        session,
        job,
        transition=cancel_unstarted_transition(job.status),
        expected_version=job.version,
        values={"current_lease_id": None, "started_at": None},
        attempt_id=attempt.id,
        source=source,
    )


def cancel_job(
    session: Session,
    *,
    tenant_id: UUID,
    job_id: UUID,
    expected_version: int,
) -> Job:
    """Cancel a job or durably request cancellation using compare-and-swap.

    The outbox row of a request names the worker, dispatch and lease, so that the
    publisher can route it to the worker that holds the job.
    """
    _require_transaction(session)
    job = _get_job(session, tenant_id=tenant_id, job_id=job_id)
    _require_version(job, expected_version)
    transition = cancellation_transition(job.status)
    if transition is None:
        return job

    _apply_transition(
        session,
        job,
        transition=transition,
        expected_version=expected_version,
        outbox_extra=_current_run_ids(session, job),
    )
    return job


def _current_run_ids(session: Session, job: Job) -> dict[str, str] | None:
    """The worker, dispatch and lease that hold the job, or None if nothing does.

    Read without a lock: the job's version changes whenever its lease does, and the
    compare-and-swap that follows tests the version these were read under.
    """
    if job.assigned_worker_id is None or job.current_lease_id is None:
        return None
    dispatch_id = session.scalar(
        select(JobAttempt.dispatch_id).where(
            JobAttempt.tenant_id == job.tenant_id,
            JobAttempt.job_id == job.id,
            JobAttempt.lease_id == job.current_lease_id,
        )
    )
    if dispatch_id is None:
        return None
    return {
        "worker_id": str(job.assigned_worker_id),
        "dispatch_id": str(dispatch_id),
        "lease_id": str(job.current_lease_id),
    }


def retry_failed_job(
    session: Session,
    *,
    tenant_id: UUID,
    job_id: UUID,
    expected_version: int,
    confirm_unknown_outcome: bool = False,
) -> Job:
    """Requeue a failed or timed-out job once per current version, keeping history.

    If its work may already have been done, running it again may do it twice, so the
    caller has to say so: a run that was declared lost finished after all, what the
    last run did is not known, or its workflow ran and the version is not
    ``retry_safe``.
    """
    _require_transaction(session)
    job = _get_job(session, tenant_id=tenant_id, job_id=job_id)
    _require_version(job, expected_version)
    # Lock order (ADR-0008): family advisory lock, job, workflow. The family is found
    # first without a lock, the job is then read again under its own lock.
    family_id = session.scalar(
        select(Workflow.workflow_family_id).where(
            Workflow.tenant_id == tenant_id, Workflow.id == job.workflow_id
        )
    )
    if family_id is not None:
        lock_family_shared(session, family_id)
    if _lock_job(session, tenant_id, job_id) is None:  # deleted since (retention.py)
        raise JobNotFoundError("The job was not found.")
    session.refresh(job)
    _require_version(job, expected_version)
    transition = manual_retry_transition(job.status)
    _require_workflow_enabled(session, tenant_id=tenant_id, job=job, shared=True)
    _require_usable_session(session, job)
    # The requeued job would be ended again at once, confirmed or not.
    left = seconds_until_deadline(session, job)
    if left is not None and left <= 0:
        raise DeadlinePassedError("The job's deadline has passed.")
    # Under the job lock, which a late report also takes before it settles this.
    if not confirm_unknown_outcome and (
        _a_run_succeeded(session, job) or _last_run_may_have_acted(session, job)
    ):
        raise OutcomeUnknownError("The job's work may already have been done.")

    new_max_attempts = job.max_attempts + 1
    if new_max_attempts > 2_147_483_647:
        raise RetryLimitExceededError("The job has reached the maximum retry limit.")

    _apply_transition(
        session,
        job,
        transition=transition,
        expected_version=expected_version,
        values={
            "max_attempts": new_max_attempts,
            "finished_at": None,
            "available_at": None,
            "dispatch_failures": 0,
        },
    )
    return job


def _require_usable_session(session: Session, job: Job) -> None:
    """For a retry. Read without a lock: the scheduler and the grant ask again."""
    if job.session_id is None:
        return
    browser_session = session.scalar(
        select(BrowserSession)
        .where(
            BrowserSession.tenant_id == job.tenant_id,
            BrowserSession.id == job.session_id,
        )
        .execution_options(populate_existing=True)
    )
    if (
        browser_session is None
        or session_refusal(session, browser_session, database_clock(session))
        is not None
    ):
        raise SessionUnavailableError("The job's session cannot be used.")


def _a_run_succeeded(session: Session, job: Job) -> bool:
    """For a job that failed: true only if a lost run reported success afterwards.

    Any such run counts, not only the latest: what it did stays done.
    """
    found = session.scalar(
        select(JobAttempt.id)
        .where(
            JobAttempt.tenant_id == job.tenant_id,
            JobAttempt.job_id == job.id,
            JobAttempt.status == "SUCCEEDED",
            _was_granted(),
        )
        .limit(1)
    )
    return found is not None


# Failures of a workflow that ran: what it did to a website by then stays done.
_ACTED_CODES = frozenset(
    {"WORKFLOW_ERROR", "RESULT_TOO_LARGE", "RESULT_NOT_SERIALIZABLE"}
)


def _last_run_may_have_acted(session: Session, job: Job) -> bool:
    """Of the latest granted attempt that was not put back unrun (rejected)."""
    last = session.execute(
        select(JobAttempt.outcome_unknown, JobAttempt.error_code)
        .where(
            JobAttempt.tenant_id == job.tenant_id,
            JobAttempt.job_id == job.id,
            JobAttempt.status.not_in(REQUEUED_ATTEMPT_STATUSES),
            _was_granted(),
        )
        .order_by(JobAttempt.attempt_number.desc())
        .limit(1)
    ).first()
    if last is None:
        return False
    if last.outcome_unknown:
        return True
    if last.error_code not in _ACTED_CODES:
        return False
    retry_safe = session.scalar(
        select(Workflow.retry_safe).where(
            Workflow.tenant_id == job.tenant_id, Workflow.id == job.workflow_id
        )
    )
    return retry_safe is not True


def _apply_transition(
    session: Session,
    job: Job,
    *,
    transition: StateTransition,
    expected_version: int,
    values: dict[str, object] | None = None,
    attempt_id: UUID | None = None,
    source: str = "api",
    event_extra: dict[str, str | int | None] | None = None,
    outbox_extra: dict[str, str] | None = None,
) -> None:
    new_version = expected_version + 1
    update_values: dict[str, object] = {
        "status": transition.to_state.value,
        "version": Job.version + 1,
        # The scheduler's note on a queued job is stale the moment the job moves.
        "scheduling_reason": None,
    }
    if transition.finish_job:
        update_values["finished_at"] = datetime.now(UTC)
    if values is not None:
        update_values.update(values)

    statement = (
        update(Job)
        .where(
            Job.tenant_id == job.tenant_id,
            Job.id == job.id,
            Job.version == expected_version,
            Job.status == transition.from_state.value,
        )
        .values(**update_values)
        .returning(Job.updated_at)
        .execution_options(synchronize_session=False)
    )
    updated_at = session.execute(statement).scalar_one_or_none()
    if updated_at is None:
        _raise_update_conflict(session, tenant_id=job.tenant_id, job_id=job.id)

    job.status = transition.to_state.value
    job.version = new_version
    job.scheduling_reason = None
    job.updated_at = updated_at
    if transition.finish_job:
        job.finished_at = update_values["finished_at"]  # type: ignore[assignment]
    if values is not None:
        for field, value in values.items():
            setattr(job, field, value)

    _append_event_and_outbox(
        session,
        job,
        event_type=transition.event_type,
        from_status=transition.from_state.value,
        to_status=transition.to_state.value,
        attempt_id=attempt_id,
        source=source,
        extra=event_extra,
        outbox_extra=outbox_extra,
    )


def _append_event_and_outbox(
    session: Session,
    job: Job,
    *,
    event_type: str,
    from_status: str | None,
    to_status: str,
    attempt_id: UUID | None = None,
    source: str = "api",
    extra: dict[str, str | int | None] | None = None,
    outbox_extra: dict[str, str] | None = None,
) -> None:
    payload: dict[str, str | int | None] = {
        "from_status": from_status,
        "to_status": to_status,
        "version": job.version,
        **(extra or {}),
    }
    session.add(
        JobEvent(
            tenant_id=job.tenant_id,
            job_id=job.id,
            attempt_id=attempt_id,
            event_type=event_type,
            source=source,
            payload=payload,
            created_at=_event_time(),
        )
    )
    outbox_payload = {
        "tenant_id": str(job.tenant_id),
        "job_id": str(job.id),
        **payload,
        **(outbox_extra or {}),
    }
    session.add(
        OutboxEvent(
            aggregate_type="job",
            aggregate_id=job.id,
            event_type=event_type,
            payload=outbox_payload,
            status="pending",
        )
    )
    session.flush()
    run = outbox_extra or {}
    _log_after_commit(
        session,
        f"job %s {from_status or 'created'} -> {to_status}",
        event=event_type,
        tenant_id=job.tenant_id,
        job_id=job.id,
        attempt_id=attempt_id,
        worker_id=run.get("worker_id"),
        dispatch_id=run.get("dispatch_id"),
        from_status=from_status,
        to_status=to_status,
        version=job.version,
        error_code=payload.get("error_code"),
    )


def _log_after_commit(session: Session, message: str, **fields: object) -> None:
    """Log one change to a job, once it is committed.

    ``message`` has one place, for the job's ID. Every value is copied here: reading
    an ORM attribute after the commit could start a query.
    """
    known = current_log_context()
    known.update(_run_ids(session, fields.get("attempt_id")))
    known.update({name: value for name, value in fields.items() if value is not None})
    run_after_commit(
        session, lambda: logger.info(message, known["job_id"], extra=known)
    )


def _run_ids(session: Session, attempt_id: object) -> dict[str, object]:
    """Whose run it is, from the attempt this session already holds. No query."""
    if attempt_id is None:
        return {}
    attempt = session.identity_map.get(identity_key(JobAttempt, attempt_id))
    loaded = {} if attempt is None else vars(attempt)
    return {
        name: loaded[name]
        for name in ("worker_id", "dispatch_id", "execution_id")
        if loaded.get(name) is not None
    }


def _attempt_ended(session: Session, attempt: JobAttempt) -> None:
    """What every end of an attempt brings with it: its session lease and its span.

    Called once wherever an attempt ends, after its status is set, and before any
    tenant, pool or worker row is locked (``end_lease`` locks the session row). Not for
    a late report: the lost run has been through here. A success is left to
    ``settle_completed_run``, which may hold the lease until the upload is checked.

    The span runs from the placement to now, once this has committed. Its end is on the
    database clock, as the start is; the attempt's own ``finished_at`` can be on the
    worker's.
    """
    if attempt.status != "SUCCEEDED":
        end_lease(
            session,
            tenant_id=attempt.tenant_id,
            job_id=attempt.job_id,
            attempt_id=attempt.id,
            outcome=(
                LeaseOutcome.LOST
                if attempt.status == LOST_STATUS
                else LeaseOutcome.RUN_FAILED
            ),
        )
    if not is_traced(attempt.job_id):
        return
    run_after_commit(
        session,
        partial(
            record_span,
            "job.attempt",
            attempt.job_id,
            started=attempt.created_at,
            ended=database_clock(session),
            dispatch_id=attempt.dispatch_id,
            failed=attempt.status not in ("SUCCEEDED", "CANCELLED"),
            tenant_id=attempt.tenant_id,
            attempt_id=attempt.id,
            attempt_number=attempt.attempt_number,
            attempt_status=attempt.status,
            worker_id=attempt.worker_id,
            execution_id=attempt.execution_id,
            outcome_unknown=attempt.outcome_unknown,
            error_code=attempt.error_code,
        ),
    )


def _get_job(session: Session, *, tenant_id: UUID, job_id: UUID) -> Job:
    job = session.scalar(
        select(Job).where(Job.tenant_id == tenant_id, Job.id == job_id)
    )
    if job is None:
        raise JobNotFoundError("The job was not found.")
    return job


def _require_version(job: Job, expected_version: int) -> None:
    if expected_version < 1 or job.version != expected_version:
        raise JobVersionConflictError("The job has changed since it was read.")


def _raise_update_conflict(
    session: Session, *, tenant_id: UUID, job_id: UUID
) -> NoReturn:
    exists = session.scalar(
        select(Job.id).where(Job.tenant_id == tenant_id, Job.id == job_id)
    )
    if exists is None:
        raise JobNotFoundError("The job was not found.")
    raise JobVersionConflictError("The job has changed since it was read.")


def _require_workflow_enabled(
    session: Session, *, tenant_id: UUID, job: Job, shared: bool = False
) -> None:
    enabled = session.execute(
        select(Workflow.enabled, WorkflowFamily.enabled)
        .join(
            WorkflowFamily,
            (WorkflowFamily.tenant_id == Workflow.tenant_id)
            & (WorkflowFamily.id == Workflow.workflow_family_id),
        )
        .where(
            Workflow.tenant_id == tenant_id,
            Workflow.id == job.workflow_id,
        )
        .with_for_update(read=shared)
    ).one_or_none()
    if enabled is None or not all(enabled):
        raise WorkflowDisabledError("The job workflow is disabled.")


def _require_transaction(session: Session) -> None:
    if not session.in_transaction():
        raise RuntimeError("Job persistence operations require an active transaction.")
