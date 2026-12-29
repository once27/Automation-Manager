"""Pass or fail checks of a load run. Plain Python: no gevent, no database, no Locust.

The report reads the rows (``report.py``) and hands them here as the small records
below, so each check can be tested on rows built by hand. Times are on the database
clock only, so the clock of a worker container cannot make two jobs seem to overlap.
"""

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

LATENCY_LIMIT_MS = 500.0


@dataclass(frozen=True)
class AttemptRow:
    """One attempt. ``held_from`` is when it took its slot (its row was made), and
    ``held_until`` when it let go (its closing event), or None while it still holds it."""

    attempt_id: UUID
    job_id: UUID
    tenant_id: UUID
    worker_id: UUID | None
    pool_id: UUID | None
    status: str
    held_from: datetime
    held_until: datetime | None


@dataclass(frozen=True)
class JobRow:
    job_id: UUID
    tenant_id: UUID
    status: str


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str


def _check(name: str, problems: Sequence[str], good: str) -> Check:
    if problems:
        shown = "; ".join(problems[:5])
        more = f" (and {len(problems) - 5} more)" if len(problems) > 5 else ""
        return Check(name, False, shown + more)
    return Check(name, True, good)


def check_exactly_once(
    jobs: Sequence[JobRow],
    attempts: Sequence[AttemptRow],
    page_hits: Mapping[UUID, int],
    *,
    expected_jobs: int,
    allow_other_attempts: bool = False,
    unknown_hits: Sequence[str] = (),
) -> Check:
    """Every submitted job ends ``SUCCEEDED`` with one successful attempt, and its
    page was fetched once (the target page counts hits per job). Unless the workflow
    allows retries, a job has no other attempt either, and no page hit may carry a tag
    that was never submitted."""
    problems: list[str] = []
    problems.extend(
        f"page hit for a tag that was never submitted: {tag}" for tag in unknown_hits
    )
    attempt_count = Counter(a.job_id for a in attempts)
    if len(jobs) != expected_jobs:
        problems.append(f"{len(jobs)} jobs found, expected {expected_jobs}")
    succeeded = Counter(a.job_id for a in attempts if a.status == "SUCCEEDED")
    for job in jobs:
        if job.status != "SUCCEEDED":
            problems.append(f"job {job.job_id} ended {job.status}")
        elif succeeded[job.job_id] != 1:
            problems.append(
                f"job {job.job_id} has {succeeded[job.job_id]} successful attempts"
            )
        elif not allow_other_attempts and attempt_count[job.job_id] != 1:
            problems.append(
                f"job {job.job_id} has {attempt_count[job.job_id]} attempts"
            )
        hits = page_hits.get(job.job_id, 0)
        if hits != 1:
            problems.append(f"job {job.job_id} fetched its page {hits} times")
    known = {job.job_id for job in jobs}
    problems.extend(
        f"page hit for unknown job {job}" for job in page_hits if job not in known
    )
    return _check(
        "every job finished exactly once",
        problems,
        f"{len(jobs)} jobs, each SUCCEEDED once, each page fetched once",
    )


def max_overlap(attempts: Sequence[AttemptRow], now: datetime) -> int:
    """Most attempts holding a slot at one moment. A slot freed at the instant
    another is taken does not overlap with it."""
    points: list[tuple[datetime, int]] = []
    for attempt in attempts:
        points.append((attempt.held_from, 1))
        points.append(
            (attempt.held_until if attempt.held_until is not None else now, -1)
        )
    # At equal times the releases (-1) come first.
    held = peak = 0
    for _, change in sorted(points, key=lambda point: (point[0], point[1])):
        held += change
        peak = max(peak, held)
    return peak


def check_limits(
    attempts: Sequence[AttemptRow],
    *,
    tenant_limits: Mapping[UUID, int | None],
    pool_limits: Mapping[UUID, int],
    worker_limits: Mapping[UUID, int],
    now: datetime,
) -> Check:
    """No tenant, pool or worker had more attempts holding slots than its limit."""
    problems: list[str] = []
    groups: list[
        tuple[Literal["tenant", "pool", "worker"], Mapping[UUID, int | None]]
    ] = [
        ("tenant", tenant_limits),
        ("pool", pool_limits),
        ("worker", worker_limits),
    ]
    peaks: list[str] = []
    for kind, limits in groups:
        for owner, limit in limits.items():
            if limit is None:
                continue
            mine = [a for a in attempts if _owner(a, kind) == owner]
            peak = max_overlap(mine, now)
            peaks.append(f"{kind} {str(owner)[:8]} {peak}/{limit}")
            if peak > limit:
                problems.append(f"{kind} {owner} held {peak} at once, limit {limit}")
    unused = [p for p in peaks if p.split()[2].startswith("0/")]
    note = (
        f"; NEVER USED (0 attempts, so not exercised): {', '.join(unused)}"
        if unused
        else ""
    )
    return _check(
        "no limit exceeded", problems, "peak/limit: " + ", ".join(peaks) + note
    )


def _owner(attempt: AttemptRow, kind: str) -> UUID | None:
    if kind == "tenant":
        return attempt.tenant_id
    if kind == "pool":
        return attempt.pool_id
    return attempt.worker_id


def check_no_errors(*, requests: int, failures: int) -> Check:
    """Locust counts every response of 400 or more as a failure, and none is expected."""
    problems: list[str] = []
    if requests == 0:
        problems.append("no request was made")
    if failures:
        problems.append(f"{failures} failed requests")
    return _check("no API errors", problems, f"{requests} requests, 0 failures")


def check_latency(p95_ms: float | None, *, limit_ms: float = LATENCY_LIMIT_MS) -> Check:
    """p95 of every request the load users sent (submit, read and list)."""
    if p95_ms is None:
        return Check("API p95 within limit", False, "no p95 was measured")
    return Check(
        "API p95 within limit",
        p95_ms <= limit_ms,
        f"p95 {p95_ms:.0f} ms, limit {limit_ms:.0f} ms",
    )


def percentile(values: Sequence[float], fraction: float) -> float | None:
    """Nearest-rank percentile; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(1, math.ceil(len(ordered) * fraction)) - 1]


# Checks of a fault run (faults.py): the broker stopped, or the API killed, under load.

# A dispatch that expired or was refused did nothing and may be placed again.
_HARMLESS = ("SUCCEEDED", "EXPIRED", "REJECTED")


def check_no_run_lost(attempts: Sequence[AttemptRow]) -> Check:
    """A restart of the broker or the API ends no run: the workers are still there."""
    problems = [
        f"attempt {a.attempt_id} of job {a.job_id} ended {a.status}"
        for a in attempts
        if a.status not in _HARMLESS
    ]
    other = Counter(a.status for a in attempts if a.status != "SUCCEEDED")
    note = f"; other attempts: {dict(other)}" if other else ""
    return _check(
        "no run was lost or failed", problems, f"{len(attempts)} attempts{note}"
    )


def check_fault_hit(
    spans: Sequence[tuple[datetime | None, datetime | None]], *, down: datetime
) -> Check:
    """Each span is a job's start and completion. A fault that found no job running,
    or none still waiting, proves nothing about recovery."""
    running = sum(
        1
        for start, end in spans
        if start is not None and start <= down and (end is None or end > down)
    )
    waiting = sum(1 for start, _ in spans if start is None or start > down)
    problems: list[str] = []
    if not running:
        problems.append("no job was running when the fault began")
    if not waiting:
        problems.append("no job was still waiting when the fault began")
    return _check(
        "the fault interrupted work",
        problems,
        f"{running} jobs running and {waiting} waiting when it began",
    )


def check_reconnected(seconds_by_worker: Mapping[str, float | None]) -> Check:
    """Seconds from the API being back to each worker's first report, None if none."""
    problems = [
        f"worker {name} did not report again"
        for name, seconds in seconds_by_worker.items()
        if seconds is None
    ]
    if not seconds_by_worker:
        problems.append("no worker was watched")
    good = ", ".join(f"{n} after {s or 0:.1f} s" for n, s in seconds_by_worker.items())
    return _check("every worker reconnected", problems, good)


def check_containers(states: Mapping[str, str]) -> Check:
    """States as ``docker inspect`` prints ``{{.State.Running}} {{.State.OOMKilled}}``.
    A worker that died by itself (low memory) makes the run's numbers unusable."""
    problems = [
        f"container {name} is not running (running, out of memory: {state})"
        for name, state in states.items()
        if state != "true false"
    ]
    return _check(
        "every worker container kept running", problems, f"{len(states)} containers"
    )
