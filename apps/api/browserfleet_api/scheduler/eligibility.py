"""Which workers may take a job, and in what order (plan D11 to D14, ADR-0008).

Pure functions: no database, no clock. The scheduler reads a worker once into a
``WorkerView`` and asks here; it asks again with the row it holds locked before it
assigns anything, so a stale view only costs a retry.

A worker's ``capabilities`` is free JSON on the server (a worker may send anything),
so every field is read defensively: a missing or malformed one makes the worker
ineligible for the rule that needs it, and never raises.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from browserfleet_api.db.models import Worker
from browserfleet_api.jobs.requirements import Requirements
from browserfleet_api.scheduler.capacity import capacity_limit
from browserfleet_api.workers.protocol import FEATURE_JOB_LEASE

NO_WORKER_ONLINE = "NO_WORKER_ONLINE"
NO_COMPATIBLE_WORKER = "NO_COMPATIBLE_WORKER"
WORKFLOW_NOT_ADVERTISED = "WORKFLOW_NOT_ADVERTISED"
NO_FREE_CAPACITY = "NO_FREE_CAPACITY"
REQUIREMENTS_UNSUPPORTED = "REQUIREMENTS_UNSUPPORTED"
WORKFLOW_DISABLED = "WORKFLOW_DISABLED"
# A worker could take the job, but its tenant already runs as many as it may.
TENANT_LIMIT_REACHED = "TENANT_LIMIT_REACHED"

_SCHEDULABLE_STATUSES = ("ONLINE", "BUSY")
_NEVER = datetime.min.replace(tzinfo=None)


@dataclass(frozen=True, slots=True)
class WorkerView:
    id: UUID
    tenant_id: UUID
    status: str
    connected: bool
    lease_valid: bool  # the worker's own lease, judged on the database clock
    leases: bool  # declares ``job.lease``
    platform: str
    environment: str
    browsers: frozenset[str]
    modes: frozenset[str]
    session_modes: frozenset[str]
    tags: frozenset[str]
    memory_mb: int | None
    workflows: frozenset[tuple[str, str]]
    limit: int
    active: int
    last_assigned_at: datetime | None

    @property
    def free(self) -> int:
        return max(0, self.limit - self.active)


@dataclass(frozen=True, slots=True)
class JobNeeds:
    tenant_id: UUID
    workflow: tuple[str, str]
    browser: str
    mode: str
    session_mode: str
    requirements: Requirements


@dataclass(frozen=True, slots=True)
class Match:
    """The workers that fit, best first, or the first stage that left none."""

    ranked: tuple[WorkerView, ...]
    reason: str | None


def _strings(value: Any) -> frozenset[str]:
    if not isinstance(value, list):
        return frozenset()
    items: list[Any] = list(value)  # pyright: ignore[reportUnknownArgumentType]
    return frozenset(item for item in items if isinstance(item, str))


def _workflows(value: Any) -> frozenset[tuple[str, str]]:
    if not isinstance(value, list):
        return frozenset()
    items: list[Any] = list(value)  # pyright: ignore[reportUnknownArgumentType]
    found: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = item  # pyright: ignore[reportUnknownVariableType]
        name, version = entry.get("name"), entry.get("version")
        if isinstance(name, str) and isinstance(version, str):
            found.add((name, version))
    return frozenset(found)


def _memory(resources: dict[str, Any]) -> int | None:
    value = resources.get("memory_mb")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def view_of(worker: Worker, *, active: int, lease_valid: bool) -> WorkerView:
    """Read a worker row. ``lease_valid`` is judged by the caller, in the database."""
    capabilities: dict[str, Any] = (
        worker.capabilities if isinstance(worker.capabilities, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance]
    )
    resources: dict[str, Any] = (
        worker.resource_capacity if isinstance(worker.resource_capacity, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance]
    )
    return WorkerView(
        id=worker.id,
        tenant_id=worker.tenant_id,
        status=worker.status,
        connected=worker.connection_id is not None,
        lease_valid=lease_valid,
        leases=FEATURE_JOB_LEASE in _strings(capabilities.get("features")),
        platform=worker.platform,
        environment=worker.environment,
        browsers=_strings(capabilities.get("browsers")),
        modes=_strings(capabilities.get("execution_modes")),
        session_modes=_strings(capabilities.get("session_modes")),
        tags=_strings(capabilities.get("workflow_tags")),
        memory_mb=_memory(resources),
        workflows=_workflows(capabilities.get("workflows")),
        limit=capacity_limit(worker.max_concurrency, capabilities),
        active=active,
        last_assigned_at=worker.last_assigned_at,
    )


def _compatible(worker: WorkerView, needs: JobNeeds) -> bool:
    required = needs.requirements
    if (
        needs.browser not in worker.browsers
        or needs.mode not in worker.modes
        or needs.session_mode not in worker.session_modes
    ):
        return False
    if required.platforms is not None and worker.platform not in required.platforms:
        return False
    if (
        required.environments is not None
        and worker.environment not in required.environments
    ):
        return False
    if required.min_memory_mb is not None and (
        worker.memory_mb is None or worker.memory_mb < required.min_memory_mb
    ):
        return False
    return required.workflow_tags <= worker.tags


def _rank_key(worker: WorkerView) -> tuple[float, datetime, str]:
    free_fraction = worker.free / worker.limit if worker.limit else 0.0
    assigned = worker.last_assigned_at
    # Compare as naive UTC; never-assigned workers go first.
    when = _NEVER if assigned is None else assigned.replace(tzinfo=None)
    return (-free_fraction, when, str(worker.id))


def match_workers(needs: JobNeeds, workers: Sequence[WorkerView]) -> Match:
    """Filter in four stages; the reason is the first one that left nothing."""
    pool = [
        worker
        for worker in workers
        if worker.tenant_id == needs.tenant_id
        and worker.status in _SCHEDULABLE_STATUSES
        and worker.connected
        and worker.lease_valid
        and worker.leases
    ]
    if not pool:
        return Match((), NO_WORKER_ONLINE)
    pool = [worker for worker in pool if _compatible(worker, needs)]
    if not pool:
        return Match((), NO_COMPATIBLE_WORKER)
    pool = [worker for worker in pool if needs.workflow in worker.workflows]
    if not pool:
        return Match((), WORKFLOW_NOT_ADVERTISED)
    pool = [worker for worker in pool if worker.free > 0]
    if not pool:
        return Match((), NO_FREE_CAPACITY)
    return Match(tuple(sorted(pool, key=_rank_key)), None)
