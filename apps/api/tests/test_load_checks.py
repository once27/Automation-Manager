"""Pass logic of the load test (scripts/load/checks.py and report.py), on rows built
by hand. No Locust, no gevent, no database."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from checks import (
    AttemptRow,
    JobRow,
    check_exactly_once,
    check_latency,
    check_limits,
    check_no_errors,
    max_overlap,
    percentile,
)
from report import JobTimes, evaluate, read_locust, render, timing_summary, utilization

T0 = datetime(2026, 1, 1, tzinfo=UTC)
NOW = T0 + timedelta(hours=1)
TENANT, POOL, WORKER = uuid4(), uuid4(), uuid4()


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def attempt(
    job: UUID,
    start: float,
    end: float | None,
    *,
    status: str = "SUCCEEDED",
    tenant: UUID = TENANT,
    worker: UUID = WORKER,
    pool: UUID | None = POOL,
) -> AttemptRow:
    return AttemptRow(
        uuid4(), job, tenant, worker, pool, status, at(start),
        None if end is None else at(end),
    )  # fmt: skip


def jobs_and_hits(count: int) -> tuple[list[JobRow], list[AttemptRow], dict[UUID, int]]:
    ids = [uuid4() for _ in range(count)]
    return (
        [JobRow(i, TENANT, "SUCCEEDED") for i in ids],
        [attempt(i, n, n + 1) for n, i in enumerate(ids)],
        {i: 1 for i in ids},
    )


def test_exactly_once_passes_on_a_clean_run() -> None:
    jobs, attempts, hits = jobs_and_hits(3)
    assert check_exactly_once(jobs, attempts, hits, expected_jobs=3).passed


def test_exactly_once_fails_on_double_success() -> None:
    jobs, attempts, hits = jobs_and_hits(3)
    attempts.append(attempt(jobs[0].job_id, 10, 11))
    result = check_exactly_once(jobs, attempts, hits, expected_jobs=3)
    assert not result.passed and "2 successful attempts" in result.detail


def test_exactly_once_fails_on_double_page_hit() -> None:
    jobs, attempts, hits = jobs_and_hits(3)
    hits[jobs[1].job_id] = 2
    result = check_exactly_once(jobs, attempts, hits, expected_jobs=3)
    assert not result.passed and "2 times" in result.detail


def test_exactly_once_fails_on_missing_page_hit() -> None:
    jobs, attempts, hits = jobs_and_hits(3)
    del hits[jobs[1].job_id]
    assert not check_exactly_once(jobs, attempts, hits, expected_jobs=3).passed


def test_exactly_once_fails_on_missing_job() -> None:
    jobs, attempts, hits = jobs_and_hits(3)
    result = check_exactly_once(jobs[:2], attempts[:2], hits, expected_jobs=3)
    assert not result.passed and "2 jobs found, expected 3" in result.detail


def test_exactly_once_fails_on_job_not_terminal() -> None:
    jobs, attempts, hits = jobs_and_hits(3)
    jobs[2] = JobRow(jobs[2].job_id, TENANT, "RUNNING")
    result = check_exactly_once(jobs, attempts, hits, expected_jobs=3)
    assert not result.passed and "ended RUNNING" in result.detail


def test_exactly_once_fails_on_a_page_hit_for_an_unknown_job() -> None:
    jobs, attempts, hits = jobs_and_hits(3)
    hits[uuid4()] = 1
    assert not check_exactly_once(jobs, attempts, hits, expected_jobs=3).passed


def test_overlap_counts_a_slot_freed_at_the_instant_another_is_taken_as_free() -> None:
    rows = [attempt(uuid4(), 0, 5), attempt(uuid4(), 5, 9)]
    assert max_overlap(rows, NOW) == 1


def test_overlap_counts_an_open_attempt_until_now() -> None:
    rows = [attempt(uuid4(), 0, None), attempt(uuid4(), 100, 101)]
    assert max_overlap(rows, NOW) == 2


def limits(tenant: int, pool: int, worker: int) -> dict[str, dict[UUID, int | None]]:
    return {
        "tenant_limits": {TENANT: tenant},
        "pool_limits": {POOL: pool},
        "worker_limits": {WORKER: worker},
    }


def test_limits_pass_when_the_peak_equals_the_limit() -> None:
    rows = [attempt(uuid4(), 0, 5), attempt(uuid4(), 1, 6)]
    assert check_limits(rows, **limits(2, 2, 2), now=NOW).passed  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("tenant", "pool", "worker", "named"),
    [(1, 2, 2, "tenant"), (2, 1, 2, "pool"), (2, 2, 1, "worker")],
)
def test_limits_fail_on_overlap_above_each_limit(
    tenant: int, pool: int, worker: int, named: str
) -> None:
    rows = [attempt(uuid4(), 0, 5), attempt(uuid4(), 1, 6)]
    result = check_limits(rows, **limits(tenant, pool, worker), now=NOW)  # type: ignore[arg-type]
    assert not result.passed and named in result.detail


def test_limits_ignore_an_unlimited_tenant() -> None:
    rows = [attempt(uuid4(), 0, 5), attempt(uuid4(), 1, 6)]
    result = check_limits(
        rows, tenant_limits={TENANT: None}, pool_limits={}, worker_limits={}, now=NOW
    )
    assert result.passed


def test_limits_do_not_mix_tenants() -> None:
    other = uuid4()
    rows = [attempt(uuid4(), 0, 5), attempt(uuid4(), 1, 6, tenant=other, pool=None)]
    result = check_limits(
        rows,
        tenant_limits={TENANT: 1, other: 1},
        pool_limits={},
        worker_limits={},
        now=NOW,
    )
    assert result.passed


def test_error_check() -> None:
    assert check_no_errors(requests=10, failures=0).passed
    assert not check_no_errors(requests=10, failures=1).passed
    assert not check_no_errors(requests=0, failures=0).passed


def test_latency_check_boundary() -> None:
    assert check_latency(500.0).passed
    assert not check_latency(501.0).passed
    assert not check_latency(None).passed


def test_percentile_is_nearest_rank() -> None:
    values = [float(n) for n in range(1, 101)]
    assert percentile(values, 0.95) == 95.0
    assert percentile(values, 0.99) == 99.0
    assert percentile([], 0.95) is None
    assert percentile([7.0], 0.95) == 7.0


def test_timing_summary() -> None:
    a, b = uuid4(), uuid4()
    summary = timing_summary(
        [
            JobTimes(a, at(0), at(2), at(3), at(5)),
            JobTimes(b, at(1), at(5), at(5.5), at(8)),
        ]
    )
    assert summary["queue_wait_max_s"] == 4
    assert summary["dispatch_latency_p95_s"] == 1
    assert summary["run_time_mean_s"] == pytest.approx(2.25)
    assert summary["submitted_per_s"] == pytest.approx(2.0)
    assert summary["completed_per_s"] == pytest.approx(0.25)


def test_timing_summary_tolerates_jobs_that_never_started() -> None:
    summary = timing_summary([JobTimes(uuid4(), at(0), None, None, None)])
    assert summary["queue_wait_max_s"] is None
    assert summary["completed_per_s"] is None


def test_utilization() -> None:
    rows = [attempt(uuid4(), 0, 5), attempt(uuid4(), 5, 10)]
    busy = utilization(rows, {WORKER: 2}, window=(at(0), at(10)))
    assert busy[WORKER] == pytest.approx(0.5)


def test_read_locust_and_evaluate(tmp_path: Path) -> None:
    header = "Type,Name,Request Count,Failure Count,50%,95%,99%,Requests/s\n"
    csv_path = tmp_path / "x_stats.csv"
    csv_path.write_text(
        header + "GET,/a,5,0,10,20,30,1\n,Aggregated,10,0,12,480,900,2.5\n",
        encoding="utf-8",
    )
    totals = read_locust(csv_path)
    assert (totals.requests, totals.p95_ms) == (10, 480.0)
    jobs, attempts, hits = jobs_and_hits(2)
    checks = evaluate(
        jobs=jobs, attempts=attempts, page_hits=hits,
        tenant_limits={TENANT: 2}, pool_limits={POOL: 2}, worker_limits={WORKER: 2},
        locust=totals, expected_jobs=2, now=NOW,
    )  # fmt: skip
    assert all(c.passed for c in checks) and len(checks) == 4
    text = render(
        header={"jobs": "2"}, checks=checks, timings={"x": 1.0}, locust=totals, busy={}
    )
    assert "PASS  no API errors" in text and "FAIL" not in text


def test_read_locust_rejects_a_file_without_totals(tmp_path: Path) -> None:
    path = tmp_path / "x_stats.csv"
    path.write_text("Type,Name,Request Count\nGET,/a,1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Aggregated"):
        read_locust(path)


def test_exactly_once_fails_on_an_extra_attempt_unless_retries_are_allowed() -> None:
    jobs, attempts, hits = jobs_and_hits(2)
    attempts.append(attempt(jobs[0].job_id, 20, 21, status="LOST"))
    result = check_exactly_once(jobs, attempts, hits, expected_jobs=2)
    assert not result.passed and "2 attempts" in result.detail
    assert check_exactly_once(
        jobs, attempts, hits, expected_jobs=2, allow_other_attempts=True
    ).passed


def test_exactly_once_fails_on_a_page_hit_with_an_unsubmitted_tag() -> None:
    jobs, attempts, hits = jobs_and_hits(2)
    result = check_exactly_once(
        jobs, attempts, hits, expected_jobs=2, unknown_hits=["abc"]
    )
    assert not result.passed and "never submitted" in result.detail


def test_limits_say_when_a_limit_was_never_used() -> None:
    result = check_limits(
        [attempt(uuid4(), 0, 1)],
        tenant_limits={TENANT: 1},
        pool_limits={uuid4(): 2},
        worker_limits={},
        now=NOW,
    )
    assert result.passed and "NEVER USED" in result.detail
