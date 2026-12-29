"""Delete jobs that ended long ago, with their history (off unless a period is set).

A job goes whole or not at all: its events, its attempts, its released session leases
and the job itself, in one transaction, which also writes its entry in the audit log. It
goes only if it ended before the period, and nothing else names it: an artifact row must
have been removed first by the artifact clean-up, which deletes the stored object before
the row (ADR-0012), and an active session lease must have ended (ADR-0020). Audit entries and outbox rows name a job without a foreign key and are left
alone.

Nearly every job has a log, so a log goes with its job: if nothing but logs keeps an old
job, they expire now, and a later pass finds the job free.

The age is that of ``updated_at``: it is on the database clock, and nothing changes a
job after it ended except a manual retry (``jobs/stats.py``). Several schedulers may
clean up at once; each takes jobs the others have not locked, and never waits for one.
"""

import logging
import os
import threading
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Select,
    String,
    and_,
    bindparam,
    delete,
    func,
    literal,
    select,
    tuple_,
)
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.artifacts.kinds import ArtifactKind
from browserfleet_api.artifacts.retention import expire_logs, not_expired
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import SYSTEM, record_all
from browserfleet_api.db.models import (
    Artifact,
    Job,
    JobAttempt,
    JobEvent,
    SessionLease,
    Tenant,
)
from browserfleet_api.jobs.stats import ENDED_STATES

logger = logging.getLogger(__name__)

RETENTION_ENV = "BROWSERFLEET_JOB_RETENTION_DAYS"
# The metrics exporter reads the events of the last 48 hours (ADR-0011).
MIN_DAYS = 7
MAX_DAYS = 3650

# Jobs looked at in one transaction, and events deleted by one statement: a job can
# have any number of progress events.
BATCH_SIZE = 200
EVENTS_AT_ONCE = 5000
# Between two batches, between two passes, and after a pass that failed.
PAUSE_SECONDS = 1.0
INTERVAL_SECONDS = 3600.0
RETRY_SECONDS = 300.0
# For each statement: a slow disk, or a table that a migration has locked.
STATEMENT_SECONDS = 5.0
# How long a stopping scheduler waits for the batch in progress. What is not committed
# by then is rolled back when the process ends.
STOP_SECONDS = 5.0
# A pass ends after this many tenants failed, and the next one goes on behind them: what
# breaks every tenant, such as a locked table, must not cost a try for each. Also how
# many failing tenants are named in the log at a time.
MAX_FAILED_TENANTS = 5
_LOGGED_EVERY = 100_000

# When a job of a page was last changed, and its ID.
Position = tuple[datetime, UUID]


def job_retention_days() -> int | None:
    """How many days ended jobs are kept, or ``None``, the default, for ever."""
    raw = os.environ.get(RETENTION_ENV, "").strip()
    if not raw:
        return None
    try:
        days = int(raw)
    except ValueError:
        days = -1
    if days == 0:
        return None
    if not MIN_DAYS <= days <= MAX_DAYS:
        raise ValueError(
            f"{RETENTION_ENV} must be a whole number of days from {MIN_DAYS} to "
            f"{MAX_DAYS}, or 0 to keep jobs forever"
        )
    return days


class TenantsFailedError(RuntimeError):
    """The pass went on, but the old jobs of some tenants are still there."""


class PassStoppedError(TenantsFailedError):
    """So many tenants failed that the pass left out the ones after them."""


@dataclass(slots=True)
class PassState:
    """What one pass leaves for the next."""

    last_failed: UUID | None = None
    # Failing tenants the log has named; one that works again is taken out.
    named: set[UUID] = field(default_factory=set[UUID])


@dataclass(frozen=True, slots=True)
class Batch:
    found: int  # jobs that ended before the period, on this page
    deleted: int
    last: Position | None  # the page's last job
    kept: int = 0  # because an artifact or a session lease names them
    expiring: int = 0  # those of them whose logs expire now


def _expired(tenant_id: UUID, days: int) -> tuple[ColumnElement[bool], ...]:
    """What every deleted job must meet. The one place that decides it."""
    if not MIN_DAYS <= days <= MAX_DAYS:
        raise ValueError(f"the period must be {MIN_DAYS} to {MAX_DAYS} days")
    # Written into the statement, so that the planner can match the partial index
    # ``ix_jobs_tenant_ended``.
    ended = bindparam(
        "ended", ENDED_STATES, type_=String(), expanding=True, literal_execute=True
    )
    return (
        Job.tenant_id == tenant_id,
        Job.status.in_(ended),
        Job.updated_at < func.now() - timedelta(days=days),
    )


def _page(
    tenant_id: UUID, *, days: int, after: Position | None, limit: int
) -> Select[tuple[UUID, datetime]]:
    """The tenant's jobs that ended before the period, the oldest first."""
    page = (
        select(Job.id, Job.updated_at)
        .where(*_expired(tenant_id, days))
        .order_by(Job.updated_at, Job.id)
        .limit(limit)
    )
    if after is not None:
        # Past the jobs that stay, and past what was just deleted: that remains in the
        # index until a vacuum.
        page = page.where(
            tuple_(Job.updated_at, Job.id)
            > tuple_(literal(after[0]), literal(after[1]))
        )
    return page


def _still_named(
    session: Session, tenant_id: UUID, job_ids: Sequence[UUID]
) -> tuple[set[UUID], set[UUID]]:
    """The jobs that an artifact or an active session lease names. They stay.

    And those of them that only logs name, of which one has not expired yet.
    """
    is_log = Artifact.artifact_type == ArtifactKind.LOG.value
    named: set[UUID] = set()
    only_logs: set[UUID] = set()
    for job_id, may_expire in session.execute(
        select(
            Artifact.job_id,
            and_(func.bool_and(is_log), func.bool_or(not_expired())),
        )
        .where(Artifact.tenant_id == tenant_id, Artifact.job_id.in_(job_ids))
        .group_by(Artifact.job_id)
    ):
        named.add(job_id)
        if may_expire:
            only_logs.add(job_id)
    leased = set(
        session.scalars(
            select(SessionLease.job_id).where(
                SessionLease.tenant_id == tenant_id,
                SessionLease.job_id.in_(job_ids),
                SessionLease.status == "active",
            )
        )
    )
    return named | leased, only_logs - leased


def _delete_page(
    session: Session, tenant_id: UUID, *, days: int, after: Position | None, limit: int
) -> Batch:
    session.execute(
        select(
            func.set_config(
                "statement_timeout", f"{int(STATEMENT_SECONDS * 1000)}ms", True
            )
        )
    )
    page = session.execute(_page(tenant_id, days=days, after=after, limit=limit)).all()
    if not page:
        return Batch(0, 0, None)
    ids = [job_id for job_id, _ in page]
    # Before any lock: jobs that stay would be locked, and so written, at every pass.
    named, only_logs = _still_named(session, tenant_id, ids)
    wanted = [job_id for job_id in ids if job_id not in named or job_id in only_logs]
    held: dict[UUID, tuple[str, datetime]] = {}
    expiring = 0
    if wanted:
        # The job before its attempts, as everywhere else (ADR-0008). Asked again
        # whether it ended: it may have been retried since. A locked one is left for
        # the next pass.
        held = {
            job_id: (status, ended_at)
            for job_id, status, ended_at in session.execute(
                select(Job.id, Job.status, Job.updated_at)
                .where(*_expired(tenant_id, days), Job.id.in_(wanted))
                .with_for_update(skip_locked=True)
            )
        }
    if held:
        # Whoever adds a row that names a job locks the job first, so from here on
        # nothing new can. This also sees what was added before the lock.
        still_named, only_logs = _still_named(session, tenant_id, list(held))
        named = (named - held.keys()) | still_named
        if only_logs:
            expiring = expire_logs(session, tenant_id, list(only_logs))
    gone = {job_id: ended for job_id, ended in held.items() if job_id not in named}
    if gone:
        _delete_jobs(session, tenant_id, list(gone), days=days)
        # Last, as everywhere: it locks the tenant's key.
        record_all(
            session,
            SYSTEM,
            tenant_id=tenant_id,
            action=Action.JOB_DELETED,
            entries=[
                (
                    job_id,
                    {
                        "final_status": status,
                        "ended_at": ended_at,
                        "retention_days": days,
                    },
                )
                for job_id, (status, ended_at) in gone.items()
            ],
        )
    last = (page[-1][1], page[-1][0])
    return Batch(len(page), len(gone), last, kept=len(named), expiring=expiring)


def _delete_jobs(
    session: Session, tenant_id: UUID, job_ids: Sequence[UUID], *, days: int
) -> None:
    """Delete locked jobs and all their history."""
    some_events = (
        select(JobEvent.id)
        .where(JobEvent.tenant_id == tenant_id, JobEvent.job_id.in_(job_ids))
        .limit(EVENTS_AT_ONCE)
    )
    while (
        _rows_deleted(
            session,
            delete(JobEvent).where(
                JobEvent.tenant_id == tenant_id, JobEvent.id.in_(some_events)
            ),
        )
        == EVENTS_AT_ONCE
    ):
        pass
    # Only ended ones: a job with an active lease is not here.
    _rows_deleted(
        session,
        delete(SessionLease).where(
            SessionLease.tenant_id == tenant_id,
            SessionLease.job_id.in_(job_ids),
            SessionLease.status != "active",
        ),
    )
    _rows_deleted(
        session,
        delete(JobAttempt).where(
            JobAttempt.tenant_id == tenant_id, JobAttempt.job_id.in_(job_ids)
        ),
    )
    # Checked once more by the statement that deletes, though the rows are locked.
    gone = _rows_deleted(
        session,
        delete(Job).where(*_expired(tenant_id, days), Job.id.in_(job_ids)),
    )
    if gone != len(job_ids):  # never keep a job without its history
        raise RuntimeError("a locked job changed while it was being deleted")


def _rows_deleted(session: Session, statement: Any) -> int:
    result: Any = session.execute(
        statement.execution_options(synchronize_session=False)
    )
    return result.rowcount


def delete_batch(
    session_factory: sessionmaker[Session],
    tenant_id: UUID,
    *,
    days: int,
    after: Position | None = None,
    limit: int = BATCH_SIZE,
) -> Batch:
    """Look at up to ``limit`` old jobs of a tenant and delete those that may go."""
    with session_factory.begin() as session:
        return _delete_page(session, tenant_id, days=days, after=after, limit=limit)


def delete_expired_jobs(
    session_factory: sessionmaker[Session],
    stop: threading.Event,
    *,
    days: int,
    pause: float = PAUSE_SECONDS,
    limit: int = BATCH_SIZE,
    state: PassState | None = None,
) -> int:
    """One pass over the ended jobs of every tenant, active or not.

    A tenant that fails does not keep the others from their turn. The pass still ends
    with ``TenantsFailedError``, or with the database's own error if that does not
    answer any more.
    """
    state = state or PassState()
    deleted = logged = failed = 0
    kept = expiring = 0
    try:
        with session_factory() as session:
            tenants = session.scalars(select(Tenant.id).order_by(Tenant.id)).all()
        last = state.last_failed
        if last is not None:
            # Behind the one that failed last, so that every tenant gets its turn
            # however many before it fail.
            tenants = sorted(tenants, key=lambda tenant_id: tenant_id <= last)
        for number, tenant_id in enumerate(tenants, 1):
            after: Position | None = None
            try:
                while not stop.is_set():
                    batch = delete_batch(
                        session_factory, tenant_id, days=days, after=after, limit=limit
                    )
                    # Only what is committed: a page that fails is in no count.
                    deleted += batch.deleted
                    kept += batch.kept
                    expiring += batch.expiring
                    after = batch.last
                    if deleted - logged >= _LOGGED_EVERY:
                        logger.info("%d old jobs deleted so far", deleted)
                        logged = deleted
                    if batch.found:
                        stop.wait(pause)
                    # Unlike old outbox rows, a page of jobs that stay says nothing
                    # about the ones after it.
                    if batch.found < limit:
                        state.named.discard(tenant_id)
                        break
            except Exception:
                failed += 1
                state.last_failed = tenant_id
                if not stop.is_set():
                    # Raises in an outage, which is not this tenant's failure.
                    with session_factory() as session:
                        session.execute(select(1))
                if tenant_id not in state.named and (
                    len(state.named) < MAX_FAILED_TENANTS
                ):
                    state.named.add(tenant_id)
                    logger.exception(
                        "deleting the old jobs of a tenant failed; not said again "
                        "until it works",
                        extra={"tenant_id": tenant_id},
                    )
                if failed >= MAX_FAILED_TENANTS and number < len(tenants):
                    # From inside the handler, so that the log shows the last cause.
                    raise PassStoppedError(
                        f"{failed} tenants failed; {len(tenants) - number} not tried"
                    )
        if failed:
            raise TenantsFailedError(
                f"the old jobs of {failed} tenant(s) could not be deleted"
            )
    finally:
        if deleted:
            logger.info(
                "deleted %d job(s) that ended more than %d day(s) ago, with their "
                "events and attempts",
                deleted,
                days,
            )
        if kept:
            logger.info(
                "%d job(s) that ended more than %d day(s) ago stay for now, because an "
                "artifact or a session lease still names them; the logs of %d of them "
                "expire now",
                kept,
                days,
                expiring,
            )
    return deleted


def run_retention(
    session_factory: sessionmaker[Session],
    stop: threading.Event,
    *,
    days: int,
    interval: float = INTERVAL_SECONDS,
    retry: float = RETRY_SECONDS,
    pause: float = PAUSE_SECONDS,
    limit: int = BATCH_SIZE,
) -> None:
    """Delete now and then every ``interval`` until ``stop`` is set.

    A failed pass never ends the loop.
    """
    state = PassState()
    failing: str | None = None
    while not stop.is_set():
        try:
            delete_expired_jobs(
                session_factory, stop, days=days, pause=pause, limit=limit, state=state
            )
        except Exception as error:
            what = "deleting old jobs failed"
            if isinstance(error, PassStoppedError):
                what += " for many tenants, perhaps all"
            elif isinstance(error, TenantsFailedError):
                what += " for some tenants"
            # Said once, and again when it changes: a few tenants that always fail must
            # not hide what stops all of them, or an outage.
            if what != failing:
                logger.exception(
                    "%s; scheduling goes on, retrying every %g s", what, retry
                )
            failing = what
        else:
            # A pass that was stopped may not have reached the tenant that failed.
            if failing and not stop.is_set():
                logger.info("deleting old jobs works again")
            failing = None
        stop.wait(retry if failing else interval)


@contextmanager
def job_retention(
    session_factory: sessionmaker[Session], stop: threading.Event, *, days: int | None
) -> Generator[None]:
    """Delete old jobs beside what runs in this block, or do nothing without a period.

    On a thread with a connection of its own, so that placing jobs never waits for it.
    Leaving the block sets ``stop``.
    """
    if days is None:
        logger.info("ended jobs are kept forever: %s is not set, or 0", RETENTION_ENV)
        yield
        return
    logger.info("jobs are deleted %d day(s) after they ended", days)
    thread = threading.Thread(
        target=run_retention,
        args=(session_factory, stop),
        kwargs={"days": days},
        name="job-retention",
        daemon=True,  # the exit of the process never waits for the database
    )
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(STOP_SECONDS)
