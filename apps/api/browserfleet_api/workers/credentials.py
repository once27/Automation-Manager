"""List, replace and revoke a worker's credentials (ADR-0014).

Every function works in the caller's transaction, records its change there and never
commits. Rows are locked in one order: the worker, then the API key that asks, then the
credentials. A worker that connects or sends a heartbeat takes the first and the last
in the same order (ADR-0008), so it either finishes first or sees the change.

Revoking also has to end a socket that is open. The row for the outbox is written here,
``disabling.py`` closes the socket.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.api_keys.service import MAX_OVERLAP_SECONDS, require_active_caller
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import Actor, record
from browserfleet_api.db.models import Worker, WorkerCredential
from browserfleet_api.workers.pools import WorkerNotFoundError
from browserfleet_api.workers.provisioning import add_credential
from browserfleet_api.workers.service import append_worker_outbox

CredentialStatus = Literal["active", "expired", "revoked"]


class CredentialNotFoundError(ValueError):
    def __init__(self) -> None:
        super().__init__("the credential was not found for this worker")


@dataclass(frozen=True, slots=True)
class IssuedCredential:
    """A new credential with its secret, which cannot be read again."""

    credential: WorkerCredential
    secret: str = field(repr=False)


def credential_status(credential: WorkerCredential, now: datetime) -> CredentialStatus:
    """Whether the credential works at ``now``, by the rule of ``authenticate_worker``."""
    if credential.revoked_at is not None:
        return "revoked"
    if credential.expires_at is not None and credential.expires_at <= now:
        return "expired"
    return "active"


def list_credentials(
    session: Session,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    limit: int | None = None,
    offset: int = 0,
) -> Sequence[WorkerCredential]:
    """The worker's credentials, oldest first, those that no longer work included."""
    known = session.scalar(
        select(Worker.id).where(Worker.tenant_id == tenant_id, Worker.id == worker_id)
    )
    if known is None:
        raise WorkerNotFoundError
    return session.scalars(
        select(WorkerCredential)
        .where(
            WorkerCredential.tenant_id == tenant_id,
            WorkerCredential.worker_id == worker_id,
        )
        .order_by(WorkerCredential.created_at, WorkerCredential.id)
        .limit(limit)
        .offset(offset)
    ).all()


def rotate_credential(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    overlap_seconds: int,
) -> IssuedCredential:
    """Issue a new credential and give every earlier one an end.

    The earlier ones work for ``overlap_seconds`` more, but never longer than they
    would have; 0 revokes them at once. Works in every state of the worker, also when
    no credential is left, so it can be repeated when the answer was lost.
    """
    if not 0 <= overlap_seconds <= MAX_OVERLAP_SECONDS:
        raise ValueError(f"the overlap must be 0 to {MAX_OVERLAP_SECONDS} seconds")
    worker = _lock_worker(session, actor, tenant_id=tenant_id, worker_id=worker_id)
    now = datetime.now(UTC)  # after the wait for the locks
    ends = now + timedelta(seconds=overlap_seconds)
    for old in _lock_unrevoked(session, worker):
        if overlap_seconds == 0:
            old.revoked_at = now
        else:
            old.expires_at = (
                ends if old.expires_at is None else min(old.expires_at, ends)
            )
    session.flush()  # the index allows one credential without an end
    credential, secret = add_credential(session, worker)
    if overlap_seconds == 0:
        append_worker_outbox(session, worker, "worker.credential_revoked")
    record(
        session,
        actor,
        tenant_id=tenant_id,
        action=Action.WORKER_CREDENTIAL_ROTATED,
        target_id=worker.id,
        new_credential_id=credential.id,
        overlap_seconds=overlap_seconds,
    )
    return IssuedCredential(credential, secret)


def revoke_credential(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    credential_id: UUID,
) -> bool:
    """End one credential at once and for good; false when it was revoked already.

    The worker's other credentials go on working.
    """
    worker = _lock_worker(session, actor, tenant_id=tenant_id, worker_id=worker_id)
    credential = session.scalar(
        select(WorkerCredential)
        .where(
            WorkerCredential.tenant_id == tenant_id,
            WorkerCredential.worker_id == worker.id,
            WorkerCredential.id == credential_id,
        )
        .with_for_update(key_share=True)
    )
    if credential is None:
        raise CredentialNotFoundError
    if credential.revoked_at is not None:
        return False
    _revoke(session, actor, worker, [credential])
    return True


def revoke_all_credentials(
    session: Session, actor: Actor, *, tenant_id: UUID, worker_id: UUID
) -> int:
    """End every credential of the worker; returns how many were not revoked yet."""
    worker = _lock_worker(session, actor, tenant_id=tenant_id, worker_id=worker_id)
    credentials = _lock_unrevoked(session, worker)
    if credentials:
        _revoke(session, actor, worker, credentials)
    return len(credentials)


def _revoke(
    session: Session,
    actor: Actor,
    worker: Worker,
    credentials: Sequence[WorkerCredential],
) -> None:
    now = datetime.now(UTC)
    for credential in credentials:
        credential.revoked_at = now
    append_worker_outbox(session, worker, "worker.credential_revoked")
    for credential in credentials:
        record(
            session,
            actor,
            tenant_id=worker.tenant_id,
            action=Action.WORKER_CREDENTIAL_REVOKED,
            target_id=worker.id,
            credential_id=credential.id,
        )


def _lock_worker(
    session: Session, actor: Actor, *, tenant_id: UUID, worker_id: UUID
) -> Worker:
    # NO KEY UPDATE: a heartbeat and a placement wait for it, a job report does not.
    worker = session.scalar(
        select(Worker)
        .where(Worker.tenant_id == tenant_id, Worker.id == worker_id)
        .with_for_update(key_share=True)
    )
    # After the wait for the worker, and before saying whether there is one.
    require_active_caller(session, actor, tenant_id=tenant_id)
    if worker is None:
        raise WorkerNotFoundError
    return worker


def _lock_unrevoked(session: Session, worker: Worker) -> Sequence[WorkerCredential]:
    return session.scalars(
        select(WorkerCredential)
        .where(
            WorkerCredential.tenant_id == worker.tenant_id,
            WorkerCredential.worker_id == worker.id,
            WorkerCredential.revoked_at.is_(None),
        )
        .order_by(WorkerCredential.created_at, WorkerCredential.id)
        .with_for_update(key_share=True)
    ).all()
