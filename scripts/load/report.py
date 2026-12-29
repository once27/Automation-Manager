"""The after-run report: reads the database and Locust's CSV, prints the numbers.

Plain Python, no gevent. ``main`` reads; everything it prints is built by pure
functions so tests can check them on rows built by hand.
"""

import csv
import json
import os
import platform
import statistics
import subprocess
import sys
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

import psutil
from checks import (
    AttemptRow,
    Check,
    JobRow,
    check_exactly_once,
    check_latency,
    check_limits,
    check_no_errors,
    percentile,
)
from sqlalchemy import Engine, text

# Events that end an attempt's hold on its slot (state_machine.py, event_type values).
# A run that ends in a retry is closed only by job.retry_scheduled.
CLOSING_EVENTS = (
    "job.retry_scheduled",
    "job.completed",
    "job.failed",
    "job.timed_out",
    "job.cancelled",
    "job.rejected",
    "job.dispatch_expired",
)


@dataclass(frozen=True)
class JobTimes:
    """Per-job times on the database clock (job_events.created_at)."""

    job_id: UUID
    queued: datetime
    dispatched: datetime | None
    started: datetime | None
    finished: datetime | None


@dataclass(frozen=True)
class LocustTotals:
    requests: int
    failures: int
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    requests_per_second: float | None


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return (end - start).total_seconds()


def timing_summary(times: Sequence[JobTimes]) -> dict[str, float | None]:
    """Queue wait is job.queued to job.dispatched, dispatch latency job.dispatched to
    job.started, run time job.started to the closing event. Throughputs are jobs per
    second over the span from the first submission."""
    waits = [v for t in times if (v := _seconds(t.queued, t.dispatched)) is not None]
    latencies = [
        v for t in times if (v := _seconds(t.dispatched, t.started)) is not None
    ]
    runs = [v for t in times if (v := _seconds(t.started, t.finished)) is not None]
    queued = sorted(t.queued for t in times)
    finished = sorted(t.finished for t in times if t.finished is not None)
    submit_span = _seconds(queued[0], queued[-1]) if queued else None
    total_span = _seconds(queued[0], finished[-1]) if queued and finished else None
    return {
        "submitted_per_s": (len(queued) / submit_span) if submit_span else None,
        # Jobs that ended with job.completed only; the others are counted apart.
        "completed_per_s": (len(finished) / total_span) if total_span else None,
        "jobs_without_completion": float(len(times) - len(finished)),
        "queue_wait_p50_s": percentile(waits, 0.5),
        "queue_wait_p95_s": percentile(waits, 0.95),
        "queue_wait_max_s": max(waits) if waits else None,
        "dispatch_latency_p50_s": percentile(latencies, 0.5),
        "dispatch_latency_p95_s": percentile(latencies, 0.95),
        "dispatch_latency_p99_s": percentile(latencies, 0.99),
        "dispatch_latency_max_s": max(latencies) if latencies else None,
        "run_time_mean_s": statistics.fmean(runs) if runs else None,
    }


def utilization(
    attempts: Sequence[AttemptRow],
    worker_limits: Mapping[UUID, int],
    *,
    window: tuple[datetime, datetime],
) -> dict[UUID, float]:
    """Slot-seconds held by each worker over slot-seconds it could have held."""
    span = (window[1] - window[0]).total_seconds()
    held: dict[UUID, float] = defaultdict(float)
    for attempt in attempts:
        if attempt.worker_id is None or attempt.held_until is None:
            continue
        start, end = (
            max(attempt.held_from, window[0]),
            min(attempt.held_until, window[1]),
        )
        held[attempt.worker_id] += max(0.0, (end - start).total_seconds())
    if span <= 0:
        return {}
    return {w: held[w] / (span * limit) for w, limit in worker_limits.items()}


def read_locust(stats_csv: Path) -> LocustTotals:
    """The 'Aggregated' row of Locust's ``--csv`` stats file."""
    with stats_csv.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            if row["Name"] == "Aggregated":
                return LocustTotals(
                    requests=int(row["Request Count"]),
                    failures=int(row["Failure Count"]),
                    p50_ms=float(row["50%"]),
                    p95_ms=float(row["95%"]),
                    p99_ms=float(row["99%"]),
                    requests_per_second=float(row["Requests/s"]),
                )
    raise ValueError(f"no Aggregated row in {stats_csv}")


def evaluate(
    *,
    jobs: Sequence[JobRow],
    attempts: Sequence[AttemptRow],
    page_hits: Mapping[UUID, int],
    tenant_limits: Mapping[UUID, int | None],
    pool_limits: Mapping[UUID, int],
    worker_limits: Mapping[UUID, int],
    locust: LocustTotals,
    expected_jobs: int,
    now: datetime,
    unknown_hits: Sequence[str] = (),
) -> list[Check]:
    return [
        check_exactly_once(
            jobs,
            attempts,
            page_hits,
            expected_jobs=expected_jobs,
            unknown_hits=unknown_hits,
        ),
        check_limits(
            attempts,
            tenant_limits=tenant_limits,
            pool_limits=pool_limits,
            worker_limits=worker_limits,
            now=now,
        ),
        check_no_errors(requests=locust.requests, failures=locust.failures),
        check_latency(locust.p95_ms),
    ]


def recovery(times: Sequence[JobTimes], back: datetime) -> dict[str, float | None]:
    """How the fleet picked up after a fault that ended at ``back`` (database clock).

    ``first_new_start_s`` is up to the first job that started after ``back``, and
    ``backlog_cleared_s`` up to the last completion of the jobs that were unfinished
    then: None if one of them never completed.
    """
    starts = [t.started for t in times if t.started is not None and t.started > back]
    open_then = [t for t in times if t.finished is None or t.finished > back]
    ends = [t.finished for t in open_then if t.finished is not None]
    complete = bool(ends) and len(ends) == len(open_then)
    return {
        "first_new_start_s": _seconds(back, min(starts)) if starts else None,
        "backlog_cleared_s": _seconds(back, max(ends)) if complete else None,
        "jobs_unfinished_when_back": float(len(open_then)),
    }


def command_output(*command: str, cwd: Path | None = None) -> str | None:
    """What a command printed, or None if it cannot be run or fails."""
    try:
        done = subprocess.run(
            command, cwd=cwd, capture_output=True, text=True, check=False, timeout=30
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


Output = Callable[..., str | None]


def cpu_model(cpuinfo: Path = Path("/proc/cpuinfo")) -> str:
    """The processor's name; ``platform.processor()`` gives only a family on Windows."""
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                return str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
        except OSError:
            pass
    else:
        try:
            for line in cpuinfo.read_text(encoding="utf-8").splitlines():
                name, _, value = line.partition(":")
                if name.strip() == "model name":
                    return value.strip()
        except OSError:
            pass
    return platform.processor() or "unknown CPU"


def hardware() -> str:
    ram = psutil.virtual_memory().total / 2**30
    return (
        f"{platform.platform()}, {cpu_model()}, {os.cpu_count()} logical CPUs, "
        f"{ram:.1f} GiB RAM, Python {platform.python_version()}"
    )


def software(
    root: Path, *, image: str | None = None, output: Output = command_output
) -> dict[str, str]:
    """Which code, Docker and worker image a run measured. ``image`` is None for a run
    without containers, which also says nothing about Docker."""
    commit = output("git", "rev-parse", "HEAD", cwd=root)
    changed = output("git", "status", "--porcelain", "--untracked-files=no", cwd=root)
    found = {"git commit": commit or "unknown"}
    if commit and changed:
        found["git commit"] += " plus uncommitted changes"
    if image is None:
        return found
    version = output("docker", "version", "--format", "{{.Server.Version}}")
    # Docker Desktop runs containers in a virtual machine with its own limits.
    limits = output("docker", "info", "--format", "{{.NCPU}} {{.MemTotal}}")
    found["docker"] = f"engine {version or 'unknown'}"
    if limits and len(parts := limits.split()) == 2 and parts[1].isdigit():
        found["docker"] += f", {parts[0]} CPUs, {int(parts[1]) / 2**30:.1f} GiB"
    built = output("docker", "image", "inspect", "--format", "{{.Id}}", image)
    found["worker image"] = f"{image} ({built or 'unknown id'})"
    return found


def render(
    *,
    header: Mapping[str, str],
    checks: Sequence[Check],
    timings: Mapping[str, float | None],
    locust: LocustTotals | None,
    busy: Mapping[str, float],
) -> str:
    def fmt(value: float | None, unit: str = "") -> str:
        return "n/a" if value is None else f"{value:.2f}{unit}"

    lines = ["== load run"]
    lines += [f"{key}: {value}" for key, value in header.items()]
    if locust is not None:
        lines.append(
            "== API (Locust, every request incl. polling and lists; Locust rounds "
            "times of 100 to 999 ms to 10 ms)"
        )
        lines.append(
            f"requests {locust.requests}, failures {locust.failures}, "
            f"{fmt(locust.requests_per_second)}/s, p50 {fmt(locust.p50_ms)} ms, "
            f"p95 {fmt(locust.p95_ms)} ms, p99 {fmt(locust.p99_ms)} ms"
        )
    lines.append("== jobs (database)")
    lines += [f"{key}: {fmt(value)}" for key, value in timings.items()]
    lines += [f"worker utilization {name}: {value:.0%}" for name, value in busy.items()]
    lines.append("== checks")
    lines += [f"{'PASS' if c.passed else 'FAIL'}  {c.name}: {c.detail}" for c in checks]
    return "\n".join(lines)


def write_report(
    base: Path,
    *,
    header: Mapping[str, str],
    checks: Sequence[Check],
    timings: Mapping[str, float | None],
    locust: LocustTotals | None,
    busy: Mapping[str, float],
) -> tuple[Path, Path]:
    """Save a run as ``<base>.txt``, as printed, and ``<base>.json``."""
    base.parent.mkdir(parents=True, exist_ok=True)
    text_file, json_file = Path(f"{base}.txt"), Path(f"{base}.json")
    printed = render(
        header=header, checks=checks, timings=timings, locust=locust, busy=busy
    )
    text_file.write_text(printed + "\n", encoding="utf-8")
    data = {
        "header": dict(header),
        "api": None if locust is None else asdict(locust),
        "timings": dict(timings),
        "utilization": dict(busy),
        "checks": [asdict(c) for c in checks],
        "passed": all(c.passed for c in checks),
    }
    json_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return text_file, json_file


def load_rows(
    engine: Engine,
) -> tuple[
    list[JobRow],
    list[AttemptRow],
    list[JobTimes],
    dict[UUID, int | None],
    dict[UUID, int],
    dict[UUID, int],
    datetime,
]:
    """Read everything the checks need. The caller owns the engine."""
    with engine.connect() as c:
        jobs = [
            JobRow(r.id, r.tenant_id, r.status)
            for r in c.execute(text("SELECT id, tenant_id, status FROM jobs"))
        ]
        by_attempt: dict[str, dict[UUID, datetime]] = {"first": {}, "last": {}}
        for r in c.execute(
            text(
                "SELECT attempt_id, event_type, created_at AS at FROM job_events "
                "WHERE attempt_id IS NOT NULL AND event_type = ANY(:t)"
            ),
            {"t": ["job.dispatched", *CLOSING_EVENTS]},
        ):
            # Event times are clock_timestamp() on the database: the dispatch event
            # is written after the scheduler counted free slots, and a closing event
            # before its commit, so a slot never seems held twice by rounding.
            if r.event_type == "job.dispatched":
                by_attempt["first"][r.attempt_id] = r.at
            else:
                by_attempt["last"][r.attempt_id] = max(
                    r.at, by_attempt["last"].get(r.attempt_id, r.at)
                )
        attempts = [
            AttemptRow(
                r.id, r.job_id, r.tenant_id, r.worker_id, r.pool_id, r.status,
                by_attempt["first"].get(r.id) or r.created_at,
                by_attempt["last"].get(r.id),
            )
            for r in c.execute(
                text(
                    "SELECT a.id, a.job_id, a.tenant_id, a.worker_id, w.pool_id, "
                    "a.status, a.created_at FROM job_attempts a "
                    "LEFT JOIN workers w ON w.tenant_id = a.tenant_id AND w.id = a.worker_id"
                )
            )
        ]  # fmt: skip
        events: dict[UUID, dict[str, datetime]] = defaultdict(dict)
        for r in c.execute(
            text(
                "SELECT job_id, event_type, min(created_at) AS at FROM job_events "
                "WHERE event_type = ANY(:t) GROUP BY job_id, event_type"
            ),
            {"t": ["job.queued", "job.dispatched", "job.started", *CLOSING_EVENTS]},
        ):
            events[r.job_id][r.event_type] = r.at
        times = [
            JobTimes(
                job,
                e["job.queued"],
                e.get("job.dispatched"),
                e.get("job.started"),
                e.get("job.completed"),
            )
            for job, e in events.items()
            if "job.queued" in e
        ]
        tenants = {
            r.id: r.max_concurrent_jobs
            for r in c.execute(text("SELECT id, max_concurrent_jobs FROM tenants"))
        }
        pools = {
            r.id: r.max_concurrency
            for r in c.execute(text("SELECT id, max_concurrency FROM worker_pools"))
        }
        workers = {
            r.id: r.max_concurrency
            for r in c.execute(text("SELECT id, max_concurrency FROM workers"))
        }
        now = c.execute(text("SELECT now()")).scalar_one()
    return jobs, attempts, times, tenants, pools, workers, now
