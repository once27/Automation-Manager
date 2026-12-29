# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Counters and histograms of the metrics exporter (Phase 9 slice 3, ADR-0011).

The jobs go through the real functions of ``jobs/service.py``. ``_Clock`` then moves
what each step wrote to a time the test chose, on one fixed day, so that nothing
depends on when the test runs.
"""

import logging
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import Job, JobAttempt, Tenant, Workflow
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs import service, state_machine
from browserfleet_api.jobs.categories import ErrorCategory
from browserfleet_api.jobs.state_machine import JobState, StateTransition
from browserfleet_api.liveness import record_alive
from browserfleet_api.metrics import history as history_module
from browserfleet_api.metrics.artifacts import ArtifactBytes
from browserfleet_api.metrics.day import DayTotals
from browserfleet_api.metrics.history import (
    QUEUEING_EVENTS,
    RUN_BUCKETS,
    RUN_END_EVENTS,
    WAIT_BUCKETS,
    JobHistory,
)
from browserfleet_api.metrics.launches import BrowserLaunches
from browserfleet_api.metrics.main import create_exporter_engine, read_metrics
from browserfleet_api.metrics.outbox import OutboxAge
from prometheus_client.core import Metric
from scheduling_support import (
    credential_of,
    make_tenant,
    make_worker,
    make_workflow,
)
from sqlalchemy import Engine, event, func, select, text, update
from sqlalchemy.orm import Session, sessionmaker
from test_phase6_metrics import (  # noqa: F401  (fixtures)
    _exporter_url,
    exporter_engine,
    fresh_migrated_engine,
    migrated_engine,
)

DAY = datetime(2026, 1, 15, tzinfo=UTC)
NOON = DAY + timedelta(hours=12)

Samples = dict[tuple[str, tuple[tuple[str, str], ...]], float]


def _at(moment: datetime) -> Callable[[Session], datetime]:
    return lambda _: moment


def _samples(metrics: list[Metric]) -> Samples:
    return {
        (sample.name, tuple(sorted(sample.labels.items()))): sample.value
        for metric in metrics
        for sample in metric.samples
    }


def caught_up(series: DayTotals[Any], factory: sessionmaker[Session]) -> list[Metric]:
    """The first reading that has the series.

    One reading stops after a second and the next goes on from there, so on a busy
    machine the day so far can take more than one.
    """
    for _ in range(20):
        if metrics := series.read(factory, 60):
            return metrics
    pytest.fail(f"{series.subject} were never ready")


def _get(samples: Samples, name: str, **labels: str) -> float | None:
    return samples.get((f"browserfleet_{name}", tuple(sorted(labels.items()))))


def _read(engine: Engine, now: datetime = NOON + timedelta(hours=1)) -> Samples:
    """What an exporter that has just started reports at ``now``."""
    samples = _samples(JobHistory(_at(now)).read(create_session_factory(engine)))
    assert _get(samples, "metrics_history_ready") == 1
    return samples


def _nonzero(samples: Samples) -> dict[str, float]:
    """The counters and histogram counts that are not 0, by a short name."""
    found: dict[str, float] = {}
    for (name, labels), value in samples.items():
        if value and name.endswith(("_total", "_count")):
            short = name.removeprefix("browserfleet_")
            found[" ".join([short, *(text for _, text in labels)])] = value
    return found


class _Fleet:
    """A tenant with a worker, and jobs taken through their lives at chosen times."""

    def __init__(self, engine: Engine, *, retry_safe: bool = False) -> None:
        self.engine = engine
        self.factory = create_session_factory(engine)
        with self.factory.begin() as session:
            tenant = make_tenant(session)
            _, workflow = make_workflow(session, tenant)
            workflow.retry_safe = retry_safe
            worker = make_worker(session, tenant)
            self.tenant_id, self.workflow_id = tenant.id, workflow.id
            self.worker_id = worker.id

    @contextmanager
    def at(self, seconds: float) -> Generator[Session]:
        """One transaction, whose rows then say it began ``seconds`` after noon."""
        with self.factory() as session:
            began = session.scalar(select(func.now()))
            yield session
            session.flush()
            for table in ("job_events", "outbox_events"):
                session.execute(
                    text(
                        f"UPDATE {table} SET created_at = :at + (created_at - :began)"
                        " WHERE created_at >= :began"
                    ),
                    {"at": NOON + timedelta(seconds=seconds), "began": began},
                )
            session.commit()

    def submit(self, seconds: float = 0, **values: Any) -> UUID:
        with self.at(seconds) as session:
            job = service.create_queued_job(
                session,
                Job(
                    tenant_id=self.tenant_id,
                    workflow_id=self.workflow_id,
                    workflow_version="1.0.0",
                    **values,
                ),
            )
            return job.id

    def dispatch(self, job_id: UUID, seconds: float) -> dict[str, Any]:
        ids = {"dispatch_id": uuid4(), "lease_id": uuid4()}
        with self.at(seconds) as session:
            service.dispatch_queued_job(
                session,
                tenant_id=self.tenant_id,
                job_id=job_id,
                worker_id=self.worker_id,
                lease_expires_at=datetime.now(UTC) + timedelta(hours=1),
                delivered_at=datetime.now(UTC),
                **ids,
            )
        return {
            "tenant_id": self.tenant_id,
            "job_id": job_id,
            "worker_id": self.worker_id,
            **ids,
        }

    def grant(self, run: dict[str, Any], seconds: float) -> dict[str, Any]:
        granted = {**run, "execution_id": uuid4()}
        with self.at(seconds) as session:
            assert service.record_job_accepted(
                session,
                **granted,
                credential_id=credential_of(session, self.worker_id),
            ).granted
        return granted

    def run(
        self, *, queued: float = 0, dispatched: float = 2, started: float = 3
    ) -> dict[str, Any]:
        job_id = self.submit(queued)
        return self.grant(self.dispatch(job_id, dispatched), started)

    def complete(self, run: dict[str, Any], seconds: float, **sent: Any) -> None:
        with self.at(seconds) as session:
            service.record_job_completed(
                session,
                **run,
                # The worker's clock is a day off, which must change nothing.
                started_at=datetime.now(UTC) - timedelta(days=1),
                finished_at=datetime.now(UTC) + timedelta(days=1),
                result={},
                duration_ms=1,
                **sent,
            )

    def fail(
        self,
        run: dict[str, Any],
        seconds: float,
        code: str = "WORKFLOW_ERROR",
        **sent: Any,
    ) -> None:
        with self.at(seconds) as session:
            service.record_job_failed(
                session,
                **run,
                started_at=datetime.now(UTC) - timedelta(days=1),
                finished_at=datetime.now(UTC) + timedelta(days=1),
                error_code=code,
                error_message="zq-message",
                **sent,
            )

    def cancel(self, job_id: UUID, seconds: float) -> None:
        with self.at(seconds) as session:
            job = session.get_one(Job, job_id)
            service.cancel_job(
                session,
                tenant_id=self.tenant_id,
                job_id=job_id,
                expected_version=job.version,
            )

    def stopped(
        self,
        run: dict[str, Any],
        seconds: float,
        *,
        workflow_started: bool,
        **sent: Any,
    ) -> None:
        with self.at(seconds) as session:
            service.record_job_cancelled(
                session,
                **run,
                finished_at=datetime.now(UTC),
                workflow_started=workflow_started,
                **sent,
            )

    def retry(self, job_id: UUID, seconds: float) -> None:
        with self.at(seconds) as session:
            job = session.get_one(Job, job_id)
            service.retry_failed_job(
                session,
                tenant_id=self.tenant_id,
                job_id=job_id,
                expected_version=job.version,
                confirm_unknown_outcome=True,
            )

    def lose(self, run: dict[str, Any], seconds: float) -> None:
        instance = uuid4()
        record_alive(self.factory, instance)
        with self.factory.begin() as session:
            session.execute(
                text("UPDATE api_instances SET alive_since = now() - interval '1 hour'")
            )
            attempt_id = session.scalar(
                select(JobAttempt.id).where(JobAttempt.lease_id == run["lease_id"])
            )
            assert attempt_id is not None
            session.execute(
                update(JobAttempt)
                .where(JobAttempt.id == attempt_id)
                .values(lease_expires_at=func.now() - timedelta(seconds=1))
            )
        with self.at(seconds) as session:
            assert service.record_run_lost(
                session,
                tenant_id=self.tenant_id,
                job_id=run["job_id"],
                attempt_id=attempt_id,
            )


# ---------------------------------------------------------------- what is counted


def test_counters_follow_a_job_through_each_ending(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    fleet.complete(fleet.run(), 10)
    fleet.fail(fleet.run(), 10)
    fleet.fail(fleet.run(), 10, "JOB_TIMEOUT")
    fleet.fail(fleet.run(), 10, "WORKER_SHUTDOWN")
    fleet.fail(fleet.run(), 10, "zq-a-worker-s-own-code")
    fleet.lose(fleet.run(), 70)
    cancelled = fleet.run()
    fleet.cancel(cancelled["job_id"], 10)
    fleet.stopped(cancelled, 11, workflow_started=True)
    fleet.cancel(fleet.submit(), 5)  # it never ran
    fleet.submit()  # still waiting
    # Nothing was published: a stopped publisher does not hide what happened.

    assert _nonzero(_read(exporter_engine)) == {
        "jobs_submitted_total": 9,
        "jobs_completed_total": 1,
        "jobs_failed_total workflow": 1,
        "jobs_failed_total timeout": 1,
        "jobs_failed_total worker_lost": 2,
        "jobs_failed_total unknown": 1,
        "jobs_cancelled_total": 2,
        "job_duration_seconds_count succeeded": 1,
        "job_duration_seconds_count failed": 4,
        "job_duration_seconds_count lost": 1,
        "job_duration_seconds_count cancelled": 1,
        "queue_wait_seconds_count": 7,
    }


def test_a_job_that_never_ran_has_no_duration(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    # Its deadline passed while it waited.
    late = fleet.submit(deadline_at=datetime.now(UTC) - timedelta(seconds=1))
    with fleet.at(5) as session:
        assert service.expire_deadline(session, tenant_id=fleet.tenant_id, job_id=late)
    # It could not be sent to any worker.
    unsendable = fleet.submit()
    with fleet.at(5) as session:
        service.fail_undispatchable(session, job=session.get_one(Job, unsendable))
    # The worker reported a failure of a dispatch it was never granted.
    fleet.fail({**fleet.dispatch(fleet.submit(), 1), "execution_id": uuid4()}, 5)
    # The worker stopped it before the workflow began.
    stopped = fleet.run()
    fleet.cancel(stopped["job_id"], 10)
    fleet.stopped(stopped, 11, workflow_started=False)

    found = _nonzero(_read(exporter_engine))

    assert not [name for name in found if name.startswith("job_duration")]
    assert found["jobs_failed_total timeout"] == 1
    assert found["jobs_failed_total unsupported"] == 1
    assert found["jobs_failed_total workflow"] == 1
    assert found["jobs_cancelled_total"] == 1


def test_retries_are_counted_by_who_asked(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine, retry_safe=True)
    job_id = fleet.submit(max_attempts=2)
    fleet.fail(fleet.grant(fleet.dispatch(job_id, 2), 3), 10)
    with fleet.at(20) as session:
        session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(available_at=func.now() - timedelta(seconds=1))
        )
        assert service.promote_retry(session, tenant_id=fleet.tenant_id, job_id=job_id)
    fleet.fail(fleet.grant(fleet.dispatch(job_id, 24), 25), 30, "RESULT_TOO_LARGE")
    fleet.retry(job_id, 100)
    fleet.complete(fleet.grant(fleet.dispatch(job_id, 108), 109), 120)

    samples = _read(exporter_engine)

    assert _nonzero(samples) == {
        "jobs_submitted_total": 1,
        "jobs_completed_total": 1,
        # The first failure was retried: the job did not end there.
        "jobs_failed_total result": 1,
        "job_retries_total automatic": 1,
        "job_retries_total manual": 1,
        "job_duration_seconds_count succeeded": 1,
        "job_duration_seconds_count failed": 2,
        "queue_wait_seconds_count": 3,
    }
    # Each wait is from the event that queued the job last: 2, 4 and 8 seconds.
    assert _get(samples, "queue_wait_seconds_sum") == pytest.approx(14, abs=0.5)
    assert _get(samples, "job_duration_seconds_sum", outcome="failed") == pytest.approx(
        7 + 5, abs=0.5
    )


def test_a_failure_without_a_grant_does_not_take_an_earlier_runs_start(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    first = fleet.run()
    fleet.fail(first, 10)
    fleet.retry(first["job_id"], 20)
    refused = fleet.dispatch(first["job_id"], 22)
    fleet.fail({**refused, "execution_id": uuid4()}, 25)

    found = _nonzero(_read(exporter_engine))

    assert found["jobs_failed_total workflow"] == 2
    assert found["job_duration_seconds_count failed"] == 1


def test_a_dispatch_that_came_back_is_waited_for_again(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    job_id = fleet.submit()
    run = fleet.dispatch(job_id, 2)
    with fleet.at(3) as session:
        assert service.record_job_rejected(session, **run, reason="zq-reason")
    fleet.dispatch(job_id, 13)

    samples = _read(exporter_engine)

    assert _nonzero(samples) == {
        "jobs_submitted_total": 1,
        "queue_wait_seconds_count": 2,
    }
    assert _get(samples, "queue_wait_seconds_sum") == pytest.approx(12, abs=0.5)


def test_run_duration_and_queue_wait_use_the_database_clock(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    # The worker's clock is a day off (``complete``).
    fleet.complete(fleet.run(queued=0, dispatched=20, started=21), 21 + 45)
    fleet.complete(fleet.run(queued=0, dispatched=1.5, started=2), 2 + 4000)

    samples = _read(exporter_engine, NOON + timedelta(hours=3))

    def buckets(name: str, bounds: tuple[float, ...], **labels: str) -> list[float]:
        found = [
            _get(samples, f"{name}_bucket", le=le, **labels)
            for le in [*(str(float(bound)) for bound in bounds), "+Inf"]
        ]
        return [value for value in found if value is not None]

    assert buckets("queue_wait_seconds", WAIT_BUCKETS) == (
        [0, 0, 1, 1, 1, 2, 2, 2, 2, 2, 2, 2, 2]
    )
    assert buckets("job_duration_seconds", RUN_BUCKETS, outcome="succeeded") == (
        [0, 0, 0, 0, 0, 1, 1, 1, 1, 1, 1, 2]
    )
    assert _get(
        samples, "job_duration_seconds_sum", outcome="succeeded"
    ) == pytest.approx(4045, abs=0.5)


def test_a_bucket_includes_its_own_bound(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    fleet.dispatch(fleet.submit(), 10)
    with migrated_engine.begin() as connection:
        for name, moment in (
            ("queued", NOON),
            ("dispatched", NOON + timedelta(seconds=10)),
        ):
            for table in ("job_events", "outbox_events"):
                connection.execute(
                    text(
                        f"UPDATE {table} SET created_at = :at WHERE event_type = :name"
                    ),
                    {"at": moment, "name": f"job.{name}"},
                )

    samples = _read(exporter_engine)

    assert _get(samples, "queue_wait_seconds_bucket", le="5.0") == 0
    assert _get(samples, "queue_wait_seconds_bucket", le="10.0") == 1


def test_every_state_change_is_known_here() -> None:
    """A transition added to the state machine must be added to the metrics."""
    found: list[StateTransition] = []
    for name in dir(state_machine):
        if name.endswith("_transition"):
            for state in JobState:
                try:
                    transition = getattr(state_machine, name)(state.value)
                except state_machine.JobDomainError:
                    continue
                if transition is not None:
                    found.append(transition)
    assert len(found) > 20
    queueing = {t.event_type for t in found if t.to_state is JobState.QUEUED}
    ended = {t.event_type for t in found if t.finish_job}
    assert {"job.queued", *queueing} == set(QUEUEING_EVENTS)
    assert ended | {"job.retry_scheduled"} == set(RUN_END_EVENTS)
    assert {t.event_type for t in found} <= {
        *QUEUEING_EVENTS,
        *RUN_END_EVENTS,
        "job.dispatched",
        "job.started",
        "job.cancel_requested",
    }


def test_worker_messages_are_not_job_changes(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    fleet.submit()
    with migrated_engine.begin() as connection:
        connection.execute(text("UPDATE outbox_events SET aggregate_type = 'worker'"))
    assert _nonzero(_read(exporter_engine)) == {}


# ---------------------------------------------------------------- labels


def test_history_labels_come_only_from_fixed_sets(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    with fleet.factory.begin() as session:
        tenant = session.get_one(Tenant, fleet.tenant_id)
        tenant.name, tenant.slug = "zq-tenant", "zq-slug"
        session.get_one(Workflow, fleet.workflow_id).name = "zq-workflow"
    run = fleet.run()
    fleet.fail(run, 10, "zq-code")

    metrics = JobHistory(_at(NOON + timedelta(hours=1))).read(
        create_session_factory(exporter_engine)
    )

    shown = repr([[metric.documentation, metric.samples] for metric in metrics])
    assert "zq" not in shown
    for value in (fleet.tenant_id, fleet.workflow_id, *run.values()):
        assert str(value) not in shown
    allowed = {
        "category": {category.value for category in ErrorCategory},
        "outcome": {"succeeded", "failed", "cancelled", "lost"},
        "trigger": {"automatic", "manual"},
        "le": {*(str(float(b)) for b in (*RUN_BUCKETS, *WAIT_BUCKETS)), "+Inf"},
    }
    for _, labels in _samples(metrics):
        for name, value in labels:
            assert value in allowed[name]


def test_the_database_never_returns_a_worker_s_own_code(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    fleet.fail(fleet.run(), 10, "zq-code")
    with create_session_factory(exporter_engine)() as session:
        totals = history_module._changes(
            session, DAY, DAY + timedelta(days=1), time.monotonic() + 60
        )
    assert ("job.failed", None, 3) in totals.counts  # 5 s < 7 s <= 10 s
    assert "zq" not in repr(totals.counts)


def test_the_number_of_series_is_fixed(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    empty = _read(exporter_engine)
    assert set(empty.values()) == {0, 1}  # 1 is ``metrics_history_ready``
    fleet = _Fleet(migrated_engine)
    for code in ("zq-1", "zq-2", "WORKFLOW_ERROR"):
        fleet.fail(fleet.run(), 10, code)
    fleet.complete(fleet.run(), 10)
    assert _read(exporter_engine).keys() == empty.keys()
    assert len(empty) == 86


# ---------------------------------------------------------------- restarts and days


def _grow(engine: Engine) -> _Fleet:
    fleet = _Fleet(engine)
    for start in (-7200, -900, 0):
        fleet.complete(
            fleet.run(queued=start, dispatched=start + 2, started=start + 3), start + 10
        )
        fleet.fail(
            fleet.run(queued=start, dispatched=start + 2, started=start + 3), start + 70
        )
    return fleet


def test_a_restarted_exporter_reports_the_same_values(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    _grow(migrated_engine)
    factory = create_session_factory(exporter_engine)
    moment = [DAY + timedelta(minutes=1)]
    running = JobHistory(lambda _: moment[0])
    submitted = [0.0]
    while moment[0] < NOON + timedelta(minutes=20):
        found = _get(_samples(running.read(factory)), "jobs_submitted_total")
        assert found is not None
        assert found >= submitted[-1]  # a counter never goes back within a day
        submitted.append(found)
        moment[0] += timedelta(minutes=7)
    samples = _samples(running.read(factory))

    restarted = _read(exporter_engine, moment[0])

    # Exactly: a sum that is lower by a rounding error is a restart to Prometheus,
    # which then adds the whole value again.
    assert samples == restarted
    assert _get(samples, "jobs_submitted_total") == 6


def test_sums_do_not_depend_on_how_the_day_was_read(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    """Adding fractions in another order gives another last digit."""
    fleet = _Fleet(migrated_engine)
    for number in range(12):
        start = number * 60
        wait = 0.1 + number * 0.7
        fleet.dispatch(fleet.submit(start), start + wait)
    factory = create_session_factory(exporter_engine)
    moment = [NOON]
    history = JobHistory(lambda _: moment[0])
    sums: list[float] = []
    for _ in range(40):
        found = _get(_samples(history.read(factory)), "queue_wait_seconds_sum")
        assert found is not None
        sums.append(found)
        moment[0] += timedelta(seconds=30)
    assert len({*sums}) == 1
    assert _get(_read(exporter_engine, moment[0]), "queue_wait_seconds_sum") == sums[0]


def test_two_exporters_agree(migrated_engine: Engine, exporter_engine: Engine) -> None:
    fleet = _grow(migrated_engine)
    factory = create_session_factory(exporter_engine)
    now = NOON + timedelta(seconds=100)
    early, late = JobHistory(_at(now)), JobHistory(_at(now))
    early.read(factory)
    fleet.complete(fleet.run(queued=80, dispatched=82, started=83), 90)
    assert _nonzero(_samples(early.read(factory))) == _nonzero(
        _samples(late.read(factory))
    )


def test_the_day_starts_again_at_zero(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    _grow(migrated_engine)
    factory = create_session_factory(exporter_engine)
    midnight = DAY + timedelta(days=1)
    moment = [midnight - timedelta(seconds=1)]
    history = JobHistory(lambda _: moment[0])
    assert _get(_samples(history.read(factory)), "jobs_submitted_total") == 6
    moment[0] = midnight
    assert _nonzero(_samples(history.read(factory))) == {}
    # The day before is not counted either.
    moment[0] = DAY - timedelta(seconds=1)
    assert _nonzero(_samples(history.read(factory))) == {}


def test_a_run_that_began_the_day_before_has_its_whole_duration(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    midnight = 12 * 3600
    run = fleet.run(
        queued=midnight - 110, dispatched=midnight - 105, started=midnight - 100
    )
    fleet.complete(run, midnight + 100)

    samples = _read(exporter_engine, DAY + timedelta(days=1, minutes=10))

    assert _nonzero(samples) == {
        "jobs_completed_total": 1,
        "job_duration_seconds_count succeeded": 1,
    }
    assert _get(
        samples, "job_duration_seconds_sum", outcome="succeeded"
    ) == pytest.approx(200, abs=0.5)


def test_deleting_rows_older_than_the_day_changes_nothing(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _grow(migrated_engine)
    day_before = -86_400
    fleet.complete(
        fleet.run(queued=day_before, dispatched=day_before, started=day_before),
        day_before + 5,
    )
    before = _read(exporter_engine)
    with migrated_engine.begin() as connection:
        gone = connection.execute(
            text("DELETE FROM outbox_events WHERE created_at < :day"), {"day": DAY}
        )
        assert gone.rowcount == 4
    assert _read(exporter_engine) == before


def test_publishing_does_not_count_twice(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    _grow(migrated_engine)
    factory = create_session_factory(exporter_engine)
    history = JobHistory(_at(NOON + timedelta(minutes=2)))
    before = _samples(history.read(factory))
    with migrated_engine.begin() as connection:
        connection.execute(
            text("UPDATE outbox_events SET status = 'published', published_at = now()")
        )
    assert _samples(history.read(factory)) == before


def test_a_late_commit_is_counted(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    factory = create_session_factory(exporter_engine)
    moment = [NOON + timedelta(minutes=4)]
    history = JobHistory(lambda _: moment[0])
    assert _get(_samples(history.read(factory)), "jobs_submitted_total") == 0
    # Its transaction began at noon and commits only now, 4 minutes later.
    fleet.submit(0)
    assert _get(_samples(history.read(factory)), "jobs_submitted_total") == 1
    moment[0] += timedelta(minutes=30)
    assert _get(_samples(history.read(factory)), "jobs_submitted_total") == 1


def test_a_late_report_changes_no_counter(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    fleet = _Fleet(migrated_engine)
    finished, stopped = fleet.run(), fleet.run()
    fleet.lose(finished, 70)
    fleet.lose(stopped, 70)
    before = _read(exporter_engine)
    assert _nonzero(before)["job_duration_seconds_count lost"] == 2

    fleet.complete(finished, 100)
    fleet.stopped(stopped, 100, workflow_started=False)

    with fleet.factory() as session:
        codes = set(session.scalars(select(JobAttempt.error_code)))
    assert codes == {None, "CANCELLED_BEFORE_START"}  # the reports were recorded
    assert _read(exporter_engine) == before


# ---------------------------------------------------------------- cost and failures


def test_catch_up_stops_at_its_time_budget(
    migrated_engine: Engine,
    exporter_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _grow(migrated_engine)
    factory = create_session_factory(exporter_engine)
    clock = [0.0]

    class _Time:
        @staticmethod
        def monotonic() -> float:
            clock[0] += 0.1  # each query takes a tenth of a second
            return clock[0]

    monkeypatch.setattr(history_module, "time", _Time)
    history = JobHistory(_at(NOON + timedelta(minutes=30)))
    readings = [_samples(history.read(factory, 1.0))]
    while _get(readings[-1], "metrics_history_ready") == 0:
        # Too low a number would look like a restart, so there is none.
        assert len(readings[-1]) == 1
        readings.append(_samples(history.read(factory, 1.0)))
        assert len(readings) < 50

    assert len(readings) > 3
    # Being out of time is not a failure.
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert _get(readings[-1], "jobs_submitted_total") == 6
    monkeypatch.undo()
    assert readings[-1] == pytest.approx(
        _read(exporter_engine, NOON + timedelta(minutes=30))
    )


def test_a_piece_that_is_too_slow_is_made_smaller(
    migrated_engine: Engine,
    exporter_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _grow(migrated_engine)
    asked: list[timedelta] = []
    real = history_module._changes

    def slow(
        session: Session, start: datetime, stop: datetime, give_up_at: float
    ) -> Any:
        asked.append(stop - start)
        if timedelta(minutes=4) < stop - start <= timedelta(minutes=15):
            session.execute(text("SET LOCAL statement_timeout = 20"))
            session.execute(text("SELECT pg_sleep(5)"))
        return real(session, start, stop, give_up_at)

    monkeypatch.setattr(history_module, "_changes", slow)
    history = JobHistory(_at(NOON + timedelta(minutes=30)))
    factory = create_session_factory(exporter_engine)
    assert _get(_samples(history.read(factory, 60)), "metrics_history_ready") == 0
    assert _get(_samples(history.read(factory, 60)), "metrics_history_ready") == 0
    samples = _samples(history.read(factory, 60))
    assert _get(samples, "jobs_submitted_total") == 6
    assert asked[:3] == [
        timedelta(minutes=15),
        timedelta(minutes=7.5),
        timedelta(minutes=3.75),
    ]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def _slowed(
    monkeypatch: pytest.MonkeyPatch,
    sleep: Callable[[datetime, datetime], float],
) -> list[timedelta]:
    """Make queries sleep in PostgreSQL first, under the timeout the reader set.

    Returns the lengths of what was asked for, in order.
    """
    asked: list[timedelta] = []
    real = history_module._changes

    def slow(
        session: Session, start: datetime, stop: datetime, give_up_at: float
    ) -> Any:
        asked.append(stop - start)
        seconds = sleep(start, stop)
        if seconds:
            real(session, start, start, give_up_at)  # sets the timeout, reads nothing
            session.execute(select(func.pg_sleep(seconds)))
        return real(session, start, stop, give_up_at)

    monkeypatch.setattr(history_module, "_changes", slow)
    return asked


def _complaints(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_piece_cancelled_with_little_time_left_is_not_made_smaller(
    exporter_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sleeps = iter([2.5, 60.0])  # the second is cancelled after half a second
    asked = _slowed(monkeypatch, lambda _start, _stop: next(sleeps, 0))
    history = JobHistory(_at(DAY + timedelta(minutes=35)))
    factory = create_session_factory(exporter_engine)

    assert _get(_samples(history.read(factory)), "metrics_history_ready") == 0
    assert _get(_samples(history.read(factory)), "metrics_history_ready") == 1

    assert asked[:3] == [timedelta(minutes=15)] * 3
    assert not _complaints(caplog)


def test_the_last_query_cancelled_with_little_time_left_is_not_an_error(
    exporter_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    sleeps = iter([2.5, 60.0])
    asked = _slowed(monkeypatch, lambda _start, _stop: next(sleeps, 0))
    history = JobHistory(_at(DAY + timedelta(minutes=20)))
    factory = create_session_factory(exporter_engine)

    assert _get(_samples(history.read(factory)), "metrics_history_ready") == 0
    assert len(asked) == 2  # one piece, then the rest of the day
    assert asked[1] > timedelta(hours=23)
    assert not _complaints(caplog)
    assert _get(_samples(history.read(factory)), "metrics_history_ready") == 1


def test_the_last_query_too_slow_for_a_whole_reading_is_one_error(
    exporter_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _slowed(monkeypatch, lambda _start, _stop: 60)
    history = JobHistory(_at(DAY + timedelta(minutes=4)))
    factory = create_session_factory(exporter_engine)
    for _ in range(2):
        assert _get(_samples(history.read(factory)), "metrics_history_ready") == 0
        assert len(_complaints(caplog)) == 1
    assert _complaints(caplog)[0].levelno == logging.ERROR


def test_a_history_always_given_little_time_still_catches_up(
    exporter_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The gauges are slow at every scrape, so no query ever gets a whole reading."""
    asked = _slowed(
        monkeypatch,
        lambda start, stop: (
            60 if timedelta(minutes=4) < stop - start < timedelta(hours=1) else 0
        ),
    )
    history = JobHistory(_at(DAY + timedelta(minutes=20)))
    factory = create_session_factory(exporter_engine)
    readings = 1
    while _get(_samples(history.read(factory, 0.6)), "metrics_history_ready") == 0:
        readings += 1
        assert readings < 15
    # One slow scrape alone changes nothing: each size is tried twice.
    assert asked[:5] == [
        timedelta(minutes=minutes) for minutes in (15, 15, 7.5, 7.5, 3.75)
    ]
    assert not _complaints(caplog)


@pytest.mark.parametrize("seconds", [-1.0, 0.4])
def test_a_history_that_never_gets_ready_is_reported(
    exporter_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    seconds: float,
) -> None:
    """No time at all, or too little for the last query, at every scrape."""
    skipped = [0.0]
    monotonic = time.monotonic

    class _Time:
        @staticmethod
        def monotonic() -> float:
            return monotonic() + skipped[0]

    monkeypatch.setattr(history_module, "time", _Time)
    slow = [True]
    _slowed(monkeypatch, lambda _start, _stop: 60 if slow[0] else 0)
    history = JobHistory(_at(DAY + timedelta(minutes=4)))
    factory = create_session_factory(exporter_engine)

    def ready(given: float) -> float | None:
        return _get(_samples(history.read(factory, given)), "metrics_history_ready")

    for minutes, reports in ((0, 0), (9, 0), (2, 1), (15, 1)):
        skipped[0] += minutes * 60
        assert ready(seconds) == 0
        assert len(_complaints(caplog)) == reports
    # Ready again, and the next outage has its own time and its own report.
    slow[0] = False
    assert ready(3.0) == 1
    slow[0] = True
    for minutes, reports in ((15, 1), (11, 2)):
        skipped[0] += minutes * 60
        assert ready(seconds) == 0
        assert len(_complaints(caplog)) == reports


def test_a_failed_history_reading_keeps_the_gauges(
    migrated_engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    """The restricted login of ``LOCAL_DEVELOPMENT.md``, before its new grants."""
    fleet = _Fleet(migrated_engine)
    fleet.submit()
    engine = create_exporter_engine(_exporter_url(migrated_engine))
    role = f"metrics_{uuid4().hex}"
    with migrated_engine.connect() as connection:
        schema = connection.scalar(text("SELECT current_schema()"))
    grants = {
        "jobs": "tenant_id, status, scheduling_reason, updated_at, available_at",
        "tenants": "id, status",
        "workers": "id, status, max_concurrency, capabilities, resource_usage,"
        " lease_expires_at",
        "job_attempts": "tenant_id, worker_id, status, lease_expires_at",
        "outbox_events": "status, created_at",
        "api_instances": "last_seen_at",
        "scheduler_instances": "last_pass_at",
        "browser_sessions": "lease_conflicts",
    }
    new_grants = {
        "outbox_events": "aggregate_type, aggregate_id, event_type, payload",
        "job_events": "tenant_id, job_id, attempt_id, event_type, created_at",
        "job_attempts": "id, error_code",
    }
    artifact_grant = {"artifacts": "created_at, artifact_type, size_bytes"}
    artifact_bytes = "artifact_upload_bytes_total"
    launch_grant = {"job_attempts": "metrics"}
    launch_count = "browser_launch_duration_seconds_count"

    def grant(tables: dict[str, str]) -> None:
        with migrated_engine.begin() as connection:
            for table, columns in tables.items():
                connection.exec_driver_sql(
                    f'GRANT SELECT ({columns}) ON {table} TO "{role}"'
                )

    @event.listens_for(engine, "connect")
    def become(connection: Any, _: object) -> None:
        connection.autocommit = True
        connection.execute(f'SET ROLE "{role}"')
        connection.autocommit = False

    with migrated_engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE ROLE "{role}"')
        connection.exec_driver_sql(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"')
    try:
        grant(grants)
        factory = create_session_factory(engine)
        history = JobHistory(_at(NOON + timedelta(hours=1)))
        stored = ArtifactBytes(_at(DAY + timedelta(minutes=10)))
        launches = BrowserLaunches(_at(DAY + timedelta(minutes=10)))

        def read() -> Samples:
            return _samples(read_metrics(factory, history, None, stored, launches))

        for _ in range(2):
            samples = read()
            assert _get(samples, "queue_depth", status="QUEUED") == 1
            assert _get(samples, "metrics_history_ready") == 0
            assert _get(samples, "jobs_submitted_total") is None
            assert _get(samples, artifact_bytes, type="log") is None
            assert _get(samples, launch_count) is None
        errors = [r.name for r in caplog.records if r.levelno >= logging.WARNING]
        # Once for each outage.
        assert errors == [
            f"browserfleet_api.metrics.{module}"
            for module in ("history", "artifacts", "launches")
        ]

        # Without its own grant only that series is missing.
        grant(new_grants)
        samples = read()
        assert _get(samples, "metrics_history_ready") == 1
        assert _get(samples, "jobs_submitted_total") == 1
        assert _get(samples, "outbox_oldest_published_seconds") == 0
        assert _get(samples, artifact_bytes, type="log") is None

        grant(artifact_grant)
        complete = read()
        assert _get(complete, artifact_bytes, type="log") == 0
        assert {name for name, _ in complete.keys() - samples.keys()} == {
            f"browserfleet_{artifact_bytes}"
        }
        assert _get(complete, launch_count) is None

        grant(launch_grant)
        assert _get(read(), launch_count) == 0
        assert len(_complaints(caplog)) == 3
    finally:
        engine.dispose()
        with migrated_engine.begin() as connection:
            connection.exec_driver_sql(f'DROP OWNED BY "{role}"')
            connection.exec_driver_sql(f'DROP ROLE "{role}"')


def test_slow_gauges_leave_the_history_less_time(
    exporter_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: list[float] = []

    class _Recorded(JobHistory):
        def read(
            self, session_factory: sessionmaker[Session], seconds: float = 0
        ) -> list[Metric]:
            given.append(seconds)
            return []

    class _RecordedAge(OutboxAge):
        def read(
            self, session_factory: sessionmaker[Session], seconds: float
        ) -> list[Metric]:
            left.append(seconds)
            return []

    class _RecordedBytes(ArtifactBytes):
        def read(
            self, session_factory: sessionmaker[Session], seconds: float
        ) -> list[Metric]:
            last.append(seconds)
            return []

    class _RecordedLaunches(BrowserLaunches):
        def read(
            self, session_factory: sessionmaker[Session], seconds: float
        ) -> list[Metric]:
            very_last.append(seconds)
            return []

    left: list[float] = []
    last: list[float] = []
    very_last: list[float] = []
    # Of each reading: its start, after the gauges, the history, the outbox's age and
    # the bytes.
    ticks = iter(
        [0.0, 0.5, 2.0, 2.5, 3.0]
        + [10.0, 15.5, 16.5, 16.75, 16.875]
        + [20.0, 29.0, 29.0, 29.0, 29.0]
    )
    monkeypatch.setattr(
        "browserfleet_api.metrics.main.time.monotonic", lambda: next(ticks)
    )
    no_gauges: list[Metric] = []

    def collect(_: object) -> list[Metric]:
        return no_gauges

    monkeypatch.setattr("browserfleet_api.metrics.main.collect", collect)
    factory = create_session_factory(exporter_engine)
    for _ in range(3):
        read_metrics(
            factory,
            _Recorded(),
            _RecordedAge(),
            _RecordedBytes(),
            _RecordedLaunches(),
        )
    assert given == [3.0, 1.5, -2.0]
    assert left == [5.0, 0.5, -2.0]
    assert last == [4.5, 0.25, -2.0]
    assert very_last == [4.0, 0.125, -2.0]
    # With no time left nothing is asked of the database.
    monkeypatch.undo()
    assert OutboxAge().read(factory, -2.0) == []
    assert ArtifactBytes().read(factory, -2.0) == []
    assert BrowserLaunches().read(factory, -2.0) == []
    assert _samples(JobHistory().read(factory, -2.0)) == {
        ("browserfleet_metrics_history_ready", ()): 0
    }


def test_history_queries_use_the_indexes(fresh_migrated_engine: Engine) -> None:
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
                " dispatch_id, lease_id, status) SELECT attempt, :tenant, job, 1,"
                " gen_random_uuid(), gen_random_uuid(), 'SUCCEEDED' FROM seed"
            ),
            (
                "INSERT INTO job_events (id, tenant_id, job_id, attempt_id, event_type,"
                " source, created_at) SELECT gen_random_uuid(), :tenant, job, attempt, e,"
                " 'api', at + o * interval '9 seconds' FROM seed, unnest(ARRAY['job.queued',"
                " 'job.dispatched', 'job.started', 'job.completed']) WITH ORDINALITY u(e, o)"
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
                text(f"EXPLAIN {history_module._CHANGES.text}"),
                {
                    "start": DAY,
                    "stop": DAY + timedelta(minutes=15),
                    **history_module._FIXED_PARAMETERS,
                },
            )
        )
    assert "Seq Scan" not in plan, plan
    assert "ix_outbox_events_status_created" in plan
    assert "ix_job_events_tenant_job_created" in plan
