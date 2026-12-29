"""Pass logic of the load test (scripts/load/checks.py and report.py), on rows built
by hand. No Locust, no gevent, no database."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from checks import (
    AttemptRow,
    JobRow,
    check_containers,
    check_exactly_once,
    check_fault_hit,
    check_latency,
    check_limits,
    check_no_errors,
    check_no_run_lost,
    check_reconnected,
    max_overlap,
    percentile,
)
from report import (
    JobTimes,
    cpu_model,
    evaluate,
    hardware,
    read_locust,
    recovery,
    render,
    software,
    timing_summary,
    utilization,
    write_report,
)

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


def test_timing_summary_reports_dispatch_p99_and_max() -> None:
    times = [JobTimes(uuid4(), at(0), at(1), at(1 + n), None) for n in range(1, 101)]
    summary = timing_summary(times)
    assert summary["dispatch_latency_p99_s"] == 99
    assert summary["dispatch_latency_max_s"] == 100
    empty = timing_summary([])
    assert empty["dispatch_latency_p99_s"] is None
    assert empty["dispatch_latency_max_s"] is None


def test_hardware_names_the_processor_and_the_memory() -> None:
    text = hardware()
    assert cpu_model() in text
    assert "logical CPUs" in text and "GiB RAM" in text


def test_software_names_the_commit_docker_and_image(tmp_path: Path) -> None:
    answers = {
        ("git", "rev-parse"): "abc123",
        ("git", "status"): " M scripts/load/run.py",
        ("docker", "version"): "28.0.1",
        ("docker", "info"): f"12 {8 * 2**30}",
        ("docker", "image"): "sha256:feed",
    }

    def output(*command: str, cwd: Path | None = None) -> str | None:
        return answers[command[0], command[1]]

    found = software(tmp_path, image="worker:1", output=output)
    assert found["git commit"] == "abc123 plus uncommitted changes"
    assert found["docker"] == "engine 28.0.1, 12 CPUs, 8.0 GiB"
    assert found["worker image"] == "worker:1 (sha256:feed)"


def test_software_without_containers_or_tools_says_so(tmp_path: Path) -> None:
    def nothing(*command: str, cwd: Path | None = None) -> str | None:
        assert command[0] != "docker"
        return None

    assert software(tmp_path, output=nothing) == {"git commit": "unknown"}


def test_recovery_counts_from_the_moment_the_service_was_back() -> None:
    before = JobTimes(uuid4(), at(0), at(1), at(2), at(3))
    across = JobTimes(uuid4(), at(0), at(4), at(5), at(25))
    after = JobTimes(uuid4(), at(0), at(21), at(22), at(30))
    found = recovery([before, across, after], at(20))
    assert found["first_new_start_s"] == 2
    assert found["backlog_cleared_s"] == 10
    assert found["jobs_unfinished_when_back"] == 2


def test_recovery_has_no_cleared_time_while_a_job_never_completed() -> None:
    stuck = JobTimes(uuid4(), at(0), None, None, None)
    done = JobTimes(uuid4(), at(0), at(21), at(22), at(30))
    found = recovery([stuck, done], at(20))
    assert found["backlog_cleared_s"] is None


def test_a_saved_report_has_the_header_the_numbers_and_the_checks(
    tmp_path: Path,
) -> None:
    checks = [check_no_errors(requests=1, failures=0), check_latency(501.0)]
    text_file, json_file = write_report(
        tmp_path / "out" / "s1.run-2",
        header={"hardware": "some machine"},
        checks=checks,
        timings={"submitted_per_s": 2.5},
        locust=None,
        busy={},
    )
    assert text_file.name == "s1.run-2.txt" and json_file.name == "s1.run-2.json"
    text = text_file.read_text(encoding="utf-8")
    assert "hardware: some machine" in text and "FAIL  API p95" in text
    assert "== API" not in text
    data = json.loads(json_file.read_text(encoding="utf-8"))
    assert data["header"] == {"hardware": "some machine"}
    assert data["timings"] == {"submitted_per_s": 2.5}
    assert data["api"] is None and data["passed"] is False


def test_a_fault_run_allows_dispatches_that_did_nothing() -> None:
    rows = [
        attempt(uuid4(), 0, 1),
        attempt(uuid4(), 0, 1, status="EXPIRED"),
        attempt(uuid4(), 0, 1, status="REJECTED"),
    ]
    result = check_no_run_lost(rows)
    assert result.passed and "EXPIRED" in result.detail


@pytest.mark.parametrize("status", ["LOST", "FAILED", "DISPATCHED", "RUNNING"])
def test_a_fault_run_fails_on_a_lost_failed_or_open_attempt(status: str) -> None:
    result = check_no_run_lost([attempt(uuid4(), 0, 1, status=status)])
    assert not result.passed and status in result.detail


def test_a_fault_must_find_work_running_and_waiting() -> None:
    running = (at(1), at(20))
    waiting = (at(30), at(31))
    done = (at(1), at(2))
    assert check_fault_hit([running, waiting], down=at(10)).passed
    assert check_fault_hit([running, (None, None)], down=at(10)).passed
    only_done = check_fault_hit([done, waiting], down=at(10))
    assert not only_done.passed and "running" in only_done.detail
    nothing_left = check_fault_hit([running, done], down=at(10))
    assert not nothing_left.passed and "waiting" in nothing_left.detail


def test_every_worker_must_report_again() -> None:
    assert check_reconnected({"w1": 1.5, "w2": 0.0}).passed
    missing = check_reconnected({"w1": 1.5, "w2": None})
    assert not missing.passed and "w2" in missing.detail
    assert not check_reconnected({}).passed


def test_a_container_that_died_spoils_the_run() -> None:
    assert check_containers({"a": "true false"}).passed
    assert not check_containers({"a": "false false"}).passed
    assert not check_containers({"a": "true true"}).passed
    assert not check_containers({"a": "missing"}).passed
