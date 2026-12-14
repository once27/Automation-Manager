"""Transactional persistence operations for job state and event records."""

from datetime import UTC, datetime
from typing import Any, NoReturn
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from browserfleet_api.db.models import (
    Job,
    JobAttempt,
    JobEvent,
    OutboxEvent,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.jobs.state_machine import (
    InvalidJobTransitionError,
    JobNotFoundError,
    JobVersionConflictError,
    RetryLimitExceededError,
    StateTransition,
    WorkflowDisabledError,
    cancellation_transition,
    complete_transition,
    dispatch_transition,
    fail_transition,
    manual_retry_transition,
    reject_transition,
    start_transition,
    timeout_transition,
)


def create_queued_job(session: Session, job: Job) -> Job:
    """Stage a new queued job, its initial event, and its pending outbox row.

    The caller must wrap this operation in a transaction. No input, execution,
    result, or credential payload is copied into event or outbox records.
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
) -> tuple[Job, JobAttempt]:
    """Assign a queued job to an eligible worker and create an initial attempt record."""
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
    )
    return job, attempt


def record_job_accepted(
    session: Session,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    job_id: UUID,
    dispatch_id: UUID,
    lease_id: UUID,
    execution_id: UUID,
) -> bool:
    """Record worker acceptance and bind the execution ID to the attempt.

    True only the first time: a repeat is recorded too, but binds nothing new.
    """
    _require_transaction(session)
    job = session.scalar(
        select(Job)
        .where(Job.tenant_id == tenant_id, Job.id == job_id)
        .with_for_update()
    )
    if (
        job is None
        or job.assigned_worker_id != worker_id
        or job.current_lease_id != lease_id
    ):
        return False

    attempt = session.scalar(
        select(JobAttempt)
        .where(
            JobAttempt.tenant_id == tenant_id,
            JobAttempt.job_id == job_id,
            JobAttempt.dispatch_id == dispatch_id,
        )
        .with_for_update()
    )
    if attempt is None:
        return False
    first = attempt.execution_id is None
    attempt.execution_id = execution_id
    session.add(
        JobEvent(
            tenant_id=tenant_id,
            job_id=job.id,
            attempt_id=attempt.id,
            event_type="job.accepted",
            source="worker",
            payload={"execution_id": str(execution_id)},
        )
    )
    session.flush()
    return first


def record_job_rejected(
    session: Session,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    job_id: UUID,
    dispatch_id: UUID,
    lease_id: UUID,
    reason: str,
) -> bool:
    """Return a declined job to the queue; False for a stale or repeated rejection."""
    _require_transaction(session)
    job = session.scalar(
        select(Job)
        .where(Job.tenant_id == tenant_id, Job.id == job_id)
        .with_for_update()
    )
    if (
        job is None
        or job.status != "DISPATCHED"
        or job.assigned_worker_id != worker_id
        or job.current_lease_id != lease_id
    ):
        return False

    attempt = session.scalar(
        select(JobAttempt)
        .where(
            JobAttempt.tenant_id == tenant_id,
            JobAttempt.job_id == job_id,
            JobAttempt.dispatch_id == dispatch_id,
        )
        .with_for_update()
    )
    if attempt is None:
        return False
    attempt.status = "REJECTED"
    attempt.finished_at = datetime.now(UTC)
    attempt.error_code = "DISPATCH_REJECTED"
    attempt.error_message = reason

    # The attempt stays in history, so its number is not reused.
    _apply_transition(
        session,
        job,
        transition=reject_transition(job.status),
        expected_version=job.version,
        values={"assigned_worker_id": None, "current_lease_id": None},
        attempt_id=attempt.id,
        source="worker",
    )
    session.flush()
    return True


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
) -> Job:
    """Transition a dispatched job to running state upon worker notification."""
    _require_transaction(session)
    job = session.scalar(
        select(Job)
        .where(Job.tenant_id == tenant_id, Job.id == job_id)
        .with_for_update()
    )
    if job is None:
        raise JobNotFoundError("The job was not found.")
    if job.assigned_worker_id != worker_id or job.current_lease_id != lease_id:
        raise InvalidJobTransitionError("Worker or lease does not match assigned job.")

    transition = start_transition(job.status)

    attempt = session.scalar(
        select(JobAttempt)
        .where(
            JobAttempt.tenant_id == tenant_id,
            JobAttempt.job_id == job_id,
            JobAttempt.dispatch_id == dispatch_id,
        )
        .with_for_update()
    )
    if attempt is None or attempt.lease_id != lease_id:
        raise InvalidJobTransitionError("No attempt matches this dispatch.")
    attempt.status = "RUNNING"
    attempt.started_at = started_at
    attempt.execution_id = execution_id

    _apply_transition(
        session,
        job,
        transition=transition,
        expected_version=job.version,
        values={"started_at": started_at},
        attempt_id=attempt.id,
        source="worker",
    )
    return job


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
) -> Job:
    """Transition a running job to succeeded and record structured results."""
    _require_transaction(session)
    job = session.scalar(
        select(Job)
        .where(Job.tenant_id == tenant_id, Job.id == job_id)
        .with_for_update()
    )
    if job is None:
        raise JobNotFoundError("The job was not found.")
    if job.assigned_worker_id != worker_id or job.current_lease_id != lease_id:
        raise InvalidJobTransitionError("Worker or lease does not match assigned job.")

    transition = complete_transition(job.status)

    attempt = session.scalar(
        select(JobAttempt)
        .where(
            JobAttempt.tenant_id == tenant_id,
            JobAttempt.job_id == job_id,
            JobAttempt.dispatch_id == dispatch_id,
        )
        .with_for_update()
    )
    if attempt is None or attempt.lease_id != lease_id:
        raise InvalidJobTransitionError("No attempt matches this dispatch.")
    attempt.status = "SUCCEEDED"
    attempt.finished_at = finished_at
    attempt.execution_id = execution_id
    attempt.metrics = {"duration_ms": duration_ms}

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
) -> Job:
    """Transition an active job to failed upon execution error."""
    _require_transaction(session)
    job = session.scalar(
        select(Job)
        .where(Job.tenant_id == tenant_id, Job.id == job_id)
        .with_for_update()
    )
    if job is None:
        raise JobNotFoundError("The job was not found.")
    if job.assigned_worker_id != worker_id or job.current_lease_id != lease_id:
        raise InvalidJobTransitionError("Worker or lease does not match assigned job.")

    timed_out = error_code == "JOB_TIMEOUT"
    transition = (
        timeout_transition(job.status) if timed_out else fail_transition(job.status)
    )

    attempt = session.scalar(
        select(JobAttempt)
        .where(
            JobAttempt.tenant_id == tenant_id,
            JobAttempt.job_id == job_id,
            JobAttempt.dispatch_id == dispatch_id,
        )
        .with_for_update()
    )
    if attempt is None or attempt.lease_id != lease_id:
        raise InvalidJobTransitionError("No attempt matches this dispatch.")
    attempt.status = "TIMED_OUT" if timed_out else "FAILED"
    attempt.finished_at = finished_at
    attempt.execution_id = execution_id
    attempt.error_code = error_code
    attempt.error_message = error_message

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


def cancel_job(
    session: Session,
    *,
    tenant_id: UUID,
    job_id: UUID,
    expected_version: int,
) -> Job:
    """Cancel a job or durably request cancellation using compare-and-swap."""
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
    )
    return job


def retry_failed_job(
    session: Session,
    *,
    tenant_id: UUID,
    job_id: UUID,
    expected_version: int,
) -> Job:
    """Requeue a failed job once per current version, preserving its history."""
    _require_transaction(session)
    job = _get_job(session, tenant_id=tenant_id, job_id=job_id)
    _require_version(job, expected_version)
    transition = manual_retry_transition(job.status)
    _require_workflow_enabled(session, tenant_id=tenant_id, job=job)

    new_max_attempts = job.max_attempts + 1
    if new_max_attempts > 2_147_483_647:
        raise RetryLimitExceededError("The job has reached the maximum retry limit.")

    _apply_transition(
        session,
        job,
        transition=transition,
        expected_version=expected_version,
        values={"max_attempts": new_max_attempts, "finished_at": None},
    )
    return job


def _apply_transition(
    session: Session,
    job: Job,
    *,
    transition: StateTransition,
    expected_version: int,
    values: dict[str, object] | None = None,
    attempt_id: UUID | None = None,
    source: str = "api",
) -> None:
    new_version = expected_version + 1
    update_values: dict[str, object] = {
        "status": transition.to_state.value,
        "version": Job.version + 1,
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
) -> None:
    payload: dict[str, str | int | None] = {
        "from_status": from_status,
        "to_status": to_status,
        "version": job.version,
    }
    session.add(
        JobEvent(
            tenant_id=job.tenant_id,
            job_id=job.id,
            attempt_id=attempt_id,
            event_type=event_type,
            source=source,
            payload=payload,
        )
    )
    outbox_payload = {
        "tenant_id": str(job.tenant_id),
        "job_id": str(job.id),
        **payload,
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
