"""Whether a container the worker runs in was started without limits."""

from __future__ import annotations

from pathlib import Path


def missing_limits(cgroup_root: Path = Path("/sys/fs/cgroup")) -> list[str]:
    """Of "memory" and "process", the limits that this container does not have.

    These two files are at the top of the tree in a container only: a host has none
    there, so a worker installed directly on it is told nothing. Nor is one that
    cannot tell, as with cgroup v1.
    """
    missing: list[str] = []
    for limit, name in (("memory", "memory.max"), ("process", "pids.max")):
        try:
            text = (cgroup_root / name).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text == "max":
            missing.append(limit)
    return missing
