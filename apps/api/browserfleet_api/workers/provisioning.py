"""Create worker identities and check their credentials.

Shared by the admin CLI, the routes, the broker consumer and the job grant, so it must
not import the other worker modules, which import the jobs.
"""

import hashlib
import secrets
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from browserfleet_api.db.models import Worker, WorkerCredential

WORKER_PLATFORMS = ("linux", "windows")
WORKER_ENVIRONMENTS = ("docker", "linux_headed", "windows_native")


def check_compatible(platform: str, environment: str) -> None:
    """Reject an environment that cannot run on the platform."""
    if (platform == "linux") != (environment in {"docker", "linux_headed"}):
        raise ValueError("platform and environment must be compatible")


def create_worker(
    session: Session,
    *,
    tenant_id: UUID,
    worker_name: str,
    platform: str,
    environment: str,
    hostname: str | None,
    max_concurrency: int,
    pool_id: UUID | None = None,
    region: str | None = None,
) -> tuple[Worker, str]:
    """Add an offline worker and return it with its one-time credential.

    Only the credential's hash is stored. The caller owns the transaction, records
    the worker in the audit log, and must not reveal the credential unless it
    commits.
    """
    check_compatible(platform, environment)
    worker = Worker(
        tenant_id=tenant_id,
        name=worker_name,
        hostname=hostname,
        platform=platform,
        environment=environment,
        status="OFFLINE",
        max_concurrency=max_concurrency,
        pool_id=pool_id,
        region=region,
    )
    session.add(worker)
    session.flush()
    _, raw_credential = add_credential(session, worker)
    session.refresh(worker)
    return worker, raw_credential


def add_credential(session: Session, worker: Worker) -> tuple[WorkerCredential, str]:
    """Add a credential without an end to the worker, and return it with its secret.

    The database allows one such credential for each worker. The caller owns the
    transaction, and must not reveal the secret unless it commits.
    """
    raw_credential = f"bfw_{secrets.token_urlsafe(32)}"
    credential = WorkerCredential(
        # The clock now, not the start of the transaction: the list is in this order,
        # and a rotation may have waited for the one before it.
        created_at=func.clock_timestamp(),
        tenant_id=worker.tenant_id,
        worker_id=worker.id,
        key_prefix=raw_credential[:16],
        secret_hash=hashlib.sha256(raw_credential.encode("utf-8")).hexdigest(),
    )
    session.add(credential)
    session.flush()
    session.refresh(credential)
    return credential, raw_credential


def credential_works(
    session: Session, *, tenant_id: UUID, worker_id: UUID, credential_id: UUID
) -> bool:
    """Whether a connection opened with it may stay, be sent jobs and run them."""
    found = session.scalar(
        select(WorkerCredential.id).where(
            WorkerCredential.tenant_id == tenant_id,
            WorkerCredential.worker_id == worker_id,
            WorkerCredential.id == credential_id,
            WorkerCredential.revoked_at.is_(None),
            or_(
                WorkerCredential.expires_at.is_(None),
                WorkerCredential.expires_at > datetime.now(UTC),
            ),
        )
    )
    return found is not None
