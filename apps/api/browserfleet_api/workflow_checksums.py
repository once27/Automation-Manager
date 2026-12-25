"""Does a worker have the code that was registered for a workflow version? (ADR-0016)

A worker reports a checksum of each workflow's code, and a version is registered with
one. This module reads both, and the setting that says what a difference means. It finds
mistakes, such as a worker that was not upgraded; a worker that somebody has taken over
can report anything.
"""

import os
import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Any, TypeGuard, cast

CHECKSUMS_ENV = "BROWSERFLEET_WORKFLOW_CHECKSUMS"

# As ``python -m browserfleet_worker.workflows.checksum`` prints it.
_CHECKSUM = re.compile(r"sha256:[0-9a-f]{64}")


class ChecksumMode(StrEnum):
    REPORT = "report"  # place the job, and log the difference
    ENFORCE = "enforce"  # place it only where the checksum is the registered one


def checksum_mode() -> ChecksumMode:
    """Read from the environment. ``RuntimeError``, because a ``ValueError`` means
    "this job can never be sent" to the scheduler and "a bad request" to the API."""
    raw = os.environ.get(CHECKSUMS_ENV, "").strip()
    try:
        return ChecksumMode(raw) if raw else ChecksumMode.REPORT
    except ValueError:
        raise RuntimeError(f"{CHECKSUMS_ENV} must be report or enforce") from None


def is_checksum(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _CHECKSUM.fullmatch(value) is not None


def reported_checksums(capabilities: Mapping[str, Any]) -> dict[tuple[str, str], str]:
    """``{(name, version): checksum}`` from ``{name: {version: checksum}}``.

    A worker may send anything, so what is malformed counts as not reported.
    """
    names = capabilities.get("workflow_checksums")
    found: dict[tuple[str, str], str] = {}
    if not isinstance(names, dict):
        return found
    for name, versions in cast(dict[str, Any], names).items():
        if not isinstance(versions, dict):
            continue
        for version, value in cast(dict[str, Any], versions).items():
            if is_checksum(value):
                found[(name, version)] = value
    return found
