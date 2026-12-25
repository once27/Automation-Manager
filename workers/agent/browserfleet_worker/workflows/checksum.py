"""The checksum of a workflow's code (ADR-0016).

It covers what a workflow brings itself: its class's source file, the files named in
its ``source_files`` (relative to that file), and the class name. It does not cover the
code that all workflows share, Playwright, the browser or Python: a release that changes
those would make every version a new one.

``python -m browserfleet_worker.workflows.checksum`` prints what to register for each
approved version. A version means one program: changed code needs a new version.

It finds mistakes, such as a worker that was not upgraded. It is no proof of what runs on
a machine that somebody has taken over.
"""

from __future__ import annotations

import hashlib
import inspect
import sys
from pathlib import Path

from browserfleet_worker.workflows.registry import WorkflowRegistry, default_registry

# The first part of what is hashed: another way of hashing gets another name.
_FORMAT = b"browserfleet-workflow-1"


def source_files(workflow: object) -> list[Path] | None:
    """The files that are hashed, in order; ``None`` if the class has no source file."""
    try:
        own = inspect.getsourcefile(type(workflow))
    except (OSError, TypeError):  # a class without a file
        return None
    if own is None:
        return None
    path = Path(own)
    listed: tuple[str, ...] = getattr(workflow, "source_files", ())
    return [path, *(path.parent / name for name in listed)]


def workflow_checksum(workflow: object) -> str | None:
    """``sha256:`` and 64 hexadecimal digits, or ``None`` if a file cannot be read."""
    files = source_files(workflow)
    if files is None:
        return None
    parts = [_FORMAT, type(workflow).__name__.encode()]
    try:
        # Git may write other line endings on Windows; the program is the same.
        parts += [file.read_bytes().replace(b"\r\n", b"\n") for file in files]
    except OSError:
        return None
    digest = hashlib.sha256()
    for part in parts:
        # With its length, so that no two lists of parts give the same bytes.
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return f"sha256:{digest.hexdigest()}"


def registry_checksums(registry: WorkflowRegistry) -> dict[str, dict[str, str]]:
    """``{name: {version: checksum}}``, without the workflows that have none."""
    found: dict[str, dict[str, str]] = {}
    for name, version in registry.approved():
        value = workflow_checksum(registry.get(name, version))
        if value is not None:
            found.setdefault(name, {})[version] = value
    return found


def main() -> int:
    registry = default_registry()
    checksums = registry_checksums(registry)
    missing = False
    for name, version in registry.approved():
        value = checksums.get(name, {}).get(version)
        if value is None:
            print(
                f"error: no readable source file for {name} {version}", file=sys.stderr
            )
            missing = True
        else:
            print(f"{name}  {version}  {value}")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
