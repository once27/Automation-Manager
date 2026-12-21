"""What a job may ask of the worker that runs it (plan D11).

Only keys the scheduler can evaluate are accepted. A deadline is not one of them
(``deadline_at`` is a field of its own): accepting a key that is then ignored would
let a client believe a placement rule holds when it does not.

Pure functions, used by the submit validation and by the scheduler.
"""

from dataclasses import dataclass
from typing import Any

from browserfleet_api.workers.pools import (
    MAX_POOL_NAME,
    check_labels,
    check_name,
    check_region,
)

_MAX_LIST = 50
_MAX_ITEM = 100
_MAX_MEMORY_MB = 16_777_216


@dataclass(frozen=True, slots=True)
class Requirements:
    platforms: frozenset[str] | None = None
    environments: frozenset[str] | None = None
    min_memory_mb: int | None = None
    workflow_tags: frozenset[str] = frozenset()
    worker_pool: str | None = None
    pool_labels: frozenset[tuple[str, str]] = frozenset()  # all must be the pool's
    regions: frozenset[str] | None = None


# Pool names, labels and regions follow the rules they are stored under, which also
# keep out what PostgreSQL cannot store.


def _pool_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return check_name(value, MAX_POOL_NAME)
    except ValueError:
        return None


def _labels(value: Any) -> frozenset[tuple[str, str]] | None:
    if not isinstance(value, dict):
        return None
    labels: dict[str, Any] = value  # pyright: ignore[reportUnknownVariableType]
    try:
        return frozenset(check_labels(labels).items())
    except ValueError:
        return None


def _regions(value: Any) -> frozenset[str] | None:
    parsed = _strings(value)
    if parsed is None:
        return None
    try:
        return frozenset(check_region(region) for region in parsed)
    except ValueError:
        return None


def _strings(value: Any) -> frozenset[str] | None:
    if not isinstance(value, list):
        return None
    items: list[Any] = list(value)  # pyright: ignore[reportUnknownArgumentType]
    if len(items) > _MAX_LIST:
        return None
    result: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not 0 < len(item) <= _MAX_ITEM:
            return None
        result.add(item)
    return frozenset(result)


def parse_requirements(requirements: dict[str, Any]) -> Requirements | None:
    """The requirements, or ``None`` if a key or a value is not supported."""
    platforms = environments = None
    tags: frozenset[str] = frozenset()
    min_memory: int | None = None
    worker_pool: str | None = None
    pool_labels: frozenset[tuple[str, str]] = frozenset()
    regions: frozenset[str] | None = None
    for key, value in requirements.items():
        if key in ("platforms", "environments"):
            parsed = _strings(value)
            if parsed is None:
                return None
            # An empty list names no constraint.
            if key == "platforms":
                platforms = parsed or None
            else:
                environments = parsed or None
        elif key == "workflow_tags":
            parsed = _strings(value)
            if parsed is None:
                return None
            tags = parsed
        elif key == "min_memory_mb":
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not 0 <= value <= _MAX_MEMORY_MB
            ):
                return None
            min_memory = value
        elif key == "worker_pool":
            worker_pool = _pool_name(value)
            if worker_pool is None:
                return None
        elif key == "pool_labels":
            labels = _labels(value)
            if labels is None:
                return None
            pool_labels = labels
        elif key == "regions":
            parsed = _regions(value)
            if parsed is None:
                return None
            regions = parsed or None
        else:
            return None
    return Requirements(
        platforms=platforms,
        environments=environments,
        min_memory_mb=min_memory,
        workflow_tags=tags,
        worker_pool=worker_pool,
        pool_labels=pool_labels,
        regions=regions,
    )
