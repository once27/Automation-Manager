# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""The scheduler's sign of life (Phase 9, ADR-0011).

A stopped, stuck or always failing scheduler must not look alive, so the loop itself
writes the sign, and only after a round in which every step worked.
"""

import itertools
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, cast
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from browserfleet_api.db.models import Job, SchedulerInstance
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.scheduler import main as scheduler_main
from browserfleet_api.scheduler import sign_of_life
from browserfleet_api.scheduler.dispatch import Dispatcher
from browserfleet_api.scheduler.sign_of_life import SignOfLife
from scheduling_support import make_job, make_tenant, make_worker, make_workflow
from sqlalchemy import Engine, inspect, select, text
from sqlalchemy.orm import Session
from test_phase6_metrics import (  # noqa: F401  (fixtures)
    _ago,
    _get,
    _scrape,
    exporter_engine,
    migrated_engine,
)
from test_phase9_migration import ALEMBIC_INI, connection  # noqa: F401  (fixture)

STEPS = ("step", "lose", "deadline", "promote", "dispatch")
FAILED = "could not record that the scheduler is alive"


def _signs(engine: Engine) -> list[datetime]:
    with Session(engine) as session:
        return list(session.scalars(select(SchedulerInstance.last_pass_at)))


def _complaints(caplog: pytest.LogCaptureFixture) -> int:
    return sum(FAILED in record.getMessage() for record in caplog.records)


def _nothing(_: object) -> int:
    return 0


@contextmanager
def _running(
    engine: Engine, *, interval: float = 0.01, **steps: Any
) -> Generator[threading.Event]:
    """The scheduler's loop in a thread, with steps that do nothing unless given."""
    stop = threading.Event()
    arguments = {**dict.fromkeys(STEPS, _nothing), **steps}
    loop = threading.Thread(
        target=scheduler_main.run,
        args=(create_session_factory(engine), stop),
        kwargs={"interval": interval, **arguments},
        daemon=True,
    )
    loop.start()
    try:
        yield stop
    finally:
        stop.set()
        loop.join(10)
        assert not loop.is_alive()


def _wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)


# ------------------------------------------------------------------------ the loop


def test_a_round_that_works_is_recorded_at_once(migrated_engine: Engine) -> None:
    with _running(migrated_engine, interval=300):
        _wait_for(lambda: len(_signs(migrated_engine)) == 1, "the first sign")


@pytest.mark.parametrize("broken", STEPS)
def test_a_step_that_keeps_failing_gives_no_sign_of_life(
    migrated_engine: Engine, broken: str
) -> None:
    rounds = [0]

    def fail(_: object) -> int:
        rounds[0] += 1
        raise ConnectionError("no")

    with _running(migrated_engine, **{broken: cast(Any, fail)}):
        _wait_for(lambda: rounds[0] >= 4, "four rounds")
        assert _signs(migrated_engine) == []


def test_a_step_that_fails_once_only_delays_the_sign(migrated_engine: Engine) -> None:
    calls = [0]

    def once(_: object) -> int:
        calls[0] += 1
        if calls[0] == 1:
            raise ConnectionError("no")
        return 0

    with _running(migrated_engine, lose=once):
        _wait_for(lambda: len(_signs(migrated_engine)) == 1, "a sign")
    assert calls[0] >= 2


def test_a_stuck_step_gives_no_sign_of_life(
    migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sign_of_life, "BEAT_SECONDS", 0.02)
    inside, release, stick = threading.Event(), threading.Event(), threading.Event()

    def step(_: object) -> int:
        if stick.is_set():
            inside.set()
            assert release.wait(30)
        return 0

    with _running(migrated_engine, deadline=step):
        try:
            _wait_for(lambda: bool(_signs(migrated_engine)), "the first sign")
            stick.set()
            assert inside.wait(10)  # the loop is in the step, and stays there
            before = _signs(migrated_engine)
            time.sleep(0.3)  # 15 times the beat
            assert not release.is_set()
            assert _signs(migrated_engine) == before
        finally:
            release.set()
        _wait_for(lambda: _signs(migrated_engine) > before, "a sign after the step")


def test_a_full_round_is_a_sign_of_life_too(migrated_engine: Engine) -> None:
    """A busy scheduler never waits between its rounds."""

    def full(_: object) -> int:
        return scheduler_main.PLACE_LIMIT

    with _running(migrated_engine, interval=300, dispatch=full):
        _wait_for(lambda: len(_signs(migrated_engine)) == 1, "the first sign")


def test_the_sign_is_renewed_during_a_long_wait(
    migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sign_of_life, "BEAT_SECONDS", 0.05)
    rounds = [0]

    def step(_: object) -> int:
        rounds[0] += 1
        return 0

    with _running(migrated_engine, interval=300, step=step):
        _wait_for(lambda: bool(_signs(migrated_engine)), "the first sign")
        first = _signs(migrated_engine)
        _wait_for(lambda: _signs(migrated_engine) > first, "a second sign")
        assert rounds[0] == 1
        assert len(_signs(migrated_engine)) == 1  # one row for each process


def test_a_long_wait_after_a_failed_round_gives_no_sign(
    migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sign_of_life, "BEAT_SECONDS", 0.02)
    failed = threading.Event()

    def fail(_: object) -> int:
        failed.set()
        raise ConnectionError("no")

    with _running(migrated_engine, interval=300, promote=fail):
        assert failed.wait(10)
        time.sleep(0.3)
        assert _signs(migrated_engine) == []


def test_the_loop_waits_for_its_whole_interval(migrated_engine: Engine) -> None:
    starts: list[float] = []

    def step(_: object) -> int:
        starts.append(time.monotonic())
        return 0

    with _running(migrated_engine, interval=0.3, step=step):
        _wait_for(lambda: len(starts) >= 3, "three rounds")
    assert all(b - a >= 0.28 for a, b in itertools.pairwise(starts))


# ----------------------------------------------------------------------- the write


def test_the_sign_is_written_at_most_once_per_beat(migrated_engine: Engine) -> None:
    sign = SignOfLife(create_session_factory(migrated_engine))
    sign.round_ended(worked=True)
    first = _signs(migrated_engine)
    sign.round_ended(worked=True)
    assert len(first) == 1
    assert _signs(migrated_engine) == first


def test_a_write_that_fails_is_said_once_and_tried_again(
    migrated_engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    # Not a closed port: this engine has no time limit for connecting.
    broken = cast(Any, object())
    sign = SignOfLife(broken)
    for _ in range(3):
        sign.round_ended(worked=True)
    assert _complaints(caplog) == 1
    sign._session_factory = create_session_factory(migrated_engine)  # it is back
    sign.round_ended(worked=True)
    assert len(_signs(migrated_engine)) == 1
    sign._session_factory, sign._next_write = broken, 0.0
    sign.round_ended(worked=True)  # a new outage is said again
    assert _complaints(caplog) == 2


def test_a_write_that_fails_does_not_stop_the_steps(
    caplog: pytest.LogCaptureFixture,
) -> None:
    rounds = [0]
    stop = threading.Event()

    def step(_: object) -> int:
        rounds[0] += 1
        if rounds[0] >= 3:
            stop.set()
        return 0

    others = dict.fromkeys(STEPS[1:], _nothing)
    scheduler_main.run(cast(Any, object()), stop, interval=0.01, step=step, **others)
    assert rounds[0] == 3
    assert _complaints(caplog) == 1


def test_jobs_are_placed_while_the_table_of_signs_is_locked(
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(sign_of_life, "LOCK_TIMEOUT", "300ms")
    waiting = text(
        "SELECT count(*) FROM pg_locks WHERE NOT granted"
        " AND relation = CAST('scheduler_instances' AS regclass)"
    )

    def blocked() -> bool:
        with Session(migrated_engine) as session:
            return session.scalar(waiting) == 1

    def placed() -> bool:
        with Session(migrated_engine) as session:
            return session.get_one(Job, job_id).status == "DISPATCHED"

    with _running(migrated_engine, dispatch=Dispatcher()):
        _wait_for(lambda: bool(_signs(migrated_engine)), "the first sign")
        monkeypatch.setattr(sign_of_life, "BEAT_SECONDS", 0.02)
        with Session(migrated_engine) as holder:
            holder.execute(text("LOCK TABLE scheduler_instances IN SHARE MODE"))
            before = _signs(migrated_engine)
            # Queued only once the scheduler waits for the lock: it places jobs first.
            _wait_for(blocked, "the scheduler to wait for the lock")
            with Session(migrated_engine) as session, session.begin():
                tenant = make_tenant(session)
                make_worker(session, tenant)
                _, workflow = make_workflow(session, tenant)
                job_id = make_job(session, tenant, workflow).id
            _wait_for(placed, "the job to be placed")
            assert _signs(migrated_engine) == before  # the lock was held all the time
        _wait_for(lambda: _signs(migrated_engine) > before, "a sign after the lock")
    assert _complaints(caplog) == 1
    assert "scheduler pass failed" not in caplog.text


def test_rows_of_schedulers_long_gone_are_deleted(migrated_engine: Engine) -> None:
    with Session(migrated_engine) as session, session.begin():
        for age in (3600, 90_000):
            session.add(SchedulerInstance(instance_id=uuid4(), last_pass_at=_ago(age)))
    SignOfLife(create_session_factory(migrated_engine)).round_ended(worked=True)
    assert len(_signs(migrated_engine)) == 2  # its own and the one of an hour ago


# ----------------------------------------------------- the exporter and the migration


def test_the_exporter_counts_schedulers_that_finished_a_pass_lately(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    name = "scheduler_instances_alive"
    assert _get(_scrape(exporter_engine), name) == 0  # none ever
    for age, alive in ((3600, 0), (65, 0), (50, 1), (0, 2)):
        with Session(migrated_engine) as session, session.begin():
            session.add(SchedulerInstance(instance_id=uuid4(), last_pass_at=_ago(age)))
        assert _get(_scrape(exporter_engine), name) == alive


def test_a_scheduler_is_not_taken_for_an_api(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    """The loss pass ends silent runs only while an API process is alive."""
    SignOfLife(create_session_factory(migrated_engine)).round_ended(worked=True)
    samples = _scrape(exporter_engine)
    assert _get(samples, "scheduler_instances_alive") == 1
    assert _get(samples, "api_instances_alive") == 0


def test_the_migration_goes_up_down_and_up(connection: Any) -> None:
    def present() -> bool:
        inspector = inspect(connection)
        inspector.clear_cache()
        return "scheduler_instances" in inspector.get_table_names(schema)

    schema = connection.execute(text("SELECT current_schema()")).scalar_one()
    config = Config(str(ALEMBIC_INI))
    config.attributes.update(connection=connection, version_table_schema=schema)
    scripts = ScriptDirectory.from_config(config)
    assert len(scripts.get_heads()) == 1
    revision = scripts.get_revision("f1a6c3e98d27")
    assert revision is not None and isinstance(revision.down_revision, str)
    before = revision.down_revision

    command.upgrade(config, before)
    assert not present()
    connection.commit()
    command.upgrade(config, revision.revision)
    assert present()
    connection.commit()
    command.downgrade(config, before)
    assert not present()
    connection.commit()
    command.upgrade(config, "head")
    command.check(config)
    assert present()
