# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""How long browsers took to start (Phase 9 slice 8c, ADR-0011).

From what a worker sends with an outcome, through ``job_attempts.metrics``, to the
histogram of the exporter. The jobs go through the real functions of ``jobs/service.py``.
"""

import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from browserfleet_api.db.models import Job, JobAttempt
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.metrics import launches as launches_module
from browserfleet_api.metrics.history import RUN_END_EVENTS, JobHistory
from browserfleet_api.metrics.launches import LAUNCH_BUCKETS, BrowserLaunches
from browserfleet_api.metrics.main import read_metrics
from browserfleet_api.workers.protocol import (
    MAX_BROWSER_LAUNCH_MS,
    JobCancelledPayload,
    JobCompletedPayload,
    JobFailedPayload,
    parse_worker_message,
)
from browserfleet_worker import protocol as worker_protocol
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session
from test_phase6_metrics import (  # noqa: F401  (fixtures)
    exporter_engine,
    fresh_migrated_engine,
    migrated_engine,
)
from test_phase9_metrics import (
    DAY,
    NOON,
    Samples,
    _at,
    _Fleet,
    _get,
    _samples,
    caught_up,
)

SERIES = "browser_launch_duration_seconds"


def _read(engine: Engine, now: datetime = NOON + timedelta(hours=1)) -> Samples:
    """What an exporter that has just started reports at ``now``."""
    return _samples(
        caught_up(BrowserLaunches(_at(now)), create_session_factory(engine))
    )


def _shown(samples: Samples) -> tuple[float | None, float | None]:
    return _get(samples, f"{SERIES}_count"), _get(samples, f"{SERIES}_sum")


# ---------------------------------------------------------------- what is counted


def test_each_ending_of_a_run_counts_its_launch_once(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    assert _shown(_read(exporter_engine)) == (0, 0)
    fleet = _Fleet(migrated_engine)
    fleet.complete(fleet.run(), 10, browser_launch_ms=1000)
    fleet.fail(fleet.run(), 10, browser_launch_ms=200)
    fleet.fail(fleet.run(), 10, "JOB_TIMEOUT", browser_launch_ms=30)
    cancelled = fleet.run()
    fleet.cancel(cancelled["job_id"], 10)
    fleet.stopped(cancelled, 11, workflow_started=False, browser_launch_ms=4)

    assert _shown(_read(exporter_engine)) == (4, 1.234)


def test_runs_without_a_time_are_not_counted(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    """An older worker, a browser that did not start, and a job that never ran."""
    fleet = _Fleet(migrated_engine)
    fleet.complete(fleet.run(), 10)
    fleet.fail(fleet.run(), 10)
    stopped = fleet.run()
    fleet.cancel(stopped["job_id"], 10)
    fleet.stopped(stopped, 11, workflow_started=False)
    fleet.cancel(fleet.submit(), 5)

    assert _shown(_read(exporter_engine)) == (0, 0)


def test_a_retried_job_counts_each_run(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    """And a job cancelled while it waits for its retry does not count one again."""
    fleet = _Fleet(migrated_engine, retry_safe=True)
    job_id = fleet.submit(max_attempts=3)
    fleet.fail(fleet.grant(fleet.dispatch(job_id, 2), 3), 10, browser_launch_ms=500)
    with migrated_engine.connect() as connection:
        assert connection.scalar(select(Job.status)) == "RETRY_PENDING"
    fleet.cancel(job_id, 20)
    assert _shown(_read(exporter_engine)) == (1, 0.5)

    failed = fleet.submit(max_attempts=1)
    fleet.fail(fleet.grant(fleet.dispatch(failed, 2), 3), 10, browser_launch_ms=30)
    fleet.retry(failed, 30)
    fleet.complete(
        fleet.grant(fleet.dispatch(failed, 31), 32), 40, browser_launch_ms=700
    )
    assert _shown(_read(exporter_engine)) == (3, 1.23)


@pytest.mark.parametrize("retry_safe", [False, True], ids=["ended", "retried"])
def test_a_lost_run_is_never_counted(
    migrated_engine: Engine, exporter_engine: Engine, retry_safe: bool
) -> None:
    """Its report comes after the end was counted: a restart must change nothing."""
    fleet = _Fleet(migrated_engine, retry_safe=retry_safe)
    run = fleet.grant(fleet.dispatch(fleet.submit(max_attempts=2), 2), 3)
    fleet.lose(run, 70)
    fleet.complete(run, 90, browser_launch_ms=800)

    with migrated_engine.connect() as connection:
        assert connection.scalar(select(JobAttempt.metrics)) == {
            "duration_ms": 1,
            "browser_launch_ms": 800,
        }
    assert _shown(_read(exporter_engine)) == (0, 0)


def test_a_bucket_includes_its_own_bound(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    sent = [0, 100, 101, 2500, 60_000, 60_001, MAX_BROWSER_LAUNCH_MS]
    for launch in sent:
        fleet.complete(fleet.run(), 10, browser_launch_ms=launch)

    samples = _read(exporter_engine)

    buckets = {
        dict(labels)["le"]: value
        for (name, labels), value in samples.items()
        if name == f"browserfleet_{SERIES}_bucket"
    }
    assert buckets == {
        "0.1": 2,
        "0.25": 3,
        "0.5": 3,
        "1.0": 3,
        "2.5": 4,
        "5.0": 4,
        "10.0": 4,
        "30.0": 4,
        "60.0": 5,
        "+Inf": 7,
    }
    assert len(buckets) == len(LAUNCH_BUCKETS) + 1
    assert _shown(samples) == (7, sum(sent) / 1000)
    # No label but the bucket: nothing names a tenant, a worker or a job.
    assert {label for _, labels in samples for label, _ in labels} == {"le"}


@pytest.mark.parametrize(
    "stored",
    [
        "-1",
        "3600001",
        "1e300",
        '"5"',
        '"zq-text"',
        "null",
        "true",
        "[1]",
        '{"a": 1}',
    ],
)
def test_what_cannot_be_a_time_is_passed_over(
    migrated_engine: Engine, exporter_engine: Engine, stored: str
) -> None:
    """The API lets none of these through. One bad row must not end the series."""
    fleet = _Fleet(migrated_engine)
    fleet.complete(fleet.run(), 10, browser_launch_ms=1)
    with migrated_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE job_attempts SET metrics ="
                " jsonb_build_object('browser_launch_ms', CAST(:bad AS jsonb))"
            ),
            {"bad": stored},
        )
    fleet.complete(fleet.run(), 10, browser_launch_ms=250)

    assert _shown(_read(exporter_engine)) == (1, 0.25)


def test_a_restarted_exporter_reports_the_same_and_the_day_starts_at_zero(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    for hours, launch in ((-13, 1), (-9, 20), (-1, 300), (0, 4000)):
        at = hours * 3600
        fleet.complete(
            fleet.run(queued=at, dispatched=at + 2, started=at + 3),
            at + 10,
            browser_launch_ms=launch,
        )
    moment = [DAY + timedelta(minutes=1)]
    running = BrowserLaunches(lambda _: moment[0])
    factory = create_session_factory(exporter_engine)
    seen = (0.0, 0.0)
    while moment[0] < NOON + timedelta(hours=1):
        shown = _shown(_samples(caught_up(running, factory)))
        assert shown[0] is not None and shown[1] is not None
        assert shown[0] >= seen[0] and shown[1] >= seen[1]
        seen = (shown[0], shown[1])
        assert _shown(_read(exporter_engine, moment[0])) == seen
        moment[0] += timedelta(minutes=47)
    assert seen == (3, 4.32)  # not the one of the day before
    moment[0] = DAY + timedelta(days=1, minutes=1)
    assert _shown(_samples(caught_up(running, factory))) == (0, 0)


def test_a_lock_on_the_attempts_ends_in_time(
    migrated_engine: Engine, exporter_engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    now = _at(DAY + timedelta(minutes=10))
    launches = BrowserLaunches(now)
    factory = create_session_factory(exporter_engine)
    with migrated_engine.begin() as connection:
        connection.execute(text("LOCK TABLE job_attempts IN ACCESS EXCLUSIVE MODE"))
        began = time.monotonic()
        assert launches.read(factory, 5) == []
        assert time.monotonic() - began < 3
    assert _shown(_samples(launches.read(factory, 5))) == (0, 0)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    whole = _samples(read_metrics(factory, JobHistory(now), launches=launches))
    assert _shown(whole) == (0, 0)


def test_the_query_uses_the_indexes(fresh_migrated_engine: Engine) -> None:
    fleet = _Fleet(fresh_migrated_engine)
    values = {
        "tenant": fleet.tenant_id,
        "workflow": fleet.workflow_id,
        "day": DAY - timedelta(days=9),
    }
    with fresh_migrated_engine.begin() as connection:
        for statement in (
            (
                "CREATE TEMP TABLE seed ON COMMIT DROP AS SELECT gen_random_uuid() AS job,"
                " gen_random_uuid() AS attempt,"
                " :day + n * interval '4 minutes' AS at FROM generate_series(1, 4000) n"
            ),
            (
                "INSERT INTO jobs (id, tenant_id, workflow_id, workflow_version, status)"
                " SELECT job, :tenant, :workflow, '1.0.0', 'SUCCEEDED' FROM seed"
            ),
            (
                "INSERT INTO job_attempts (id, tenant_id, job_id, attempt_number,"
                " dispatch_id, lease_id, status, metrics) SELECT attempt, :tenant, job, 1,"
                " gen_random_uuid(), gen_random_uuid(), 'SUCCEEDED',"
                " jsonb_build_object('browser_launch_ms', 5) FROM seed"
            ),
            (
                "INSERT INTO job_events (id, tenant_id, job_id, attempt_id, event_type,"
                " source, created_at) SELECT gen_random_uuid(), :tenant, job, attempt,"
                " 'job.completed', 'api', at FROM seed"
            ),
            (
                "INSERT INTO outbox_events (id, aggregate_type, aggregate_id, event_type,"
                " status, payload, created_at) SELECT gen_random_uuid(), 'job', job_id,"
                " event_type, 'published', jsonb_build_object('tenant_id', tenant_id),"
                " created_at FROM job_events"
            ),
        ):
            connection.execute(text(statement), values)
    with fresh_migrated_engine.connect().execution_options(
        isolation_level="AUTOCOMMIT"
    ) as connection:
        connection.execute(text("ANALYZE"))
        plan = "\n".join(
            connection.scalars(
                text(f"EXPLAIN {launches_module._LAUNCHES.text}"),
                {
                    "start": DAY,
                    "stop": DAY + timedelta(minutes=15),
                    "ended": list(RUN_END_EVENTS),
                    "bounds": [1, 2],
                    "longest": MAX_BROWSER_LAUNCH_MS,
                },
            )
        )
    assert "Seq Scan" not in plan, plan
    assert "ix_outbox_events_status_created" in plan
    assert "ix_job_events_tenant_job_created" in plan


# ---------------------------------------------------------------- what a worker sends


def _outcomes(launch_ms: int | None) -> list[Any]:
    ids: Any = {
        name: uuid4() for name in ("job_id", "dispatch_id", "lease_id", "execution_id")
    }
    now = datetime.now(UTC)
    return [
        worker_protocol.JobCompletedPayload(
            **ids,
            started_at=now,
            finished_at=now,
            duration_ms=1,
            browser_launch_ms=launch_ms,
        ),
        worker_protocol.JobFailedPayload(
            **ids,
            finished_at=now,
            error_code="E",
            error_message="boom",
            browser_launch_ms=launch_ms,
        ),
        worker_protocol.JobCancelledPayload(
            **ids, finished_at=now, workflow_started=False, browser_launch_ms=launch_ms
        ),
    ]


KINDS = ("job.completed", "job.failed", "job.cancelled")


def _parsed(kind: str, body: dict[str, Any]) -> Any:
    _, payload = parse_worker_message(
        json.dumps(
            {
                "protocol_version": "v1",
                "message_id": str(uuid4()),
                "message_type": kind,
                "timestamp": datetime.now(UTC).isoformat(),
                "payload": body,
            }
        )
    )
    assert isinstance(
        payload, JobCompletedPayload | JobFailedPayload | JobCancelledPayload
    )
    return payload


@pytest.mark.parametrize("index", range(3), ids=KINDS)
def test_both_sides_name_the_time_alike(index: int) -> None:
    said = _outcomes(1234)[index].model_dump(mode="json")
    assert _parsed(KINDS[index], said).browser_launch_ms == 1234
    # Left out and not null: an older API refuses a name it does not know.
    silent = _outcomes(None)[index].model_dump(mode="json")
    assert "browser_launch_ms" not in silent
    assert _parsed(KINDS[index], silent).browser_launch_ms is None


@pytest.mark.parametrize(
    "sent",
    [-1, MAX_BROWSER_LAUNCH_MS + 1, 10**40, 1.5, True, "5", None, [1], {"a": 1}],
    ids=str,
)
@pytest.mark.parametrize("index", range(3), ids=KINDS)
def test_an_impossible_time_does_not_cost_the_outcome(index: int, sent: object) -> None:
    said = {**_outcomes(1)[index].model_dump(mode="json"), "browser_launch_ms": sent}
    assert _parsed(KINDS[index], said).browser_launch_ms is None


def test_a_job_event_does_not_show_the_time(migrated_engine: Engine) -> None:
    """It is for the operator's metrics; a tenant reads events and attempts."""
    fleet = _Fleet(migrated_engine)
    fleet.complete(fleet.run(), 10, browser_launch_ms=77)
    with Session(migrated_engine) as session:
        payloads = [
            str(payload)
            for table in ("job_events", "outbox_events")
            for payload in session.scalars(text(f"SELECT payload FROM {table}"))
        ]
    assert payloads
    assert not [payload for payload in payloads if "launch" in payload]
