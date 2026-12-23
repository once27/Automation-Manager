"""Create worker identities; shared by the admin CLI and the registration route."""

import hashlib
import secrets
from uuid import UUID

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
    raw_credential = f"bfw_{secrets.token_urlsafe(32)}"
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
    session.add(
        WorkerCredential(
            tenant_id=tenant_id,
            worker_id=worker.id,
            key_prefix=raw_credential[:16],
            secret_hash=hashlib.sha256(raw_credential.encode("utf-8")).hexdigest(),
        )
    )
    session.flush()
    session.refresh(worker)
    return worker, raw_credential
