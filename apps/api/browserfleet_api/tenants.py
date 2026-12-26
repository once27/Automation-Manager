"""Suspend and resume a tenant (ADR-0014).

Every function works in the caller's transaction, records its change there and never
commits. The rest of the system reads ``tenants.status``, so the change alone already
refuses keys, connections, placements and grants. What it cannot do is end a socket
that is open: the rows for the outbox are written here, ``workers/disabling.py`` stops
the runs and closes the socket. The sessions of people are ended for good, by the
suspension and once more by the resume, so nobody comes back in on an old one.

The tenant row is only ever changed with a plain ``UPDATE``, never locked with
``SELECT ... FOR UPDATE``. That would also hold up every insert that names the tenant,
among them the event of a grant that has passed its checks: it would wait for the
suspension and then give out the run all the same.
"""

from collections import Counter
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import Actor, record
from browserfleet_api.broker.messages import WORKER_TENANT_SUSPENDED
from browserfleet_api.db.models import Job, Tenant, Worker
from browserfleet_api.jobs.state_machine import JobState
from browserfleet_api.login.access import end_sessions
from browserfleet_api.workers.service import append_worker_outbox

ACTIVE = "active"
SUSPENDED = "suspended"
# ``set-artifact-retention --apply-to-existing`` can hold the tenant row for minutes.
LOCK_WAIT = "10s"
_ATTEMPTS = 3

_RUNNING = (JobState.RUNNING, JobState.CANCEL_REQUESTED)
_WAITING = (JobState.QUEUED, JobState.RETRY_PENDING, JobState.DISPATCHED)


class TenantStatusError(ValueError):
    """The tenant cannot be suspended or resumed; nothing was changed."""


@dataclass(frozen=True, slots=True)
class StatusChange:
    changed: bool  # false: it had the status already
    open_connections: int  # worker sockets that are being closed
    running_jobs: int
    waiting_jobs: int
    ended_sessions: int  # of people who had logged in


def suspend_tenant(session: Session, actor: Actor, *, tenant_id: UUID) -> StatusChange:
    """Refuse the tenant's keys, workers and people, and have its worker sockets closed.

    Safe to repeat: the sockets still open are closed again, also those of a tenant
    that was suspended with SQL.
    """
    changed = _set_status(session, tenant_id, old=ACTIVE, new=SUSPENDED)
    # Read, not locked: the closing socket sets its worker ``OFFLINE``, as always.
    workers = session.scalars(
        select(Worker)
        .where(Worker.tenant_id == tenant_id, Worker.connection_id.is_not(None))
        .order_by(Worker.id)
    ).all()
    for worker in workers:
        append_worker_outbox(session, worker, WORKER_TENANT_SUSPENDED)
    ended = end_sessions(session, tenant_id=tenant_id)
    if changed:
        record(
            session,
            actor,
            tenant_id=tenant_id,
            action=Action.TENANT_SUSPENDED,
            target_id=tenant_id,
            open_connections=len(workers),
        )
    return _result(session, tenant_id, changed, len(workers), ended)


def resume_tenant(session: Session, actor: Actor, *, tenant_id: UUID) -> StatusChange:
    """Make the tenant active again. Workers that ended have to be started by hand."""
    changed = _set_status(session, tenant_id, old=SUSPENDED, new=ACTIVE)
    ended = 0
    if changed:
        # Stored by a login that was under way during the suspension, or left from
        # before one that was made with SQL.
        ended = end_sessions(session, tenant_id=tenant_id)
        record(
            session,
            actor,
            tenant_id=tenant_id,
            action=Action.TENANT_RESUMED,
            target_id=tenant_id,
        )
    return _result(session, tenant_id, changed, 0, ended)


def _set_status(session: Session, tenant_id: UUID, *, old: str, new: str) -> bool:
    """Change the status from ``old`` to ``new``; false if it was ``new`` already.

    ``UPDATE`` looks for the row as it was when the statement began, so a change that
    is not committed yet hides it from the first of the two statements. The second one
    finds it then and waits; when it is let go, the first one is tried again. So
    neither answer is given while somebody else is changing the status.
    """
    session.execute(select(func.set_config("lock_timeout", LOCK_WAIT, True)))
    for _ in range(_ATTEMPTS):
        for current in (old, new):
            found = session.scalar(
                update(Tenant)
                .where(Tenant.id == tenant_id, Tenant.status == current)
                .values(status=new)
                .returning(Tenant.id)
                .execution_options(synchronize_session=False)
            )
            if found is not None:
                return current == old
        status = session.scalar(select(Tenant.status).where(Tenant.id == tenant_id))
        if status not in (old, new):
            break
    else:
        raise TenantStatusError("the tenant's status keeps changing; try again")
    if status is None:
        raise TenantStatusError("the tenant does not exist")
    # Only SQL can have set it, and what it means is not known here.
    raise TenantStatusError(
        f"the tenant's status is {status!r}, not {ACTIVE!r} or {SUSPENDED!r}; "
        "nothing was changed"
    )


def _result(
    session: Session,
    tenant_id: UUID,
    changed: bool,
    open_connections: int,
    ended_sessions: int,
) -> StatusChange:
    rows = session.execute(
        select(Job.status, func.count())
        .where(Job.tenant_id == tenant_id, Job.status.in_((*_RUNNING, *_WAITING)))
        .group_by(Job.status)
    )
    jobs = Counter({status: count for status, count in rows})
    return StatusChange(
        changed,
        open_connections,
        running_jobs=sum(jobs[state] for state in _RUNNING),
        waiting_jobs=sum(jobs[state] for state in _WAITING),
        ended_sessions=ended_sessions,
    )
