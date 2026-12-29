# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""The counter of stored artifact bytes (Phase 9 slice 8c, ADR-0011) and its index."""

import logging
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from browserfleet_api.db.models import Artifact, Job
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.metrics import artifacts as artifacts_module
from browserfleet_api.metrics import day as day_module
from browserfleet_api.metrics.artifacts import TYPES, ArtifactBytes
from browserfleet_api.metrics.history import SETTLE, JobHistory
from browserfleet_api.metrics.main import read_metrics
from database_support import ALEMBIC_INI
from scheduling_support import make_job, make_tenant, make_workflow
from sqlalchemy import Connection, Engine, event, text
from sqlalchemy.orm import Session
from test_phase6_metrics import (  # noqa: F401  (fixtures)
    exporter_engine,
    fresh_migrated_engine,
    migrated_engine,
)
from test_phase9_metrics import DAY, NOON, Samples, _at, _get, _samples, caught_up
from test_phase11_audit import _wait_for_blocked

REVISION = "e7c2b9f4d160"
INDEX = "ix_artifacts_created_at"
WANTED = (f"CREATE INDEX {INDEX} ON artifacts USING btree (created_at)", True)


def _job(engine: Engine) -> tuple[UUID, UUID]:
    """A job of a tenant of its own."""
    with Session(engine) as session, session.begin():
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        job: Job = make_job(session, tenant, workflow)
        return tenant.id, job.id


def _artifact(
    job: tuple[UUID, UUID], at: datetime, size: int, kind: str = "screenshot"
) -> Artifact:
    return Artifact(
        tenant_id=job[0],
        job_id=job[1],
        artifact_type=kind,
        object_key=f"zq-key/{uuid4().hex}",
        content_type="zq-content",
        size_bytes=size,
        checksum="zq-checksum",
        created_at=at,
    )


def _store(engine: Engine, *artifacts: Artifact) -> None:
    with Session(engine) as session, session.begin():
        session.add_all(artifacts)


def _bytes(samples: Samples) -> dict[str, float]:
    return {
        dict(labels)["type"]: value
        for (name, labels), value in samples.items()
        if name == "browserfleet_artifact_upload_bytes_total"
    }


def _read(engine: Engine, now: datetime = NOON) -> dict[str, float]:
    """What an exporter that has just started reports at ``now``."""
    return _bytes(
        _samples(caught_up(ArtifactBytes(_at(now)), create_session_factory(engine)))
    )


NOTHING = {"screenshot": 0, "log": 0, "trace": 0, "other": 0}


# ---------------------------------------------------------------- what is counted


def test_bytes_are_added_up_by_type_over_all_tenants(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    assert _read(exporter_engine) == NOTHING
    one, other = _job(migrated_engine), _job(migrated_engine)
    _store(
        migrated_engine,
        _artifact(one, NOON - timedelta(hours=3), 1000),
        _artifact(other, NOON - timedelta(minutes=1), 234),
        _artifact(one, NOON - timedelta(hours=3), 50, "log"),
        _artifact(one, NOON - timedelta(hours=1), 3_000_000_000, "trace"),
    )
    assert _read(exporter_engine) == {
        "screenshot": 1234,
        "log": 50,
        "trace": 3_000_000_000,
        "other": 0,
    }


def test_a_type_that_is_not_in_the_list_is_other(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    """Videos are not made; the column is free text, so any value can be there."""
    job = _job(migrated_engine)
    kinds = ("video", "zq-secret", "Screenshot", "other", "")
    _store(
        migrated_engine,
        *(_artifact(job, NOON - timedelta(hours=1), 10, kind) for kind in kinds),
    )
    metrics = caught_up(
        ArtifactBytes(_at(NOON)), create_session_factory(exporter_engine)
    )
    assert _bytes(_samples(metrics)) == {**NOTHING, "other": 50}
    shown = repr([[metric.documentation, metric.samples] for metric in metrics])
    for hidden in ("zq", "video", *map(str, job)):
        assert hidden not in shown
    # The database already leaves the text out.
    with create_session_factory(exporter_engine)() as session:
        found = ArtifactBytes().query(session, DAY, DAY + timedelta(days=1))
    assert found == {"other": 50}


def test_the_day_starts_again_at_zero(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    job = _job(migrated_engine)
    midnight = DAY + timedelta(days=1)
    moment = [midnight - timedelta(seconds=1)]
    running = ArtifactBytes(lambda _: moment[0])
    factory = create_session_factory(exporter_engine)
    _store(
        migrated_engine,
        _artifact(job, DAY - timedelta(microseconds=1), 1),
        _artifact(job, DAY, 20),
        _artifact(job, midnight - timedelta(microseconds=1), 300),
        _artifact(job, midnight, 4000),
    )
    assert _bytes(_samples(caught_up(running, factory)))["screenshot"] == 320
    moment[0] = midnight + timedelta(hours=2)
    assert _bytes(_samples(caught_up(running, factory)))["screenshot"] == 4000


def test_a_restarted_exporter_reports_the_same_and_never_less(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    job = _job(migrated_engine)
    for minutes in range(0, 720, 37):
        _store(
            migrated_engine, _artifact(job, DAY + timedelta(minutes=minutes), minutes)
        )
    factory = create_session_factory(exporter_engine)
    moment = [DAY + timedelta(minutes=1)]
    running = ArtifactBytes(lambda _: moment[0])
    seen = [0.0]
    while moment[0] < NOON + timedelta(hours=1):
        seen.append(_bytes(_samples(caught_up(running, factory)))["screenshot"])
        assert seen[-1] >= seen[-2]
        moment[0] += timedelta(minutes=7)
    assert seen[-1] == sum(range(0, 720, 37))
    assert _read(exporter_engine, moment[0])["screenshot"] == seen[-1]


def test_a_late_commit_is_counted_once(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    job = _job(migrated_engine)
    factory = create_session_factory(exporter_engine)
    moment = [NOON]
    running = ArtifactBytes(lambda _: moment[0])
    assert _bytes(_samples(caught_up(running, factory))) == NOTHING
    # Its transaction began almost ``SETTLE`` before the last reading.
    began = NOON - SETTLE + timedelta(seconds=10)
    _store(migrated_engine, _artifact(job, began, 7))
    for _ in range(3):
        assert _bytes(_samples(caught_up(running, factory)))["screenshot"] == 7
        moment[0] += timedelta(minutes=30)


def test_deleting_artifacts_of_the_day_before_changes_nothing(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    """Retention is at least a day, so the clean-up deletes no younger ones."""
    job = _job(migrated_engine)
    _store(
        migrated_engine,
        _artifact(job, DAY - timedelta(hours=1), 5),
        _artifact(job, DAY + timedelta(hours=1), 6),
    )
    before = _read(exporter_engine)
    with migrated_engine.begin() as connection:
        gone = connection.execute(
            text("DELETE FROM artifacts WHERE created_at < :day"), {"day": DAY}
        )
        assert gone.rowcount == 1
    assert _read(exporter_engine) == before == {**NOTHING, "screenshot": 6}


# ---------------------------------------------------------------- cost and failures


def _asked(
    monkeypatch: pytest.MonkeyPatch, *, slow_over: timedelta | None = None
) -> list[tuple[datetime, datetime]]:
    """Record what is asked for; let PostgreSQL cancel what covers too much."""
    asked: list[tuple[datetime, datetime]] = []
    real = ArtifactBytes._between

    def between(
        self: ArtifactBytes,
        session: Session,
        start: datetime,
        stop: datetime,
        give_up_at: float,
    ) -> Any:
        asked.append((start, stop))
        if slow_over is not None and slow_over < stop - start <= timedelta(hours=1):
            session.execute(text("SET LOCAL statement_timeout = 20"))
            session.execute(text("SELECT pg_sleep(5)"))
        return real(self, session, start, stop, give_up_at)

    monkeypatch.setattr(ArtifactBytes, "_between", between)
    return asked


def _complaints(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_only_the_last_minutes_are_read_again(
    exporter_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One reading stops after LIMIT_SECONDS; a slow runner must not end it early.
    monkeypatch.setattr(day_module, "LIMIT_SECONDS", 60.0)
    asked = _asked(monkeypatch)
    running = ArtifactBytes(_at(NOON))
    factory = create_session_factory(exporter_engine)
    running.read(factory, 60)
    assert len(asked) == 13  # twelve pieces of the morning, then the rest
    asked.clear()
    running.read(factory, 60)
    assert asked == [(NOON - SETTLE, DAY + timedelta(days=1))]


def test_a_piece_that_is_too_slow_is_made_smaller(
    migrated_engine: Engine,
    exporter_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _store(
        migrated_engine,
        _artifact(_job(migrated_engine), DAY + timedelta(minutes=50), 9),
    )
    # One reading stops after LIMIT_SECONDS; a slow runner must not end it early.
    monkeypatch.setattr(day_module, "LIMIT_SECONDS", 60.0)
    asked = _asked(monkeypatch, slow_over=timedelta(minutes=20))
    running = ArtifactBytes(_at(DAY + timedelta(hours=2)))
    factory = create_session_factory(exporter_engine)
    # Too low a number would look like a restart, so there is none.
    assert running.read(factory, 60) == []
    assert running.read(factory, 60) == []
    assert _bytes(_samples(running.read(factory, 60)))["screenshot"] == 9
    assert [stop - start for start, stop in asked[:3]] == [
        timedelta(minutes=minutes) for minutes in (60, 30, 15)
    ]
    assert not _complaints(caplog)


def test_catching_up_goes_on_at_the_next_reading(
    migrated_engine: Engine, exporter_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _job(migrated_engine)
    for hour in range(12):
        _store(migrated_engine, _artifact(job, DAY + timedelta(hours=hour), 1))
    clock = [0.0]

    class _Time:
        @staticmethod
        def monotonic() -> float:
            clock[0] += 0.1  # each query takes a tenth of a second
            return clock[0]

    monkeypatch.setattr(day_module, "time", _Time)
    running = ArtifactBytes(_at(NOON))
    factory = create_session_factory(exporter_engine)
    readings = 1
    while not (metrics := running.read(factory, 0.6)):
        readings += 1
        assert readings < 20
    assert readings > 2
    assert _bytes(_samples(metrics))["screenshot"] == 12


def test_without_time_nothing_is_asked_and_a_long_absence_is_reported_once(
    exporter_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = [0.0]

    class _Time:
        @staticmethod
        def monotonic() -> float:
            return clock[0]

    monkeypatch.setattr(day_module, "time", _Time)
    asked = _asked(monkeypatch)
    running = ArtifactBytes(_at(DAY))
    factory = create_session_factory(exporter_engine)
    for minutes, reports in ((0, 0), (9, 0), (2, 1), (15, 1)):
        clock[0] += minutes * 60
        assert running.read(factory, -2.0) == []
        assert len(_complaints(caplog)) == reports
    assert asked == []
    # There again, and the next absence has a time and a report of its own.
    assert _bytes(_samples(running.read(factory, 1.0))) == NOTHING
    for minutes, reports in ((15, 1), (11, 2)):
        clock[0] += minutes * 60
        assert running.read(factory, -2.0) == []
        assert len(_complaints(caplog)) == reports


def test_a_failure_costs_only_this_series(
    migrated_engine: Engine, exporter_engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    """A lock on the table, say: every other series is still there, and in time."""
    now = _at(DAY + timedelta(minutes=10))  # little to catch up on
    history, stored = JobHistory(now), ArtifactBytes(now)
    factory = create_session_factory(exporter_engine)

    def broken(_c: Any, _cur: Any, sql: str, parameters: Any, *_: Any) -> Any:
        if "FROM artifacts" in sql:
            return "SELECT zq_missing", {}
        return sql, parameters

    event.listen(exporter_engine, "before_cursor_execute", broken, retval=True)
    try:
        for _ in range(2):
            samples = _samples(read_metrics(factory, history, None, stored))
            assert _bytes(samples) == {}
            assert _get(samples, "metrics_history_ready") == 1
            assert _get(samples, "jobs_submitted_total") == 0
            assert _get(samples, "outbox_oldest_published_seconds") == 0
    finally:
        event.remove(exporter_engine, "before_cursor_execute", broken)
    assert len(_complaints(caplog)) == 1  # once per outage

    with migrated_engine.begin() as connection:
        connection.execute(text("LOCK TABLE artifacts IN ACCESS EXCLUSIVE MODE"))
        began = time.monotonic()
        samples = _samples(read_metrics(factory, history, None, stored))
        assert time.monotonic() - began < 4
        assert _bytes(samples) == {}
        assert _get(samples, "outbox_oldest_published_seconds") == 0
    samples = _samples(read_metrics(factory, history, None, stored))
    assert _bytes(samples) == NOTHING


def test_the_types_are_the_ones_that_are_documented() -> None:
    assert set(NOTHING) == set(TYPES)
    assert len(TYPES) == 4


# ---------------------------------------------------------------- the index


def test_the_query_uses_the_index(fresh_migrated_engine: Engine) -> None:
    tenant_id, job_id = _job(fresh_migrated_engine)
    with fresh_migrated_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO artifacts (id, tenant_id, job_id, artifact_type,"
                " object_key, content_type, size_bytes, checksum, created_at)"
                " SELECT gen_random_uuid(), :tenant, :job, 'screenshot', n::text,"
                " 'image/png', 1, 'x', :day + n * interval '4 minutes'"
                " FROM generate_series(1, 4000) n"
            ),
            {"tenant": tenant_id, "job": job_id, "day": DAY - timedelta(days=9)},
        )
    with fresh_migrated_engine.connect().execution_options(
        isolation_level="AUTOCOMMIT"
    ) as connection:
        connection.execute(text("ANALYZE artifacts"))
        plan = "\n".join(
            connection.scalars(
                text(f"EXPLAIN {artifacts_module._STORED.text}"),
                {
                    "start": DAY,
                    "stop": DAY + timedelta(hours=1),
                    "known": list(artifacts_module._KNOWN),
                },
            )
        )
    assert "Seq Scan" not in plan, plan
    assert INDEX in plan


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


def _index(connection: Connection) -> tuple[str, bool] | None:
    """Definition without the schema, and whether it is valid."""
    row = connection.execute(
        text(
            "SELECT replace(pg_get_indexdef(i.indexrelid), current_schema() || '.', ''),"
            " i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
            " WHERE c.relnamespace = to_regnamespace(current_schema())"
            " AND c.relname = :name"
        ),
        {"name": INDEX},
    ).one_or_none()
    connection.commit()
    return None if row is None else (row[0], row[1])


def test_the_migration_goes_down_and_up(migrating: tuple[Config, Connection]) -> None:
    config, connection = migrating
    assert _index(connection) == WANTED
    command.downgrade(config, _before(config))
    assert _index(connection) is None
    command.upgrade(config, "head")
    command.check(config)
    connection.commit()
    assert _index(connection) == WANTED


def test_an_interrupted_upgrade_can_be_run_again(
    migrating: tuple[Config, Connection], fresh_migrated_engine: Engine
) -> None:
    """And while the index is built, artifacts can be recorded and deleted."""
    config, connection = migrating
    engine = fresh_migrated_engine
    job = _job(engine)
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
        with Session(engine) as other, other.begin():
            other.execute(text("SET LOCAL lock_timeout = '2s'"))
            other.add(_artifact(job, NOON, 1))
            other.flush()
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
    left = _index(connection)
    assert left is not None and left[1] is False
    version = text("SELECT version_num FROM alembic_version")
    assert connection.scalar(version) == before
    connection.commit()

    command.upgrade(config, "head")
    command.check(config)
    connection.commit()
    assert _index(connection) == WANTED
