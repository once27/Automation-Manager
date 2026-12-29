"""The exclusive lease of a persistent session, held by one attempt (ADR-0020).

A lease is taken in the placement transaction, with the attempt, and ends where the
attempt stops being ``DISPATCHED`` or ``RUNNING``. After a success with a new state it
is held on until the API has checked the upload, so that the next job cannot start
with the old state.

Lock order: family, job, workflow, **session row**, tenant, pool, worker. Every
function here that writes takes the session row first, so call it before a tenant,
pool or worker row is locked. Times are on the database clock. Callers own the
transaction.
"""

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from browserfleet_api.db.models import BrowserSession, SessionLease, SessionSnapshot
from browserfleet_api.sessions.crypto import MAX_SEALED_BYTES
from browserfleet_api.workers.protocol import SessionStateReport

# How long a lease is held after ``job.completed`` for the upload to be checked.
SAVE_HOLD = timedelta(minutes=5)
# How long a session is held back after a lost run. Its worker may be cut off and not
# yet have ended the browser that acts with the login.
LOSS_HOLD = timedelta(seconds=60)

SessionRefusal = Literal["revoked", "expired", "restore_failed"]


class LeaseOutcome(StrEnum):
    """What became of the session's state; in ``session_leases.outcome``."""

    SAVED = "saved"
    UNCHANGED = "unchanged"  # there was nothing to save
    RUN_FAILED = "run_failed"  # also cancelled, rejected, expired: nothing was saved
    NOT_SENT = "not_sent"  # the run succeeded without a new state
    REFUSED = "refused"  # an upload that could not be accepted
    SUPERSEDED = "superseded"  # reset or revoked since the grant
    LOST = "lost"  # the run was declared lost


def _clock(session: Session) -> datetime:
    return session.scalars(select(func.clock_timestamp())).one()


def lock_session(
    session: Session, tenant_id: UUID, session_id: UUID
) -> BrowserSession | None:
    """The session row, locked until the transaction ends, read fresh."""
    return session.scalars(
        select(BrowserSession)
        .where(BrowserSession.tenant_id == tenant_id, BrowserSession.id == session_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).one_or_none()


def unusable_reason(
    browser_session: BrowserSession, now: datetime
) -> SessionRefusal | None:
    """Why no new run may use the session, or None.

    ``restore_failed``: a run could not open or read the saved state, so no other is
    given it until the session is reset. It is said last: a session that is also over
    is revoked or expired.

    Both ends of its life count: the maximum lifetime, and the idle time since it was
    last used (since it was made, if never). A session in use is not idle: do not
    apply this to the run that holds the lease.
    """
    if browser_session.status == "revoked":
        return "revoked"
    last = browser_session.last_used_at or browser_session.created_at
    idle = timedelta(seconds=browser_session.idle_timeout_seconds)
    ends = browser_session.expires_at
    if (
        browser_session.status == "expired"
        or (ends is not None and now >= ends)
        or now - last >= idle
    ):
        return "expired"
    if browser_session.restore_failed_at is not None:
        return "restore_failed"
    return None


def idle_ends_at() -> ColumnElement[datetime]:
    """When the idle time of a session ends, as SQL; see ``unusable_reason``."""
    return func.coalesce(
        BrowserSession.last_used_at, BrowserSession.created_at
    ) + func.make_interval(0, 0, 0, 0, 0, 0, BrowserSession.idle_timeout_seconds)


def count_saved_logins(session: Session) -> int:
    """Sessions with a saved state that a key would open: a run could still use them.

    For the warning at startup, across all tenants: it returns a number only.
    """
    return session.scalars(
        select(func.count())
        .select_from(BrowserSession)
        .where(
            BrowserSession.status == "available",
            BrowserSession.restore_failed_at.is_(None),  # needs a reset, key or not
            or_(
                BrowserSession.expires_at.is_(None),
                BrowserSession.expires_at > func.now(),
            ),
            idle_ends_at() > func.now(),
            exists().where(
                SessionSnapshot.tenant_id == BrowserSession.tenant_id,
                SessionSnapshot.session_id == BrowserSession.id,
                SessionSnapshot.status == "current",
                SessionSnapshot.wrapped_key.is_not(None),
            ),
        )
    ).one()


def active_lease_exists(
    tenant_id: InstrumentedAttribute[UUID],
    session_id: InstrumentedAttribute[UUID | None],
) -> ColumnElement[bool]:
    """For a query of jobs: is this job's session in use?

    ``active_lease_exists(Job.tenant_id, Job.session_id)``.
    """
    return exists().where(
        and_(
            SessionLease.tenant_id == tenant_id,
            SessionLease.session_id == session_id,
            SessionLease.status == "active",
        )
    )


def session_taken(
    tenant_id: InstrumentedAttribute[UUID] | UUID,
    session_id: InstrumentedAttribute[UUID | None] | UUID,
) -> ColumnElement[bool]:
    """Whether no run may begin with the session yet: one has it, or one that was
    lost less than ``LOSS_HOLD`` ago had it."""
    return exists().where(
        and_(
            SessionLease.tenant_id == tenant_id,
            SessionLease.session_id == session_id,
            or_(
                SessionLease.status == "active",
                and_(
                    SessionLease.status == "expired",
                    SessionLease.outcome == LeaseOutcome.LOST.value,
                    SessionLease.released_at > func.clock_timestamp() - LOSS_HOLD,
                ),
            ),
        )
    )


def is_session_taken(session: Session, tenant_id: UUID, session_id: UUID) -> bool:
    """``session_taken``, asked of one session with its row held."""
    return bool(session.scalar(select(session_taken(tenant_id, session_id))))


def active_lease(
    session: Session, tenant_id: UUID, session_id: UUID
) -> SessionLease | None:
    return session.scalars(
        select(SessionLease)
        .where(
            SessionLease.tenant_id == tenant_id,
            SessionLease.session_id == session_id,
            SessionLease.status == "active",
        )
        .execution_options(populate_existing=True)
    ).one_or_none()


def lease_of_attempt(
    session: Session, tenant_id: UUID, job_id: UUID, attempt_id: UUID
) -> SessionLease | None:
    return session.scalars(
        select(SessionLease)
        .where(
            SessionLease.tenant_id == tenant_id,
            SessionLease.job_id == job_id,
            SessionLease.attempt_id == attempt_id,
        )
        .execution_options(populate_existing=True)
    ).one_or_none()


def take_lease(
    session: Session,
    *,
    browser_session: BrowserSession,
    job_id: UUID,
    worker_id: UUID,
    attempt_id: UUID,
    expires_at: datetime,
) -> SessionLease | None:
    """The lease of a new attempt, or None while the session is taken.

    ``browser_session`` must come from ``lock_session`` in this transaction. Whether
    it may be used at all is the caller's question (``unusable_reason``).
    """
    if is_session_taken(session, browser_session.tenant_id, browser_session.id):
        return None
    version = browser_session.storage_version
    lease = SessionLease(
        tenant_id=browser_session.tenant_id,
        session_id=browser_session.id,
        job_id=job_id,
        worker_id=worker_id,
        attempt_id=attempt_id,
        base_version=None if version is None else int(version),
        status="active",
        expires_at=expires_at,
    )
    session.add(lease)
    session.flush()
    return lease


def _locked_lease(
    session: Session, tenant_id: UUID, job_id: UUID, attempt_id: UUID
) -> tuple[BrowserSession, SessionLease] | None:
    """The attempt's lease if it is still active, with its session locked."""
    found = lease_of_attempt(session, tenant_id, job_id, attempt_id)
    if found is None:
        return None
    browser_session = lock_session(session, tenant_id, found.session_id)
    # Read again: it may have ended while this waited for the session.
    lease = lease_of_attempt(session, tenant_id, job_id, attempt_id)
    if browser_session is None or lease is None or lease.status != "active":
        return None
    return browser_session, lease


def _discard_uploads(session: Session, lease: SessionLease) -> None:
    """Snapshots of this attempt that did not become current are of no use."""
    for snapshot in session.scalars(
        select(SessionSnapshot).where(
            SessionSnapshot.tenant_id == lease.tenant_id,
            SessionSnapshot.session_id == lease.session_id,
            SessionSnapshot.attempt_id == lease.attempt_id,
            SessionSnapshot.status.in_(("pending", "declared")),
        )
    ):
        snapshot.status = "discarded"
        snapshot.wrapped_key = None


def end_lease(
    session: Session,
    *,
    tenant_id: UUID,
    job_id: UUID,
    attempt_id: UUID,
    outcome: LeaseOutcome,
    saved_version: int | None = None,
    not_saved_reason: str | None = None,
) -> bool:
    """End the attempt's lease; False if it has none that is active.

    Unless the outcome is ``SAVED``, what the attempt uploaded is discarded. Safe to
    call for a job without a session and to repeat.
    """
    found = _locked_lease(session, tenant_id, job_id, attempt_id)
    if found is None:
        return False
    browser_session, lease = found
    now = _clock(session)
    lease.status = "expired" if outcome is LeaseOutcome.LOST else "released"
    lease.outcome = outcome.value
    lease.released_at = now
    lease.saved_version = saved_version
    lease.not_saved_reason = not_saved_reason
    browser_session.last_used_at = now
    if outcome is not LeaseOutcome.SAVED:
        _discard_uploads(session, lease)
    session.flush()
    return True


def settle_completed_run(
    session: Session,
    *,
    tenant_id: UUID,
    job_id: UUID,
    attempt_id: UUID,
    report: SessionStateReport | None,
) -> bool:
    """What ``job.completed`` means for the session of the attempt.

    True if an upload now waits to be checked: its snapshot is ``declared`` and the
    lease is held for ``SAVE_HOLD``. Otherwise the lease has ended and the last good
    state stays.
    """
    found = _locked_lease(session, tenant_id, job_id, attempt_id)
    if found is None:
        return False
    browser_session, lease = found

    def end(outcome: LeaseOutcome, reason: str | None = None) -> bool:
        end_lease(
            session,
            tenant_id=tenant_id,
            job_id=job_id,
            attempt_id=attempt_id,
            outcome=outcome,
            not_saved_reason=reason,
        )
        return False

    if report is None or not report.saved:
        return end(LeaseOutcome.NOT_SENT, None if report is None else report.reason)
    # A reset or a revocation raises the generation, so look for any of this attempt.
    snapshot = session.scalars(
        select(SessionSnapshot).where(
            SessionSnapshot.tenant_id == tenant_id,
            SessionSnapshot.session_id == lease.session_id,
            SessionSnapshot.attempt_id == attempt_id,
            SessionSnapshot.status == "pending",
            SessionSnapshot.version == report.version,
        )
    ).one_or_none()
    # Idle time does not count against a session that is in use.
    now = _clock(session)
    ends = browser_session.expires_at
    if (
        browser_session.status != "available"
        or (ends is not None and now >= ends)
        or (snapshot is not None and snapshot.generation != browser_session.generation)
    ):
        return end(LeaseOutcome.SUPERSEDED)
    if (
        snapshot is None
        or report.size_bytes is None
        or report.size_bytes > MAX_SEALED_BYTES
    ):
        return end(LeaseOutcome.REFUSED)
    snapshot.status = "declared"
    snapshot.size_bytes = report.size_bytes
    snapshot.checksum = report.checksum
    lease.expires_at = now + SAVE_HOLD
    session.flush()
    return True


def declared_snapshot_of_job(
    session: Session, tenant_id: UUID, job_id: UUID
) -> SessionSnapshot | None:
    """The upload of this job that waits to be checked, if there is one."""
    return session.scalars(
        select(SessionSnapshot)
        .join(
            SessionLease,
            and_(
                SessionLease.tenant_id == SessionSnapshot.tenant_id,
                SessionLease.session_id == SessionSnapshot.session_id,
                SessionLease.attempt_id == SessionSnapshot.attempt_id,
            ),
        )
        .where(
            SessionLease.tenant_id == tenant_id,
            SessionLease.job_id == job_id,
            SessionLease.status == "active",
            SessionSnapshot.status == "declared",
        )
    ).one_or_none()


def find_overdue_saves(session: Session, *, limit: int = 100) -> list[SessionLease]:
    """Held leases whose upload was not accepted in time, of every tenant.

    For the clean-up, which ends each with ``REFUSED``.
    """
    return list(
        session.scalars(
            select(SessionLease)
            .where(
                SessionLease.status == "active",
                SessionLease.expires_at < func.clock_timestamp(),
                exists().where(
                    SessionSnapshot.tenant_id == SessionLease.tenant_id,
                    SessionSnapshot.session_id == SessionLease.session_id,
                    SessionSnapshot.attempt_id == SessionLease.attempt_id,
                    SessionSnapshot.status == "declared",
                ),
            )
            .order_by(SessionLease.expires_at)
            .limit(limit)
        )
    )


def mark_restore_failed(session: Session, tenant_id: UUID, session_id: UUID) -> None:
    """A run could not restore the state: the session is flagged for a reset."""
    browser_session = lock_session(session, tenant_id, session_id)
    if browser_session is not None:
        browser_session.restore_failed_at = _clock(session)
        session.flush()
