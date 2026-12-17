"""The dispatch pass: place queued jobs on workers (ADR-0008).

One pass reads every schedulable worker once, scans the queue in order, and takes
locks only for a job that has a plausible worker. Each placement is its own
transaction, holding the locks in the order family advisory lock, job, workflow,
worker, and one worker only (a transaction that tried two could deadlock with another
scheduler trying them in the other order). Everything read before the locks is only
a filter: the job and the worker are read again under their locks.

Placing a job writes the attempt, the lease, the job event and the outbox row in
one transaction, through ``dispatch_queued_job``. Nothing is published here: the
publisher sends the outbox row after the commit (ADR-0006).
"""

import logging
import time
from dataclasses import dataclass, field, replace
from datetime import timedelta
from enum import Enum
from typing import Any
from uuid import UUID, uuid4

import psycopg.errors
from sqlalchemy import func, or_, select, text, tuple_, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.db.models import (
    Job,
    OutboxEvent,
    Tenant,
    Worker,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.jobs.dispatch_message import NotDispatchable, check_sendable
from browserfleet_api.jobs.leases import lease_length
from browserfleet_api.jobs.requirements import parse_requirements
from browserfleet_api.jobs.schemas import execution_spec
from browserfleet_api.jobs.service import (
    database_clock,
    dispatch_queued_job,
    fail_undispatchable,
    require_workflow_enabled,
)
from browserfleet_api.jobs.state_machine import WorkflowDisabledError
from browserfleet_api.scheduler.capacity import active_counts, count_active
from browserfleet_api.scheduler.eligibility import (
    NO_FREE_CAPACITY,
    REQUIREMENTS_UNSUPPORTED,
    WORKFLOW_DISABLED,
    JobNeeds,
    WorkerView,
    match_workers,
    view_of,
)
from browserfleet_api.workflow_locks import lock_family_shared

logger = logging.getLogger(__name__)

# Examined per pass. More than this many jobs that cannot be placed, at the head of
# the queue, delay the jobs behind them until fairness work (Phase 6).
CANDIDATE_LIMIT = 1000
# Placed per pass; a pass that placed this many is followed at once by another.
PLACE_LIMIT = 100
# The scheduler stops placing while a dispatch has waited this long to be published.
PAUSE_AFTER_SECONDS = 30.0
# A lock held longer than this by someone else skips the job for this pass.
LOCK_TIMEOUT = "5s"
# Consecutive jobs that raised before the pass is given up (the database is down).
MAX_CONSECUTIVE_ERRORS = 5
_SEEN_LIMIT = 10_000


class Outcome(Enum):
    PLACED = "placed"
    SKIPPED = "skipped"  # someone else has the job, or it changed: not this pass
    WORKER_FULL = "worker full"
    WORKER_UNFIT = "worker unfit"
    WORKFLOW_DISABLED = "workflow disabled"
    FAILED = "failed"  # the job could never be sent and was failed


@dataclass(frozen=True, slots=True)
class Candidate:
    job_id: UUID
    tenant_id: UUID
    family_id: UUID
    workflow_name: str
    workflow_version: str
    requirements: dict[str, Any]
    execution_config: dict[str, Any]
    timeout_seconds: int
    reason: str | None


@dataclass(slots=True)
class DispatchState:
    """What one scheduler process remembers between passes, to log things once."""

    paused: bool = False
    unsupported_logged: set[UUID] = field(default_factory=lambda: set[UUID]())
    # Jobs already found sendable while no worker could take them, pruned each pass
    # to the current candidates. A queued job's input and settings never change.
    sendable_checked: set[UUID] = field(default_factory=lambda: set[UUID]())


def _oldest_unsent_dispatch_seconds(session: Session) -> float | None:
    age = session.scalar(
        select(func.extract("epoch", func.now() - func.min(OutboxEvent.created_at)))
        .where(
            OutboxEvent.status == "pending",
            OutboxEvent.event_type == "job.dispatched",
        )
    )
    return None if age is None else float(age)


def _load_workers(session: Session) -> dict[UUID, list[WorkerView]]:
    rows = session.execute(
        select(Worker, Worker.lease_expires_at > func.now()).where(
            Worker.status.in_(("ONLINE", "BUSY")), Worker.connection_id.is_not(None)
        )
    ).all()
    counts = active_counts(session, worker_ids=[row[0].id for row in rows])
    by_tenant: dict[UUID, list[WorkerView]] = {}
    for worker, lease_valid in rows:
        view = view_of(
            worker, active=counts.get(worker.id, 0), lease_valid=bool(lease_valid)
        )
        by_tenant.setdefault(worker.tenant_id, []).append(view)
    return by_tenant


def _load_candidates(session: Session) -> list[Candidate]:
    rows = session.execute(
        select(
            Job.id,
            Job.tenant_id,
            Workflow.workflow_family_id,
            Workflow.name,
            Workflow.version,
            Job.requirements,
            Job.execution_config,
            Job.timeout_seconds,
            Job.scheduling_reason,
        )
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
            Job.status == "QUEUED",
            or_(Job.available_at.is_(None), Job.available_at <= func.now()),
            or_(Job.deadline_at.is_(None), Job.deadline_at > func.now()),
            Tenant.status == "active",
            Workflow.enabled.is_(True),
            WorkflowFamily.enabled.is_(True),
        )
        .order_by(Job.priority.desc(), Job.created_at, Job.id)
        .limit(CANDIDATE_LIMIT)
    ).all()
    return [Candidate(*row) for row in rows]


def _needs_of(candidate: Candidate) -> JobNeeds | str:
    """What the job needs, or the reason it cannot be placed or sent at all."""
    requirements = parse_requirements(candidate.requirements)
    if requirements is None:
        return REQUIREMENTS_UNSUPPORTED
    spec = execution_spec(candidate.execution_config, candidate.timeout_seconds)
    return JobNeeds(
        tenant_id=candidate.tenant_id,
        workflow=(candidate.workflow_name, candidate.workflow_version),
        browser=spec.browser,
        mode=spec.mode,
        session_mode=spec.session_mode,
        requirements=requirements,
    )


def _is_lock_timeout(error: OperationalError) -> bool:
    return isinstance(error.orig, psycopg.errors.LockNotAvailable)


def _locked_job(session: Session, candidate: Candidate) -> Job | None:
    return session.scalar(
        select(Job)
        .where(
            Job.tenant_id == candidate.tenant_id,
            Job.id == candidate.job_id,
            Job.status == "QUEUED",
            or_(Job.available_at.is_(None), Job.available_at <= func.now()),
            # Not the time the transaction began: the family lock may have been waited for.
            or_(Job.deadline_at.is_(None), Job.deadline_at > func.clock_timestamp()),
        )
        .with_for_update(skip_locked=True)
    )


def _tenant_is_active(session: Session, tenant_id: UUID) -> bool:
    return session.scalar(select(Tenant.status).where(Tenant.id == tenant_id)) == "active"


def attempt_placement(
    session_factory: sessionmaker[Session],
    candidate: Candidate,
    needs: JobNeeds,
    worker_id: UUID,
) -> Outcome:
    """Try to place one job on one worker, in one transaction."""
    try:
        with session_factory.begin() as session:
            session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            return _place_locked(session, candidate, needs, worker_id)
    except OperationalError as error:
        if _is_lock_timeout(error):
            logger.info("job %s is locked by someone else; left for later", candidate.job_id)
            return Outcome.SKIPPED
        raise


def _claim(session: Session, candidate: Candidate) -> Job | Outcome:
    """Hold the family lock and the job; fail the job if it could never be sent."""
    lock_family_shared(session, candidate.family_id)
    job = _locked_job(session, candidate)
    if job is None or not _tenant_is_active(session, candidate.tenant_id):
        return Outcome.SKIPPED
    try:
        require_workflow_enabled(session, tenant_id=candidate.tenant_id, job=job)
    except WorkflowDisabledError:
        return Outcome.WORKFLOW_DISABLED
    try:
        check_sendable(
            job_id=job.id,
            attempt_number=job.attempt_count + 1,
            workflow_name=candidate.workflow_name,
            workflow_version=candidate.workflow_version,
            execution_config=job.execution_config,
            timeout_seconds=job.timeout_seconds,
            input_payload=job.input_payload,
            artifact_policy=job.artifact_policy,
        )
    except NotDispatchable as error:
        logger.warning("failing job %s: it can never be sent (%s)", job.id, error.reason)
        fail_undispatchable(session, job=job)
        return Outcome.FAILED
    return job


def fail_if_unsendable(
    session_factory: sessionmaker[Session], candidate: Candidate
) -> Outcome | None:
    """Claim the job to fail it if it could never be sent; ``None`` if it can be.

    Used for a job with no plausible worker, which is not claimed otherwise, so that
    an unsendable job fails instead of waiting for a worker (and for a job whose
    settings cannot be read at all).
    """
    try:
        with session_factory.begin() as session:
            session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            claimed = _claim(session, candidate)
            return claimed if isinstance(claimed, Outcome) else None
    except OperationalError as error:
        if _is_lock_timeout(error):
            return Outcome.SKIPPED
        raise


def _place_locked(
    session: Session, candidate: Candidate, needs: JobNeeds, worker_id: UUID
) -> Outcome:
    claimed = _claim(session, candidate)
    if isinstance(claimed, Outcome):
        return claimed

    # NO KEY UPDATE (SQLAlchemy spells it key_share): it conflicts with itself, so a
    # second scheduler waits here and counts again once this one has committed. It
    # does not block the key-share lock a report takes through the foreign key.
    worker = session.scalar(
        select(Worker)
        .where(Worker.tenant_id == candidate.tenant_id, Worker.id == worker_id)
        .with_for_update(key_share=True)
    )
    if worker is None:
        return Outcome.WORKER_UNFIT
    # Every lock is held: no wait can be taken off the lease, or hide that the
    # worker's own lease ran out.
    now = database_clock(session)
    lease_valid = worker.lease_expires_at is not None and worker.lease_expires_at > now
    active = count_active(session, tenant_id=candidate.tenant_id, worker_id=worker_id)
    verdict = match_workers(
        needs, [view_of(worker, active=active, lease_valid=lease_valid)]
    )
    if verdict.reason == NO_FREE_CAPACITY:
        return Outcome.WORKER_FULL
    if verdict.reason is not None:
        return Outcome.WORKER_UNFIT

    worker.last_assigned_at = now
    dispatch_queued_job(
        session,
        tenant_id=candidate.tenant_id,
        job_id=candidate.job_id,
        worker_id=worker_id,
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        lease_expires_at=now + lease_length(),
    )
    return Outcome.PLACED


JobKey = tuple[UUID, UUID]  # (tenant_id, job_id)


def write_reasons(
    session_factory: sessionmaker[Session], reasons: dict[JobKey, str | None]
) -> None:
    """Record why queued jobs wait. Never changes ``version``, ``updated_at`` or events.

    A job someone else holds (a cancel, a claim) is skipped, not waited for, so this
    cannot delay a client. Written only where the reason differs from what is stored.
    Jobs are named by ``(tenant_id, job_id)`` and every statement filters on both.
    """
    by_reason: dict[str | None, list[JobKey]] = {}
    for key, reason in reasons.items():
        by_reason.setdefault(reason, []).append(key)
    for reason, keys in by_reason.items():
        for start in range(0, len(keys), 500):
            chunk = keys[start : start + 500]
            with session_factory.begin() as session:
                locked = (
                    select(Job.tenant_id, Job.id)
                    .where(
                        tuple_(Job.tenant_id, Job.id).in_(chunk),
                        Job.status == "QUEUED",
                        Job.scheduling_reason.is_distinct_from(reason),
                    )
                    .with_for_update(skip_locked=True)
                )
                session.execute(
                    update(Job)
                    .where(tuple_(Job.tenant_id, Job.id).in_(locked))
                    # Named, so that the column's onupdate does not touch it.
                    .values(scheduling_reason=reason, updated_at=Job.updated_at)
                    .execution_options(synchronize_session=False)
                )


def _mark_disabled_workflows(session_factory: sessionmaker[Session]) -> None:
    """Show ``WORKFLOW_DISABLED`` on queued jobs of a disabled workflow or family.

    Those are not scanned for placement, so they do not use up the candidate limit.
    """
    with session_factory() as session:
        keys = [
            (row[0], row[1])
            for row in session.execute(
                select(Job.tenant_id, Job.id)
                .join(
                    Workflow,
                    (Workflow.tenant_id == Job.tenant_id)
                    & (Workflow.id == Job.workflow_id),
                )
                .join(
                    WorkflowFamily,
                    (WorkflowFamily.tenant_id == Workflow.tenant_id)
                    & (WorkflowFamily.id == Workflow.workflow_family_id),
                )
                .join(Tenant, Tenant.id == Job.tenant_id)
                .where(
                    Tenant.status == "active",
                    Job.status == "QUEUED",
                    Job.scheduling_reason.is_distinct_from(WORKFLOW_DISABLED),
                    or_(Workflow.enabled.is_(False), WorkflowFamily.enabled.is_(False)),
                )
                .limit(CANDIDATE_LIMIT)
            )
        ]
    if keys:
        write_reasons(session_factory, {key: WORKFLOW_DISABLED for key in keys})


class Dispatcher:
    """One scheduler's dispatch pass. Callable: returns how many jobs it placed."""

    def __init__(self) -> None:
        self.state = DispatchState()

    def __call__(self, session_factory: sessionmaker[Session]) -> int:
        return run_dispatch_pass(session_factory, self.state)


def run_dispatch_pass(
    session_factory: sessionmaker[Session], state: DispatchState | None = None
) -> int:
    """Place as many queued jobs as the workers can take. Returns how many."""
    state = state if state is not None else DispatchState()
    with session_factory() as session:
        age = _oldest_unsent_dispatch_seconds(session)
        if age is not None and age > PAUSE_AFTER_SECONDS:
            if not state.paused:
                logger.warning(
                    "dispatches are not being published (the oldest has waited %.0f s); "
                    "placing no more jobs until they are",
                    age,
                )
            state.paused = True
            return 0
        if state.paused:
            logger.info("dispatches are being published again; placing jobs")
        state.paused = False
        workers = _load_workers(session)
        candidates = _load_candidates(session)
        # Ranked against stored times, so not this host's clock.
        read_at, started = database_clock(session), time.perf_counter()
    # Forget jobs that are no longer candidates, so the set stays within the limit.
    state.sendable_checked &= {candidate.job_id for candidate in candidates}

    reasons: dict[JobKey, str | None] = {}
    placed = errors = 0
    for candidate in candidates:
        if placed >= PLACE_LIMIT:
            break
        try:
            outcome, reason, used = _handle(session_factory, state, candidate, workers)
            errors = 0
        except Exception:
            logger.exception("could not place job %s", candidate.job_id)
            errors += 1
            if errors >= MAX_CONSECUTIVE_ERRORS:
                raise
            continue
        if outcome is Outcome.PLACED and used is not None:
            placed += 1
            reasons.pop((candidate.tenant_id, candidate.job_id), None)
            tenant_workers = workers[candidate.tenant_id]
            tenant_workers[:] = [
                replace(
                    view,
                    active=view.active + 1,
                    last_assigned_at=read_at
                    + timedelta(seconds=time.perf_counter() - started),
                )
                if view.id == used
                else view
                for view in tenant_workers
            ]
        elif reason is not None and reason != candidate.reason:
            reasons[(candidate.tenant_id, candidate.job_id)] = reason
    if reasons:
        write_reasons(session_factory, reasons)
    _mark_disabled_workflows(session_factory)
    return placed


def _fail_if_never_sendable(
    session_factory: sessionmaker[Session], state: DispatchState, candidate: Candidate
) -> Outcome | None:
    """Fail a job no worker could ever be sent, even when no worker could take it now.

    Returns ``FAILED`` if it did. A job that waits for a disabled workflow or a lock
    is not marked checked, so it is looked at again.
    """
    if candidate.job_id in state.sendable_checked:
        return None
    outcome = fail_if_unsendable(session_factory, candidate)
    if outcome is None:
        state.sendable_checked.add(candidate.job_id)
        return None
    return outcome if outcome is Outcome.FAILED else None


def _handle(
    session_factory: sessionmaker[Session],
    state: DispatchState,
    candidate: Candidate,
    workers: dict[UUID, list[WorkerView]],
) -> tuple[Outcome | None, str | None, UUID | None]:
    """One candidate: ``(outcome, reason to show, worker used)``."""
    try:
        needs = _needs_of(candidate)
    except ValueError:
        # Settings no worker could ever be sent: the claim step fails the job.
        return fail_if_unsendable(session_factory, candidate) or Outcome.SKIPPED, None, None
    if isinstance(needs, str):
        failed = _fail_if_never_sendable(session_factory, state, candidate)
        if failed is not None:
            return failed, None, None
        if candidate.job_id not in state.unsupported_logged:
            if len(state.unsupported_logged) < _SEEN_LIMIT:
                state.unsupported_logged.add(candidate.job_id)
            logger.warning(
                "job %s has requirements the scheduler cannot evaluate; it stays queued",
                candidate.job_id,
            )
        return None, needs, None

    match = match_workers(needs, workers.get(candidate.tenant_id, []))
    if match.reason is not None:
        failed = _fail_if_never_sendable(session_factory, state, candidate)
        if failed is not None:
            return failed, None, None
        return None, match.reason, None
    for worker in match.ranked:
        outcome = attempt_placement(session_factory, candidate, needs, worker.id)
        if outcome is Outcome.PLACED:
            return outcome, None, worker.id
        if outcome is Outcome.WORKFLOW_DISABLED:
            return outcome, WORKFLOW_DISABLED, None
        if outcome in (Outcome.SKIPPED, Outcome.FAILED):
            return outcome, None, None
        # The worker was full or unfit once locked: the next one.
    return Outcome.WORKER_FULL, NO_FREE_CAPACITY, None

