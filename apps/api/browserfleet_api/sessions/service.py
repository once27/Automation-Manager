"""Make, read, revoke and reset persistent sessions (ADR-0020).

Revoke and reset lock only the session row, commit, and then touch jobs in
transactions of their own: a placement locks the job before the session, so nothing
may lock the session and then a job.
"""

import ipaddress
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import Actor, record
from browserfleet_api.db.models import (
    BrowserSession,
    Job,
    SessionLease,
    SessionSnapshot,
    WorkerPool,
    WorkflowFamily,
)
from browserfleet_api.jobs.service import cancel_job, database_clock
from browserfleet_api.sessions.leases import (
    LeaseOutcome,
    active_lease,
    declared_snapshot_of_job,
    end_lease,
    lock_session,
    unusable_reason,
)
from browserfleet_api.workers.pools import find_pool

MAX_SESSION_NAME = 160
MAX_WORKFLOWS = 20
MAX_ORIGINS = 20  # as in the grant (``workers/protocol.py``)
MAX_REGIONS = 20
MAX_ORIGIN_LENGTH = 300
# Owner, 2026-12-28: idle 7 days and lifetime 30 days unless said otherwise.
MIN_TIMEOUT = timedelta(hours=1)
DEFAULT_IDLE = timedelta(days=7)
MAX_IDLE = timedelta(days=90)
DEFAULT_LIFETIME = timedelta(days=30)
MAX_LIFETIME = timedelta(days=365)

# ``needs_reset``: a run could not open the saved state, so no job is taken until a
# reset.
SessionStatus = Literal["available", "in_use", "needs_reset", "revoked", "expired"]

# The same rule as ``browserfleet_worker.job_secrets.is_exact_origin``: the worker
# refuses a grant with any other origin. ``test_phase10_session_api.py`` compares them.
_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
_ORIGIN = re.compile(
    rf"(https?)://(\[[0-9a-f:]+\]|{_LABEL}(?:\.{_LABEL})*)(?::([1-9][0-9]{{0,4}}))?"
)
_DEFAULT_PORTS = {"http": "80", "https": "443"}


def is_exact_origin(text: str) -> bool:
    """Whether this is scheme, host and port just as a browser writes them."""
    match = _ORIGIN.fullmatch(text)
    if match is None:
        return False
    scheme, host, port = match.groups()
    if port is not None and (port == _DEFAULT_PORTS[scheme] or int(port) > 65535):
        return False
    try:
        if host.startswith("["):
            address = ipaddress.IPv6Address(host[1:-1])
            return address.ipv4_mapped is None and address.compressed == host[1:-1]
        if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", host.rpartition(".")[2]):
            # A browser reads this as an IPv4 address, in whatever form it is.
            return str(ipaddress.IPv4Address(host)) == host
    except ValueError:
        return False
    return len(host) <= 253


class SessionNotFoundError(Exception):
    """No session of this tenant has the ID."""


class SessionNameTakenError(Exception):
    pass


class SessionUnavailableError(Exception):
    """Revoked or expired: it cannot be reset."""


class UnknownWorkflowError(Exception):
    """A name that is no workflow family of the tenant."""


@dataclass(frozen=True, slots=True)
class SessionView:
    """One session as the API shows it: no object key, data key or link."""

    row: BrowserSession
    status: SessionStatus
    worker_pool: str | None
    current_job_id: UUID | None
    # When it ends if it is not used; None while in use and once it has ended.
    idle_expires_at: datetime | None


def create_session(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    name: str,
    browser: str,
    workflows: Sequence[str],
    origins: Sequence[str],
    worker_pool: str | None,
    regions: Sequence[str],
    idle_timeout: timedelta,
    max_lifetime: timedelta,
) -> BrowserSession:
    """Raises ``UnknownWorkflowError``, ``PoolNotFoundError`` or
    ``SessionNameTakenError``."""
    known = session.scalar(
        select(func.count())
        .select_from(WorkflowFamily)
        .where(
            WorkflowFamily.tenant_id == tenant_id,
            WorkflowFamily.name.in_(list(workflows)),
        )
    )
    if known != len(set(workflows)):
        raise UnknownWorkflowError
    pool_id = (
        None
        if worker_pool is None
        else find_pool(session, tenant_id=tenant_id, name=worker_pool).id
    )
    row = BrowserSession(
        tenant_id=tenant_id,
        name=name,
        browser=browser,
        session_mode="persistent",
        worker_pool_id=pool_id,
        allowed_workflows=list(workflows),
        allowed_origins=list(origins),
        allowed_regions=list(regions),
        idle_timeout_seconds=int(idle_timeout.total_seconds()),
        expires_at=database_clock(session) + max_lifetime,
        created_by=actor.user_id,
    )
    session.add(row)
    try:
        session.flush()
    except IntegrityError as error:
        diagnostic = getattr(error.orig, "diag", None)
        if (
            getattr(diagnostic, "constraint_name", None)
            == "uq_browser_sessions_tenant_name"
        ):
            raise SessionNameTakenError from error
        raise
    session.refresh(row)
    record(
        session,
        actor,
        tenant_id=tenant_id,
        action=Action.SESSION_CREATED,
        target_id=row.id,
        expires_at=row.expires_at,
        idle_timeout_seconds=row.idle_timeout_seconds,
    )
    return row


def get_session(session: Session, *, tenant_id: UUID, session_id: UUID) -> SessionView:
    row = session.scalars(
        select(BrowserSession)
        .where(BrowserSession.tenant_id == tenant_id, BrowserSession.id == session_id)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if row is None:
        raise SessionNotFoundError
    return _views(session, tenant_id, [row])[0]


def list_sessions(
    session: Session, *, tenant_id: UUID, limit: int, offset: int
) -> list[SessionView]:
    """Oldest first."""
    rows = session.scalars(
        select(BrowserSession)
        .where(BrowserSession.tenant_id == tenant_id)
        .order_by(BrowserSession.created_at, BrowserSession.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return _views(session, tenant_id, rows)


def _views(
    session: Session, tenant_id: UUID, rows: Sequence[BrowserSession]
) -> list[SessionView]:
    ids = [row.id for row in rows]
    in_use: dict[UUID, UUID] = {
        session_id: job_id
        for session_id, job_id in session.execute(
            select(SessionLease.session_id, SessionLease.job_id).where(
                SessionLease.tenant_id == tenant_id,
                SessionLease.session_id.in_(ids),
                SessionLease.status == "active",
            )
        )
    }
    pools: dict[UUID, str] = {
        pool_id: name
        for pool_id, name in session.execute(
            select(WorkerPool.id, WorkerPool.name).where(
                WorkerPool.tenant_id == tenant_id,
                WorkerPool.id.in_([row.worker_pool_id for row in rows]),
            )
        )
    }
    now = database_clock(session)
    views: list[SessionView] = []
    for row in rows:
        job_id = in_use.get(row.id)
        status = _status(row, now, in_use=job_id is not None)
        idle_end = None
        if status in ("available", "needs_reset") and job_id is None:
            last = row.last_used_at or row.created_at
            idle_end = last + timedelta(seconds=row.idle_timeout_seconds)
        views.append(
            SessionView(
                row=row,
                status=status,
                worker_pool=(
                    None
                    if row.worker_pool_id is None
                    else pools.get(row.worker_pool_id)
                ),
                current_job_id=job_id,
                idle_expires_at=idle_end,
            )
        )
    return views


def _status(row: BrowserSession, now: datetime, *, in_use: bool) -> SessionStatus:
    reason = unusable_reason(row, now)
    if reason == "revoked":
        return "revoked"
    # A session in use is not idle; only its lifetime can have ended.
    ended = row.status == "expired" or (
        row.expires_at is not None and now >= row.expires_at
    )
    if ended or (not in_use and reason == "expired"):
        return "expired"
    if row.restore_failed_at is not None:
        return "needs_reset"
    return "in_use" if in_use else "available"


def history(
    session: Session, *, tenant_id: UUID, session_id: UUID, limit: int, offset: int
) -> list[SessionLease]:
    """The runs that had the session, newest first."""
    found = session.scalar(
        select(BrowserSession.id).where(
            BrowserSession.tenant_id == tenant_id, BrowserSession.id == session_id
        )
    )
    if found is None:
        raise SessionNotFoundError
    return list(
        session.scalars(
            select(SessionLease)
            .where(
                SessionLease.tenant_id == tenant_id,
                SessionLease.session_id == session_id,
            )
            .order_by(SessionLease.created_at.desc(), SessionLease.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )


def _end_held_lease(session: Session, lease: SessionLease | None) -> None:
    """A lease held after a success, for an upload that will now never be accepted.

    Nothing else would end it: its snapshot is discarded here, and the clean-up looks
    for overdue leases by their ``declared`` snapshot.
    """
    if lease is None or lease.attempt_id is None:
        return
    declared = declared_snapshot_of_job(session, lease.tenant_id, lease.job_id)
    if declared is not None:
        end_lease(
            session,
            tenant_id=lease.tenant_id,
            job_id=lease.job_id,
            attempt_id=lease.attempt_id,
            outcome=LeaseOutcome.SUPERSEDED,
        )


def revoke_session(
    session: Session, actor: Actor, *, tenant_id: UUID, session_id: UUID
) -> UUID | None:
    """Destroy the data keys and refuse every further use, for good.

    Safe to repeat. Returns the job that holds the lease, for ``cancel_revoked_run``
    once this transaction has committed.
    """
    row = lock_session(session, tenant_id, session_id)
    if row is None:
        raise SessionNotFoundError
    lease = active_lease(session, tenant_id, session_id)
    job_id = None if lease is None else lease.job_id
    if row.status != "revoked":
        _end_held_lease(session, lease)
        row.status = "revoked"
        row.revoked_at = database_clock(session)
        row.generation += 1
        row.storage_ref = None
        row.storage_version = None
        session.execute(
            update(SessionSnapshot)
            .where(
                SessionSnapshot.tenant_id == tenant_id,
                SessionSnapshot.session_id == session_id,
            )
            .values(status="discarded", wrapped_key=None)
        )
        record(
            session,
            actor,
            tenant_id=tenant_id,
            action=Action.SESSION_REVOKED,
            target_id=row.id,
            generation=row.generation,
        )
    return job_id


def cancel_revoked_run(
    session: Session, actor: Actor, *, tenant_id: UUID, job_id: UUID
) -> None:
    """Ask the worker to stop the run that has a revoked session.

    A transaction of its own, which holds no session row. A run that has ended
    meanwhile is left alone.
    """
    job = session.scalars(
        select(Job)
        .where(Job.tenant_id == tenant_id, Job.id == job_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if job is None or job.status not in ("DISPATCHED", "RUNNING"):
        return
    cancel_job(
        session, tenant_id=tenant_id, job_id=job_id, expected_version=job.version
    )
    record(
        session,
        actor,
        tenant_id=tenant_id,
        action=Action.JOB_CANCEL_REQUESTED,
        target_id=job_id,
    )


def reset_session(
    session: Session, actor: Actor, *, tenant_id: UUID, session_id: UUID
) -> None:
    """Throw the saved state away. A run that has the session goes on, and what it
    saves is refused: its generation is no longer the session's."""
    row = lock_session(session, tenant_id, session_id)
    if row is None:
        raise SessionNotFoundError
    lease = active_lease(session, tenant_id, session_id)
    if _status(row, database_clock(session), in_use=lease is not None) in (
        "revoked",
        "expired",
    ):
        raise SessionUnavailableError
    _end_held_lease(session, lease)
    row.generation += 1
    row.storage_ref = None
    row.storage_version = None
    row.restore_failed_at = None
    session.execute(
        update(SessionSnapshot)
        .where(
            SessionSnapshot.tenant_id == tenant_id,
            SessionSnapshot.session_id == session_id,
            # A pending one is of the run that goes on; it cannot become current.
            SessionSnapshot.status.in_(("current", "declared")),
        )
        .values(status="discarded", wrapped_key=None)
    )
    record(
        session,
        actor,
        tenant_id=tenant_id,
        action=Action.SESSION_RESET,
        target_id=row.id,
        generation=row.generation,
    )
