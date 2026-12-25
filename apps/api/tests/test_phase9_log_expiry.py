# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""A job's log goes with its job, and each deleted job is in the audit log.

Most tests are about what must not happen: an entry without a deletion or a deletion
without an entry, and a log that is lost although its job stays.
"""

import hashlib
import json
import logging
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from artifact_support import Bucket, bucket, put
from browserfleet_api.artifacts.keys import artifact_object_key, kind_artifact_id
from browserfleet_api.artifacts.kinds import ArtifactKind
from browserfleet_api.artifacts.retention import ArtifactCleanUp
from browserfleet_api.audit.actions import Action, AuditDetailError
from browserfleet_api.audit.log import SYSTEM, record_all
from browserfleet_api.db.models import Artifact, AuditLog, Job, JobAttempt, JobEvent
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs import retention
from browserfleet_api.jobs.retention import delete_batch
from browserfleet_api.workers.job_artifacts import _record
from browserfleet_api.workers.protocol import JobArtifactFile
from browserfleet_api.workers.service import WorkerPrincipal
from log_support import Lines, clean_logging, lines  # noqa: F401  (fixtures)
from retention_support import Run, make_run
from sqlalchemy import Engine, event, func, select, text, update
from test_phase6_metrics import (  # noqa: F401  (fixtures)
    fresh_migrated_engine,
    migrated_engine,
)
from test_phase11_audit import (  # noqa: F401  (fixture)
    World,
    _add_tenant,
    world,
)
from test_phase11_job_retention import (  # noqa: F401  (fixtures)
    DAY,
    Factory,
    Maker,
    _add_artifact,
    _age,
    _before_the_lock,
    _failed_run,
    _fill,
    _history,
    _jobs,
    _one_pass,
    _retry,
    factory,
    maker,
)

__all__ = ["bucket"]

MARK = "zqsecret"


def _log(maker: Maker, job_id: UUID, *, until: timedelta | None = None) -> UUID:
    """A log of the job, which expires that long from now, or never."""
    artifact_id = maker.artifact(job_id)
    with maker.factory.begin() as session:
        session.execute(
            update(Artifact)
            .where(Artifact.id == artifact_id)
            .values(
                artifact_type="log",
                retention_until=None if until is None else func.now() + until,
            )
        )
    return artifact_id


def _expiries(factory: Factory) -> dict[UUID, datetime | None]:
    with factory() as session:
        return {
            artifact_id: until
            for artifact_id, until in session.execute(
                select(Artifact.id, Artifact.retention_until)
            )
        }


def _now(factory: Factory) -> datetime:
    with factory() as session:
        now = session.scalar(select(func.now()))
        assert now is not None
        return now


def _expired(factory: Factory) -> set[UUID]:
    now = _now(factory)
    return {
        artifact_id
        for artifact_id, until in _expiries(factory).items()
        if until is not None and until <= now
    }


def _entries(factory: Factory) -> list[AuditLog]:
    with factory() as session:
        return list(session.scalars(select(AuditLog).order_by(AuditLog.created_at)))


@contextmanager
def _statements(engine: Engine) -> Generator[list[str]]:
    seen: list[str] = []

    def note(_c: Any, _cur: Any, sql: str, *_: Any) -> None:
        seen.append(sql)

    event.listen(engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", note)


@contextmanager
def _failing(engine: Engine, start: str) -> Generator[None]:
    """Statements that begin like this fail."""

    def fail(_c: Any, _cur: Any, sql: str, *_: Any) -> None:
        if sql.startswith(start):
            raise RuntimeError("cut off")

    event.listen(engine, "before_cursor_execute", fail)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", fail)


# ---------------------------------------------------------------- the audit entry


@pytest.mark.parametrize(
    "status", ["SUCCEEDED", "FAILED", "CANCELLED", "CANCELED", "TIMED_OUT"]
)
def test_a_deleted_job_leaves_one_entry_without_its_contents(
    maker: Maker, factory: Factory, status: str, lines: Lines
) -> None:
    job_id = maker.job(
        30 * DAY,
        status,
        input_payload={MARK: MARK},
        result_payload={MARK: MARK},
        idempotency_key=MARK,
    )
    with factory.begin() as session:
        session.execute(update(JobAttempt).values(error_message=MARK))
        session.execute(update(JobEvent).values(payload={MARK: MARK}))
        ended = session.get_one(Job, job_id).updated_at
    started = _now(factory)

    assert maker.delete(days=9) == 1

    [entry] = _entries(factory)
    assert (entry.tenant_id, entry.action) == (maker.tenant_id, "job.deleted")
    assert (entry.target_type, entry.target_id) == ("job", job_id)
    assert entry.actor_type == "system"
    assert (entry.actor_api_key_id, entry.actor_label, entry.request_id) == (None,) * 3
    assert started <= entry.created_at <= _now(factory)
    stored = {
        "final_status": status,
        "ended_at": ended.isoformat().replace("+00:00", "Z"),
        "retention_days": 9,
    }
    assert entry.metadata_json == stored
    with factory() as session:
        whole = session.scalar(text("SELECT a::text FROM audit_logs a"))
    assert whole and MARK not in whole
    assert MARK not in lines.text
    [line] = [x for x in lines.all() if x.get("event") == "audit.job.deleted"]
    assert (line["job_id"], line["tenant_id"]) == (str(job_id), str(maker.tenant_id))
    assert json.dumps(stored, separators=(",", ":")) in line["message"]


@pytest.mark.parametrize(
    "start",
    ["DELETE FROM job_events", "DELETE FROM jobs", "INSERT INTO audit_logs"],
)
def test_a_batch_that_fails_deletes_and_records_nothing(
    maker: Maker, factory: Factory, migrated_engine: Engine, start: str, lines: Lines
) -> None:
    job_id = maker.job()
    log_only = maker.job()
    _log(maker, log_only)
    with (
        _failing(migrated_engine, start),
        pytest.raises(RuntimeError, match="cut off"),
    ):
        maker.delete()
    assert _entries(factory) == []
    assert _jobs(factory) == {job_id, log_only}
    assert _expired(factory) == set()
    assert "job.deleted" not in lines.text


def test_the_entry_and_its_log_line_wait_for_the_commit(
    maker: Maker, factory: Factory, lines: Lines
) -> None:
    jobs = {maker.job() for _ in range(3)}
    for commit in (False, True):
        with factory() as session:
            batch = retention._delete_page(
                session, maker.tenant_id, days=7, after=None, limit=10
            )
            assert batch.deleted == 3
            assert _entries(factory) == []
            assert "job.deleted" not in lines.text
            if commit:
                session.commit()
            else:
                session.rollback()
        assert len(_entries(factory)) == (3 if commit else 0)
    logged = [x for x in lines.all() if x.get("event") == "audit.job.deleted"]
    assert {UUID(line["job_id"]) for line in logged} == jobs
    assert len(logged) == 3


def test_many_schedulers_leave_one_entry_for_each_job(
    maker: Maker, factory: Factory
) -> None:
    jobs = [maker.job() for _ in range(40)]
    logs = {_log(maker, maker.job()) for _ in range(10)}
    start = threading.Barrier(4)
    failures: list[BaseException] = []

    def copy() -> None:
        try:
            start.wait(10)
            for _ in range(3):
                _one_pass(factory, limit=7)
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    threads = [threading.Thread(target=copy) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert failures == []
    assert sorted(str(e.target_id) for e in _entries(factory)) == sorted(map(str, jobs))
    assert _expired(factory) == logs


def test_a_full_batch_is_recorded_with_one_insert(
    maker: Maker, factory: Factory, migrated_engine: Engine
) -> None:
    with migrated_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO jobs (id, tenant_id, workflow_id, workflow_version, status,"
                " updated_at) SELECT gen_random_uuid(), :tenant, :workflow, '1.0.0',"
                " 'FAILED', now() - interval '30 days' FROM generate_series(1, 200)"
            ),
            {"tenant": maker.tenant_id, "workflow": maker.workflow_id},
        )
    jobs = _jobs(factory)
    with _statements(migrated_engine) as seen:
        assert maker.delete() == 200
    assert sum(sql.startswith("INSERT INTO audit_logs") for sql in seen) == 1
    entries = _entries(factory)
    assert {entry.target_id for entry in entries} == jobs
    assert len({entry.id for entry in entries}) == 200


def test_nobody_sees_the_entry_of_another_tenant(world: World) -> None:
    _, other_key, _ = _add_tenant(world.factory, "other", "audit:read")
    job_id = _failed_run(world)
    assert _one_pass(world.factory) == 1

    query = {"action": "job.deleted", "target_type": "job", "target_id": str(job_id)}
    [mine] = world.http("GET", "/audit-logs", 200, params=query).json()["items"]
    assert (mine["target_id"], mine["actor"]) == (str(job_id), {"type": "system"})
    assert mine["details"]["final_status"] == "FAILED"
    theirs = world.client.get(
        "/api/v1/audit-logs", headers={"Authorization": f"Bearer {other_key}"}
    )
    assert theirs.json()["items"] == []
    assert str(job_id) in world.cli("list-audit-log", "--action", "job.deleted")


def test_record_all_refuses_what_record_refuses(world: World) -> None:
    good = {"confirmed_unknown_outcome": True}
    with world.factory.begin() as session:
        with pytest.raises(AuditDetailError):
            record_all(
                session,
                SYSTEM,
                tenant_id=world.tenant_id,
                action=Action.JOB_RETRY_REQUESTED,
                entries=[(uuid4(), good), (uuid4(), {**good, "input": MARK})],
            )
        record_all(
            session,
            SYSTEM,
            tenant_id=world.tenant_id,
            action=Action.JOB_RETRY_REQUESTED,
            entries=[],
        )
    assert world.rows() == []


# ------------------------------------------------------- the log expires with its job


@pytest.mark.parametrize("left", [None, 400 * DAY, timedelta(minutes=1)])
def test_a_log_that_alone_keeps_an_old_job_expires_now(
    maker: Maker, factory: Factory, left: timedelta | None
) -> None:
    job_id = maker.job(attempts=2)
    logs = {_log(maker, job_id, until=left) for _ in range(2)}
    before = _now(factory)

    batch = delete_batch(factory, maker.tenant_id, days=7)

    assert (batch.deleted, batch.kept, batch.expiring) == (0, 1, 1)
    # The object goes first, by the artifact clean-up: the rows and the job stay.
    assert _history(factory) == {job_id: (3, 2)}
    expiries = _expiries(factory)
    assert expiries.keys() == logs
    for until in expiries.values():
        assert until is not None and before <= until <= _now(factory)
    assert _entries(factory) == []


def test_an_expiry_that_has_passed_is_not_moved(maker: Maker, factory: Factory) -> None:
    job_id = maker.job()
    _log(maker, job_id, until=-DAY)
    _log(maker, job_id)
    [passed] = [until for until in _expiries(factory).values() if until is not None]
    assert delete_batch(factory, maker.tenant_id, days=7).expiring == 1
    assert passed in _expiries(factory).values()


def test_kept_rows_are_written_once(
    maker: Maker, factory: Factory, migrated_engine: Engine
) -> None:
    _log(maker, maker.job())
    assert delete_batch(factory, maker.tenant_id, days=7).expiring == 1
    expiries = _expiries(factory)
    with _statements(migrated_engine) as seen:
        batch = delete_batch(factory, maker.tenant_id, days=7)
    assert (batch.kept, batch.expiring) == (1, 0)
    assert seen and not [s for s in seen if " UPDATE" in s or s.startswith("UPDATE")]
    assert _expiries(factory) == expiries


@pytest.mark.parametrize("other", ["screenshot", "expired screenshot", "lease"])
def test_a_job_that_something_else_names_keeps_its_log(
    maker: Maker, factory: Factory, migrated_engine: Engine, other: str
) -> None:
    job_id = maker.job()
    log = _log(maker, job_id)
    if other == "lease":
        maker.lease(job_id)
    else:
        screenshot = maker.artifact(job_id)
        if other.startswith("expired"):
            with factory.begin() as session:
                session.get_one(Artifact, screenshot).retention_until = _now(factory)
    with _statements(migrated_engine) as seen:
        batch = delete_batch(factory, maker.tenant_id, days=7)
    assert (batch.deleted, batch.kept, batch.expiring) == (0, 1, 0)
    assert _expiries(factory)[log] is None
    assert not [sql for sql in seen if "FOR UPDATE" in sql]
    assert _jobs(factory) == {job_id}


def test_the_logs_of_other_jobs_are_left_alone(factory: Factory) -> None:
    mine, theirs = Maker.new(factory), Maker.new(factory)
    kept = {
        _log(mine, mine.job(6 * DAY)),
        _log(mine, mine.job(30 * DAY, "RUNNING")),
        _log(mine, mine.job(30 * DAY, "RETRY_PENDING")),
        _log(theirs, theirs.job()),
    }
    old = _log(mine, mine.job())
    batch = delete_batch(factory, mine.tenant_id, days=7)
    assert (batch.kept, batch.expiring) == (1, 1)
    assert _expired(factory) == {old}
    assert {a for a, until in _expiries(factory).items() if until is None} == kept


def test_what_is_recorded_before_the_lock_counts(
    maker: Maker, factory: Factory, migrated_engine: Engine
) -> None:
    """A screenshot saves the job's log; a log on a free job expires at once."""
    with_log, free = maker.job(), maker.job()
    log = _log(maker, with_log)
    late: list[UUID] = []

    def meanwhile() -> None:
        maker.artifact(with_log)
        late.append(_log(maker, free))

    with _before_the_lock(migrated_engine, meanwhile):
        batch = delete_batch(factory, maker.tenant_id, days=7)
    assert (batch.deleted, batch.kept, batch.expiring) == (0, 2, 1)
    assert _expired(factory) == set(late)
    assert _expiries(factory)[log] is None


def test_a_retried_job_keeps_its_log_and_leaves_no_entry(world: World) -> None:
    job_id, answers = _failed_run(world), list[Any]()
    with world.factory.begin() as session:
        log = _add_artifact(session, world.tenant_id, job_id, None)
        session.execute(update(Artifact).values(artifact_type="log"))
    with _before_the_lock(world.engine, lambda: _retry(world, job_id, answers)):
        batch = delete_batch(world.factory, world.tenant_id, days=7)
    assert [answer.status_code for answer in answers] == [202]
    assert (batch.deleted, batch.expiring) == (0, 0)
    assert _expiries(world.factory) == {log: None}
    assert [row.action for row in world.rows()] == ["job.retry_requested"]


def test_a_job_retried_after_its_log_expired_stays_without_that_log(
    world: World,
) -> None:
    """The log's object may be gone already, so a retry cannot bring it back."""
    job_id, answers = _failed_run(world), list[Any]()
    with world.factory.begin() as session:
        log = _add_artifact(session, world.tenant_id, job_id, None)
        session.execute(update(Artifact).values(artifact_type="log"))
    assert delete_batch(world.factory, world.tenant_id, days=7).expiring == 1
    _retry(world, job_id, answers)
    assert [answer.status_code for answer in answers] == [202]
    assert delete_batch(world.factory, world.tenant_id, days=7).found == 0
    assert _expired(world.factory) == {log}
    assert [row.action for row in world.rows()] == ["job.retry_requested"]


@pytest.mark.parametrize("table", ["jobs", "artifacts"])
def test_a_locked_job_or_log_is_not_waited_for(
    maker: Maker, factory: Factory, monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    monkeypatch.setattr(retention, "STATEMENT_SECONDS", 1.0)  # a wait fails
    _log(maker, maker.job())
    with factory() as other:
        other.execute(text(f"SELECT id FROM {table} FOR UPDATE"))
        batch = delete_batch(factory, maker.tenant_id, days=7)
        assert (batch.deleted, batch.kept, batch.expiring) == (0, 1, 0)
    assert delete_batch(factory, maker.tenant_id, days=7).expiring == 1


def test_a_pass_says_how_many_old_jobs_stay(
    maker: Maker, factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    maker.artifact(maker.job())
    maker.job(status="QUEUED")
    for _ in range(3):
        _log(maker, maker.job())
    maker.job()
    with caplog.at_level(logging.INFO, logger=retention.__name__):
        _one_pass(factory, limit=2)
        _one_pass(factory, limit=2)
    stay = [r.getMessage() for r in caplog.records if " stay " in r.getMessage()]
    assert stay == [
        (
            "4 job(s) that ended more than 7 day(s) ago stay for now, because an "
            f"artifact or a session lease still names them; the logs of {count} of "
            "them expire now"
        )
        for count in (3, 0)
    ]


def test_a_tenant_that_fails_halfway_counts_only_what_was_committed(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Its second page is rolled back; the tenant after it has its turn."""
    first, second = sorted(
        (Maker.new(factory) for _ in range(2)), key=lambda maker: maker.tenant_id
    )
    done = {_log(first, first.job(age * DAY)) for age in (40, 39)}
    undone = {_log(first, first.job(age * DAY)) for age in (30, 29)}
    done.add(_log(second, second.job()))
    gone = second.job()
    real = retention.expire_logs
    calls: list[UUID] = []

    def expire(session: Any, tenant_id: UUID, job_ids: Any) -> int:
        count = real(session, tenant_id, job_ids)
        calls.append(tenant_id)
        if len(calls) == 2:
            raise RuntimeError("cut off")
        return count

    monkeypatch.setattr(retention, "expire_logs", expire)
    with (
        caplog.at_level(logging.INFO, logger=retention.__name__),
        pytest.raises(retention.TenantsFailedError),
    ):
        _one_pass(factory, limit=2)
    assert calls == [first.tenant_id, first.tenant_id, second.tenant_id]
    assert _expired(factory) == done
    assert {a for a, until in _expiries(factory).items() if until is None} == undone
    assert [entry.target_id for entry in _entries(factory)] == [gone]
    [stay] = [r.getMessage() for r in caplog.records if " stay " in r.getMessage()]
    assert stay.startswith("3 job(s) ")
    assert stay.endswith("the logs of 3 of them expire now")


def test_no_statement_about_logs_reads_a_whole_table(
    fresh_migrated_engine: Engine,
) -> None:
    engine = fresh_migrated_engine
    tenant_id = _fill(engine, 12_000)
    with engine.begin() as connection:
        connection.execute(text("UPDATE artifacts SET artifact_type = 'log'"))
        connection.execute(text("ANALYZE"))
        start = connection.scalar(text("SELECT now() - interval '49 days'"))
    assert isinstance(start, datetime)
    plans: dict[str, str] = {}

    def explain(_c: Any, cursor: Any, sql: str, parameters: Any, *_: Any) -> None:
        if "set_config" not in sql:
            cursor.execute(f"EXPLAIN {sql}", parameters)
            plans[sql] = "\n".join(row[0] for row in cursor.fetchall())

    event.listen(engine, "before_cursor_execute", explain)
    try:
        with create_session_factory(engine).begin() as session:
            batch = retention._delete_page(
                session, tenant_id, days=7, after=(start, UUID(int=0)), limit=50
            )
    finally:
        event.remove(engine, "before_cursor_execute", explain)
    assert batch.expiring == 50
    assert [sql for sql in plans if sql.startswith("UPDATE artifacts")]
    for sql, plan in plans.items():
        for table in ("jobs", "artifacts", "session_leases"):
            if table != "session_leases":  # empty, and it has no index on the job
                assert f"Seq Scan on {table}" not in plan, f"{sql}\n{plan}"


# ------------------------------------------------------------------ the whole path


def _uploaded_log(factory: Factory, bucket: Bucket) -> tuple[Run, str]:
    """An old job whose log came the way a worker's does."""
    run, data = make_run(factory), b'{"event":"run.accepted"}\n'
    key = artifact_object_key(
        tenant_id=run.tenant_id,
        job_id=run.job_id,
        attempt_id=run.attempt_id,
        artifact_id=kind_artifact_id(run.attempt_id, ArtifactKind.LOG),
    )
    store = bucket.store()
    assert put(store.upload_url(key, expires=timedelta(minutes=5)), data) == 200
    _record(
        factory,
        WorkerPrincipal(
            tenant_id=run.tenant_id, worker_id=run.worker_id, credential_id=uuid4()
        ),
        store,
        job_id=run.job_id,
        attempt_id=run.attempt_id,
        kind=ArtifactKind.LOG,
        file=JobArtifactFile(
            kind="log",
            size_bytes=len(data),
            checksum=f"sha256:{hashlib.sha256(data).hexdigest()}",
        ),
        stopping=lambda: False,
    )
    _age(factory, run.job_id, 30 * DAY, "SUCCEEDED")
    assert key in bucket.names()
    return run, key


def _let_time_pass(factory: Factory) -> None:
    with factory.begin() as session:
        session.execute(
            update(Artifact).values(
                retention_until=Artifact.retention_until - timedelta(minutes=11)
            )
        )


def test_the_log_goes_then_the_job_and_the_entry_stays(
    factory: Factory, bucket: Bucket
) -> None:
    run, key = _uploaded_log(factory, bucket)
    clean_up = ArtifactCleanUp(factory, bucket.store())

    clean_up()  # it has no expiry
    assert _one_pass(factory) == 0
    clean_up()  # a link given out just before still works for a while
    assert key in bucket.names()
    assert _one_pass(factory) == 0
    assert (_jobs(factory), _entries(factory)) == ({run.job_id}, [])

    _let_time_pass(factory)
    clean_up()
    assert bucket.names() == set()
    assert _expiries(factory) == {}
    assert _jobs(factory) == {run.job_id}

    assert _one_pass(factory) == 1
    assert _history(factory) == {}
    [entry] = _entries(factory)
    assert (entry.action, entry.target_id) == ("job.deleted", run.job_id)


def _off(_factory: Factory, _bucket: Bucket) -> None:
    """Artifacts are turned off: no clean-up runs."""


def _another_bucket(factory: Factory, bucket: Bucket) -> None:
    ArtifactCleanUp(factory, bucket.store(bucket=f"{bucket.name}-b"))()


def _down(factory: Factory, bucket: Bucket) -> None:
    nowhere = "http://127.0.0.1:1"
    store = bucket.store(endpoint=nowhere, worker_endpoint=nowhere)
    ArtifactCleanUp(factory, store)()


@pytest.mark.parametrize("storage", [_off, _another_bucket, _down])
def test_a_job_whose_log_cannot_be_deleted_stays_and_is_counted(
    factory: Factory,
    bucket: Bucket,
    caplog: pytest.LogCaptureFixture,
    storage: Callable[[Factory, Bucket], None],
) -> None:
    run, key = _uploaded_log(factory, bucket)
    assert _one_pass(factory) == 0
    _let_time_pass(factory)
    storage(factory, bucket)
    with caplog.at_level(logging.INFO, logger=retention.__name__):
        assert _one_pass(factory) == 0
    assert "1 job(s) that ended more than 7 day(s) ago stay for now" in caplog.text
    assert (_jobs(factory), _entries(factory)) == ({run.job_id}, [])
    assert key in bucket.names()
    ArtifactCleanUp(factory, bucket.store())()  # storage is back
    assert _one_pass(factory) == 1
