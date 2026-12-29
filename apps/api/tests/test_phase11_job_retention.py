# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slice 4: deleting jobs that ended long ago.

It deletes for good, so most tests are about what must stay: a job that has not ended,
one that is younger than the period, one that something still names, and the whole
history of every job that stays.
"""

import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import product
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from browserfleet_api import structured_logs
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import SYSTEM, record
from browserfleet_api.db.models import (
    Artifact,
    AuditLog,
    Base,
    BrowserSession,
    Job,
    JobAttempt,
    JobEvent,
    OutboxEvent,
    SessionLease,
    Tenant,
    Workflow,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs import retention
from browserfleet_api.jobs.retention import (
    RETENTION_ENV,
    delete_batch,
    delete_expired_jobs,
    job_retention,
    job_retention_days,
    run_retention,
)
from browserfleet_api.jobs.state_machine import JobState
from browserfleet_api.metrics.history import JobHistory
from browserfleet_api.scheduler import main as scheduler_main
from fastapi.testclient import TestClient
from retention_support import make_run
from scheduling_support import make_job, make_tenant, make_worker, make_workflow
from sqlalchemy import Connection, Engine, delete, event, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    AUTH,
    Seed,
    api_client,
    seed,
)
from test_phase6_loss import _cancelled_report, _deliver, _late, _lose_a_run
from test_phase6_metrics import (  # noqa: F401  (fixtures)
    exporter_engine,
    fresh_migrated_engine,
    migrated_engine,
)
from test_phase9_log_processes import _run, _schema_url, _wait
from test_phase9_metrics import _at, _Fleet, _samples
from test_phase11_audit import World, _wait_for_blocked, world  # noqa: F401  (fixture)

Factory = sessionmaker[Session]

MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)
ENDED = ("SUCCEEDED", "FAILED", "CANCELLED", "CANCELED", "TIMED_OUT")
STATES = sorted({*(state.value for state in JobState), "CANCELED"})
REVISION = "b3f8d2a6c471"
INDEXES = {
    "ix_job_events_tenant_attempt": "job_events",
    "ix_artifacts_tenant_attempt": "artifacts",
}
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"


@pytest.fixture
def factory(migrated_engine: Engine) -> Factory:
    return create_session_factory(migrated_engine)


def _age(factory: Factory, job_id: UUID, age: timedelta, status: str) -> None:
    """Let the job have this state since then, on the database clock."""
    with factory.begin() as session:
        session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(status=status, updated_at=func.now() - age)
        )


@dataclass(frozen=True, slots=True)
class Maker:
    """One tenant, and jobs of it that have a history."""

    factory: Factory
    tenant_id: UUID
    workflow_id: UUID
    worker_id: UUID

    @classmethod
    def new(cls, factory: Factory, *, status: str = "active") -> "Maker":
        with factory.begin() as session:
            tenant = make_tenant(session, status=status)
            _, workflow = make_workflow(session, tenant)
            worker = make_worker(session, tenant)
            return cls(factory, tenant.id, workflow.id, worker.id)

    def job(
        self,
        age: timedelta = 30 * DAY,
        status: str = "SUCCEEDED",
        *,
        attempts: int = 1,
        events: int = 1,
        **values: Any,
    ) -> UUID:
        """A job with this many attempts, each with this many events, and one without."""
        with self.factory.begin() as session:
            job = Job(
                tenant_id=self.tenant_id,
                workflow_id=self.workflow_id,
                workflow_version="1.0.0",
                **values,
            )
            session.add(job)
            session.flush()
            ids = {"tenant_id": self.tenant_id, "job_id": job.id}
            session.add(JobEvent(**ids, event_type="job.queued", source="api"))
            for number in range(1, attempts + 1):
                attempt = JobAttempt(
                    **ids,
                    attempt_number=number,
                    worker_id=self.worker_id,
                    dispatch_id=uuid4(),
                    lease_id=uuid4(),
                    status="FAILED",
                )
                session.add(attempt)
                session.flush()
                session.add_all(
                    JobEvent(
                        **ids,
                        attempt_id=attempt.id,
                        event_type="job.progress",
                        source="worker",
                    )
                    for _ in range(events)
                )
        _age(self.factory, job.id, age, status)
        return job.id

    def artifact(self, job_id: UUID) -> UUID:
        with self.factory.begin() as session:
            attempt_id = session.scalar(
                select(JobAttempt.id).where(JobAttempt.job_id == job_id).limit(1)
            )
            return _add_artifact(session, self.tenant_id, job_id, attempt_id)

    def lease(self, job_id: UUID, status: str = "active") -> None:
        with self.factory.begin() as session:
            browser = BrowserSession(
                tenant_id=self.tenant_id,
                name=f"kept-{uuid4().hex}",
                browser="chromium",
                session_mode="persistent",
            )
            session.add(browser)
            session.flush()
            session.add(
                SessionLease(
                    tenant_id=self.tenant_id,
                    session_id=browser.id,
                    job_id=job_id,
                    worker_id=self.worker_id,
                    status=status,
                    expires_at=func.now(),
                )
            )

    def delete(self, *, days: int = 7, limit: int = 200) -> int:
        return delete_batch(
            self.factory, self.tenant_id, days=days, limit=limit
        ).deleted


def _add_artifact(
    session: Session, tenant_id: UUID, job_id: UUID, attempt_id: UUID | None
) -> UUID:
    artifact = Artifact(
        tenant_id=tenant_id,
        job_id=job_id,
        attempt_id=attempt_id,
        artifact_type="screenshot",
        object_key=uuid4().hex,
        content_type="image/png",
        size_bytes=1,
        checksum="sha256:test",
    )
    session.add(artifact)
    session.flush()
    return artifact.id


@pytest.fixture
def maker(factory: Factory) -> Maker:
    return Maker.new(factory)


def _jobs(factory: Factory) -> set[UUID]:
    with factory() as session:
        return set(session.scalars(select(Job.id)))


def _history(factory: Factory) -> dict[UUID, tuple[int, int]]:
    """How many events and attempts each job has, for a job of any table."""
    with factory() as session:
        counts = [
            {
                job_id: count
                for job_id, count in session.execute(
                    select(table.job_id, func.count()).group_by(table.job_id)
                )
            }
            for table in (JobEvent, JobAttempt)
        ]
    jobs = _jobs(factory) | counts[0].keys() | counts[1].keys()
    return {job: (counts[0].get(job, 0), counts[1].get(job, 0)) for job in jobs}


def _one_pass(factory: Factory, **values: Any) -> int:
    options: dict[str, Any] = {"days": 7, "pause": 0, **values}
    return delete_expired_jobs(factory, threading.Event(), **options)


# ------------------------------------------------------------------ which jobs go


@pytest.mark.parametrize("days", [7, 3650])
def test_only_ended_jobs_past_the_period_go(
    maker: Maker, factory: Factory, days: int
) -> None:
    period = days * DAY
    ages = [-DAY, timedelta(0), period - MINUTE, period + MINUTE, period + 400 * DAY]
    kept: dict[UUID, tuple[int, int]] = {}
    gone = 0
    for status, age in product(STATES, ages):
        job = maker.job(age, status)
        if status in ENDED and age > period:
            gone += 1
        else:
            kept[job] = (2, 1)
    assert gone == 10
    assert _one_pass(factory, days=days, limit=3) == gone
    assert _history(factory) == kept


@pytest.mark.parametrize("days", [-7, 0, 1, 6, 3651])
def test_a_period_out_of_range_is_refused_by_the_delete_itself(
    maker: Maker, factory: Factory, days: int
) -> None:
    job = maker.job(4000 * DAY)
    with pytest.raises(ValueError, match="7 to 3650"):
        maker.delete(days=days)
    assert _jobs(factory) == {job}


def test_a_worker_clock_does_not_make_a_job_old(maker: Maker, factory: Factory) -> None:
    """``finished_at`` can be the worker's; a job that just ended stays."""
    job = maker.job(MINUTE)
    with factory.begin() as session:
        session.execute(
            update(Job).values(
                finished_at=func.now() - 400 * DAY,
                created_at=func.now() - 400 * DAY,
                updated_at=Job.updated_at,
            )
        )
    assert maker.delete() == 0
    assert _jobs(factory) == {job}


def test_a_job_goes_with_all_its_history_and_nothing_else(
    maker: Maker, factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retention, "EVENTS_AT_ONCE", 4)
    old = [maker.job(attempts=3, events=5), maker.job(attempts=0)]
    young = maker.job(DAY, attempts=2, events=3)
    with factory.begin() as session:
        for job_id in old:
            session.add(
                OutboxEvent(
                    aggregate_type="job",
                    aggregate_id=job_id,
                    event_type="job.completed",
                    payload={},
                )
            )
            record(
                session,
                SYSTEM,
                tenant_id=maker.tenant_id,
                action=Action.JOB_CANCEL_REQUESTED,
                target_id=job_id,
            )
    assert maker.delete() == 2
    assert _history(factory) == {young: (7, 2)}
    # They name a job without a foreign key: what was sent, and who did what.
    with factory() as session:
        assert set(session.scalars(select(OutboxEvent.aggregate_id))) == set(old)
        assert set(session.scalars(select(AuditLog.target_id))) == set(old)


def test_every_tenant_and_only_the_one_asked_for(factory: Factory) -> None:
    makers = [Maker.new(factory, status=s) for s in ("active", "suspended", "active")]
    jobs = [maker.job() for maker in makers]
    assert makers[0].delete() == 1
    assert _jobs(factory) == {jobs[1], jobs[2]}
    assert _one_pass(factory) == 2
    assert _jobs(factory) == set()


def test_every_table_that_names_a_job_or_an_attempt_is_known() -> None:
    """A new foreign key to either needs a decision here, and an index."""
    named = {
        (table.name, constraint.referred_table.name)
        for table in Base.metadata.sorted_tables
        for constraint in table.foreign_key_constraints
        if constraint.referred_table.name in ("jobs", "job_attempts")
    }
    assert named == {
        ("job_attempts", "jobs"),
        ("job_events", "jobs"),
        ("job_events", "job_attempts"),
        ("artifacts", "jobs"),
        ("artifacts", "job_attempts"),
        ("session_leases", "jobs"),
    }


# ------------------------------------------------------- jobs something still names


def test_a_released_session_lease_goes_with_its_job(
    maker: Maker, factory: Factory
) -> None:
    job_id = maker.job(attempts=1)
    maker.lease(job_id, status="released")
    assert maker.delete() == 1
    assert job_id not in _jobs(factory)
    with factory() as session:
        assert session.scalars(select(SessionLease)).all() == []


def test_a_job_with_an_artifact_or_a_session_lease_stays_whole(
    maker: Maker, factory: Factory
) -> None:
    with_artifact, with_lease, free = (maker.job(attempts=2) for _ in range(3))
    maker.artifact(with_artifact)
    maker.lease(with_lease)
    assert maker.delete() == 1
    assert _history(factory) == {with_artifact: (3, 2), with_lease: (3, 2)}
    assert free not in _jobs(factory)
    with factory.begin() as session:  # as the artifact clean-up does, object first
        session.execute(delete(Artifact))
    assert maker.delete() == 1
    assert _jobs(factory) == {with_lease}


@contextmanager
def _before_the_lock(engine: Engine, action: Callable[[], None]) -> Generator[None]:
    """Do something once, after a batch chose its jobs and before it locks them."""
    done: list[bool] = []

    def note(_c: Any, _cur: Any, sql: str, *_: Any) -> None:
        if "SKIP LOCKED" in sql and not done:
            done.append(True)
            action()

    event.listen(engine, "before_cursor_execute", note)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", note)
    assert done


def test_an_artifact_recorded_meanwhile_keeps_its_job(
    maker: Maker, factory: Factory, migrated_engine: Engine
) -> None:
    named, free = maker.job(), maker.job()
    with _before_the_lock(migrated_engine, lambda: void(maker.artifact(named))):
        assert maker.delete() == 1  # the other one still goes
    assert _history(factory) == {named: (2, 1)}
    assert free not in _jobs(factory)


def void(_: object) -> None:
    """For a callback whose result nobody wants."""


def test_a_screenshot_being_recorded_is_not_waited_for(
    maker: Maker, factory: Factory
) -> None:
    """It holds the job row ``FOR KEY SHARE``, as every insert that names a job."""
    job = maker.job()
    with factory() as recording:
        recording.execute(
            select(Job.id)
            .where(Job.id == job)
            .with_for_update(read=True, key_share=True)
        )
        began = time.monotonic()
        assert maker.delete() == 0
        assert time.monotonic() - began < 3
        _add_artifact(recording, maker.tenant_id, job, None)
        recording.commit()
    assert maker.delete() == 0
    assert _jobs(factory) == {job}


# ---------------------------------------------------------- a retry, a late report


def _failed_run(world: World) -> UUID:
    run = make_run(world.factory, world.tenant_id)
    _age(world.factory, run.job_id, 30 * DAY, "FAILED")
    return run.job_id


def _retry(world: World, job_id: UUID, answers: list[Any]) -> None:
    answers.append(
        world.client.post(
            f"/api/v1/jobs/{job_id}/retry",
            headers={**world.auth, "If-Match": '"1"'},
        )
    )


def test_a_retry_that_came_first_keeps_the_job(world: World) -> None:
    job_id = _failed_run(world)
    tenant = world.tenant_id
    with world.factory() as retrying:
        job = retrying.get_one(Job, job_id, with_for_update=True)
        assert delete_batch(world.factory, tenant, days=7).deleted == 0
        job.status = "QUEUED"
        retrying.commit()
    assert delete_batch(world.factory, tenant, days=7).deleted == 0
    assert _jobs(world.factory) == {job_id}


def test_a_retry_between_the_choice_and_the_lock_keeps_the_job(world: World) -> None:
    job_id, answers = _failed_run(world), list[Any]()
    with _before_the_lock(world.engine, lambda: _retry(world, job_id, answers)):
        assert delete_batch(world.factory, world.tenant_id, days=7).deleted == 0
    assert [answer.status_code for answer in answers] == [202]
    # Its one event is the retry's.
    assert _history(world.factory) == {job_id: (1, 1)}


def test_a_retry_that_waited_for_the_delete_is_answered_not_found(
    world: World,
) -> None:
    job_id, answers = _failed_run(world), list[Any]()
    with world.factory() as deleting:
        batch = retention._delete_page(
            deleting, world.tenant_id, days=7, after=None, limit=10
        )
        assert batch.deleted == 1
        thread = threading.Thread(target=_retry, args=(world, job_id, answers))
        thread.start()
        _wait_for_blocked(world.engine, 1)
        deleting.commit()
    thread.join(15)
    [answer] = answers
    assert answer.status_code == 404, answer.text
    assert answer.json()["error"]["code"] == "JOB_NOT_FOUND"
    assert _history(world.factory) == {}
    # The retry changed nothing, so it has no audit entry.
    assert [row.action for row in world.rows()] == ["job.deleted"]


def test_a_deleted_job_is_not_found_and_frees_its_idempotency_key(
    world: World,
) -> None:
    with world.factory.begin() as session:
        make_workflow(session, session.get_one(Tenant, world.tenant_id))
    body: dict[str, Any] = {
        "workflow": {"name": "demo_extraction", "version": "1.0.0"},
        **{name: {} for name in ("execution", "requirements", "input", "retry_policy")},
    }

    def submit() -> str:
        headers = {"Idempotency-Key": "once"}
        return world.http("POST", "/jobs", 202, json=body, headers=headers).json()["id"]

    first = submit()
    assert submit() == first
    _age(world.factory, UUID(first), 8 * DAY, "SUCCEEDED")
    assert submit() == first
    assert world.http("GET", "/jobs/stats", 200).json()["total"] == 1
    assert _one_pass(world.factory) == 1
    for path in ("", "/events", "/attempts"):
        world.http("GET", f"/jobs/{first}{path}", 404)
    for change in ("cancel", "retry"):
        world.http("POST", f"/jobs/{first}/{change}", 404, headers={"If-Match": '"1"'})
    assert world.http("GET", "/jobs/stats", 200).json()["total"] == 0
    assert submit() != first


@pytest.mark.parametrize(
    "message_type",
    ["job.completed", "job.failed", "job.cancelled", "job.rejected"],
)
def test_a_late_report_for_a_deleted_job_is_acknowledged_and_ignored(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, message_type: str
) -> None:
    """So that the worker stops holding it, and its connection stays."""
    execution = _lose_a_run(api_client, migrated_engine, seed)
    factory = create_session_factory(migrated_engine)
    _age(factory, seed.job_id, 30 * DAY, "FAILED")
    assert _one_pass(factory) == 1
    if message_type == "job.cancelled":
        report = _cancelled_report(execution, workflow_started=True)
    elif message_type == "job.failed":
        report = _late(message_type, execution, error_code="WORKFLOW_ERROR")
    else:
        report = _late(message_type, execution)

    _deliver(api_client, seed, message_type, report, report)

    assert _history(factory) == {}
    gone = api_client.get(f"/api/v1/jobs/{seed.job_id}", headers=AUTH)
    assert gone.status_code == 404


# ----------------------------------------------------- several copies, crash, locks


def test_two_copies_do_not_wait_for_each_other(maker: Maker, factory: Factory) -> None:
    for _ in range(10):
        maker.job()
    with factory() as first:
        held = retention._delete_page(
            first, maker.tenant_id, days=7, after=None, limit=4
        )
        assert held.deleted == 4  # and not committed: the jobs are locked
        began = time.monotonic()
        assert maker.delete(limit=100) == 6
        assert time.monotonic() - began < 3
        first.commit()
    assert _history(factory) == {}


def test_many_copies_delete_each_job_once(maker: Maker, factory: Factory) -> None:
    for _ in range(60):
        maker.job()
    kept = {maker.job(6 * DAY), maker.job(status="RUNNING")}
    start = threading.Barrier(4)
    deleted: list[int] = []
    failures: list[BaseException] = []

    def copy() -> None:
        try:
            start.wait(10)
            for _ in range(3):
                deleted.append(_one_pass(factory, limit=7))
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    threads = [threading.Thread(target=copy) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert failures == []
    assert sum(deleted) == 60
    assert _history(factory) == dict.fromkeys(kept, (2, 1))


@pytest.mark.parametrize("table", ["job_attempts", "jobs"])
def test_a_batch_that_dies_halfway_deletes_nothing(
    maker: Maker, factory: Factory, migrated_engine: Engine, table: str
) -> None:
    """Killed before this delete: the ones before it are undone."""
    maker.job(attempts=2)
    before = _history(factory)

    def kill(connection: Connection, _cur: Any, sql: str, *_: Any) -> None:
        if sql.startswith(f"DELETE FROM {table} "):
            driver: Any = connection.connection.driver_connection
            with migrated_engine.connect() as other:
                other.execute(
                    text("SELECT pg_terminate_backend(:pid)"),
                    {"pid": driver.info.backend_pid},
                )

    event.listen(migrated_engine, "before_cursor_execute", kill)
    try:
        with pytest.raises(DBAPIError):
            maker.delete()
    finally:
        event.remove(migrated_engine, "before_cursor_execute", kill)
    assert _history(factory) == before
    assert maker.delete() == 1


def test_a_batch_gives_up_on_a_locked_table(
    maker: Maker,
    factory: Factory,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retention, "STATEMENT_SECONDS", 0.3)
    maker.job()
    before = _history(factory)
    with migrated_engine.begin() as connection:
        connection.execute(text("LOCK TABLE job_events IN ACCESS EXCLUSIVE MODE"))
        began = time.monotonic()
        with pytest.raises(DBAPIError, match="statement timeout"):
            maker.delete()
        assert 0.2 < time.monotonic() - began < 4
    assert _history(factory) == before
    # The limit is for that transaction only: placing jobs uses the connection next.
    with migrated_engine.connect() as connection:
        assert connection.scalar(text("SHOW statement_timeout")) == "0"


# ---------------------------------------------------------------------- the pass


def _lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """What the clean-up itself logged. The audit log also has a line for each job, seen
    here only if a test before this one left its logger on."""
    return [record for record in caplog.records if record.name == retention.__name__]


def test_a_pass_goes_on_past_pages_of_jobs_that_stay(
    maker: Maker, factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    """Also when they all ended at one moment, as after a change by hand."""
    named = {maker.job(40 * DAY) for _ in range(5)}
    for job_id in named:
        maker.artifact(job_id)
    for _ in range(5):
        maker.job(40 * DAY)
    with factory.begin() as session:
        moment = session.scalar(select(func.min(Job.updated_at)))
        session.execute(update(Job).values(updated_at=moment))
    for _ in range(5):
        maker.job()
    with caplog.at_level(logging.INFO, logger=retention.__name__):
        assert _one_pass(factory, limit=2) == 10
        assert _one_pass(factory, limit=2) == 0
    assert _jobs(factory) == named
    stay = (
        "5 job(s) that ended more than 7 day(s) ago stay for now, because an artifact "
        "or a session lease still names them; the logs of 0 of them expire now"
    )
    assert [r.getMessage() for r in _lines(caplog)] == [
        (
            "deleted 10 job(s) that ended more than 7 day(s) ago, with their events and "
            "attempts"
        ),
        stay,
        stay,
    ]


def test_jobs_that_stay_are_not_locked(
    maker: Maker, factory: Factory, migrated_engine: Engine
) -> None:
    """A lock writes the row: every pass would write every job that has artifacts."""
    maker.artifact(maker.job())
    seen: list[str] = []

    def note(_c: Any, _cur: Any, sql: str, *_: Any) -> None:
        seen.append(sql)

    event.listen(migrated_engine, "before_cursor_execute", note)
    try:
        assert maker.delete() == 0
    finally:
        event.remove(migrated_engine, "before_cursor_execute", note)
    assert seen and not [sql for sql in seen if "FOR UPDATE" in sql]


def _until(condition: Callable[[], bool], what: str) -> None:
    ends = time.monotonic() + 15
    while not condition():
        assert time.monotonic() < ends, f"waited too long for {what}"
        time.sleep(0.02)


@contextmanager
def _running(factory: Factory, **values: Any) -> Generator[None]:
    """``run_retention`` on a thread; leaving must not wait out the interval."""
    stop = threading.Event()
    options: dict[str, Any] = {"days": 7, "interval": 30, "retry": 0.02, "pause": 0}
    thread = threading.Thread(
        target=run_retention, args=(factory, stop), kwargs={**options, **values}
    )
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(5)
    assert not thread.is_alive()


def _makers(factory: Factory, count: int) -> list[Maker]:
    """Tenants with one old job each, in the order a pass takes them."""
    makers = sorted(
        (Maker.new(factory) for _ in range(count)), key=lambda maker: maker.tenant_id
    )
    for maker in makers:
        maker.job()
    return makers


def _named(caplog: pytest.LogCaptureFixture) -> list[UUID]:
    """The tenants the log names, one for each line that does."""
    return [
        record.__dict__["tenant_id"]
        for record in _lines(caplog)
        if "tenant_id" in record.__dict__
    ]


def test_it_survives_an_outage(
    factory: Factory,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It begins during a batch: one try and one line, not one for each tenant."""
    _makers(factory, 3)
    away = threading.Event()
    tried: list[UUID] = []
    refused: list[str] = []

    def failing(factory: Factory, tenant_id: UUID, **values: Any) -> Any:
        tried.append(tenant_id)
        if len(tried) == 1:
            away.set()
            raise RuntimeError("database is away")
        return delete_batch(factory, tenant_id, **values)

    def refuse(_c: Any, _cur: Any, sql: str, *_: Any) -> None:
        if away.is_set():
            refused.append(sql)
            raise RuntimeError("database is away")

    monkeypatch.setattr(retention, "delete_batch", failing)
    event.listen(migrated_engine, "before_cursor_execute", refuse)
    try:
        with (
            caplog.at_level(logging.INFO, logger=retention.__name__),
            _running(factory),
        ):
            _until(lambda: len(refused) >= 4, "a few passes in the outage")
            assert len(tried) == 1
            away.clear()
            _until(lambda: "works again" in caplog.text, "a pass that works")
    finally:
        event.remove(migrated_engine, "before_cursor_execute", refuse)
    assert _jobs(factory) == set()
    messages = [r.getMessage() for r in _lines(caplog)]
    assert messages[0].startswith("deleting old jobs failed; scheduling goes on")
    assert len(messages) == 3
    assert _named(caplog) == []


def test_a_tenant_that_always_fails_does_not_stop_the_others(
    factory: Factory,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The first one's statement runs into the time limit, at every pass."""
    monkeypatch.setattr(retention, "STATEMENT_SECONDS", 1.0)
    first, *_ = _makers(factory, 3)
    [stuck] = [job for job in _jobs(factory) if _owner(factory, job) == first.tenant_id]
    with (
        caplog.at_level(logging.INFO, logger=retention.__name__),
        migrated_engine.connect() as blocker,
    ):
        blocker.execute(
            text("SELECT id FROM job_events WHERE tenant_id = :tenant FOR UPDATE"),
            {"tenant": first.tenant_id},
        )
        with _running(factory):
            _until(lambda: _jobs(factory) == {stuck}, "the other tenants' jobs to go")
            _until(lambda: "for some tenants" in caplog.text, "the end of the pass")
            assert _history(factory) == {stuck: (2, 1)}
            blocker.rollback()
            _until(lambda: "works again" in caplog.text, "a pass that works")
    assert _jobs(factory) == set()
    assert _named(caplog) == [first.tenant_id]
    [line] = [r for r in _lines(caplog) if "tenant_id" in r.__dict__]
    written = json.loads(structured_logs._JsonFormatter("scheduler").format(line))
    assert written["tenant_id"] == str(first.tenant_id)
    assert written["exception"][0]["sqlstate"] == "57014"  # the time limit
    assert "message" not in written["exception"][0]  # it would quote the statement


def _owner(factory: Factory, job_id: UUID) -> UUID:
    with factory() as session:
        return session.get_one(Job, job_id).tenant_id


def test_many_failing_tenants_end_a_pass_but_keep_nobody_from_a_turn(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(retention, "MAX_FAILED_TENANTS", 2)
    a, b, c, d = (maker.tenant_id for maker in _makers(factory, 4))
    bad = {a, b, c}
    tried: list[UUID] = []

    def failing(factory: Factory, tenant_id: UUID, **values: Any) -> Any:
        tried.append(tenant_id)
        if tenant_id in bad:
            raise RuntimeError("too slow")
        return delete_batch(factory, tenant_id, **values)

    monkeypatch.setattr(retention, "delete_batch", failing)
    state = retention.PassState()

    def failed_pass() -> list[UUID]:
        tried.clear()
        with pytest.raises(retention.TenantsFailedError):
            _one_pass(factory, state=state)
        return list(tried)

    with caplog.at_level(logging.INFO, logger=retention.__name__):
        assert failed_pass() == [a, b]
        assert failed_pass() == [c, d, a]
        assert failed_pass() == [b, c]
        assert _named(caplog) == [a, b]  # each once, and no more than two
        bad.clear()
        assert _one_pass(factory, state=state) == 3
        assert _jobs(factory) == set()
        bad.add(c)
        failed_pass()
        assert _named(caplog) == [a, b, c]


def test_a_stop_during_a_failure_tries_no_other_tenant(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    makers = _makers(factory, 3)
    stop = threading.Event()
    tried: list[UUID] = []

    def failing(_factory: Factory, tenant_id: UUID, **_: Any) -> Any:
        tried.append(tenant_id)
        stop.set()
        raise RuntimeError("cut off")

    monkeypatch.setattr(retention, "delete_batch", failing)
    with pytest.raises(retention.TenantsFailedError):
        delete_expired_jobs(factory, stop, days=7, pause=0)
    assert tried == [makers[0].tenant_id]


@pytest.mark.parametrize("failing", [1, 2])
def test_a_few_failing_tenants_do_not_hide_that_all_fail(
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing: int,
) -> None:
    """The database answers, but no tenant can be cleaned, as with a locked table."""
    monkeypatch.setattr(retention, "MAX_FAILED_TENANTS", 2)
    tenants = [maker.tenant_id for maker in _makers(factory, 4)]
    bad = set(tenants[-failing:])

    def batch(factory: Factory, tenant_id: UUID, **values: Any) -> Any:
        if tenant_id in bad:
            raise RuntimeError("no permission")
        return delete_batch(factory, tenant_id, **values)

    # What happens after each pass; two of each kind, the second says nothing.
    after = [lambda: None, lambda: bad.update(tenants), lambda: None, bad.clear]
    stop = threading.Event()

    class Stop:
        def is_set(self) -> bool:
            return stop.is_set()

        def wait(self, seconds: float) -> None:
            if seconds == 0:  # between two batches
                return
            if after:
                after.pop(0)()
            else:
                stop.set()

    monkeypatch.setattr(retention, "delete_batch", batch)
    ending: Any = Stop()
    with caplog.at_level(logging.INFO, logger=retention.__name__):
        run_retention(factory, ending, days=7, pause=0)
    tail = "; scheduling goes on, retrying every 300 s"
    lines = [r for r in _lines(caplog) if "tenant_id" not in r.__dict__]
    assert [m for r in lines if "job(s)" not in (m := r.getMessage())] == [
        f"deleting old jobs failed for some tenants{tail}",
        f"deleting old jobs failed for many tenants, perhaps all{tail}",
        "deleting old jobs works again",
    ]
    assert len(_named(caplog)) == 2
    assert _jobs(factory) == set()


@pytest.mark.parametrize("stopped", [False, True])
def test_a_failing_tenant_does_not_hide_an_outage(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, stopped: bool
) -> None:
    some, all_ = retention.TenantsFailedError("one"), RuntimeError("database is away")
    passes: list[Exception | None] = [some, some, all_, all_, some, None]
    stop = threading.Event()

    def one_pass(*_: Any, **__: Any) -> int:
        result = passes.pop(0)
        if result is not None:
            raise result
        if stopped:  # cut short, so it proves nothing about the tenant
            stop.set()
        return 0

    class Stop:
        """Ends the loop after the last pass, and waits for nothing."""

        def is_set(self) -> bool:
            return stop.is_set()

        def wait(self, _seconds: float) -> None:
            if not passes:
                stop.set()

    monkeypatch.setattr(retention, "delete_expired_jobs", one_pass)
    unused: Any = None
    ending: Any = Stop()
    with caplog.at_level(logging.INFO, logger=retention.__name__):
        run_retention(unused, ending, days=7)
    tail = "; scheduling goes on, retrying every 300 s"
    assert [r.getMessage() for r in _lines(caplog)] == [
        f"deleting old jobs failed for some tenants{tail}",
        f"deleting old jobs failed{tail}",
        f"deleting old jobs failed for some tenants{tail}",
        *([] if stopped else ["deleting old jobs works again"]),
    ]


def test_scheduling_goes_on_while_a_batch_hangs_and_the_stop_does_not_wait_long(
    maker: Maker, factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    hanging, release, placed = (threading.Event() for _ in range(3))

    def hang(*_: Any, **__: Any) -> Any:
        hanging.set()
        release.wait(20)
        raise RuntimeError("released")

    monkeypatch.setattr(retention, "delete_batch", hang)
    monkeypatch.setattr(retention, "STOP_SECONDS", 0.2)
    with factory.begin() as session:
        tenant = session.get_one(Tenant, maker.tenant_id)
        workflow = session.get_one(Workflow, maker.workflow_id)
        job_id = make_job(session, tenant, workflow).id
    stop = threading.Event()

    def dispatch(sessions: Factory) -> int:
        assert hanging.wait(10)
        done = scheduler_main.Dispatcher()(sessions)
        placed.set()
        stop.set()
        return done

    try:
        with job_retention(factory, stop, days=7):
            scheduler_main.run(factory, stop, interval=0.05, dispatch=dispatch)
            assert placed.is_set() and not release.is_set()
            began = time.monotonic()
        assert time.monotonic() - began < 2
        with factory() as session:
            assert session.get_one(Job, job_id).status == "DISPATCHED"
    finally:
        release.set()
    for thread in threading.enumerate():
        if thread.name == "job-retention":
            thread.join(5)


def test_the_thread_stops_when_the_scheduler_fails(factory: Factory) -> None:
    stop = threading.Event()
    with pytest.raises(RuntimeError), job_retention(factory, stop, days=7):
        raise RuntimeError("the loop broke")
    assert stop.is_set()
    assert "job-retention" not in {thread.name for thread in threading.enumerate()}


def test_the_exporter_counts_the_same_after_a_delete(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    """It reads the events of today's changes, and the shortest period is 7 days."""
    fleet = _Fleet(migrated_engine)
    runs = [fleet.run() for _ in range(3)]
    for run in runs:
        fleet.complete(run, 5)
    factory = create_session_factory(migrated_engine)
    with factory.begin() as session:
        now = session.scalar(select(func.now()))
        assert isinstance(now, datetime)
        first = session.scalar(select(func.min(OutboxEvent.created_at)))
        old = runs[0]["job_id"]
        for table, column in (
            ("outbox_events", "aggregate_id"),
            ("job_events", "job_id"),
        ):
            for where, days in (("=", 8), ("<>", 0)):
                session.execute(
                    text(
                        f"UPDATE {table} SET created_at = created_at - :first + :at"
                        f" WHERE {column} {where} :job"
                    ),
                    {"first": first, "at": now - days * DAY - MINUTE, "job": old},
                )
    _age(factory, old, 8 * DAY, "SUCCEEDED")

    def read() -> Any:
        history = JobHistory(_at(now + MINUTE))
        return _samples(history.read(create_session_factory(exporter_engine)))

    before = read()
    assert before[("browserfleet_jobs_completed_total", ())] == 2
    assert _one_pass(factory) == 1
    assert read() == before


# ---------------------------------------------------------------------- plans


def _fill(engine: Engine, jobs: int) -> UUID:
    """Ended jobs of the last 100 days, each with an attempt and two events.

    Those of the last 50 days have an artifact.
    """
    factory = create_session_factory(engine)
    maker = Maker.new(factory)
    ids = {
        "tenant": maker.tenant_id,
        "workflow": maker.workflow_id,
        "worker": maker.worker_id,
        "jobs": jobs,
    }
    with engine.begin() as connection:
        for statement in (
            (
                "INSERT INTO jobs (id, tenant_id, workflow_id, workflow_version, status,"
                " created_at, updated_at) SELECT gen_random_uuid(), :tenant, :workflow,"
                " '1.0.0', 'SUCCEEDED', now() - n * interval '100 days' / :jobs,"
                " now() - n * interval '100 days' / :jobs FROM generate_series(1, :jobs) n"
            ),
            (
                "INSERT INTO job_attempts (id, tenant_id, job_id, attempt_number, worker_id,"
                " dispatch_id, lease_id, status) SELECT gen_random_uuid(), :tenant, id, 1,"
                " :worker, gen_random_uuid(), gen_random_uuid(), 'SUCCEEDED' FROM jobs"
            ),
            (
                "INSERT INTO job_events (id, tenant_id, job_id, attempt_id, event_type,"
                " source) SELECT gen_random_uuid(), :tenant, job_id, id, 'job.x', 'worker'"
                " FROM job_attempts, generate_series(1, 2)"
            ),
            (
                "INSERT INTO artifacts (id, tenant_id, job_id, attempt_id, artifact_type,"
                " object_key, content_type, size_bytes, checksum) SELECT gen_random_uuid(),"
                " :tenant, j.id, a.id, 'screenshot', a.id::text, 'image/png', 1, 'x'"
                " FROM job_attempts a JOIN jobs j ON j.id = a.job_id"
                " WHERE j.updated_at > now() - interval '50 days'"
            ),
        ):
            wanted = {k: v for k, v in ids.items() if f":{k}" in statement}
            connection.execute(text(statement), wanted)
        connection.execute(text("ANALYZE"))
    return maker.tenant_id


def test_no_statement_reads_a_whole_table(fresh_migrated_engine: Engine) -> None:
    engine = fresh_migrated_engine
    tenant_id = _fill(engine, 12_000)
    factory = create_session_factory(engine)
    plans: dict[str, str] = {}

    def explain(
        connection: Connection, cursor: Any, sql: str, parameters: Any, *_: Any
    ) -> None:
        if "set_config" in sql:
            return
        cursor.execute(f"EXPLAIN {sql}", parameters)
        plans[sql] = "\n".join(row[0] for row in cursor.fetchall())

    event.listen(engine, "before_cursor_execute", explain)
    try:
        with factory.begin() as session:
            batch = retention._delete_page(
                session, tenant_id, days=7, after=None, limit=50
            )
    finally:
        event.remove(engine, "before_cursor_execute", explain)
    assert batch.deleted == 50
    assert len(plans) >= 6
    for sql, plan in plans.items():
        for table in ("jobs", "job_attempts", "job_events", "artifacts"):
            assert f"Seq Scan on {table}" not in plan, f"{sql}\n{plan}"
    [page] = [
        plan
        for sql, plan in plans.items()
        if "LIMIT" in sql and "jobs.updated" in sql and "DELETE" not in sql
    ]
    assert "ix_jobs_tenant_ended" in page


def test_deleting_an_attempt_reads_the_new_indexes(
    fresh_migrated_engine: Engine,
) -> None:
    """The lookups PostgreSQL makes for the foreign keys, by its own statistics."""
    engine = fresh_migrated_engine
    tenant_id = _fill(engine, 3000)
    factory = create_session_factory(engine)

    def scans() -> dict[str, int]:
        with engine.connect() as connection:
            connection.execute(text("SELECT pg_stat_clear_snapshot()"))
            rows = connection.execute(
                text(
                    "SELECT indexrelname, idx_scan FROM pg_stat_user_indexes"
                    " WHERE schemaname = current_schema()"
                    " AND indexrelname = ANY(:names)"
                ),
                {"names": list(INDEXES)},
            )
            return {name: scans for name, scans in rows}

    engine.dispose()  # a session reports what it read when it ends
    before = scans()
    assert delete_batch(factory, tenant_id, days=7, limit=100).deleted == 100
    engine.dispose()
    _until(
        lambda: all(count - before[name] >= 100 for name, count in scans().items()),
        "a lookup in each index for each attempt",
    )


# ------------------------------------------------------------------ the migration


@pytest.fixture
def migrating(fresh_migrated_engine: Engine) -> Iterator[tuple[Config, Connection]]:
    with fresh_migrated_engine.connect() as connection:
        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
        connection.commit()
        config = Config(str(ALEMBIC_INI))
        config.attributes.update(connection=connection, version_table_schema=schema)
        yield config, connection


def _before(config: Config) -> str:
    scripts = ScriptDirectory.from_config(config)
    assert len(scripts.get_heads()) == 1
    revision = scripts.get_revision(REVISION)
    assert revision is not None and isinstance(revision.down_revision, str)
    return revision.down_revision


def _indexes(connection: Connection) -> dict[str, tuple[str, bool]]:
    """Definition without the schema, and whether it is valid."""
    rows = connection.execute(
        text(
            "SELECT c.relname, t.relname, pg_get_indexdef(i.indexrelid), i.indisvalid"
            " FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
            " JOIN pg_class t ON t.oid = i.indrelid"
            " WHERE c.relnamespace = to_regnamespace(current_schema())"
            " AND c.relname = ANY(:names)"
        ),
        {"names": list(INDEXES)},
    ).all()
    connection.commit()
    return {
        name: (f"{table} {d.partition(' USING ')[2]}", ok)
        for name, table, d, ok in rows
    }


WANTED = {
    name: (f"{table} btree (tenant_id, attempt_id)", True)
    for name, table in INDEXES.items()
}


def test_the_migration_goes_down_and_up(
    migrating: tuple[Config, Connection],
) -> None:
    config, connection = migrating
    assert _indexes(connection) == WANTED
    command.downgrade(config, _before(config))
    assert _indexes(connection) == {}
    command.upgrade(config, "head")
    command.check(config)
    connection.commit()
    assert _indexes(connection) == WANTED


def test_an_interrupted_upgrade_can_be_run_again(
    migrating: tuple[Config, Connection], fresh_migrated_engine: Engine
) -> None:
    """And while the index is built, the table can be written."""
    config, connection = migrating
    engine = fresh_migrated_engine
    before = _before(config)
    command.downgrade(config, before)
    failures: list[BaseException] = []

    def upgrade() -> None:
        try:
            command.upgrade(config, REVISION)
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    with engine.connect() as writer:
        # A write in progress: the build waits until it ends.
        writer.execute(text("DELETE FROM artifacts"))
        thread = threading.Thread(target=upgrade)
        thread.start()
        _wait_for_blocked(engine, 1)
        with engine.begin() as other:
            other.execute(text("SET LOCAL lock_timeout = '2s'"))
            other.execute(text("DELETE FROM job_events"))
            other.execute(text("DELETE FROM artifacts"))
            other.execute(
                text(
                    "SELECT pg_cancel_backend(pid) FROM pg_stat_activity"
                    " WHERE datname = current_database()"
                    " AND cardinality(pg_blocking_pids(pid)) > 0"
                )
            )
        thread.join(15)
        writer.rollback()
    [failure] = failures
    assert "canceling statement" in str(failure)
    connection.rollback()
    left = _indexes(connection)
    assert left["ix_artifacts_tenant_attempt"][1] is False
    version = text("SELECT version_num FROM alembic_version")
    assert connection.scalar(version) == before
    connection.commit()

    command.upgrade(config, "head")
    command.check(config)
    connection.commit()
    assert _indexes(connection) == WANTED


# ------------------------------------------------------------ setting, process


@pytest.mark.parametrize(
    ("raw", "days"),
    [(None, None), ("", None), ("0", None), (" 7 ", 7), ("3650", 3650)],
)
def test_the_setting_is_off_unless_it_is_set(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, days: int | None
) -> None:
    if raw is None:
        monkeypatch.delenv(RETENTION_ENV, raising=False)
    else:
        monkeypatch.setenv(RETENTION_ENV, raw)
    assert job_retention_days() == days


@pytest.mark.parametrize("raw", ["1", "6", "-1", "7.5", "3651", "30d", "off"])
def test_a_bad_setting_stops_the_scheduler(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str
) -> None:
    monkeypatch.setenv(RETENTION_ENV, raw)
    monkeypatch.setenv(
        "BROWSERFLEET_DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/none"
    )
    assert scheduler_main.main() == 2
    assert RETENTION_ENV in caplog.text


def test_nothing_is_deleted_by_default(
    maker: Maker, factory: Factory, migrated_engine: Engine, tmp_path: Path
) -> None:
    job = maker.job(3000 * DAY)
    env = {"BROWSERFLEET_DATABASE_URL": _schema_url(migrated_engine), RETENTION_ENV: ""}
    with _run("scheduler", env, tmp_path) as run:
        _wait(lambda: "jobs are kept forever" in run.text, "the start", run)
        time.sleep(2)  # with a period, the first batch comes right after this line
        assert _history(factory) == {job: (2, 1)}


def test_the_scheduler_process_deletes_and_stops_between_two_batches(
    maker: Maker, factory: Factory, migrated_engine: Engine, tmp_path: Path
) -> None:
    with migrated_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO jobs (id, tenant_id, workflow_id, workflow_version, status,"
                " updated_at) SELECT gen_random_uuid(), :tenant, :workflow, '1.0.0',"
                " 'FAILED', now() - interval '30 days' FROM generate_series(1, 3000)"
            ),
            {"tenant": maker.tenant_id, "workflow": maker.workflow_id},
        )
    env = {
        "BROWSERFLEET_DATABASE_URL": _schema_url(migrated_engine),
        RETENTION_ENV: "7",
    }
    with _run("scheduler", env, tmp_path) as run:
        _wait(lambda: len(_jobs(factory)) < 3000, "a first batch", run)
        if sys.platform == "win32":
            os.kill(run.process.pid, signal.CTRL_BREAK_EVENT)
        else:
            run.process.terminate()
        assert run.process.wait(20) == 0
        left = len(_jobs(factory))
        lines = [line["message"] for line in run.lines()]
    assert 0 < left < 3000 and left % retention.BATCH_SIZE == 0
    assert "jobs are deleted 7 day(s) after they ended" in lines
    assert (
        f"deleted {3000 - left} job(s) that ended more than 7 day(s) ago, with their "
        "events and attempts"
    ) in lines
    assert lines[-1] == "scheduler stopped"
