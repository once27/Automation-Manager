"""Worker pools and worker regions, shared by the admin CLI and the pool routes.

A pool groups a tenant's workers under labels and a limit, and a region says where
a worker runs. Operators set both; a worker never reports them. A job's requirements
can name a pool, pool labels and regions, and the scheduler keeps to a pool's limit
(ADR-0008).

Callers own the transaction; the audit row of each change is written in it, by the
functions here. Setting a value to what it already is changes nothing and leaves no
row. The errors are ``ValueError`` so that the CLI can print them.
"""

import hashlib
import json
import unicodedata
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from browserfleet_api.audit.actions import POOL_FIELDS, Action
from browserfleet_api.audit.log import Actor, record
from browserfleet_api.db.models import MAX_REGION_LENGTH, Worker, WorkerPool

MAX_POOL_NAME = 120
MAX_DESCRIPTION = 1000
MAX_LABELS = 50
MAX_LABEL_LENGTH = 100
# The columns are 32-bit integers.
MAX_CONCURRENCY = 2_147_483_647
# Characters that change the direction of the text around them.
_DIRECTION_CONTROLS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


class PoolNameTakenError(ValueError):
    def __init__(self) -> None:
        super().__init__("a worker pool with this name already exists for the tenant")


class PoolNotFoundError(ValueError):
    def __init__(self) -> None:
        super().__init__("the worker pool was not found in this tenant")


class WorkerNotFoundError(ValueError):
    def __init__(self) -> None:
        super().__init__("the worker was not found in this tenant")


def check_name(value: str, limit: int) -> str:
    """Accept only text that a person can retype: these are matched exactly.

    PostgreSQL also cannot store a NUL or a lone surrogate, which are not printable.
    """
    if not 0 < len(value) <= limit:
        raise ValueError(f"must be 1 to {limit} characters")
    if value != value.strip() or not value.isprintable():
        raise ValueError("must be printable text with no spaces around it")
    return value


def check_description(value: str) -> str:
    """Free text, newlines and tabs included, that is safe to print as it is."""
    if not 0 < len(value) <= MAX_DESCRIPTION:
        raise ValueError(f"must be 1 to {MAX_DESCRIPTION} characters")
    for character in value:
        if character in _DIRECTION_CONTROLS or (
            unicodedata.category(character) in ("Cc", "Cs") and character not in "\n\t"
        ):
            raise ValueError("must not contain control characters")
    return value


def check_region(value: str) -> str:
    return check_name(value, MAX_REGION_LENGTH)


def check_labels(labels: dict[str, Any]) -> dict[str, str]:
    """Return the labels if they are a bounded set of text pairs."""
    if len(labels) > MAX_LABELS:
        raise ValueError(f"must have at most {MAX_LABELS} labels")
    checked: dict[str, str] = {}
    for key, value in labels.items():
        if not isinstance(value, str):
            raise ValueError("label values must be strings")  # noqa: TRY004  (what Pydantic reports)
        if "=" in key:  # the CLI writes a label as key=value
            raise ValueError("label keys must not contain '='")
        checked[check_name(key, MAX_LABEL_LENGTH)] = check_name(value, MAX_LABEL_LENGTH)
    return checked


def pool_version(pool: WorkerPool) -> str:
    """Identify what a client can edit, for ``ETag`` and ``If-Match``.

    A digest of the content, so the table needs no version column.
    """
    content = json.dumps(
        [pool.name, pool.description, pool.labels, pool.max_concurrency],
        sort_keys=True,
    )
    return hashlib.sha256(content.encode()).hexdigest()[:32]


def create_pool(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    name: str,
    max_concurrency: int,
    description: str | None = None,
    labels: dict[str, str] | None = None,
) -> WorkerPool:
    pool = WorkerPool(
        tenant_id=tenant_id,
        name=name,
        description=description,
        labels=labels or {},
        max_concurrency=max_concurrency,
    )
    session.add(pool)
    try:
        session.flush()
    except IntegrityError as error:
        diagnostic = getattr(error.orig, "diag", None)
        if getattr(diagnostic, "constraint_name", None) == "uq_worker_pools_tenant_name":
            raise PoolNameTakenError from error
        raise
    session.refresh(pool)
    record(
        session,
        actor,
        tenant_id=tenant_id,
        action=Action.POOL_CREATED,
        target_id=pool.id,
        max_concurrency=max_concurrency,
    )
    return pool


def edit_pool(
    session: Session, actor: Actor, pool: WorkerPool, changes: dict[str, Any]
) -> None:
    """Apply the changes to a pool that the caller has locked."""
    changed = [
        name
        for name in POOL_FIELDS
        if name in changes and changes[name] != getattr(pool, name)
    ]
    if not changed:
        return
    previous = pool.max_concurrency
    for name in changed:
        setattr(pool, name, changes[name])
    record(
        session,
        actor,
        tenant_id=pool.tenant_id,
        action=Action.POOL_UPDATED,
        target_id=pool.id,
        changed_fields=changed,
        old_max_concurrency=previous,
        new_max_concurrency=pool.max_concurrency,
    )


def get_pool(
    session: Session, *, tenant_id: UUID, pool_id: UUID, lock: bool = False
) -> WorkerPool:
    statement = select(WorkerPool).where(
        WorkerPool.tenant_id == tenant_id, WorkerPool.id == pool_id
    )
    if lock:
        # NO KEY UPDATE: an edit must not hold up a worker being added to the pool,
        # whose foreign key takes a key-share lock on this row.
        statement = statement.with_for_update(key_share=True)
    pool = session.scalar(statement)
    if pool is None:
        raise PoolNotFoundError
    return pool


def find_pool(session: Session, *, tenant_id: UUID, name: str) -> WorkerPool:
    pool = session.scalar(
        select(WorkerPool).where(
            WorkerPool.tenant_id == tenant_id, WorkerPool.name == name
        )
    )
    if pool is None:
        raise PoolNotFoundError
    return pool


def lock_worker(session: Session, *, tenant_id: UUID, worker_id: UUID) -> Worker:
    """Lock the worker as a placement does, so that neither sees the other half done.

    NO KEY UPDATE, like the scheduler: it does not block a job report, which takes
    a key-share lock on this row.
    """
    worker = session.scalar(
        select(Worker)
        .where(Worker.tenant_id == tenant_id, Worker.id == worker_id)
        .with_for_update(key_share=True)
    )
    if worker is None:
        raise WorkerNotFoundError
    return worker


def move_worker(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    pool_id: UUID | None,
) -> Worker:
    """Put the worker in a pool, or in none. Jobs it already has are not touched."""
    worker = lock_worker(session, tenant_id=tenant_id, worker_id=worker_id)
    if pool_id is not None:
        get_pool(session, tenant_id=tenant_id, pool_id=pool_id)
    previous = worker.pool_id
    if previous != pool_id:
        worker.pool_id = pool_id
        record(
            session,
            actor,
            tenant_id=tenant_id,
            action=Action.WORKER_POOL_CHANGED,
            target_id=worker.id,
            old_pool_id=previous,
            new_pool_id=pool_id,
        )
    return worker


def set_worker_region(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    worker_id: UUID,
    region: str | None,
) -> Worker:
    worker = lock_worker(session, tenant_id=tenant_id, worker_id=worker_id)
    if worker.region != region:
        worker.region = region
        record(
            session,
            actor,
            tenant_id=tenant_id,
            action=Action.WORKER_REGION_CHANGED,
            target_id=worker.id,
            cleared=region is None,
        )
    return worker
