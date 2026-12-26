# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 12: CPU, memory and jobs of a worker over the last 24 hours.

The samples are taken beside the heartbeats, so most tests here are about what must not
wait for them, and what must not stop them.
"""

import asyncio
import logging
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from browserfleet_api import main
from browserfleet_api.audit.log import SYSTEM
from browserfleet_api.db.models import Worker, WorkerUsageSample
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.scheduler.dispatch import Outcome
from browserfleet_api.workers import usage_history
from browserfleet_api.workers.protocol import HeartbeatPayload
from browserfleet_api.workers.service import (
    WorkerPrincipal,
    record_heartbeat,
    request_worker_drain,
)
from browserfleet_api.workers.usage_history import (
    delete_old_samples,
    record_samples,
    run_round,
    run_usage_history,
    sample_statement,
)
from database_support import (  # noqa: F401  (fixture)
    ALEMBIC_INI,
    fresh_migrated_engine,
    require_database_url,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scheduling_support import (
    assign,
    credential_of,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
)
from sqlalchemy import Engine, create_engine, func, inspect, literal, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker
from test_phase5_scheduler import (  # noqa: F401  (fixtures)
    AUTH,
    _api_key,
    client,
    factory,
    migrated_engine,
)
from test_phase12_worker_jobs import _key

Factory = sessionmaker[Session]

REVISION = "c4e7a1f9d258"
TABLE = "worker_usage_samples"
READING = {"cpu": 0.25, "memory": 0.5}
MINUTE = datetime(2026, 12, 26, 20, 0, tzinfo=UTC)


@pytest.fixture
def one_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every sample is of the same minute, also if the test runs past a full one."""
    monkeypatch.setattr(usage_history, "_this_minute", lambda: literal(MINUTE))


@pytest.fixture
def patient(monkeypatch: pytest.MonkeyPatch) -> None:
    """A round that waits while the test looks at it, also on a slow machine."""
    monkeypatch.setattr(usage_history, "LOCK_TIMEOUT", "15s")
    monkeypatch.setattr(usage_history, "STATEMENT_TIMEOUT", "15s")


def _worker(session: Session, tenant: Any, usage: Any = None, **options: Any) -> UUID:
    worker = make_worker(session, tenant, **options)
    worker.resource_usage = READING if usage is None else usage
    session.flush()
    return worker.id


def _samples(factory: Factory) -> dict[UUID, tuple[float | None, float | None, int]]:
    with factory() as session:
        return {
            row.worker_id: (row.cpu, row.memory, row.active_jobs)
            for row in session.scalars(select(WorkerUsageSample))
        }


def _add(session: Session, worker: Worker, at: Any, **values: Any) -> None:
    session.add(
        WorkerUsageSample(
            tenant_id=worker.tenant_id,
            worker_id=worker.id,
            sampled_at=at,
            **{"active_jobs": 0, **values},
        )
    )


def _wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)


def _blocked_by(factory: Factory, pid: int) -> bool:
    with factory() as session:
        waiting = session.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE :blocker = ANY(pg_blocking_pids(pid))"
            ),
            {"blocker": pid},
        )
        return bool(waiting)


def _pid(session: Session) -> int:
    return session.execute(text("SELECT pg_backend_pid()")).scalar_one()


def _in_a_thread[T](call: Callable[[], T]) -> Future[T]:
    pool = ThreadPoolExecutor(1)
    try:
        return pool.submit(call)
    finally:
        pool.shutdown(wait=False)


# ---------------------------------------------------------------- T1: the sample


def test_a_round_writes_one_row_for_each_worker(
    factory: Factory, one_minute: None
) -> None:
    with factory.begin() as session:
        tenant, other = make_tenant(session), make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        busy = _worker(session, tenant, {"cpu": 0.31, "memory": 0.62})
        idle = _worker(session, other, {"cpu": 0, "memory": 1})
        jobs = [make_job(session, tenant, workflow).id for _ in range(2)]
    for job_id in jobs:
        assert assign(factory, job_id, busy) is Outcome.PLACED

    assert record_samples(factory) == 2
    first = _samples(factory)
    assert first == {
        busy: (pytest.approx(0.31), pytest.approx(0.62), 2),
        idle: (0.0, 1.0, 0),
    }

    with factory.begin() as session:
        session.get_one(Worker, idle).resource_usage = {"cpu": 0.9, "memory": 0.9}
    assert record_samples(factory) == 0
    assert _samples(factory) == first


def test_a_sample_is_of_the_databases_current_minute(factory: Factory) -> None:
    with factory.begin() as session:
        _worker(session, make_tenant(session))
    with factory() as session:
        before = session.execute(select(func.now())).scalar_one()
    record_samples(factory)
    with factory() as session:
        now, at = session.execute(
            select(func.now(), WorkerUsageSample.sampled_at)
        ).one()
    assert (at.second, at.microsecond) == (0, 0)
    assert before - timedelta(minutes=1) < at <= now


# ------------------------------------------------------------- T2: who is left out


def test_only_connected_workers_with_a_reading_are_sampled(
    factory: Factory, one_minute: None
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _worker(session, tenant, connected=False)
        _worker(session, tenant, lease_valid=False)
        _worker(session, tenant, {})
        no_lease = session.get_one(Worker, _worker(session, tenant))
        no_lease.lease_expires_at = None
        draining = _worker(session, tenant, status="DRAINING")

    assert record_samples(factory) == 1
    assert set(_samples(factory)) == {draining}


def test_a_suspended_tenants_workers_are_not_sampled(
    factory: Factory, one_minute: None
) -> None:
    """Also while their sockets are still open."""
    with factory.begin() as session:
        _worker(session, make_tenant(session, status="suspended"))
        active = _worker(session, make_tenant(session))

    assert record_samples(factory) == 1
    assert set(_samples(factory)) == {active}


@pytest.mark.parametrize(
    "bad", ["0.5", "NaN", None, True, [0.5], {"a": 1}, -0.1, 1.01, 10**400]
)
def test_a_bad_reading_costs_only_itself(
    factory: Factory, one_minute: None, bad: Any
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        half = _worker(session, tenant, {"cpu": bad, "memory": 0.5})
        _worker(session, tenant, {"cpu": bad})
        _worker(session, tenant, [bad])
        good = _worker(session, tenant)

    assert record_samples(factory) == 2
    assert _samples(factory) == {half: (None, 0.5, 0), good: (0.25, 0.5, 0)}


def test_a_reading_too_small_for_the_column_is_zero(
    factory: Factory, one_minute: None
) -> None:
    """A heartbeat may bring it, and ``real`` refuses it: every worker would lose."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        tiny = _worker(session, tenant, {"cpu": 1e-300, "memory": 0.5})
    assert record_samples(factory) == 1
    assert _samples(factory) == {tiny: (0.0, 0.5, 0)}


# ------------------------------------------------------------ T3: several processes


def test_a_second_process_waits_and_adds_nothing(
    factory: Factory, one_minute: None, patient: None
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        for _ in range(3):
            _worker(session, tenant)
    with factory() as first:
        first.execute(sample_statement())
        pid = _pid(first)
        second = _in_a_thread(lambda: record_samples(factory))
        _wait_for(lambda: _blocked_by(factory, pid), "the second round to wait")
        first.commit()
    assert second.result(20) == 0
    assert len(_samples(factory)) == 3


def test_the_rows_are_inserted_in_the_order_of_the_worker_ids(
    factory: Factory, one_minute: None, patient: None
) -> None:
    """Two processes in different orders could each wait for the other."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        workers = [
            session.get_one(Worker, _worker(session, tenant)) for _ in range(12)
        ]
        workers.sort(key=lambda worker: worker.id.int)
        session.expunge_all()
    low, middle, high = workers[0], workers[6], workers[-1]

    def taken(worker: Worker) -> bool:
        """Whether the waiting round has inserted this worker's row already."""
        with factory() as session:
            session.execute(text("SET LOCAL lock_timeout = '200ms'"))
            _add(session, worker, MINUTE)
            try:
                session.flush()
            except OperationalError as error:
                assert isinstance(error.orig, psycopg.errors.LockNotAvailable)
                return True
            finally:
                session.rollback()
            return False

    with factory() as holder:
        _add(holder, middle, MINUTE)
        holder.flush()
        pid = _pid(holder)
        waiting = _in_a_thread(lambda: record_samples(factory))
        _wait_for(lambda: _blocked_by(factory, pid), "the round to wait")
        found = taken(low), taken(high)
        holder.rollback()
    assert found == (True, False)
    assert waiting.result(20) == 12


# ------------------------------------------------- T4: heartbeats, and who holds a row


@pytest.fixture
def impatient() -> Iterator[Callable[[Engine], Factory]]:
    """Sessions that fail after two seconds where they would wait for a lock."""
    engines: list[Engine] = []

    def make(engine: Engine) -> Factory:
        with engine.connect() as connection:
            schema = connection.execute(text("SELECT current_schema()")).scalar_one()
        options = f"-csearch_path={schema},public -clock_timeout=2000"
        engines.append(
            create_engine(require_database_url(), connect_args={"options": options})
        )
        return create_session_factory(engines[-1])

    yield make
    for engine in engines:
        engine.dispose()


def _connected(factory: Factory) -> tuple[WorkerPrincipal, UUID]:
    with factory.begin() as session:
        tenant = make_tenant(session)
        worker = session.get_one(Worker, _worker(session, tenant))
        assert worker.connection_id is not None
        principal = WorkerPrincipal(
            tenant_id=tenant.id,
            worker_id=worker.id,
            credential_id=credential_of(session, worker.id),
        )
        return principal, worker.connection_id


def _beat(factory: Factory, worker: tuple[WorkerPrincipal, UUID], cpu: float) -> None:
    principal, connection_id = worker
    payload = HeartbeatPayload(
        status="ONLINE", free_concurrency=1, resource_usage={"cpu": cpu, "memory": 0.5}
    )
    assert record_heartbeat(factory, principal, connection_id, payload)
    with factory() as session:
        stored = session.get_one(Worker, principal.worker_id).resource_usage
        assert stored == {"cpu": cpu, "memory": 0.5}


def test_a_heartbeat_does_not_wait_for_an_open_sample(
    factory: Factory,
    migrated_engine: Engine,
    impatient: Callable[[Engine], Factory],
    one_minute: None,
) -> None:
    worker = _connected(factory)
    with factory() as sampling:
        result: Any = sampling.execute(sample_statement())
        assert result.rowcount == 1
        _beat(impatient(migrated_engine), worker, 0.75)
        sampling.commit()
    # And the other way round: a sample does not wait for an open heartbeat.
    with factory() as beating:
        beating.scalar(
            select(Worker)
            .where(Worker.id == worker[0].worker_id)
            .with_for_update(key_share=True)
        )
        with factory.begin() as session:
            session.execute(text(f"DELETE FROM {TABLE}"))
        assert record_samples(factory) == 1


def _gives_up(factory: Factory, holder: Session, meanwhile: Callable[[], None]) -> None:
    """A round waits for what ``holder`` holds, and ends within its limit."""
    pid = _pid(holder)
    waiting = _in_a_thread(lambda: record_samples(factory))
    _wait_for(lambda: _blocked_by(factory, pid), "the round to wait")
    meanwhile()
    with pytest.raises(OperationalError) as raised:
        waiting.result(20)
    assert isinstance(raised.value.orig, psycopg.errors.LockNotAvailable)


def test_heartbeats_go_on_while_the_table_is_locked(
    factory: Factory,
    migrated_engine: Engine,
    impatient: Callable[[Engine], Factory],
    one_minute: None,
) -> None:
    worker = _connected(factory)
    quick = impatient(migrated_engine)
    with factory() as holder:
        holder.execute(text(f"LOCK TABLE {TABLE} IN SHARE MODE"))
        _gives_up(factory, holder, lambda: _beat(quick, worker, 0.75))
    assert record_samples(factory) == 1


def test_a_round_gives_up_while_a_worker_is_being_drained(
    factory: Factory, one_minute: None
) -> None:
    principal, _ = _connected(factory)
    with factory() as holder:
        holder.scalar(
            select(Worker).where(Worker.id == principal.worker_id).with_for_update()
        )
        _gives_up(factory, holder, lambda: None)
    assert _samples(factory) == {}
    assert record_samples(factory) == 1  # the next round


def test_a_drain_goes_through_once_an_open_sample_ends(
    factory: Factory, one_minute: None
) -> None:
    principal, _ = _connected(factory)

    def drain() -> str:
        return request_worker_drain(
            factory,
            tenant_id=principal.tenant_id,
            worker_id=principal.worker_id,
            actor=SYSTEM,
        ).status

    with factory() as sampling:
        sampling.execute(sample_statement())
        pid = _pid(sampling)
        waiting = _in_a_thread(drain)
        _wait_for(lambda: _blocked_by(factory, pid), "the drain to wait")
        sampling.commit()
    assert waiting.result(20) == "DRAINING"
    assert len(_samples(factory)) == 1


# ----------------------------------------------------------------- T5: the clean-up


def _aged(factory: Factory, *minutes: int) -> UUID:
    """A worker that is not connected, with a sample of each age."""
    with factory.begin() as session:
        worker_id = _worker(session, make_tenant(session), connected=False)
        worker = session.get_one(Worker, worker_id)
        now = session.execute(select(func.now())).scalar_one()
        for age in minutes:
            _add(session, worker, now - timedelta(minutes=age))
    return worker_id


def _count(factory: Factory) -> int:
    with factory() as session:
        return session.scalar(select(func.count()).select_from(WorkerUsageSample)) or 0


def test_old_samples_go_oldest_first_in_batches(factory: Factory) -> None:
    _aged(factory, 1, 1439, *range(1441, 1446))
    assert delete_old_samples(factory, limit=3) == 3
    with factory() as session:
        oldest = session.scalar(select(func.min(WorkerUsageSample.sampled_at)))
        now = session.scalar(select(func.now()))
    assert oldest is not None and now is not None
    assert timedelta(minutes=1442) <= now - oldest < timedelta(minutes=1443)
    assert delete_old_samples(factory, limit=3) == 2
    assert delete_old_samples(factory, limit=3) == 0
    assert _count(factory) == 2


def test_two_clean_ups_do_not_wait_for_each_other(factory: Factory) -> None:
    _aged(factory, *range(1441, 1446))
    with factory() as first:
        result: Any = first.execute(usage_history.clean_up_statement(3))
        assert result.rowcount == 3
        assert delete_old_samples(factory) == 2
        first.commit()
    assert _count(factory) == 0


def test_sample_and_clean_up_do_not_depend_on_each_other(
    factory: Factory, one_minute: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_: object) -> int:
        raise ConnectionError("no")

    _aged(factory, 1441)
    with factory.begin() as session:
        _worker(session, make_tenant(session))
    with monkeypatch.context() as patched:
        patched.setattr(usage_history, "delete_old_samples", fail)
        with pytest.raises(ConnectionError):
            run_round(factory)
    assert _count(factory) == 2  # the sample is stored, the old row is still there
    with factory.begin() as session:
        session.execute(
            text(f"DELETE FROM {TABLE} WHERE sampled_at = :at"), {"at": MINUTE}
        )
    with monkeypatch.context() as patched:
        patched.setattr(usage_history, "record_samples", fail)
        with pytest.raises(ConnectionError):
            run_round(factory)
    assert _count(factory) == 0


def test_the_task_goes_on_after_failures_and_says_each_outage_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    outcomes = [False, False, True, False]

    async def run() -> None:
        done = asyncio.Event()
        loop = asyncio.get_running_loop()

        def round_() -> None:
            if not outcomes:
                loop.call_soon_threadsafe(done.set)
            elif not outcomes.pop(0):
                raise ConnectionError("database briefly unavailable")

        task = asyncio.create_task(run_usage_history(round_, interval_seconds=0.01))
        try:
            await asyncio.wait_for(done.wait(), timeout=10)
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    with caplog.at_level(logging.ERROR):
        asyncio.run(run())
    said = [r for r in caplog.records if "usage of the workers" in r.getMessage()]
    assert len(said) == 2


class _NoDelivery:
    """In place of the broker's consumer."""

    bindings = None

    def __init__(self, **_: object) -> None: ...

    def start(self) -> None: ...

    async def stop(self) -> None: ...


def test_the_api_runs_it_from_start_to_stop(
    migrated_engine: Engine, factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    with factory.begin() as session:
        _worker(session, make_tenant(session))
    seen: list[str] = []

    def nothing(*_: object) -> None: ...

    def engine(_: object) -> Engine:
        return migrated_engine

    monkeypatch.setattr(main, "create_engine", engine)
    monkeypatch.setattr(main, "DeliveryRuntime", _NoDelivery)
    for name in (
        "configure_request_logging",
        "load_broker_settings",
        "get_database_url",
        "start_tracing",
        "stop_tracing",
        "verify_schema_is_current",
        "aio_pika_consumer",
        "load_artifact_store",
    ):
        monkeypatch.setattr(main, name, nothing)

    async def run() -> None:
        sampled = asyncio.Event()

        async def once(round_: Callable[[], object]) -> None:
            await asyncio.to_thread(round_)
            sampled.set()
            try:
                await asyncio.Event().wait()
            finally:
                seen.append("stopped")

        monkeypatch.setattr(main, "run_usage_history", once)
        async with main.lifespan(FastAPI()):
            await asyncio.wait_for(sampled.wait(), timeout=10)
            assert seen == []

    asyncio.run(run())
    assert seen == ["stopped"]
    assert _count(factory) == 1


# ------------------------------------------------------------- T6 and T7: the read


def _read(client: TestClient, worker_id: UUID) -> dict[str, Any]:
    response = client.get(f"/api/v1/workers/{worker_id}/usage-history", headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def _own_worker(factory: Factory) -> UUID:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _api_key(session, tenant)
        return _worker(session, tenant)


def test_the_history_is_read_in_steps_of_ten_minutes(
    factory: Factory, client: TestClient
) -> None:
    worker_id = _own_worker(factory)
    with factory() as session:
        now = session.execute(select(func.now())).scalar_one()
    this_step = now.replace(minute=now.minute // 10 * 10, second=0, microsecond=0)
    early, late = this_step - timedelta(hours=2), this_step - timedelta(hours=1)
    minute = timedelta(minutes=1)
    with factory.begin() as session:
        worker = session.get_one(Worker, worker_id)
        _add(session, worker, early, cpu=0.2, memory=0.5, active_jobs=1)
        _add(session, worker, early + 4 * minute, cpu=0.4, memory=0.7, active_jobs=3)
        _add(session, worker, early + 9 * minute, memory=0.6)
        _add(session, worker, late, cpu=1.0, active_jobs=2)
        _add(session, worker, now - timedelta(hours=24, minutes=1), cpu=0.9)
        # Another worker's rows are not mixed in.
        stranger = session.get_one(Worker, _worker(session, make_tenant(session)))
        _add(session, stranger, early, cpu=1.0, memory=1.0, active_jobs=9)

    body = _read(client, worker_id)

    def shown(at: datetime) -> str:
        return at.astimezone(UTC).isoformat().replace("+00:00", "Z")

    assert set(body) == {"as_of", "window_seconds", "bucket_seconds", "items"}
    assert (body["window_seconds"], body["bucket_seconds"]) == (86_400, 600)
    as_of = datetime.fromisoformat(body["as_of"])
    assert body["as_of"].endswith("Z")
    assert now <= as_of < now + timedelta(minutes=1)
    assert body["items"] == [
        {
            "from": shown(early),
            "cpu_avg": 0.3,
            "cpu_max": 0.4,
            "memory_avg": 0.6,
            "memory_max": 0.7,
            "active_jobs_max": 3,
        },
        {
            "from": shown(late),
            "cpu_avg": 1.0,
            "cpu_max": 1.0,
            "memory_avg": None,
            "memory_max": None,
            "active_jobs_max": 2,
        },
    ]


def test_a_full_day_has_at_most_145_steps(factory: Factory, client: TestClient) -> None:
    worker_id = _own_worker(factory)
    with factory.begin() as session:
        session.execute(
            text(
                f"INSERT INTO {TABLE}"
                " (tenant_id, worker_id, sampled_at, cpu, memory, active_jobs)"
                " SELECT tenant_id, id, date_trunc('minute', now())"
                "   - n * interval '1 minute', 0.5, 0.5, 1"
                " FROM workers, generate_series(0, 1500) AS n WHERE id = :id"
            ),
            {"id": worker_id},
        )
    items = _read(client, worker_id)["items"]
    assert 144 <= len(items) <= 145
    starts = [datetime.fromisoformat(item["from"]) for item in items]
    assert starts == sorted(starts)


def test_a_worker_without_samples_has_an_empty_history(
    factory: Factory, client: TestClient
) -> None:
    assert _read(client, _own_worker(factory))["items"] == []


def test_another_tenants_worker_looks_like_an_unknown_one(
    factory: Factory, client: TestClient
) -> None:
    _own_worker(factory)
    with factory.begin() as session:
        theirs = _worker(session, make_tenant(session))
        _add(session, session.get_one(Worker, theirs), MINUTE, cpu=0.5)

    answers = [
        client.get(f"/api/v1/workers/{worker_id}/usage-history", headers=AUTH)
        for worker_id in (theirs, uuid4())
    ]

    for answer in answers:
        assert answer.status_code == 404, answer.text
        assert answer.json()["error"]["code"] == "WORKER_NOT_FOUND"


def test_worker_read_is_needed(factory: Factory, client: TestClient) -> None:
    worker_id = _own_worker(factory)
    path = f"/api/v1/workers/{worker_id}/usage-history"
    reader = _key(factory, "bf_history_reader_01", ["worker:read"])
    outsider = _key(factory, "bf_history_other_002", ["job:read", "worker:write"])

    assert client.get(path, headers=reader).status_code == 200
    assert client.get(path, headers=outsider).status_code == 403
    assert client.get(path).status_code == 401


# ------------------------------------------------------------- T10: the migration


def test_the_migration_goes_down_and_up_and_keeps_the_workers(
    fresh_migrated_engine: Engine,
) -> None:
    with fresh_migrated_engine.connect() as connection:

        def present() -> bool:
            inspector = inspect(connection)
            inspector.clear_cache()
            found = TABLE in inspector.get_table_names()
            connection.commit()
            return found

        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
        connection.commit()
        config = Config(str(ALEMBIC_INI))
        config.attributes.update(connection=connection, version_table_schema=schema)
        scripts = ScriptDirectory.from_config(config)
        assert len(scripts.get_heads()) == 1
        revision = scripts.get_revision(REVISION)
        assert revision is not None and isinstance(revision.down_revision, str)

        assert present()
        command.downgrade(config, revision.down_revision)
        connection.commit()
        assert not present()
        tenant, worker = uuid4(), uuid4()
        connection.execute(
            text("INSERT INTO tenants (id, name, slug) VALUES (:id, 'T', 'kept')"),
            {"id": tenant},
        )
        connection.execute(
            text(
                "INSERT INTO workers"
                " (id, tenant_id, name, platform, environment, max_concurrency)"
                " VALUES (:id, :tenant, 'kept', 'linux', 'docker', 1)"
            ),
            {"id": worker, "tenant": tenant},
        )
        connection.commit()
        command.upgrade(config, "head")
        command.check(config)
        connection.commit()
        assert present()
        names = connection.execute(text("SELECT name FROM workers")).scalars().all()
        assert names == ["kept"]


@pytest.mark.parametrize(
    "values", [{"cpu": 1.5}, {"memory": -0.1}, {"active_jobs": -1}]
)
def test_the_table_refuses_impossible_values(
    factory: Factory, values: dict[str, Any]
) -> None:
    """The drift check does not compare check constraints."""
    worker_id = _aged(factory)
    with factory() as session:
        _add(session, session.get_one(Worker, worker_id), MINUTE, **values)
        with pytest.raises(IntegrityError):
            session.flush()
