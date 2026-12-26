"""Whether a worker can be given a job now, and if not, the first reason why.

Asked with the scheduler's own functions, so that the answer is what it would do. It is
about the worker alone: a job may still need something this worker does not offer.
"""

from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.db.models import Tenant, Worker, WorkerPool
from browserfleet_api.scheduler.capacity import (
    count_tenant_active,
    pool_active_counts,
)
from browserfleet_api.scheduler.eligibility import (
    PoolState,
    WorkerView,
    pool_labels_of,
    view_of,
)


class PlacementReason(StrEnum):
    """In the order in which they are checked."""

    DISABLED = "DISABLED"
    DRAINING = "DRAINING"
    ERROR = "ERROR"
    NOT_CONNECTED = "NOT_CONNECTED"
    UNSUPPORTED_VERSION = "UNSUPPORTED_VERSION"
    OFFERS_NOTHING = "OFFERS_NOTHING"
    FULL = "FULL"
    POOL_FULL = "POOL_FULL"
    TENANT_LIMIT_REACHED = "TENANT_LIMIT_REACHED"


_STATUS_REASONS = {
    "DISABLED": PlacementReason.DISABLED,
    "DRAINING": PlacementReason.DRAINING,
    "ERROR": PlacementReason.ERROR,
}


@dataclass(frozen=True, slots=True)
class Placement:
    reason: PlacementReason | None
    job_limit: int

    @property
    def can_take_jobs(self) -> bool:
        return self.reason is None


def reason_against(
    view: WorkerView, *, tenant_full: bool
) -> PlacementReason | None:
    """The first thing that keeps every job from the worker, or ``None``."""
    if view.status in _STATUS_REASONS:
        return _STATUS_REASONS[view.status]
    # The scheduler takes only these two; OFFLINE and REGISTERING are not connected.
    online = view.status in ("ONLINE", "BUSY")
    if not (online and view.connected and view.lease_valid):
        return PlacementReason.NOT_CONNECTED
    if not view.leases:
        return PlacementReason.UNSUPPORTED_VERSION
    # A job needs one of each.
    if not (view.browsers and view.modes and view.session_modes and view.workflows):
        return PlacementReason.OFFERS_NOTHING
    if view.free == 0:
        return PlacementReason.FULL
    if view.pool is not None and view.pool.full:
        return PlacementReason.POOL_FULL
    if tenant_full:
        return PlacementReason.TENANT_LIMIT_REACHED
    return None


def read_placement(
    session: Session, worker: Worker, *, active: int, lease_valid: bool
) -> Placement:
    """Judge a worker as it is stored now. ``lease_valid`` is on the database clock."""
    view = view_of(
        worker, active=active, lease_valid=lease_valid, pool=_pool_of(session, worker)
    )
    limit = session.scalar(
        select(Tenant.max_concurrent_jobs).where(Tenant.id == worker.tenant_id)
    )
    tenant_full = (
        limit is not None
        and count_tenant_active(session, tenant_id=worker.tenant_id) >= limit
    )
    return Placement(reason_against(view, tenant_full=tenant_full), view.limit)


def _pool_of(session: Session, worker: Worker) -> PoolState | None:
    if worker.pool_id is None:
        return None
    pool = session.scalar(
        select(WorkerPool).where(
            WorkerPool.tenant_id == worker.tenant_id, WorkerPool.id == worker.pool_id
        )
    )
    if pool is None:
        return None
    counts = pool_active_counts(session, [pool.id], tenant_id=worker.tenant_id)
    return PoolState(
        id=pool.id,
        name=pool.name,
        labels=pool_labels_of(pool.labels),
        limit=pool.max_concurrency,
        active=counts.get(pool.id, 0),
    )
