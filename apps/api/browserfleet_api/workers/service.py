"""Transactional worker identity, registration, and heartbeat operations."""

import hashlib
import logging
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import case, exists, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql import ColumnElement

from browserfleet_api.artifacts.keys import artifact_object_key, screenshot_artifact_id
from browserfleet_api.artifacts.retention import new_artifact_expiry
from browserfleet_api.artifacts.storage import ArtifactStore
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import Actor, record
from browserfleet_api.db.models import (
    Artifact,
    Job,
    JobAttempt,
    OutboxEvent,
    Tenant,
    Worker,
    WorkerCredential,
)
from browserfleet_api.jobs.dispatch_message import declares_feature
from browserfleet_api.jobs.leases import renew_running_leases
from browserfleet_api.jobs.service import (
    LOST_STATUS,
    SESSION_NOT_GIVEN,
    GrantDecision,
    database_clock,
    record_job_accepted,
    record_job_cancelled,
    record_job_completed,
    record_job_failed,
    record_job_progress,
    record_job_rejected,
    record_job_started,
)
from browserfleet_api.jobs.state_machine import (
    InvalidJobTransitionError,
    JobNotFoundError,
    JobVersionConflictError,
)
from browserfleet_api.structured_logs import bind_log_context
from browserfleet_api.tracing import is_traced, record_span, span_of_step
from browserfleet_api.workers.protocol import (
    CANCEL_REQUESTED_REASON,
    FEATURE_JOB_CANCEL,
    LEASE_LOST_REASON,
    WORKER_DISABLED_REASON,
    HeartbeatPayload,
    JobAcceptedPayload,
    JobCancelledPayload,
    JobCancelPayload,
    JobCompletedPayload,
    JobFailedPayload,
    JobProgressPayload,
    JobRejectedPayload,
    JobStartedPayload,
    JobStepsPayload,
    RegistrationPayload,
)
from browserfleet_api.workers.usage import read_usage

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 15
WORKER_LEASE_DURATION_SECONDS = 60


class WorkerAuthenticationError(Exception):
    """The presented machine credential cannot establish a connection."""


class WorkerConnectionError(Exception):
    """A valid worker attempted an invalid connection state transition."""


@dataclass(frozen=True, slots=True)
class WorkerPrincipal:
    """Identity derived from a current worker credential, never from its payload."""

    tenant_id: UUID
    worker_id: UUID
    credential_id: UUID


@dataclass(frozen=True, slots=True)
class RegisteredWorker:
    """Server-issued current connection details for the worker client."""

    worker_id: UUID
    connection_id: UUID
    status: str


def _tenant_is_active() -> ColumnElement[bool]:
    """The rule API keys follow: only an active tenant's credentials work.

    A subquery rather than a join, so ``FOR UPDATE`` does not lock the tenant row
    that all of the tenant's workers share.
    """
    return exists().where(Tenant.id == Worker.tenant_id, Tenant.status == "active")


def authenticate_worker(
    session_factory: sessionmaker[Session], raw_credential: str
) -> WorkerPrincipal:
    """Verify one revocable worker credential and derive its tenant-bound identity."""
    if not raw_credential or len(raw_credential) > 4096:
        raise WorkerAuthenticationError
    now = datetime.now(UTC)
    secret_hash = hashlib.sha256(raw_credential.encode("utf-8")).hexdigest()
    of_this_worker = (Worker.tenant_id == WorkerCredential.tenant_id) & (
        Worker.id == WorkerCredential.worker_id
    )
    usable = (
        WorkerCredential.key_prefix == raw_credential[:16],
        WorkerCredential.secret_hash == secret_hash,
        WorkerCredential.revoked_at.is_(None),
        or_(WorkerCredential.expires_at.is_(None), WorkerCredential.expires_at > now),
        _tenant_is_active(),
    )
    with session_factory.begin() as session:
        # The worker row before the credential row, as in _active_credential_worker: the
        # other order deadlocks with a heartbeat on the worker's old socket (ADR-0008).
        # So the worker is found without a lock, and the credential is checked again
        # once the worker is held: it may have been revoked during the wait.
        worker_id = session.scalar(
            select(WorkerCredential.worker_id).join(Worker, of_this_worker).where(*usable)
        )
        if worker_id is None:
            raise WorkerAuthenticationError
        worker = session.scalar(
            select(Worker).where(Worker.id == worker_id).with_for_update()
        )
        credential = session.scalar(
            select(WorkerCredential)
            .join(Worker, of_this_worker)
            .where(WorkerCredential.worker_id == worker_id, *usable)
            .with_for_update(of=WorkerCredential)
        )
        if worker is None or credential is None or worker.status == "DISABLED":
            raise WorkerAuthenticationError
        credential.last_used_at = now
        return WorkerPrincipal(
            tenant_id=worker.tenant_id,
            worker_id=worker.id,
            credential_id=credential.id,
        )


def register_worker(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    payload: RegistrationPayload,
) -> RegisteredWorker:
    """Persist a fresh connection and currently reported capabilities atomically."""
    now = datetime.now(UTC)
    connection_id = uuid4()
    with session_factory.begin() as session:
        # NO KEY UPDATE: it renews attempt rows below, while a report being applied
        # holds one and waits for a key-share lock on this row (ADR-0007).
        worker = _active_credential_worker(
            session, principal, lock=True, now=now, no_key_update=True
        )
        _verify_provisioned_identity(worker, payload)
        # The database clock, on which the scheduler and the sweep judge the lease.
        # Read once the row is held: the wait for it must not shorten the lease.
        registered_at = database_clock(session)
        worker.capabilities = {
            **payload.capabilities,
            "features": sorted(set(payload.features)),
            "workflows": [
                {"name": ref.name, "version": ref.version} for ref in payload.workflows
            ],
        }
        worker.resource_capacity = payload.resources
        # From an earlier connection, perhaps long ago. The next heartbeat has a new one.
        worker.resource_usage = {}
        worker.worker_version = payload.worker_version
        worker.protocol_version = "v1"
        if worker.status != "DRAINING":
            worker.status = "ONLINE"
        worker.connection_id = connection_id
        worker.last_heartbeat_at = registered_at
        worker.lease_expires_at = registered_at + timedelta(
            seconds=WORKER_LEASE_DURATION_SECONDS
        )
        # Jobs the worker still runs keep their leases, in the transaction that
        # makes the worker eligible again (D43).
        renew_running_leases(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            execution_ids=payload.active_execution_ids,
        )
    return RegisteredWorker(
        worker_id=principal.worker_id,
        connection_id=connection_id,
        status=worker.status,
    )


def record_heartbeat(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    connection_id: UUID,
    payload: HeartbeatPayload,
) -> bool:
    """Extend the server-issued worker lease only for the current connection.

    Returns whether the usage readings were all usable. A bad one is dropped, and the
    heartbeat counts all the same.
    """
    now = datetime.now(UTC)
    usage, usage_readable = read_usage(payload.resource_usage)
    with session_factory.begin() as session:
        # NO KEY UPDATE, not UPDATE: see register_worker. Dispatch takes the same
        # lock, so it still waits for a heartbeat, and for a drain, which does not
        # share it.
        worker = _active_credential_worker(
            session, principal, lock=True, now=now, no_key_update=True
        )
        # The socket is closed on either refusal, and nothing else says why.
        if worker.connection_id != connection_id:
            logger.warning(
                "refused a heartbeat from worker %s on connection %s: "
                "its current connection is %s",
                principal.worker_id,
                connection_id,
                worker.connection_id,
            )
            raise WorkerConnectionError
        if payload.free_concurrency > worker.max_concurrency:
            logger.warning(
                "refused a heartbeat from worker %s: it reports %d free job slots "
                "and is provisioned for at most %d",
                principal.worker_id,
                payload.free_concurrency,
                worker.max_concurrency,
            )
            raise WorkerConnectionError
        # As in register_worker: the database clock, read once the row is held.
        received_at = database_clock(session)
        if worker.status != "DRAINING":
            worker.status = payload.status
        worker.resource_usage = usage
        worker.last_heartbeat_at = received_at
        worker.lease_expires_at = received_at + timedelta(
            seconds=WORKER_LEASE_DURATION_SECONDS
        )
        renew_running_leases(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            lease_ids=payload.active_lease_ids,
        )
    return usage_readable


def find_cancel_requests(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    *,
    lease_ids: Sequence[UUID] = (),
    execution_ids: Sequence[UUID] = (),
) -> list[JobCancelPayload]:
    """Which of the runs the worker says it holds have been asked to stop.

    The broker's message can be lost, and then nothing else would tell the worker.
    One read without row locks, in a transaction of its own: it waits for no report
    or scheduler, and takes no part in the lock order (ADR-0008).
    """
    if not lease_ids and not execution_ids:
        return []
    listed: list[ColumnElement[bool]] = []
    if lease_ids:
        listed.append(JobAttempt.lease_id.in_(lease_ids))
    if execution_ids:
        listed.append(JobAttempt.execution_id.in_(execution_ids))
    with session_factory() as session:
        rows = session.execute(
            select(JobAttempt.job_id, JobAttempt.dispatch_id, JobAttempt.lease_id)
            .join(
                Job,
                (Job.tenant_id == JobAttempt.tenant_id)
                & (Job.id == JobAttempt.job_id)
                & (Job.current_lease_id == JobAttempt.lease_id),
            )
            .where(
                JobAttempt.tenant_id == principal.tenant_id,
                JobAttempt.worker_id == principal.worker_id,
                JobAttempt.status.in_(("DISPATCHED", "RUNNING")),
                or_(*listed),
                Job.status == "CANCEL_REQUESTED",
            )
        ).all()
    return [
        JobCancelPayload(
            job_id=job_id,
            dispatch_id=dispatch_id,
            lease_id=lease_id,
            reason=CANCEL_REQUESTED_REASON,
        )
        for job_id, dispatch_id, lease_id in rows
    ]


def find_lost_runs_held(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    *,
    lease_ids: Sequence[UUID] = (),
    execution_ids: Sequence[UUID] = (),
) -> list[JobCancelPayload]:
    """Which of the runs the worker says it holds were declared lost: stop them.

    Each job has ended or is being retried, so what the worker does with that run now
    is wasted, and may
    run beside a retry. Read like ``find_cancel_requests``, without locks.
    """
    if not lease_ids and not execution_ids:
        return []
    listed: list[ColumnElement[bool]] = []
    if lease_ids:
        listed.append(JobAttempt.lease_id.in_(lease_ids))
    if execution_ids:
        listed.append(JobAttempt.execution_id.in_(execution_ids))
    with session_factory() as session:
        rows = session.execute(
            select(
                JobAttempt.job_id, JobAttempt.dispatch_id, JobAttempt.lease_id
            ).where(
                JobAttempt.tenant_id == principal.tenant_id,
                JobAttempt.worker_id == principal.worker_id,
                JobAttempt.status == LOST_STATUS,
                or_(*listed),
            )
        ).all()
    return [
        JobCancelPayload(
            job_id=job_id,
            dispatch_id=dispatch_id,
            lease_id=lease_id,
            reason=LEASE_LOST_REASON,
        )
        for job_id, dispatch_id, lease_id in rows
    ]


def find_runs_to_stop(
    session_factory: sessionmaker[Session],
    *,
    tenant_id: UUID,
    worker_id: UUID,
    reason: str = WORKER_DISABLED_REASON,
) -> list[JobCancelPayload]:
    """The granted runs a worker being cut off should stop, if it knows how."""
    with session_factory() as session:
        worker = session.scalar(
            select(Worker).where(Worker.tenant_id == tenant_id, Worker.id == worker_id)
        )
        # A worker that does not know the message would stop for good on it.
        if worker is None or not declares_feature(worker, FEATURE_JOB_CANCEL):
            return []
        rows = session.execute(
            select(JobAttempt.job_id, JobAttempt.dispatch_id, JobAttempt.lease_id)
            .join(
                Job,
                (Job.tenant_id == JobAttempt.tenant_id)
                & (Job.id == JobAttempt.job_id)
                & (Job.current_lease_id == JobAttempt.lease_id),
            )
            .where(
                JobAttempt.tenant_id == tenant_id,
                JobAttempt.worker_id == worker_id,
                JobAttempt.status == "RUNNING",
            )
        ).all()
    return [
        JobCancelPayload(
            job_id=job_id,
            dispatch_id=dispatch_id,
            lease_id=lease_id,
            reason=reason,
        )
        for job_id, dispatch_id, lease_id in rows
    ]


def mark_worker_draining(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    connection_id: UUID,
) -> None:
    """Persist an explicit drain acknowledgement for the current connection."""
    now = datetime.now(UTC)
    with session_factory.begin() as session:
        worker = _active_credential_worker(session, principal, lock=True, now=now)
        if worker.connection_id != connection_id:
            raise WorkerConnectionError
        worker.status = "DRAINING"


def disconnect_worker(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    connection_id: UUID,
) -> None:
    """Take only this connection offline; never clobber a newer reconnect."""
    with session_factory.begin() as session:
        worker = session.scalar(
            select(Worker)
            .where(
                Worker.tenant_id == principal.tenant_id,
                Worker.id == principal.worker_id,
                Worker.connection_id == connection_id,
            )
            .with_for_update()
        )
        if worker is None or worker.status == "DISABLED":
            return
        worker.connection_id = None
        # A drain is the operator's decision: only enable may end it.
        if worker.status == "DRAINING":
            worker.lease_expires_at = None
        else:
            worker.status = "OFFLINE"


def expire_worker_leases(session_factory: sessionmaker[Session]) -> int:
    """Mark workers with elapsed server-side leases offline and detach sockets.

    Judged on the database clock, on which the lease was written: API hosts need not
    agree on the time.
    """
    with session_factory.begin() as session:
        result = cast(
            CursorResult[Any],
            session.execute(
            update(Worker)
            .where(
                Worker.lease_expires_at.is_not(None),
                Worker.lease_expires_at <= func.now(),
                Worker.status.in_(("REGISTERING", "ONLINE", "BUSY", "DRAINING", "ERROR")),
            )
            .values(
                # A drain outlives the lease; clearing the lease stops a re-sweep.
                status=case((Worker.status == "DRAINING", "DRAINING"), else_="OFFLINE"),
                lease_expires_at=case(
                    (Worker.status == "DRAINING", None), else_=Worker.lease_expires_at
                ),
                connection_id=None,
            )
            ),
        )
        return result.rowcount


def set_worker_enabled(
    session_factory: sessionmaker[Session],
    *,
    tenant_id: UUID,
    worker_id: UUID,
    enabled: bool,
    actor: Actor,
) -> Worker:
    """Enable or disable one tenant-owned worker without trusting client tenancy.

    Recorded in the audit log even if it already was so: its connection is dropped.
    """
    now = datetime.now(UTC)
    with session_factory.begin() as session:
        worker = session.scalar(
            select(Worker)
            .where(Worker.tenant_id == tenant_id, Worker.id == worker_id)
            .with_for_update()
        )
        if worker is None:
            raise WorkerConnectionError
        previous = worker.status
        if enabled:
            worker.status = "OFFLINE"
            worker.disabled_at = None
        else:
            worker.status = "DISABLED"
            worker.disabled_at = now
        worker.connection_id = None
        worker.lease_expires_at = None
        if not enabled:
            # Written with the change, so the process that holds the socket hears
            # about it even when this one does not (D19). Enabling needs no message.
            append_worker_outbox(session, worker, "worker.disabled")
        record(
            session,
            actor,
            tenant_id=tenant_id,
            action=Action.WORKER_ENABLED if enabled else Action.WORKER_DISABLED,
            target_id=worker.id,
            previous_status=previous,
        )
        return worker


def request_worker_drain(
    session_factory: sessionmaker[Session],
    *,
    tenant_id: UUID,
    worker_id: UUID,
    actor: Actor,
) -> Worker:
    """Persist a drain request so it survives WebSocket reconnection."""
    with session_factory.begin() as session:
        worker = session.scalar(
            select(Worker)
            .where(Worker.tenant_id == tenant_id, Worker.id == worker_id)
            .with_for_update()
        )
        if worker is None or worker.status == "DISABLED":
            raise WorkerConnectionError
        previous = worker.status
        worker.status = "DRAINING"
        append_worker_outbox(session, worker, "worker.drain_requested")
        record(
            session,
            actor,
            tenant_id=tenant_id,
            action=Action.WORKER_DRAIN_REQUESTED,
            target_id=worker.id,
            previous_status=previous,
        )
        return worker


def append_worker_outbox(session: Session, worker: Worker, event_type: str) -> None:
    """Tell the API process that holds the worker's socket, once this has committed."""
    session.add(
        OutboxEvent(
            aggregate_type="worker",
            aggregate_id=worker.id,
            event_type=event_type,
            payload={"tenant_id": str(worker.tenant_id), "worker_id": str(worker.id)},
            status="pending",
        )
    )
    session.flush()


def _active_credential_worker(
    session: Session,
    principal: WorkerPrincipal,
    *,
    lock: bool,
    now: datetime,
    no_key_update: bool = False,
) -> Worker:
    statement = (
        select(Worker)
        .join(
            WorkerCredential,
            (WorkerCredential.tenant_id == Worker.tenant_id)
            & (WorkerCredential.worker_id == Worker.id),
        )
        .where(
            Worker.tenant_id == principal.tenant_id,
            Worker.id == principal.worker_id,
            WorkerCredential.id == principal.credential_id,
            WorkerCredential.revoked_at.is_(None),
            or_(WorkerCredential.expires_at.is_(None), WorkerCredential.expires_at > now),
            _tenant_is_active(),
        )
    )
    if lock:
        statement = statement.with_for_update(key_share=no_key_update)
    worker = session.scalar(statement)
    if worker is None or worker.status == "DISABLED":
        raise WorkerAuthenticationError
    return worker


def _verify_provisioned_identity(worker: Worker, payload: RegistrationPayload) -> None:
    if (
        worker.name != payload.worker_name
        or worker.platform != payload.platform
        or worker.environment != payload.environment
        or worker.hostname != payload.hostname
    ):
        raise WorkerConnectionError


def record_worker_job_accepted(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    payload: JobAcceptedPayload,
) -> GrantDecision:
    """Decide whether the worker may run the job it accepted."""
    with session_factory.begin() as session:
        decision = record_job_accepted(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            credential_id=principal.credential_id,
            job_id=payload.job_id,
            dispatch_id=payload.dispatch_id,
            lease_id=payload.lease_id,
            execution_id=payload.execution_id,
        )
    if not decision.granted:
        logger.info(
            "refused the run of job %s to worker %s: %s",
            payload.job_id,
            principal.worker_id,
            decision.reason,
        )
    return decision


def record_worker_job_rejected(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    payload: JobRejectedPayload,
) -> bool:
    """Requeue a job that the authenticated worker declined; False if ignored."""
    with session_factory.begin() as session:
        return record_job_rejected(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            job_id=payload.job_id,
            dispatch_id=payload.dispatch_id,
            lease_id=payload.lease_id,
            reason=payload.reason,
        )


def record_worker_session_not_given(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    payload: JobAcceptedPayload,
) -> bool:
    """Put back a granted run that the server cannot give its session."""
    with session_factory.begin() as session:
        return record_job_rejected(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            job_id=payload.job_id,
            dispatch_id=payload.dispatch_id,
            lease_id=payload.lease_id,
            reason=SESSION_NOT_GIVEN,
            session_not_given=True,
        )


def record_worker_job_progress(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    payload: JobProgressPayload,
) -> None:
    with session_factory.begin() as session:
        record_job_progress(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            job_id=payload.job_id,
            execution_id=payload.execution_id,
            percent=payload.percent,
            message=payload.message,
        )


def record_worker_job_steps(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    payload: JobStepsPayload,
) -> None:
    """Make a span of each step, if this worker holds the run. Stores nothing.

    The worker says only how long after its grant a step began and how long it took.
    The grant is on the database clock, as the attempt's span is, and no step is shown
    as going on after now.
    """
    if not is_traced(payload.job_id):
        return
    with session_factory() as session:
        run = session.execute(
            select(
                JobAttempt.id,
                JobAttempt.attempt_number,
                Job.started_at,
                func.clock_timestamp(),
            )
            .join(
                Job,
                (Job.tenant_id == JobAttempt.tenant_id)
                & (Job.id == JobAttempt.job_id)
                & (Job.current_lease_id == JobAttempt.lease_id),
            )
            .where(
                JobAttempt.tenant_id == principal.tenant_id,
                JobAttempt.worker_id == principal.worker_id,
                JobAttempt.job_id == payload.job_id,
                JobAttempt.dispatch_id == payload.dispatch_id,
                JobAttempt.lease_id == payload.lease_id,
                JobAttempt.execution_id == payload.execution_id,
                JobAttempt.status == "RUNNING",
                Job.started_at.is_not(None),
            )
        ).one_or_none()
    if run is None:
        logger.info(
            "ignored the steps of job %s: the worker does not hold that run",
            payload.job_id,
        )
        return
    attempt_id, attempt_number, granted_at, now = run
    longest = max(0, int((now - granted_at) / timedelta(milliseconds=1)))
    for step in payload.steps:
        start = min(step.start_ms, longest)
        end = min(step.start_ms + step.duration_ms, longest)
        record_span(
            span_of_step(step.name),
            payload.job_id,
            started=granted_at + timedelta(milliseconds=start),
            ended=granted_at + timedelta(milliseconds=end),
            dispatch_id=payload.dispatch_id,
            failed=not step.ok,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            attempt_id=attempt_id,
            attempt_number=attempt_number,
            execution_id=payload.execution_id,
            ok=step.ok,
        )


def record_worker_job_started(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    payload: JobStartedPayload,
) -> bool:
    """Note that a granted execution began; False if ignored or already noted."""
    with _ignoring_stale("job.started", payload.job_id), session_factory.begin() as session:
        return record_job_started(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            job_id=payload.job_id,
            dispatch_id=payload.dispatch_id,
            lease_id=payload.lease_id,
            execution_id=payload.execution_id,
            started_at=payload.started_at,
        )
    return False


def record_worker_job_completed(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    payload: JobCompletedPayload,
) -> bool:
    """Transition a job to succeeded upon worker completion; False if ignored."""
    with _ignoring_stale("job.completed", payload.job_id), session_factory.begin() as session:
        record_job_completed(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            job_id=payload.job_id,
            dispatch_id=payload.dispatch_id,
            lease_id=payload.lease_id,
            execution_id=payload.execution_id,
            started_at=payload.started_at,
            finished_at=payload.finished_at,
            result=payload.result,
            duration_ms=payload.duration_ms,
            browser_launch_ms=payload.browser_launch_ms,
            session_state=payload.session_state,
        )
        return True
    return False


def record_worker_job_failed(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    payload: JobFailedPayload,
) -> bool:
    """Transition a job to failed or timed out upon the report; False if ignored."""
    with _ignoring_stale("job.failed", payload.job_id), session_factory.begin() as session:
        record_job_failed(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            job_id=payload.job_id,
            dispatch_id=payload.dispatch_id,
            lease_id=payload.lease_id,
            execution_id=payload.execution_id,
            started_at=payload.started_at,
            finished_at=payload.finished_at,
            error_code=payload.error_code,
            error_message=payload.error_message,
            workflow_started=payload.workflow_started,
            browser_launch_ms=payload.browser_launch_ms,
        )
        return True
    return False


def record_worker_job_cancelled(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    payload: JobCancelledPayload,
) -> bool:
    """Finish a cancel request once the worker has stopped; False if ignored."""
    with _ignoring_stale("job.cancelled", payload.job_id), session_factory.begin() as session:
        record_job_cancelled(
            session,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            job_id=payload.job_id,
            dispatch_id=payload.dispatch_id,
            lease_id=payload.lease_id,
            execution_id=payload.execution_id,
            finished_at=payload.finished_at,
            workflow_started=payload.workflow_started,
            browser_launch_ms=payload.browser_launch_ms,
        )
        return True
    return False


@contextmanager
def _ignoring_stale(message_type: str, job_id: UUID) -> Generator[None]:
    """A late or repeated report changes nothing and keeps the connection."""
    try:
        yield
    except (InvalidJobTransitionError, JobNotFoundError, JobVersionConflictError) as error:
        logger.warning("ignored %s for job %s: %s", message_type, job_id, error)


def record_uploaded_screenshot(
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    store: ArtifactStore,
    *,
    job_id: UUID,
    dispatch_id: UUID,
    lease_id: UUID,
    artifact_ids: Sequence[UUID],
    checksums: Mapping[UUID, str | None] | None = None,
    declares_checksums: bool = False,
    stopping: Callable[[], bool] = lambda: False,
) -> None:
    """Record the upload this dispatch was offered, if it really arrived.

    ``checksums`` holds what the worker declared, by artifact. An upload that differs
    was damaged or replaced by someone else holding the link, so it is not recorded.
    An upload it says nothing about is recorded unchecked. That is logged here if the
    worker ``declares_checksums``; an older one got a warning when it connected.

    Call it only for an outcome report that was applied: that is what shows the
    report may add to the job. It reads storage, which can be slow, so it runs
    after the job's transaction and off the worker's socket, and holds no database
    connection while reading.
    """
    with session_factory() as session:
        attempt_id = session.scalar(
            select(JobAttempt.id).where(
                JobAttempt.tenant_id == principal.tenant_id,
                JobAttempt.worker_id == principal.worker_id,
                JobAttempt.job_id == job_id,
                JobAttempt.dispatch_id == dispatch_id,
                JobAttempt.lease_id == lease_id,
            )
        )
        if attempt_id is None:
            return
        # Also for the line of the caller, should this fail.
        bind_log_context(attempt_id=attempt_id)
        artifact_id = screenshot_artifact_id(attempt_id)
        if artifact_id not in artifact_ids:
            return
        # ``inspect`` writes the object, which must not change once it is recorded.
        if session.scalar(
            select(Artifact.id).where(
                Artifact.tenant_id == principal.tenant_id, Artifact.id == artifact_id
            )
        ):
            return
    key = artifact_object_key(
        tenant_id=principal.tenant_id,
        job_id=job_id,
        attempt_id=attempt_id,
        artifact_id=artifact_id,
    )
    stored = store.inspect(key)
    if stored is None or stopping():
        return
    if (
        checksums is not None
        and artifact_id in checksums
        and checksums[artifact_id] != stored.checksum
    ):
        # Not recorded, the upload and its copy are left to the clean-up.
        logger.warning(
            "the screenshot of job %s is not recorded: what was stored is not what "
            "the worker declared",
            job_id,
            extra={"event": "artifact.checksum_mismatch"},
        )
        return
    with session_factory.begin() as session:
        # The job before the attempt, as everywhere else: the insert checks its
        # foreign keys in the other order and would deadlock with a report.
        session.execute(
            select(Job.id)
            .where(Job.tenant_id == principal.tenant_id, Job.id == job_id)
            .with_for_update(read=True, key_share=True)
        )
        session.add(
            Artifact(
                id=artifact_id,
                tenant_id=principal.tenant_id,
                job_id=job_id,
                attempt_id=attempt_id,
                artifact_type="screenshot",
                object_key=key,
                bucket=stored.bucket,
                content_type="image/png",
                size_bytes=stored.size_bytes,
                checksum=stored.checksum,
                retention_until=new_artifact_expiry(session, principal.tenant_id),
            )
        )
    if declares_checksums and artifact_id not in (checksums or {}):
        # Not always the worker's doing: its result may have left no room for it, or
        # an API process that does not ask for checksums sent the job.
        logger.warning(
            "the screenshot of job %s is recorded unchecked: its report declares no "
            "checksum for it",
            job_id,
            extra={"event": "artifact.unchecked"},
        )
