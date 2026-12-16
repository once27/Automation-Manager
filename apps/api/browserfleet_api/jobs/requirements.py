"""What a job may ask of the worker that runs it (plan D11).

Only keys the scheduler can evaluate are accepted. ``worker_pool``, regions and
deadlines are not among them: accepting a key that is then ignored would let a
client believe a placement rule holds when it does not.

Pure functions, used by the submit validation and by the scheduler.
"""

from dataclasses import dataclass
from typing import Any

_MAX_LIST = 50
_MAX_ITEM = 100
_MAX_MEMORY_MB = 16_777_216


@dataclass(frozen=True, slots=True)
class Requirements:
    platforms: frozenset[str] | None = None
    environments: frozenset[str] | None = None
    min_memory_mb: int | None = None
    workflow_tags: frozenset[str] = frozenset()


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
        else:
            return None
    return Requirements(
        platforms=platforms,
        environments=environments,
        min_memory_mb=min_memory,
        workflow_tags=tags,
    )
