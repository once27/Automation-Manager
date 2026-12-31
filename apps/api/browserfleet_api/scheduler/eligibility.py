"""Which workers may take a job, and in what order (plan D11 to D14, ADR-0008).

Pure functions: no database, no clock. The scheduler reads a worker once into a
``WorkerView`` and asks here; it asks again with the row it holds locked before it
assigns anything, so a stale view only costs a retry.

A worker's ``capabilities`` is free JSON on the server (a worker may send anything),
so every field is read defensively: a missing or malformed one makes the worker
ineligible for the rule that needs it, and never raises.
"""

from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from browserfleet_api.db.models import Worker
from browserfleet_api.jobs.requirements import Requirements
from browserfleet_api.scheduler.capacity import capacity_limit
from browserfleet_api.workers.protocol import (
    FEATURE_JOB_CONTEXT,
    FEATURE_JOB_LEASE,
    FEATURE_JOB_SECRETS,
    FEATURE_SESSION_STATE,
)
from browserfleet_api.workers.usage import read_usage
from browserfleet_api.workflow_checksums import reported_checksums

NO_WORKER_ONLINE = "NO_WORKER_ONLINE"
NO_COMPATIBLE_WORKER = "NO_COMPATIBLE_WORKER"
WORKFLOW_NOT_ADVERTISED = "WORKFLOW_NOT_ADVERTISED"
# Only with ``enforce``: a worker has the workflow, but not the registered code of it.
WORKFLOW_CHECKSUM_MISMATCH = "WORKFLOW_CHECKSUM_MISMATCH"
# A worker could run the workflow, but none has all the secrets the job names.
SECRET_NOT_AVAILABLE = "SECRET_NOT_AVAILABLE"
NO_FREE_CAPACITY = "NO_FREE_CAPACITY"
REQUIREMENTS_UNSUPPORTED = "REQUIREMENTS_UNSUPPORTED"
WORKFLOW_DISABLED = "WORKFLOW_DISABLED"
# A worker could take the job, but its pool already runs as many as it may.
POOL_LIMIT_REACHED = "POOL_LIMIT_REACHED"
# A worker could take the job, but its tenant already runs as many as it may.
TENANT_LIMIT_REACHED = "TENANT_LIMIT_REACHED"
# Another run has the job's persistent session (ADR-0020).
SESSION_IN_USE = "SESSION_IN_USE"

_SCHEDULABLE_STATUSES = ("ONLINE", "BUSY")
_NEVER = datetime.min.replace(tzinfo=None)

# Architecture 9.3, rescaled to add up to 1 without the two affinity terms, which have
# no data yet (ADR-0008).
_SLOTS_WEIGHT, _MEMORY_WEIGHT, _CPU_WEIGHT = 0.4375, 0.3125, 0.25
_UNKNOWN_USAGE = 0.5  # a worker without a reading counts as half loaded
# Both, or a worker is given no persistent run.
_SESSION_FEATURES = frozenset({FEATURE_SESSION_STATE, FEATURE_JOB_CONTEXT})


@dataclass(slots=True, eq=False)
class PoolState:
    """A pool as a pass knows it.

    The views of the workers in a pool share one, so that a placement, or what was
    seen under a lock, counts for all of them at once.
    """

    id: UUID
    name: str
    labels: frozenset[tuple[str, str]]
    limit: int
    active: int
    locked: bool = False  # its lock timed out: not tried again in this pass

    @property
    def full(self) -> bool:
        return self.active >= self.limit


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
    region: str | None
    pool: PoolState | None
    memory_headroom: float = 1 - _UNKNOWN_USAGE
    cpu_headroom: float = 1 - _UNKNOWN_USAGE
    # What it reports for a workflow's (name, version), if that is a checksum at all.
    checksums: Mapping[tuple[str, str], str] = field(
        default_factory=dict[tuple[str, str], str]
    )
    # Declares all that restoring and saving a session needs.
    sessions: bool = False
    # The names in its secrets folder; none for a worker that does not take secrets.
    secret_names: frozenset[str] = frozenset()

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
    # The registered one, if only a worker that reports the same may take the job.
    checksum: str | None = None
    # Of a persistent session: its pool, if it has one, and its regions (none: any).
    session_pool_id: UUID | None = None
    session_regions: frozenset[str] = frozenset()
    # Names in the worker's secrets folder that the job asks for.
    secret_names: frozenset[str] = frozenset()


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


def secret_names_of(capabilities: Mapping[str, Any]) -> frozenset[str]:
    """The secrets a worker can be given: none unless it declared the feature."""
    if FEATURE_JOB_SECRETS not in _strings(capabilities.get("features")):
        return frozenset()
    return _strings(capabilities.get("secret_names"))


def advertised_workflows(value: Any) -> frozenset[tuple[str, str]]:
    """The (name, version) pairs in a worker's ``capabilities.workflows``."""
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


def pool_labels_of(value: Any) -> frozenset[tuple[str, str]]:
    """Read a pool's stored labels, leaving out what is not a pair of strings."""
    if not isinstance(value, dict):
        return frozenset()
    labels: dict[str, Any] = value  # pyright: ignore[reportUnknownVariableType]
    return frozenset((key, item) for key, item in labels.items() if isinstance(item, str))


def _headroom(usage: dict[str, float], field: str) -> float:
    """In tenths, so that similar loads usually tie; a pair astride an edge does not."""
    return round(1 - usage.get(field, _UNKNOWN_USAGE), 1)


def view_of(
    worker: Worker, *, active: int, lease_valid: bool, pool: PoolState | None
) -> WorkerView:
    """Read a worker row. ``lease_valid`` is judged by the caller, in the database."""
    capabilities: dict[str, Any] = (
        worker.capabilities if isinstance(worker.capabilities, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance]
    )
    resources: dict[str, Any] = (
        worker.resource_capacity if isinstance(worker.resource_capacity, dict) else {}  # pyright: ignore[reportUnnecessaryIsInstance]
    )
    usage, _ = read_usage(worker.resource_usage)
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
        workflows=advertised_workflows(capabilities.get("workflows")),
        limit=capacity_limit(worker.max_concurrency, capabilities),
        active=active,
        last_assigned_at=worker.last_assigned_at,
        region=worker.region,
        pool=pool,
        memory_headroom=_headroom(usage, "memory"),
        cpu_headroom=_headroom(usage, "cpu"),
        checksums=reported_checksums(capabilities),
        sessions=_SESSION_FEATURES <= _strings(capabilities.get("features")),
        secret_names=secret_names_of(capabilities),
    )


def _compatible(worker: WorkerView, needs: JobNeeds) -> bool:
    required = needs.requirements
    if (
        needs.browser not in worker.browsers
        or needs.mode not in worker.modes
        or needs.session_mode not in worker.session_modes
    ):
        return False
    if needs.session_mode == "persistent" and not worker.sessions:
        return False
    if needs.session_pool_id is not None and (
        worker.pool is None or worker.pool.id != needs.session_pool_id
    ):
        return False
    if needs.session_regions and worker.region not in needs.session_regions:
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
    if required.regions is not None and worker.region not in required.regions:
        return False
    pool = worker.pool
    if required.worker_pool is not None and (
        pool is None or pool.name != required.worker_pool
    ):
        return False
    if required.pool_labels and (
        pool is None or not required.pool_labels <= pool.labels
    ):
        return False
    return required.workflow_tags <= worker.tags


def _rank_key(worker: WorkerView) -> tuple[float, datetime, str]:
    free_fraction = worker.free / worker.limit if worker.limit else 0.0
    score = (
        _SLOTS_WEIGHT * free_fraction
        + _MEMORY_WEIGHT * worker.memory_headroom
        + _CPU_WEIGHT * worker.cpu_headroom
    )
    assigned = worker.last_assigned_at
    # Compare as naive UTC; never-assigned workers go first.
    when = _NEVER if assigned is None else assigned.replace(tzinfo=None)
    # Rounded, so that equal scores reached by different sums compare as equal.
    return (-round(score, 6), when, str(worker.id))


def _takes_jobs(worker: WorkerView) -> bool:
    return (
        worker.status in _SCHEDULABLE_STATUSES
        and worker.connected
        and worker.lease_valid
        and worker.leases
    )


def matching_profile(worker: WorkerView) -> Hashable | None:
    """What of a worker decides which jobs it could ever take; ``None`` if it takes
    none now. How busy it is does not count.
    """
    if not _takes_jobs(worker):
        return None
    pool = worker.pool
    return (
        worker.tenant_id,
        worker.platform,
        worker.environment,
        worker.browsers,
        worker.modes,
        worker.session_modes,
        worker.tags,
        worker.memory_mb,
        worker.workflows,
        worker.region,
        None if pool is None else (pool.id, pool.name, pool.labels),
        frozenset(worker.checksums.items()),
        worker.sessions,
        worker.secret_names,
    )


def has_room(workers: Sequence[WorkerView]) -> bool:
    """Whether any of these workers could be given some job now."""
    return any(
        _takes_jobs(worker)
        and worker.free > 0
        and (worker.pool is None or not worker.pool.full)
        for worker in workers
    )


def match_workers(needs: JobNeeds, workers: Sequence[WorkerView]) -> Match:
    """Filter in stages; the reason is the first one that left nothing."""
    left = [
        worker
        for worker in workers
        if worker.tenant_id == needs.tenant_id and _takes_jobs(worker)
    ]
    if not left:
        return Match((), NO_WORKER_ONLINE)
    left = [worker for worker in left if _compatible(worker, needs)]
    if not left:
        return Match((), NO_COMPATIBLE_WORKER)
    left = [worker for worker in left if needs.workflow in worker.workflows]
    if not left:
        return Match((), WORKFLOW_NOT_ADVERTISED)
    if needs.checksum is not None:
        left = [
            worker
            for worker in left
            if worker.checksums.get(needs.workflow) == needs.checksum
        ]
        if not left:
            return Match((), WORKFLOW_CHECKSUM_MISMATCH)
    if needs.secret_names:
        left = [worker for worker in left if needs.secret_names <= worker.secret_names]
        if not left:
            return Match((), SECRET_NOT_AVAILABLE)
    left = [worker for worker in left if worker.free > 0]
    if not left:
        return Match((), NO_FREE_CAPACITY)
    left = [worker for worker in left if worker.pool is None or not worker.pool.full]
    if not left:
        return Match((), POOL_LIMIT_REACHED)
    return Match(tuple(sorted(left, key=_rank_key)), None)
