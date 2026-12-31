"""The dispatch pass: place queued jobs on workers (ADR-0008).

One pass reads every schedulable worker once, scans the queue with tenants taking
turns (reading again without the kinds of job no worker can take now, if those hid
others), and takes locks only for a job that has a plausible worker and whose tenant is
below its limit. Each placement is its own transaction, holding the locks in the order
family advisory lock, job, workflow, tenant advisory lock (only for a tenant with a
limit), pool advisory lock (only for a worker in a pool), worker, and one worker only
(a transaction that tried two could deadlock with another scheduler trying them in
the other order). Everything read before the locks is only
a filter: the job, the tenant's count, the pool and the worker are read again under
their locks.

A job with a persistent browser session (ADR-0020) also locks the session row, after
the workflow and before the tenant, and takes its one lease with the attempt. Jobs of a
session in use are left out of the scan, and jobs of a session that no run may be given
are failed.

Placing a job writes the attempt, the lease, the job event and the outbox row in
one transaction, through ``dispatch_queued_job``. Nothing is published here: the
publisher sends the outbox row after the commit (ADR-0006).
"""

import logging
import time
from collections import Counter
from collections.abc import Hashable, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from enum import Enum
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import psycopg.errors
from sqlalchemy import (
    ColumnElement,
    Row,
    Select,
    Text,
    all_,
    and_,
    any_,
    cast,
    func,
    literal,
    literal_column,
    or_,
    select,
    text,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.db.models import (
    BrowserSession,
    Job,
    JobAttempt,
    OutboxEvent,
    Tenant,
    Worker,
    WorkerPool,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.db.session import run_after_commit
from browserfleet_api.jobs.dispatch_message import NotDispatchable, check_sendable
from browserfleet_api.jobs.leases import lease_length
from browserfleet_api.jobs.requirements import parse_requirements
from browserfleet_api.jobs.schemas import execution_spec
from browserfleet_api.jobs.service import (
    database_clock,
    dispatch_queued_job,
    fail_undispatchable,
    fail_unusable_session,
    require_workflow_enabled,
    session_refusal,
)
from browserfleet_api.jobs.state_machine import WorkflowDisabledError
from browserfleet_api.scheduler.capacity import (
    active_counts,
    count_active,
    count_tenant_active,
    counts_as_active,
    pool_active_counts,
)
from browserfleet_api.scheduler.eligibility import (
    NO_COMPATIBLE_WORKER,
    NO_FREE_CAPACITY,
    NO_WORKER_ONLINE,
    POOL_LIMIT_REACHED,
    REQUIREMENTS_UNSUPPORTED,
    SECRET_NOT_AVAILABLE,
    SESSION_IN_USE,
    TENANT_LIMIT_REACHED,
    WORKFLOW_CHECKSUM_MISMATCH,
    WORKFLOW_DISABLED,
    WORKFLOW_NOT_ADVERTISED,
    JobNeeds,
    PoolState,
    WorkerView,
    has_room,
    match_workers,
    matching_profile,
    pool_labels_of,
    view_of,
)
from browserfleet_api.sessions.leases import (
    active_lease_exists,
    is_session_taken,
    lock_session,
    session_taken,
    take_lease,
)
from browserfleet_api.structured_logs import log_context
from browserfleet_api.tracing import record_span
from browserfleet_api.workflow_checksums import (
    CHECKSUMS_ENV,
    ChecksumMode,
    checksum_mode,
)
from browserfleet_api.workflow_locks import (
    lock_family_shared,
    lock_pool,
    lock_tenant,
)

logger = logging.getLogger(__name__)

# Examined per pass, of one tenant and in all. A tenant's jobs that cannot be placed
# can use up its own share of them, not another tenant's.
CANDIDATE_LIMIT = 1000
# Read of each tenant's queue at first; more only if that did not fill the limit.
FIRST_CUT = 100
# Reads of the queue in one pass, each without the kinds of job found before that no
# worker can take now. Bounds the pass when there are very many such kinds.
MAX_READS = 10
# No further read is begun after this long, except the first one: the other passes of
# the scheduler wait while this one reads.
READ_SECONDS = 2.0
# A worker could run the job, only not now.
_CAPACITY_REASONS = (NO_FREE_CAPACITY, POOL_LIMIT_REACHED)
# Reasons that say a job cannot run and can stop holding: a worker comes or changes,
# or its workflow is enabled again. (``REQUIREMENTS_UNSUPPORTED`` never does.)
_PASSING_REASONS = (
    NO_WORKER_ONLINE,
    NO_COMPATIBLE_WORKER,
    WORKFLOW_NOT_ADVERTISED,
    WORKFLOW_CHECKSUM_MISMATCH,
    SECRET_NOT_AVAILABLE,
    WORKFLOW_DISABLED,
)
# Jobs whose inputs are held in memory at once while checking that they can be sent.
SEND_CHECK_CHUNK = 50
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
    TENANT_FULL = "tenant full"
    TENANT_LOCKED = "tenant locked"  # held too long by another scheduler
    POOL_FULL = "pool full"
    POOL_LOCKED = "pool locked"  # held too long by another scheduler
    SESSION_BUSY = "session busy"  # another run took it since the scan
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
    tenant_limit: int | None
    tenant_active: int
    workflow_id: UUID
    checksum: str  # as registered
    session_id: UUID | None = None
    session_pool_id: UUID | None = None
    session_regions: list[str] | None = None
    secret_refs: dict[str, str] = field(default_factory=dict[str, str])
    # The same for jobs that any set of workers would treat alike (``_kind_of``).
    kind: str = ""


@dataclass(slots=True)
class TenantSlots:
    """How many more jobs of one tenant this pass may place, as far as it knows."""

    limit: int | None
    active: int
    locked: bool = False  # its lock timed out: not tried again in this pass

    @property
    def full(self) -> bool:
        return self.limit is not None and self.active >= self.limit


class _TenantLockTimeout(Exception):
    pass


class _PoolLockTimeout(Exception):
    pass


@dataclass(slots=True)
class DispatchState:
    """What one scheduler process remembers between passes, to log things once."""

    paused: bool = False
    # The workers' profiles and the enabled workflows of the last pass: what a new one
    # of may let a kind of job run again.
    could_run: frozenset[Hashable] = frozenset()
    # While reasons that no longer hold are being cleared: the kinds found still to
    # hold. ``None``: nothing to clear.
    clearing: set[str] | None = None
    reads_exhausted: bool = False  # logged once while it lasts
    unsupported_logged: set[UUID] = field(default_factory=lambda: set[UUID]())
    # Jobs already found sendable while they waited, pruned each pass to the current
    # candidates, so one that left the scan and came back is checked again. A queued
    # job's input and settings never change.
    sendable_checked: set[UUID] = field(default_factory=lambda: set[UUID]())
    # (worker, workflow version, registered checksum, reported checksum)
    checksum_logged: set[tuple[UUID, UUID, str, str | None]] = field(
        default_factory=lambda: set[tuple[UUID, UUID, str, str | None]]()
    )


def _oldest_unsent_dispatch_seconds(session: Session) -> float | None:
    age = session.scalar(
        select(func.extract("epoch", func.now() - func.min(OutboxEvent.created_at)))
        .where(
            OutboxEvent.status == "pending",
            OutboxEvent.event_type == "job.dispatched",
        )
    )
    return None if age is None else float(age)


def _load_pools(
    session: Session, pool_ids: set[UUID], tenant_id: UUID | None = None
) -> dict[UUID, PoolState]:
    """The pools and how full they are. With no tenant: the pass's snapshot only.

    Two statements, each seeing what was committed before it, so that under the pool
    lock both include what its last holder did.
    """
    if not pool_ids:
        return {}
    # Columns, not rows: an entity already loaded would hide a newer value.
    statement = select(
        WorkerPool.id, WorkerPool.name, WorkerPool.labels, WorkerPool.max_concurrency
    ).where(WorkerPool.id.in_(pool_ids))
    if tenant_id is not None:
        statement = statement.where(WorkerPool.tenant_id == tenant_id)
    rows = session.execute(statement).all()
    counts = pool_active_counts(session, pool_ids, tenant_id=tenant_id)
    return {
        row.id: PoolState(
            id=row.id,
            name=row.name,
            labels=pool_labels_of(row.labels),
            limit=row.max_concurrency,
            active=counts.get(row.id, 0),
        )
        for row in rows
    }


def _load_workers(session: Session) -> dict[UUID, list[WorkerView]]:
    rows = session.execute(
        select(Worker, Worker.lease_expires_at > func.now()).where(
            Worker.status.in_(("ONLINE", "BUSY")), Worker.connection_id.is_not(None)
        )
    ).all()
    counts = active_counts(session, worker_ids=[row[0].id for row in rows])
    pools = _load_pools(
        session, {row[0].pool_id for row in rows if row[0].pool_id is not None}
    )
    by_tenant: dict[UUID, list[WorkerView]] = {}
    for worker, lease_valid in rows:
        view = view_of(
            worker,
            active=counts.get(worker.id, 0),
            lease_valid=bool(lease_valid),
            pool=None if worker.pool_id is None else pools.get(worker.pool_id),
        )
        by_tenant.setdefault(worker.tenant_id, []).append(view)
    return by_tenant


def _plan_with_values(session: Session) -> None:
    """For a query with a list of kinds: a reused plan, made without the list, would
    search it one kind at a time for every job.
    """
    session.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))


def _load_candidates(
    session: Session, passed_over: Sequence[str] = ()
) -> list[Candidate]:
    """The jobs to look at, in the order to try them, tenants taking turns (ADR-0008).

    Jobs of the kinds in ``passed_over`` are left out. Fewer than ``CANDIDATE_LIMIT``
    of them means that no job was left out by the limit or a cut.

    Two decisions, kept apart. Which jobs are looked at goes by their place in their
    own tenant's queue (priority, then age), so every tenant gets an equal part of the
    scan. The order adds the jobs the tenant already has on workers, so no tenant's
    backlog, priority or age puts it ahead of another tenant that has less. If that
    sum also chose the jobs, tenants whose jobs cannot be placed, and so never have
    more running, would push a tenant with many running out of the scan for good.

    Each tenant's queue is read through its index and cut short, because numbering
    every queued job is slow with a large backlog. The first cut is small, for the
    case of many tenants with a backlog each. Only if it left jobs out and did not
    fill the limit is it read again with the full cut: a full result already holds
    nothing deeper than the cut.
    """
    # Compiling this query can cost more than running it, and it runs every second.
    session.execute(text("SET LOCAL jit = off"))
    _plan_with_values(session)
    cut = min(FIRST_CUT, CANDIDATE_LIMIT)
    rows = session.execute(_candidate_query(cut, passed_over)).all()
    if len(rows) < CANDIDATE_LIMIT and any(row.place == cut for row in rows):
        rows = session.execute(_candidate_query(CANDIDATE_LIMIT, passed_over)).all()
    # Not the priority: a tie between tenants goes to the older job.
    rows = sorted(rows, key=lambda row: (row.running + row.place, row.created_at, row.id))
    return [Candidate(*row[:-2]) for row in rows]


def _kind_of(
    workflow_id: Any,
    checksum: Any,
    requirements: Any,
    execution_config: Any,
    secret_refs: Any,
    session_id: Any,
    session_pool_id: Any,
    session_regions: Any,
) -> ColumnElement[str]:
    """A digest of everything about a job that decides which workers may take it
    (``_needs_of``), worked out in the database so that a scan can leave a kind out.
    """

    def field_of(document: Any, key: str) -> Any:
        return document.op("->>", return_type=Text)(literal_column(f"'{key}'"))

    parts: tuple[Any, ...] = (
        workflow_id,
        checksum,
        requirements,
        field_of(execution_config, "browser"),
        field_of(execution_config, "mode"),
        field_of(execution_config, "session_mode"),
        field_of(
            execution_config.op("->", return_type=JSONB)(literal_column("'session'")),
            "mode",
        ),
        secret_refs,
        session_id.is_(None),
        session_pool_id,
        session_regions,
    )
    # An absent part stays in its place as an empty one. Plain text, not a JSON array:
    # this is worked out for every queued job that a read leaves out.
    empty = literal_column("''", Text)
    return func.md5(
        func.concat_ws(
            literal_column("'|'"),
            *(func.coalesce(cast(part, Text), empty) for part in parts),
        )
    )


def _job_kind() -> ColumnElement[str]:
    return _kind_of(
        Workflow.id,
        Workflow.checksum,
        Job.requirements,
        Job.execution_config,
        Job.secret_refs,
        Job.session_id,
        BrowserSession.worker_pool_id,
        BrowserSession.allowed_regions,
    )


def _could_go_now() -> tuple[ColumnElement[bool], ...]:
    """What a queued job of an active tenant must be for a scan to look at it."""
    return (
        Job.status == "QUEUED",
        or_(Job.available_at.is_(None), Job.available_at <= func.now()),
        or_(Job.deadline_at.is_(None), Job.deadline_at > func.now()),
        Workflow.enabled.is_(True),
        WorkflowFamily.enabled.is_(True),
        or_(
            Job.session_id.is_(None),
            ~session_taken(Job.tenant_id, Job.session_id),
        ),
    )


def _candidate_query(cut: int, passed_over: Sequence[str]) -> Select[Any]:
    """The first jobs of every tenant that could be placed now, at most ``cut`` each.

    What cannot be placed now is left out before the cut, so it uses up no turn.
    """
    active = (
        select(JobAttempt.tenant_id, func.count().label("active"))
        .where(counts_as_active())
        .group_by(JobAttempt.tenant_id)
        .subquery()
    )
    own_queue = (
        select(
            Job.id,
            Workflow.workflow_family_id,
            Workflow.id.label("workflow_id"),
            Workflow.name,
            Workflow.version,
            Workflow.checksum,
            Job.requirements,
            Job.execution_config,
            Job.timeout_seconds,
            Job.scheduling_reason,
            Job.priority,
            Job.created_at,
            Job.session_id,
            BrowserSession.worker_pool_id.label("session_pool_id"),
            BrowserSession.allowed_regions.label("session_regions"),
            Job.secret_refs,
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
        .outerjoin(
            BrowserSession,
            (BrowserSession.tenant_id == Job.tenant_id)
            & (BrowserSession.id == Job.session_id),
        )
        .where(Job.tenant_id == Tenant.id, *_could_go_now())
        .order_by(Job.priority.desc(), Job.created_at, Job.id)
        .limit(cut)
        .correlate(Tenant)
    )
    if passed_over:
        kinds = literal(list(passed_over), ARRAY(Text))
        own_queue = own_queue.where(_job_kind() != all_(kinds))
    own_queue = own_queue.subquery()
    place = func.row_number().over(
        order_by=(own_queue.c.priority.desc(), own_queue.c.created_at, own_queue.c.id)
    )
    queue = select(own_queue, place.label("place")).lateral()
    return (
        select(
            queue.c.id,
            Tenant.id,
            queue.c.workflow_family_id,
            queue.c.name,
            queue.c.version,
            queue.c.requirements,
            queue.c.execution_config,
            queue.c.timeout_seconds,
            queue.c.scheduling_reason,
            Tenant.max_concurrent_jobs,
            func.coalesce(active.c.active, 0).label("running"),
            queue.c.workflow_id,
            queue.c.checksum,
            queue.c.session_id,
            queue.c.session_pool_id,
            queue.c.session_regions,
            queue.c.secret_refs,
            _kind_of(
                queue.c.workflow_id,
                queue.c.checksum,
                queue.c.requirements,
                queue.c.execution_config,
                queue.c.secret_refs,
                queue.c.session_id,
                queue.c.session_pool_id,
                queue.c.session_regions,
            ),
            queue.c.place,
            queue.c.created_at,
        )
        .select_from(Tenant)
        .outerjoin(active, active.c.tenant_id == Tenant.id)
        .join(queue, true())
        .where(Tenant.status == "active")
        .order_by(queue.c.place, queue.c.created_at, queue.c.id)
        .limit(CANDIDATE_LIMIT)
    )


def _needs_of(candidate: Candidate) -> JobNeeds | str:
    """What the job needs, or the reason it cannot be placed or sent at all."""
    requirements = parse_requirements(candidate.requirements)
    if requirements is None:
        return REQUIREMENTS_UNSUPPORTED
    spec = execution_spec(candidate.execution_config, candidate.timeout_seconds)
    # Stored before a session had to be named: there is no state to give it.
    if spec.session_mode == "persistent" and candidate.session_id is None:
        return REQUIREMENTS_UNSUPPORTED
    return JobNeeds(
        tenant_id=candidate.tenant_id,
        workflow=(candidate.workflow_name, candidate.workflow_version),
        browser=spec.browser,
        mode=spec.mode,
        session_mode=spec.session_mode,
        requirements=requirements,
        checksum=(
            candidate.checksum if checksum_mode() is ChecksumMode.ENFORCE else None
        ),
        session_pool_id=candidate.session_pool_id,
        session_regions=frozenset(candidate.session_regions or ()),
        secret_names=frozenset(candidate.secret_refs.values()),
    )


def _why_none_can_take(
    candidate: Candidate, workers: dict[UUID, list[WorkerView]]
) -> str | None:
    """Why no worker can take the job now; ``None`` if one can."""
    try:
        needs = _needs_of(candidate)
    except ValueError:
        return None  # the pass has to look at it, to fail it
    if isinstance(needs, str):
        return needs
    return match_workers(needs, workers.get(candidate.tenant_id, [])).reason


def _find_candidates(
    session: Session, workers: dict[UUID, list[WorkerView]], state: "DispatchState"
) -> tuple[list[Candidate], dict[str, str]]:
    """The candidates of a pass, and the kinds it looked past, each with its reason.

    Jobs no worker can take now stay queued, however many there are, so they must not
    hide the others, and each of them must still say why it waits: while a read was
    full and held a kind that no worker can run, it is made again without those kinds.
    What can run keeps its order, and a kind is back as soon as a worker can take it,
    as nothing is remembered between passes. A kind that only waits for a free slot or
    for room in a pool causes a further read just when it may hide a job that could be
    placed now, so a fleet that is simply busy is read once.
    """
    began = time.monotonic()
    first = read = _load_candidates(session)
    reads = 1
    roomy = {tenant_id for tenant_id, views in workers.items() if has_room(views)}
    found: dict[str, str | None] = {}
    passed_over: dict[str, str] = {}
    exhausted = False
    while len(read) >= CANDIDATE_LIMIT:
        # More tenants than one read holds: any of them can hide one with room.
        crowded = bool(roomy - {candidate.tenant_id for candidate in read})
        hiding = False
        for candidate in read:
            if candidate.kind not in found:
                reason = found[candidate.kind] = _why_none_can_take(candidate, workers)
                if reason is None:
                    continue
                passed_over[candidate.kind] = reason
                full = TenantSlots(candidate.tenant_limit, candidate.tenant_active).full
                hiding = (
                    hiding
                    or reason not in _CAPACITY_REASONS
                    or crowded
                    or (candidate.tenant_id in roomy and not full)
                )
        if not hiding:
            break
        if reads >= MAX_READS or (reads > 1 and time.monotonic() - began > READ_SECONDS):
            exhausted = True
            break
        read = _load_candidates(session, list(passed_over))
        reads += 1
    if exhausted and not state.reads_exhausted:
        logger.warning(
            "queued jobs of more than %d kinds that no worker can take now are ahead "
            "of others, more than a pass can look past; those may wait until some "
            "are cancelled",
            len(passed_over),
        )
    state.reads_exhausted = exhausted
    if reads == 1:
        return first, {}
    # Those of the first read that were left out later still get the usual care.
    later = {candidate.job_id for candidate in read}
    kept = [c for c in first if c.kind in passed_over and c.job_id not in later]
    return [*read, *kept], passed_over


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
    views: list[WorkerView] | None = None,
) -> Outcome:
    """Try to place one job on one worker, in one transaction.

    ``views`` is what the pass knows of the tenant's workers; the worker's pool there
    is the one whose lock is taken (read now if there are none). If the worker is
    refused once it is locked, its view is corrected there, so that the pass does not offer it
    again to a job it cannot take. A lock held by someone else corrects nothing.
    """
    started = time.time_ns()
    try:
        with session_factory.begin() as session:
            session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            return _place_locked(
                session, candidate, needs, worker_id, views, started
            )
    except _TenantLockTimeout:
        logger.info("tenant %s is locked by someone else; left for later", candidate.tenant_id)
        return Outcome.TENANT_LOCKED
    except _PoolLockTimeout:
        logger.info(
            "the pool of worker %s is locked by someone else; left for later", worker_id
        )
        return Outcome.POOL_LOCKED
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
            secret_refs=job.secret_refs,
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

    For a job that failed the same check without locks, or whose settings cannot be
    read at all: the claim checks it again under its locks.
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


def _tenant_limit(session: Session, tenant_id: UUID) -> int | None:
    # The column, not the row: an entity already loaded would hide a newer value.
    return session.scalar(
        select(Tenant.max_concurrent_jobs).where(Tenant.id == tenant_id)
    )


def _tenant_is_full(session: Session, tenant_id: UUID) -> bool:
    """Hold the tenant's lock if it has a limit, and count its jobs under it.

    Three statements on purpose: each sees what was committed before it began, so the
    limit and the count read after the lock include what its last holder did.
    """
    if _tenant_limit(session, tenant_id) is None:
        return False
    try:
        lock_tenant(session, tenant_id)
    except OperationalError as error:
        if _is_lock_timeout(error):
            raise _TenantLockTimeout from error
        raise
    limit = _tenant_limit(session, tenant_id)
    return limit is not None and count_tenant_active(session, tenant_id=tenant_id) >= limit


def _correct_view(
    views: list[WorkerView] | None, worker_id: UUID, seen: WorkerView | None
) -> None:
    """Replace a worker's view with the one seen under its lock; ``None``: it is gone."""
    if views is None:
        return
    if seen is not None and seen.pool is not None:
        # The pass's own object for the pool is brought up to date and kept, so that
        # the other workers of the pool see it too.
        fresh = seen.pool
        for view in views:
            shared = view.pool
            if shared is not None and shared.id == fresh.id:
                shared.name, shared.labels = fresh.name, fresh.labels
                shared.limit, shared.active = fresh.limit, fresh.active
                seen = replace(seen, pool=shared)
                break
    others = [view for view in views if view.id != worker_id]
    views[:] = others if seen is None else [*others, seen]


def _with_current_checksum(
    session: Session, candidate: Candidate, needs: JobNeeds
) -> JobNeeds:
    """The needs with the checksum that is registered now.

    A correction holds the family's lock exclusive, so with that lock held here it
    cannot change before the commit.
    """
    if needs.checksum is None:
        return needs
    current = session.scalar(
        select(Workflow.checksum).where(
            Workflow.tenant_id == candidate.tenant_id,
            Workflow.id == candidate.workflow_id,
        )
    )
    return replace(needs, checksum=current or "")  # "" matches no worker


def _seen_pool_id(
    session: Session,
    tenant_id: UUID,
    worker_id: UUID,
    views: list[WorkerView] | None,
) -> UUID | None:
    """The pool to lock: the one the pass saw the worker in."""
    if views is not None:
        for view in views:
            if view.id == worker_id:
                return None if view.pool is None else view.pool.id
    return session.scalar(
        select(Worker.pool_id).where(
            Worker.tenant_id == tenant_id, Worker.id == worker_id
        )
    )


def _lock_seen_pool(session: Session, pool_id: UUID) -> None:
    try:
        lock_pool(session, pool_id)
    except OperationalError as error:
        if _is_lock_timeout(error):
            raise _PoolLockTimeout from error
        raise


def _place_locked(
    session: Session,
    candidate: Candidate,
    needs: JobNeeds,
    worker_id: UUID,
    views: list[WorkerView] | None,
    started: int,
) -> Outcome:
    claimed = _claim(session, candidate)
    if isinstance(claimed, Outcome):
        return claimed
    needs = _with_current_checksum(session, candidate, needs)
    # Before the tenant, the pool and the worker (ADR-0008, ADR-0020).
    browser_session = None
    if candidate.session_id is not None:
        browser_session = lock_session(
            session, candidate.tenant_id, candidate.session_id
        )
        if browser_session is None:
            return Outcome.SKIPPED
        if session_refusal(session, browser_session, database_clock(session)):
            fail_unusable_session(session, job=claimed)
            return Outcome.FAILED
        if is_session_taken(session, candidate.tenant_id, candidate.session_id):
            return Outcome.SESSION_BUSY
    # Before the worker: waiting here with its row held would stop its heartbeats.
    if _tenant_is_full(session, candidate.tenant_id):
        return Outcome.TENANT_FULL
    # Also before the worker, for the same reason. Whatever the job asked for: its
    # run counts against the pool.
    pool_id = _seen_pool_id(session, candidate.tenant_id, worker_id, views)
    if pool_id is not None:
        _lock_seen_pool(session, pool_id)

    # NO KEY UPDATE (SQLAlchemy spells it key_share): it conflicts with itself, so a
    # second scheduler waits here and counts again once this one has committed. It
    # does not block the key-share lock a report takes through the foreign key.
    worker = session.scalar(
        select(Worker)
        .where(Worker.tenant_id == candidate.tenant_id, Worker.id == worker_id)
        .with_for_update(key_share=True)
    )
    if worker is None:
        _correct_view(views, worker_id, None)
        return Outcome.WORKER_UNFIT
    # Every lock is held: no wait can be taken off the lease, or hide that the
    # worker's own lease ran out.
    now = database_clock(session)
    lease_valid = worker.lease_expires_at is not None and worker.lease_expires_at > now
    active = count_active(session, tenant_id=candidate.tenant_id, worker_id=worker_id)
    # A move takes the worker's row lock, so its pool cannot change from here on.
    moved = worker.pool_id != pool_id
    pool = None
    if worker.pool_id is not None:
        pools = _load_pools(session, {worker.pool_id}, candidate.tenant_id)
        pool = pools[worker.pool_id]
    seen = view_of(worker, active=active, lease_valid=lease_valid, pool=pool)
    if moved:
        # The lock held is not this pool's. The next job takes the right one.
        _correct_view(views, worker_id, seen)
        return Outcome.WORKER_UNFIT
    verdict = match_workers(needs, [seen])
    if verdict.reason is not None:
        _correct_view(views, worker_id, seen)
        if verdict.reason == POOL_LIMIT_REACHED:
            return Outcome.POOL_FULL
        full = verdict.reason == NO_FREE_CAPACITY
        return Outcome.WORKER_FULL if full else Outcome.WORKER_UNFIT

    worker.last_assigned_at = now
    expires = now + lease_length()
    _, attempt = dispatch_queued_job(
        session,
        tenant_id=candidate.tenant_id,
        job_id=candidate.job_id,
        worker_id=worker_id,
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        lease_expires_at=expires,
    )
    if browser_session is not None and not take_lease(
        session,
        browser_session=browser_session,
        job_id=candidate.job_id,
        worker_id=worker_id,
        attempt_id=attempt.id,
        expires_at=expires,
    ):
        raise RuntimeError("a locked session was taken")  # nothing is committed
    run_after_commit(
        session,
        partial(
            record_span,
            "job.place",
            candidate.job_id,
            started=started,
            dispatch_id=attempt.dispatch_id,
            tenant_id=candidate.tenant_id,
            attempt_id=attempt.id,
            attempt_number=attempt.attempt_number,
            worker_id=worker_id,
        ),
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
    A job that begins to wait for its session is counted on the session, in the same
    transaction, for the metrics.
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
                written = (
                    update(Job)
                    .where(tuple_(Job.tenant_id, Job.id).in_(locked))
                    # Named, so that the column's onupdate does not touch it.
                    .values(scheduling_reason=reason, updated_at=Job.updated_at)
                    .execution_options(synchronize_session=False)
                )
                if reason != SESSION_IN_USE:
                    session.execute(written)
                    continue
                waiting = session.execute(
                    written.returning(Job.tenant_id, Job.session_id)
                ).all()
                _count_conflicts(session, [(row[0], row[1]) for row in waiting])


def _count_conflicts(
    session: Session, waiting: list[tuple[UUID, UUID | None]]
) -> None:
    """One for each job that began to wait; the sessions in a fixed order."""
    counts = Counter(waiting)
    for tenant_id, session_id in sorted(counts, key=str):
        if session_id is None:
            continue
        session.execute(
            update(BrowserSession)
            .where(
                BrowserSession.tenant_id == tenant_id,
                BrowserSession.id == session_id,
            )
            .values(
                lease_conflicts=BrowserSession.lease_conflicts
                + counts[(tenant_id, session_id)],
                updated_at=BrowserSession.updated_at,
            )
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


def _mark_sessions_in_use(session_factory: sessionmaker[Session]) -> None:
    """Show ``SESSION_IN_USE`` on queued jobs whose session is taken: another run has
    it, or a lost one had it moments ago.

    Those are not scanned for placement, so they do not use up their tenant's part.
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
                    Job.session_id.is_not(None),
                    Job.scheduling_reason.is_distinct_from(SESSION_IN_USE),
                    or_(Job.available_at.is_(None), Job.available_at <= func.now()),
                    or_(Job.deadline_at.is_(None), Job.deadline_at > func.now()),
                    Workflow.enabled.is_(True),
                    WorkflowFamily.enabled.is_(True),
                    session_taken(Job.tenant_id, Job.session_id),
                )
                .limit(CANDIDATE_LIMIT)
            )
        ]
    if keys:
        write_reasons(session_factory, {key: SESSION_IN_USE for key in keys})


def _mark_passed_over(
    session_factory: sessionmaker[Session], passed_over: dict[str, str]
) -> None:
    """Show why they wait on the jobs that the pass looked past without reading.

    Some at a time, like the other marks: a large backlog is explained over passes.
    """
    by_reason: dict[str, list[str]] = {}
    for kind, reason in passed_over.items():
        by_reason.setdefault(reason, []).append(kind)
    for reason, kinds in by_reason.items():
        with session_factory() as session:
            session.execute(text("SET LOCAL jit = off"))
            _plan_with_values(session)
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
                    .outerjoin(
                        BrowserSession,
                        (BrowserSession.tenant_id == Job.tenant_id)
                        & (BrowserSession.id == Job.session_id),
                    )
                    .where(
                        Tenant.status == "active",
                        *_could_go_now(),
                        Job.scheduling_reason.is_distinct_from(reason),
                        _job_kind() == any_(literal(kinds, ARRAY(Text))),
                    )
                    .limit(CANDIDATE_LIMIT)
                )
            ]
        if keys:
            write_reasons(session_factory, {key: reason for key in keys})


def _what_could_run(
    session: Session, workers: dict[UUID, list[WorkerView]]
) -> frozenset[Hashable]:
    """Everything that can turn "cannot run" into "can run" for a queued job."""
    enabled = session.execute(
        select(Workflow.id, Workflow.checksum)
        .join(
            WorkflowFamily,
            (WorkflowFamily.tenant_id == Workflow.tenant_id)
            & (WorkflowFamily.id == Workflow.workflow_family_id),
        )
        .join(Tenant, Tenant.id == Workflow.tenant_id)
        .where(
            Tenant.status == "active",
            Workflow.enabled.is_(True),
            WorkflowFamily.enabled.is_(True),
        )
    ).all()
    found: set[Hashable] = {(row.id, row.checksum) for row in enabled}
    for views in workers.values():
        found.update(matching_profile(view) for view in views)
    found.discard(None)
    return frozenset(found)


def _clear_passed_reasons(
    session_factory: sessionmaker[Session],
    workers: dict[UUID, list[WorkerView]],
    state: "DispatchState",
) -> None:
    """Take back "cannot run" from queued jobs that can, also from those deeper than a
    pass reads. Otherwise they would say so until they reach the head of the queue.

    Some at a time, and only after something new could run them, until none is left.
    Their reason becomes ``NULL``: not looked at yet.
    """
    if state.clearing is None:
        return
    with session_factory() as session:
        session.execute(text("SET LOCAL jit = off"))
        _plan_with_values(session)
        statement = (
            select(
                Job.id.label("job_id"),
                Job.tenant_id,
                Workflow.workflow_family_id.label("family_id"),
                Workflow.name.label("workflow_name"),
                Workflow.version.label("workflow_version"),
                Job.requirements,
                Job.execution_config,
                Job.timeout_seconds,
                Job.scheduling_reason.label("reason"),
                Workflow.id.label("workflow_id"),
                Workflow.checksum,
                Job.session_id,
                BrowserSession.worker_pool_id.label("session_pool_id"),
                BrowserSession.allowed_regions.label("session_regions"),
                Job.secret_refs,
                _job_kind().label("kind"),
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
            .outerjoin(
                BrowserSession,
                (BrowserSession.tenant_id == Job.tenant_id)
                & (BrowserSession.id == Job.session_id),
            )
            .where(
                Tenant.status == "active",
                *_could_go_now(),
                Job.scheduling_reason.in_(_PASSING_REASONS),
            )
            .limit(CANDIDATE_LIMIT)
        )
        if state.clearing:
            kinds = literal(list(state.clearing), ARRAY(Text))
            statement = statement.where(_job_kind() != all_(kinds))
        rows = session.execute(statement).mappings().all()
    can_run: dict[str, bool] = {}
    cleared: dict[JobKey, str | None] = {}
    for row in rows:
        candidate = Candidate(tenant_limit=None, tenant_active=0, **row)
        if candidate.kind not in can_run:
            reason = _why_none_can_take(candidate, workers)
            can_run[candidate.kind] = reason is None or reason in _CAPACITY_REASONS
        if can_run[candidate.kind]:
            cleared[(candidate.tenant_id, candidate.job_id)] = None
        else:
            state.clearing.add(candidate.kind)
    if cleared:
        write_reasons(session_factory, cleared)
    # Done once nothing is left to look at. A job that someone held is found again.
    if not rows or (not cleared and len(rows) < CANDIDATE_LIMIT):
        state.clearing = None
    elif len(state.clearing) > _SEEN_LIMIT:
        state.clearing = None  # the rest is put right as it is read


def _find_unusable_session_jobs(session: Session) -> list[JobKey]:
    """Queued jobs whose session looks unusable. Reads only; the lock decides."""
    idle = func.coalesce(BrowserSession.last_used_at, BrowserSession.created_at)
    timeout = func.make_interval(
        0, 0, 0, 0, 0, 0, BrowserSession.idle_timeout_seconds
    )
    rows = session.execute(
        select(Job.tenant_id, Job.id)
        .join(
            BrowserSession,
            (BrowserSession.tenant_id == Job.tenant_id)
            & (BrowserSession.id == Job.session_id),
        )
        .join(Tenant, Tenant.id == Job.tenant_id)
        .where(
            Tenant.status == "active",
            Job.status == "QUEUED",
            or_(
                BrowserSession.status != "available",
                BrowserSession.expires_at <= func.now(),
                BrowserSession.restore_failed_at.is_not(None),
                # A session in use is not idle.
                and_(
                    func.now() - idle >= timeout,
                    ~active_lease_exists(Job.tenant_id, Job.session_id),
                ),
            ),
        )
        .limit(PLACE_LIMIT)
    )
    return [(row[0], row[1]) for row in rows]


def fail_unusable_session_job(
    session_factory: sessionmaker[Session], key: JobKey
) -> bool:
    """Fail one queued job if, under the locks, its session is still unusable."""
    tenant_id, job_id = key
    try:
        with session_factory.begin() as session:
            session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            job = session.scalar(
                select(Job)
                .where(
                    Job.tenant_id == tenant_id,
                    Job.id == job_id,
                    Job.status == "QUEUED",
                )
                .with_for_update(skip_locked=True)
            )
            if job is None or job.session_id is None:
                return False
            browser_session = lock_session(session, tenant_id, job.session_id)
            if browser_session is None or not session_refusal(
                session, browser_session, database_clock(session)
            ):
                return False
            fail_unusable_session(session, job=job)
            return True
    except OperationalError as error:
        if _is_lock_timeout(error):
            return False
        raise


def _fail_unusable_sessions(session_factory: sessionmaker[Session]) -> None:
    """End the queued jobs that no run can ever be given their session for."""
    with session_factory() as session:
        keys = _find_unusable_session_jobs(session)
    for key in keys:
        with log_context(tenant_id=key[0], job_id=key[1]):
            try:
                fail_unusable_session_job(session_factory, key)
            except Exception:
                logger.exception("could not fail job %s", key[1])


def _log_checksum(
    state: DispatchState, candidate: Candidate, worker: WorkerView
) -> None:
    """Say once that a worker got a job without having the registered code for it.

    With ``enforce`` it gets none. Other code is a warning. No checksum is only
    information: what the worker runs is not known, and an older worker reports none.
    """
    reported = worker.checksums.get(
        (candidate.workflow_name, candidate.workflow_version)
    )
    if reported == candidate.checksum or checksum_mode() is ChecksumMode.ENFORCE:
        return
    key = (worker.id, candidate.workflow_id, candidate.checksum, reported)
    if key in state.checksum_logged:
        return
    if len(state.checksum_logged) >= _SEEN_LIMIT:
        state.checksum_logged.clear()  # some are then said again
    state.checksum_logged.add(key)
    logger.log(
        logging.INFO if reported is None else logging.WARNING,
        "worker %s reports %s for workflow version %s; it still gets its jobs, "
        "because %s is not enforce",
        worker.id,
        "no checksum"
        if reported is None
        else "another checksum than the registered one",
        candidate.workflow_id,
        CHECKSUMS_ENV,
        extra={"tenant_id": candidate.tenant_id, "worker_id": worker.id},
    )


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
    # Whether or not dispatches go out: these jobs can never be placed.
    _fail_unusable_sessions(session_factory)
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
        candidates, passed_over = _find_candidates(session, workers, state)
        could_run = _what_could_run(session, workers)
        if not could_run <= state.could_run:
            state.clearing = set()  # from the start: what held before may not now
        state.could_run = could_run
        # Ranked against stored times, so not this host's clock.
        read_at, started = database_clock(session), time.perf_counter()
    # Forget jobs that are no longer candidates, so the set stays within the limit.
    state.sendable_checked &= {candidate.job_id for candidate in candidates}

    tenants = {
        candidate.tenant_id: TenantSlots(candidate.tenant_limit, candidate.tenant_active)
        for candidate in candidates
    }
    reasons: dict[JobKey, str | None] = {}
    waiting: list[Candidate] = []
    placed = errors = 0
    # Sessions this pass has seen taken: each is given once.
    taken: set[UUID] = set()
    for candidate in candidates:
        if placed >= PLACE_LIMIT:
            break
        if candidate.session_id in taken:
            continue  # ``_mark_sessions_in_use`` says why
        with log_context(tenant_id=candidate.tenant_id, job_id=candidate.job_id):
            try:
                outcome, reason, used = _handle(
                    session_factory,
                    state,
                    candidate,
                    workers,
                    tenants[candidate.tenant_id],
                )
                errors = 0
                if outcome is None:
                    waiting.append(candidate)
            except Exception:
                logger.exception("could not place job %s", candidate.job_id)
                errors += 1
                if errors >= MAX_CONSECUTIVE_ERRORS:
                    raise
                continue
        if candidate.session_id is not None and outcome in (
            Outcome.PLACED,
            Outcome.SESSION_BUSY,
        ):
            taken.add(candidate.session_id)
        if outcome is Outcome.PLACED and used is not None:
            placed += 1
            tenants[candidate.tenant_id].active += 1
            reasons.pop((candidate.tenant_id, candidate.job_id), None)
            tenant_workers = workers[candidate.tenant_id]
            for view in tenant_workers:
                if view.id != used:
                    continue
                _log_checksum(state, candidate, view)
                if view.pool is not None:
                    view.pool.active += 1  # shared by the pool's workers: once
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
    _mark_passed_over(session_factory, passed_over)
    _mark_disabled_workflows(session_factory)
    _mark_sessions_in_use(session_factory)
    # After the loop and the marks, which write what holds for the jobs they look at.
    _clear_passed_reasons(session_factory, workers, state)
    _fail_unsendable(session_factory, state, waiting)
    return placed


def _fail_unsendable(
    session_factory: sessionmaker[Session],
    state: DispatchState,
    waiting: list[Candidate],
) -> None:
    """Fail the jobs that could never be sent, among those nobody tried to place.

    Without this such a job would wait for a worker or for its tenant's limit instead
    of failing. The check needs no lock, as a queued job's input and settings never
    change, so only a job that does not pass is claimed, and checked again there.
    A few inputs are in memory at a time. Each is usually no more than about one
    message, but can be far larger: stored jsonb writes a large float out as an
    integer, so an input that passed the check at submission can grow past the limit.

    A stored value that cannot be loaded raises while it is read, not while it is
    checked, and takes its whole chunk with it. That chunk is then read job by job,
    so only the job concerned is left unchecked. Such a row does not count towards
    giving the check up, as the good jobs between broken ones are not read again and
    any number of them can end up in a row. Only database errors in a row do. (This is
    about jobs nobody tried to place: placing one loads its input too, and there the
    placement loop's own guard applies.)
    """
    unchecked = {
        (candidate.tenant_id, candidate.job_id): candidate
        for candidate in waiting
        if candidate.job_id not in state.sendable_checked
    }
    keys = list(unchecked)
    errors = 0
    for start in range(0, len(keys), SEND_CHECK_CHUNK):
        chunk = keys[start : start + SEND_CHECK_CHUNK]
        try:
            rows = _read_inputs(session_factory, chunk)
        except Exception:
            logger.warning(
                "could not read %d jobs at once; reading them one by one",
                len(chunk),
                exc_info=True,
            )
            rows = None
        for key in chunk:
            candidate = unchecked[key]
            with log_context(tenant_id=candidate.tenant_id, job_id=candidate.job_id):
                try:
                    found = (
                        _read_inputs(session_factory, [key]) if rows is None else rows
                    )
                    row = found.get(key)
                    if row is None:  # no longer queued
                        continue
                    if _sendable(candidate, row):
                        state.sendable_checked.add(candidate.job_id)
                    else:
                        fail_if_unsendable(session_factory, candidate)
                    errors = 0
                except DBAPIError:
                    logger.exception("could not check job %s", candidate.job_id)
                    errors += 1
                    if errors >= MAX_CONSECUTIVE_ERRORS:
                        raise
                except Exception:
                    errors = 0  # the database answered; the stored value is at fault
                    logger.exception("could not check job %s", candidate.job_id)


def _read_inputs(
    session_factory: sessionmaker[Session], keys: list[JobKey]
) -> dict[JobKey, Row[Any]]:
    """What the check needs and the scan did not read, of those still queued."""
    with session_factory() as session:
        rows = session.execute(
            select(
                Job.tenant_id,
                Job.id,
                Job.attempt_count,
                Job.input_payload,
                Job.artifact_policy,
            ).where(
                tuple_(Job.tenant_id, Job.id).in_(keys),
                Job.status == "QUEUED",
            )
        ).all()
    return {(row.tenant_id, row.id): row for row in rows}


def _sendable(candidate: Candidate, row: Row[Any]) -> bool:
    try:
        check_sendable(
            job_id=candidate.job_id,
            attempt_number=row.attempt_count + 1,
            workflow_name=candidate.workflow_name,
            workflow_version=candidate.workflow_version,
            execution_config=candidate.execution_config,
            timeout_seconds=candidate.timeout_seconds,
            input_payload=row.input_payload,
            artifact_policy=row.artifact_policy,
            secret_refs=candidate.secret_refs,
        )
    except NotDispatchable:
        return False
    return True


def _handle(
    session_factory: sessionmaker[Session],
    state: DispatchState,
    candidate: Candidate,
    workers: dict[UUID, list[WorkerView]],
    tenant: TenantSlots,
) -> tuple[Outcome | None, str | None, UUID | None]:
    """One candidate: ``(outcome, reason to show, worker used)``.

    The outcome is ``None`` for a job that waits and was not claimed.
    """
    try:
        needs = _needs_of(candidate)
    except ValueError:
        # Settings no worker could ever be sent: the claim step fails the job.
        return fail_if_unsendable(session_factory, candidate) or Outcome.SKIPPED, None, None
    if isinstance(needs, str):
        if candidate.job_id not in state.unsupported_logged:
            if len(state.unsupported_logged) < _SEEN_LIMIT:
                state.unsupported_logged.add(candidate.job_id)
            logger.warning(
                "job %s has requirements the scheduler cannot evaluate; it stays queued",
                candidate.job_id,
            )
        return None, needs, None

    views = workers.get(candidate.tenant_id, [])
    match = match_workers(needs, views)
    # The worker's reason first: raising the tenant's limit would not help that job.
    reason = match.reason or (TENANT_LIMIT_REACHED if tenant.full else None)
    if reason is not None:
        return None, reason, None
    if tenant.locked:
        return Outcome.SKIPPED, None, None
    outcome = Outcome.SKIPPED
    for worker in match.ranked:
        # Filled or locked since the ranking: no use asking its other workers.
        if worker.pool is not None and (worker.pool.locked or worker.pool.full):
            continue
        outcome = attempt_placement(session_factory, candidate, needs, worker.id, views)
        if outcome is Outcome.PLACED:
            return outcome, None, worker.id
        if outcome is Outcome.WORKFLOW_DISABLED:
            return outcome, WORKFLOW_DISABLED, None
        if outcome is Outcome.TENANT_FULL:
            # Another scheduler took the last slot, or the limit was just lowered.
            tenant.limit = tenant.active
            return outcome, TENANT_LIMIT_REACHED, None
        if outcome is Outcome.TENANT_LOCKED:
            tenant.locked = True
            return outcome, None, None
        if outcome is Outcome.POOL_LOCKED and worker.pool is not None:
            worker.pool.locked = True
            continue  # a worker of another pool, or of none
        if outcome in (Outcome.SKIPPED, Outcome.FAILED, Outcome.SESSION_BUSY):
            return outcome, None, None
        # The worker or its pool was full or unfit once locked, and the views say so:
        # the next one.
    return outcome, match_workers(needs, views).reason, None

