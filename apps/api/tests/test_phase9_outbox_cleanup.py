# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""The clean-up of finished outbox rows (Phase 9 slice 4, ADR-0006, ADR-0011).

It deletes for good, so most tests are about what must stay: a pending row, and a row
that is younger than the period by either of its times.
"""

import asyncio
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from broker_support import FakeBroker
from browserfleet_api.broker import cleanup
from browserfleet_api.broker.cleanup import (
    RETENTION_ENV,
    delete_batch,
    outbox_retention_days,
    run_clean_up,
)
from browserfleet_api.broker.main import main, publish_and_clean_up
from browserfleet_api.broker.publisher import claim_batch
from browserfleet_api.db.models import JobEvent, OutboxEvent
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.metrics.history import JobHistory
from browserfleet_api.metrics.main import read_metrics
from browserfleet_api.metrics.outbox import OutboxAge
from scheduling_support import migrated_engine
from sqlalchemy import Engine, event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker
from test_phase6_metrics import (  # noqa: F401  (fixtures)
    exporter_engine,
    fresh_migrated_engine,
)
from test_phase9_log_processes import _run, _schema_url, _wait
from test_phase9_metrics import _at, _Fleet, _samples

__all__ = ["migrated_engine"]

MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(migrated_engine)


def _add(
    engine: Engine,
    status: str,
    created: timedelta,
    published: timedelta | None = None,
) -> UUID:
    """A row this old, on the database clock."""
    row_id = uuid4()
    with Session(engine) as session, session.begin():
        session.add(
            OutboxEvent(
                id=row_id,
                aggregate_type="job",
                aggregate_id=uuid4(),
                event_type="job.queued",
                payload={},
                status=status,
                created_at=func.now() - created,
                published_at=None if published is None else func.now() - published,
            )
        )
    return row_id


def _add_many(engine: Engine, count: int, *, published: str = "30 days") -> None:
    """Published rows created 30 to 40 days ago."""
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO outbox_events (id, aggregate_type, aggregate_id,"
                " event_type, payload, status, created_at, published_at)"
                " SELECT gen_random_uuid(), 'job', gen_random_uuid(), 'job.queued',"
                " '{}', 'published', now() - interval '40 days'"
                " + g * interval '10 days' / :count,"
                " now() - CAST(:published AS interval)"
                " FROM generate_series(1, :count) g"
            ),
            {"count": count, "published": published},
        )


def _ids(engine: Engine) -> set[UUID]:
    with Session(engine) as session:
        return set(session.scalars(select(OutboxEvent.id)))


def _clean(
    factory: sessionmaker[Session],
    *,
    days: int = 7,
    limit: int = 1000,
    until: Callable[[], bool],
) -> None:
    """Passes until ``until``, and for a moment longer than one takes."""

    async def scenario() -> None:
        stop = asyncio.Event()
        running = asyncio.create_task(
            run_clean_up(factory, stop, days=days, interval=0.05, pause=0, limit=limit)
        )
        ends = time.monotonic() + 15
        await asyncio.sleep(0.5)
        while not until() and time.monotonic() < ends:
            await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(running, 10)

    asyncio.run(scenario())


# ------------------------------------------------------------- which rows go


@pytest.mark.parametrize("days", [2, 7, 3650])
def test_only_finished_rows_past_the_period_by_both_times_are_deleted(
    migrated_engine: Engine, factory: sessionmaker[Session], days: int
) -> None:
    period = days * DAY
    ages = [
        timedelta(0),
        -DAY,  # the database clock was set back since
        period / 2,
        2 * DAY - MINUTE,
        period - MINUTE,
        period + MINUTE,
        period + 400 * DAY,
    ]
    gone: set[UUID] = set()
    kept: set[UUID] = set()
    for status, created, published in product(
        ("pending", "published", "failed"), ages, [None, *ages]
    ):
        row_id = _add(migrated_engine, status, created, published)
        old = created > period and (published is None or published > period)
        (gone if old and status != "pending" else kept).add(row_id)
    assert gone
    # Small pages, so that kept and deleted rows share them.
    for status in ("published", "failed"):
        after = None
        for _ in range(60):
            batch = delete_batch(factory, status, days=days, after=after, limit=5)
            after = batch.last or after
    assert _ids(migrated_engine) == kept


def test_old_published_and_failed_rows_are_deleted(
    migrated_engine: Engine, factory: sessionmaker[Session]
) -> None:
    _add(migrated_engine, "published", 8 * DAY, 8 * DAY)
    _add(migrated_engine, "failed", 8 * DAY)
    pending = _add(migrated_engine, "pending", 400 * DAY)
    young = _add(migrated_engine, "failed", 6 * DAY)
    _clean(factory, until=lambda: len(_ids(migrated_engine)) == 2)
    assert _ids(migrated_engine) == {pending, young}


@pytest.mark.parametrize("days", [-7, 0, 1, 3651])
def test_a_period_under_48_hours_is_refused_by_the_delete_itself(
    migrated_engine: Engine, factory: sessionmaker[Session], days: int
) -> None:
    row = _add(migrated_engine, "published", 400 * DAY, 400 * DAY)
    with pytest.raises(ValueError, match="2 to 3650"):
        delete_batch(factory, "published", days=days)
    assert _ids(migrated_engine) == {row}


def test_pending_rows_cannot_be_asked_for(
    migrated_engine: Engine, factory: sessionmaker[Session]
) -> None:
    row = _add(migrated_engine, "pending", 400 * DAY)
    with pytest.raises(ValueError, match="pending"):
        delete_batch(factory, "pending", days=7)
    assert _ids(migrated_engine) == {row}


def test_a_row_published_late_is_kept_for_the_whole_period(
    migrated_engine: Engine, factory: sessionmaker[Session]
) -> None:
    """The broker was down for longer than the period."""
    row = _add(migrated_engine, "pending", 30 * DAY)
    batch = claim_batch(factory)
    assert [claimed.id for claimed in batch.rows] == [row]
    # The publisher holds it: neither waited for nor deleted.
    assert delete_batch(factory, "published", days=7).deleted == 0
    batch.finish({row: "published"})
    assert delete_batch(factory, "published", days=7).deleted == 0
    assert _ids(migrated_engine) == {row}


def test_a_row_made_pending_again_meanwhile_is_kept(
    migrated_engine: Engine, factory: sessionmaker[Session]
) -> None:
    """An operator sends a row again by hand; until that commits it is locked."""
    row = _add(migrated_engine, "published", 30 * DAY, 30 * DAY)
    with migrated_engine.begin() as connection:
        connection.execute(text("UPDATE outbox_events SET status = 'pending'"))
        assert delete_batch(factory, "published", days=7).deleted == 0
    assert delete_batch(factory, "published", days=7).deleted == 0
    assert _ids(migrated_engine) == {row}


def test_the_age_is_read_from_the_database_clock(
    migrated_engine: Engine, factory: sessionmaker[Session]
) -> None:
    _add(migrated_engine, "published", 8 * DAY, 8 * DAY)
    with Session(migrated_engine) as session:
        created = session.scalar(select(OutboxEvent.created_at))
    seen: list[tuple[str, Any]] = []

    def note(_c: Any, _cur: Any, sql: str, parameters: Any, *_: Any) -> None:
        if "outbox_events" in sql:
            seen.append((sql, parameters))

    event.listen(migrated_engine, "before_cursor_execute", note)
    try:
        assert delete_batch(factory, "published", days=7).deleted == 1
    finally:
        event.remove(migrated_engine, "before_cursor_execute", note)
    assert [sql.split()[0] for sql, _ in seen] == ["SELECT", "DELETE"]
    sent = [
        [v for v in parameters.values() if isinstance(v, datetime)]
        for _, parameters in seen
    ]
    # Both statements check both times by now(), and send no time of this computer: only
    # the page's first and last creation times go back, as they were read.
    assert [sql.count("now()") for sql, _ in seen] == [2, 2]
    assert sent == [[], [created, created]]


def test_job_events_are_not_touched_and_the_counters_do_not_change(
    migrated_engine: Engine, exporter_engine: Engine, factory: sessionmaker[Session]
) -> None:
    fleet = _Fleet(migrated_engine)
    for _ in range(3):
        fleet.complete(fleet.run(), 5)
    with migrated_engine.begin() as connection:
        now = connection.scalar(select(func.now()))
        assert now is not None
        midnight = now.astimezone(UTC).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        # Jobs of today, of the start of yesterday (never 48 hours ago) and older.
        jobs = connection.scalars(text("SELECT id FROM jobs")).all()
        for job, moment in zip(
            jobs, (midnight, midnight - DAY, now - 3 * DAY), strict=True
        ):
            for table, column in (
                ("outbox_events", "aggregate_id"),
                ("job_events", "job_id"),
            ):
                connection.execute(
                    text(
                        f"UPDATE {table} SET created_at = :at + (created_at - "
                        f"(SELECT min(created_at) FROM {table} WHERE {column} = :job))"
                        f" WHERE {column} = :job"
                    ),
                    {"at": moment, "job": job},
                )
        connection.execute(
            text("UPDATE outbox_events SET status='published', published_at=created_at")
        )

    def read(day: datetime) -> Any:
        history = JobHistory(_at(day + DAY - timedelta(seconds=1)))
        return _samples(history.read(create_session_factory(exporter_engine)))

    def job_events() -> int:
        with Session(migrated_engine) as session:
            return session.scalar(select(func.count()).select_from(JobEvent)) or 0

    days = [midnight, midnight - DAY]
    before, events = [read(day) for day in days], job_events()
    for reading in before:
        assert reading[("browserfleet_jobs_completed_total", ())] == 1
    assert delete_batch(factory, "published", days=2).deleted == 4  # the old job's
    assert [read(day) for day in days] == before
    assert job_events() == events


# --------------------------------------------------------- several copies, crash


def test_two_copies_do_not_wait_for_each_other(
    migrated_engine: Engine, factory: sessionmaker[Session]
) -> None:
    _add_many(migrated_engine, 10)
    pending = _add(migrated_engine, "pending", 30 * DAY)
    with factory() as first:
        held = cleanup._delete_page(first, "published", days=7, after=None, limit=4)
        assert held.deleted == 4  # and not committed: its rows are locked
        began = time.monotonic()
        second = delete_batch(factory, "published", days=7, limit=100)
        assert second.deleted == 6
        assert time.monotonic() - began < 3
        first.commit()
    assert _ids(migrated_engine) == {pending}


def test_many_copies_delete_each_row_once(
    migrated_engine: Engine, factory: sessionmaker[Session]
) -> None:
    _add_many(migrated_engine, 400)
    kept = {_add(migrated_engine, s, 6 * DAY) for s in ("pending", "published")}
    kept.add(_add(migrated_engine, "pending", 30 * DAY))
    start = threading.Barrier(4)
    deleted: list[int] = []

    def copy() -> None:
        start.wait(10)
        for _ in range(40):
            deleted.append(delete_batch(factory, "published", days=7, limit=20).deleted)

    threads = [threading.Thread(target=copy) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sum(deleted) == 400
    assert _ids(migrated_engine) == kept


def test_an_unfinished_batch_deletes_nothing(
    migrated_engine: Engine, factory: sessionmaker[Session]
) -> None:
    _add_many(migrated_engine, 5)
    before = _ids(migrated_engine)
    with factory() as session:
        assert (
            cleanup._delete_page(
                session, "published", days=7, after=None, limit=10
            ).deleted
            == 5
        )
        pid = session.scalar(text("SELECT pg_backend_pid()"))
        with migrated_engine.connect() as other:  # as if the process was killed
            other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        with pytest.raises(DBAPIError):
            session.commit()
            session.execute(text("SELECT 1"))
    assert _ids(migrated_engine) == before


def test_a_batch_gives_up_on_a_locked_table(
    migrated_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cleanup, "STATEMENT_SECONDS", 0.3)
    _add_many(migrated_engine, 1)
    with migrated_engine.begin() as connection:
        connection.execute(text("LOCK TABLE outbox_events IN ACCESS EXCLUSIVE MODE"))
        began = time.monotonic()
        with pytest.raises(DBAPIError, match="statement timeout"):
            delete_batch(factory, "published", days=7)
        assert 0.2 < time.monotonic() - began < 4
    # The limit is for that transaction only: the publisher uses the connection next.
    with migrated_engine.connect() as connection, Session(connection) as session:
        cleanup._delete_page(session, "published", days=7, after=None, limit=1)
        assert session.scalar(text("SHOW statement_timeout")) == "300ms"
        session.commit()
        assert session.scalar(text("SHOW statement_timeout")) == "0"


# ------------------------------------------------------------------ the pass


def test_a_pass_goes_through_all_pages_and_says_how_many(
    migrated_engine: Engine,
    factory: sessionmaker[Session],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _add_many(migrated_engine, 250)
    with caplog.at_level(logging.INFO, logger="browserfleet_api.broker"):
        _clean(factory, limit=100, until=lambda: not _ids(migrated_engine))
    assert _ids(migrated_engine) == set()
    # One line, although more passes ran and found nothing.
    assert [r.getMessage() for r in caplog.records] == [
        "deleted 250 outbox row(s) older than 7 day(s)"
    ]


def test_rows_published_late_do_not_cause_a_scan(
    migrated_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add_many(migrated_engine, 50, published="1 hour")
    calls: list[str] = []

    def counted(*args: Any, **values: Any) -> Any:
        calls.append(args[1])
        return delete_batch(*args, **values)

    monkeypatch.setattr(cleanup, "delete_batch", counted)

    async def one_pass() -> None:
        stop = asyncio.Event()
        await cleanup._clean_up_once(factory, stop, days=7, pause=0, limit=10)

    asyncio.run(one_pass())
    assert calls == ["published", "failed"]
    assert len(_ids(migrated_engine)) == 50


def test_a_pass_goes_on_past_a_page_that_has_rows_to_keep(
    migrated_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    late = {_add(migrated_engine, "published", 50 * DAY, DAY) for _ in range(3)}
    _add_many(migrated_engine, 30)
    starts: list[datetime | None] = []
    ends: list[datetime | None] = []

    def recorded(
        factory: sessionmaker[Session], status: str, **values: Any
    ) -> cleanup.Batch:
        batch = delete_batch(factory, status, **values)
        if status == "published":
            starts.append(values["after"])
            ends.append(batch.last)
        return batch

    monkeypatch.setattr(cleanup, "delete_batch", recorded)
    asyncio.run(
        cleanup._clean_up_once(factory, asyncio.Event(), days=7, pause=0, limit=10)
    )
    assert _ids(migrated_engine) == late
    assert len(starts) > 3
    assert starts == [None, *ends[:-1]]


def test_the_clean_up_survives_an_outage(
    migrated_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _add_many(migrated_engine, 5)
    failures = [0]

    def failing(*args: Any, **values: Any) -> Any:
        if failures[0] < 3:
            failures[0] += 1
            raise RuntimeError("database is away")
        return delete_batch(*args, **values)

    monkeypatch.setattr(cleanup, "delete_batch", failing)
    with caplog.at_level(logging.INFO, logger="browserfleet_api.broker"):
        _clean(factory, until=lambda: not _ids(migrated_engine))
    assert _ids(migrated_engine) == set()
    messages = [r.getMessage() for r in caplog.records]
    assert messages[0].startswith("outbox clean-up failed")
    assert sorted(messages[1:]) == [
        "deleted 5 outbox row(s) older than 7 day(s)",
        "outbox clean-up works again",
    ]


def test_publishing_goes_on_while_a_clean_up_batch_hangs(
    migrated_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hanging, release = threading.Event(), threading.Event()
    ended = threading.Event()

    def hang(*_: Any, **__: Any) -> Any:
        hanging.set()
        release.wait(20)
        ended.set()
        raise RuntimeError("released")

    monkeypatch.setattr(cleanup, "delete_batch", hang)

    async def scenario() -> None:
        stop = asyncio.Event()
        running = asyncio.create_task(
            publish_and_clean_up(factory, FakeBroker(), stop, interval=0.05, days=7)
        )
        try:
            assert await asyncio.to_thread(hanging.wait, 10)
            row = _add(migrated_engine, "pending", timedelta(0))
            ends = time.monotonic() + 10
            while time.monotonic() < ends:
                with Session(migrated_engine) as session:
                    if session.get_one(OutboxEvent, row).status == "published":
                        break
                await asyncio.sleep(0.05)
            else:
                pytest.fail("not published while the clean-up hung")
            assert not ended.is_set()
        finally:
            release.set()
            stop.set()
            await asyncio.wait_for(running, 10)

    asyncio.run(scenario())


def test_the_batch_uses_the_index(fresh_migrated_engine: Engine) -> None:
    _add_many(fresh_migrated_engine, 20_000)
    with fresh_migrated_engine.connect().execution_options(
        isolation_level="AUTOCOMMIT"
    ) as connection:
        connection.execute(text("ANALYZE outbox_events"))
        page = cleanup._page("published", days=7, after=None, limit=1000)
        sql = page.compile(
            fresh_migrated_engine, compile_kwargs={"render_postcompile": True}
        )
        plan = "\n".join(
            connection.exec_driver_sql(f"EXPLAIN {sql}", sql.params).scalars()
        )
    assert "ix_outbox_events_status_created" in plan
    assert "Sort" not in plan and "Seq Scan" not in plan


# ------------------------------------------------------------ setting, process


@pytest.mark.parametrize(
    ("raw", "days"),
    [(None, 7), ("", 7), (" 2 ", 2), ("3650", 3650), ("0", None)],
)
def test_the_setting(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, days: int | None
) -> None:
    if raw is None:
        monkeypatch.delenv(RETENTION_ENV, raising=False)
    else:
        monkeypatch.setenv(RETENTION_ENV, raw)
    assert outbox_retention_days() == days


@pytest.mark.parametrize("raw", ["1", "-1", "-0.5", "1.9", "3651", "7d", "off"])
def test_a_bad_setting_stops_the_publisher(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str
) -> None:
    monkeypatch.setenv(RETENTION_ENV, raw)
    monkeypatch.setenv("BROWSERFLEET_RABBITMQ_URL", "amqp://u:p@127.0.0.1:1/")
    monkeypatch.setenv(
        "BROWSERFLEET_DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/none"
    )
    assert main() == 2
    assert RETENTION_ENV in caplog.text


def _environment(engine: Engine, days: str) -> dict[str, str]:
    return {
        "BROWSERFLEET_DATABASE_URL": _schema_url(engine),
        "BROWSERFLEET_RABBITMQ_URL": "amqp://u:p@127.0.0.1:1/",
        RETENTION_ENV: days,
    }


def test_the_publisher_stops_during_a_clean_up(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    _add_many(migrated_engine, 20_000)
    with _run("publisher", _environment(migrated_engine, "7"), tmp_path) as run:
        _wait(lambda: len(_ids(migrated_engine)) < 20_000, "a first batch", run)
        if sys.platform == "win32":
            os.kill(run.process.pid, signal.CTRL_BREAK_EVENT)
        else:
            run.process.terminate()
        assert run.process.wait(20) == 0
        left = len(_ids(migrated_engine))
        lines = [line["message"] for line in run.lines()]
    assert 0 < left < 20_000 and left % 1000 == 0
    assert "finished outbox rows are kept for 7 day(s)" in lines
    assert f"deleted {20_000 - left} outbox row(s) older than 7 day(s)" in lines
    assert lines[-1] == "publisher stopped"


def test_zero_keeps_rows_forever(migrated_engine: Engine, tmp_path: Path) -> None:
    row = _add(migrated_engine, "published", 400 * DAY, 400 * DAY)
    with _run("publisher", _environment(migrated_engine, "0"), tmp_path) as run:
        _wait(lambda: "rows are kept forever" in run.text, "the start", run)
        time.sleep(2)  # with a period, the first batch comes right after this line
        assert _ids(migrated_engine) == {row}


# --------------------------------------------------------------------- gauge


def _age(engine: Engine, age: OutboxAge | None = None) -> float | None:
    """The gauge, in a reading that must have the other series whatever happens."""
    factory = create_session_factory(engine)
    samples = _samples(read_metrics(factory, JobHistory(), age))
    assert ("browserfleet_outbox_pending", ()) in samples
    assert samples[("browserfleet_metrics_history_ready", ())] == 1
    return samples.get(("browserfleet_outbox_oldest_published_seconds", ()))


def test_the_age_of_the_oldest_published_row(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    assert _age(exporter_engine) == 0
    _add(migrated_engine, "pending", 90 * DAY)
    _add(migrated_engine, "failed", 80 * DAY)
    assert _age(exporter_engine) == 0
    _add(migrated_engine, "published", 5 * DAY, 5 * DAY)
    _add(migrated_engine, "published", DAY, DAY)
    age = _age(exporter_engine)
    assert age is not None and 0 <= age - 5 * 86_400 < 120


def test_a_failed_outbox_age_keeps_the_other_gauges(
    migrated_engine: Engine,
    exporter_engine: Engine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    age = OutboxAge()

    def slow(_c: Any, _cur: Any, sql: str, parameters: Any, *_: Any) -> Any:
        if "min(outbox_events.created_at)" in sql and "pending" not in str(parameters):
            return "SELECT pg_sleep(30)", {}
        return sql, parameters

    event.listen(exporter_engine, "before_cursor_execute", slow, retval=True)
    try:
        for _ in range(2):
            began = time.monotonic()
            assert _age(exporter_engine, age) is None
            assert time.monotonic() - began < 4  # the exporter's own limit is 5 s
    finally:
        event.remove(exporter_engine, "before_cursor_execute", slow)
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1  # once per outage
    assert _age(exporter_engine, age) == 0
