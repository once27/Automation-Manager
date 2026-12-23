# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 5 slice 3: the outbox rows and the publisher, against PostgreSQL.

The broker here is the in-memory one; ``test_phase5_broker.py`` uses RabbitMQ.
"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from broker_support import FakeBroker
from browserfleet_api.audit.log import SYSTEM
from browserfleet_api.broker.publisher import claim_batch, publish_pass, run_publisher
from browserfleet_api.broker.transport import BrokerUnavailable
from browserfleet_api.db.models import Job, JobAttempt, JobEvent, OutboxEvent
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs.service import dispatch_queued_job
from browserfleet_api.workers.service import request_worker_drain, set_worker_enabled
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    API_ROOT,
    Seed,
    migrated_engine,
    seed,
)


def _tenant_id(engine: Engine, seed: Seed) -> UUID:
    with Session(engine) as session:
        return session.get_one(Job, seed.job_id).tenant_id


def _assign(engine: Engine, seed: Seed, *, commit: bool = True) -> tuple[UUID, UUID]:
    """Dispatch the seeded job in one transaction; returns (dispatch_id, lease_id)."""
    dispatch_id, lease_id = uuid4(), uuid4()
    with Session(engine) as session, session.begin():
        job = session.get_one(Job, seed.job_id)
        dispatch_queued_job(
            session,
            tenant_id=job.tenant_id,
            job_id=job.id,
            worker_id=seed.worker_id,
            dispatch_id=dispatch_id,
            lease_id=lease_id,
            lease_expires_at=datetime.now(UTC) + timedelta(seconds=60),
        )
        if not commit:
            session.rollback()
    return dispatch_id, lease_id


def _outbox(engine: Engine, event_type: str | None = None) -> list[OutboxEvent]:
    with Session(engine) as session:
        statement = select(OutboxEvent).order_by(OutboxEvent.created_at)
        if event_type is not None:
            statement = statement.where(OutboxEvent.event_type == event_type)
        return list(session.scalars(statement))


def _add_event(engine: Engine, event_type: str = "job.queued") -> None:
    with Session(engine) as session, session.begin():
        session.add(
            OutboxEvent(
                aggregate_type="job",
                aggregate_id=uuid4(),
                event_type=event_type,
                payload={},
                status="pending",
            )
        )


def test_dispatch_and_its_outbox_row_commit_or_roll_back_together(
    migrated_engine: Engine, seed: Seed
) -> None:
    with (
        pytest.raises(RuntimeError, match="boom"),
        Session(migrated_engine) as session,
        session.begin(),
    ):
        job = session.get_one(Job, seed.job_id)
        dispatch_queued_job(
            session,
            tenant_id=job.tenant_id,
            job_id=job.id,
            worker_id=seed.worker_id,
            dispatch_id=uuid4(),
            lease_id=uuid4(),
            lease_expires_at=datetime.now(UTC) + timedelta(seconds=60),
        )
        raise RuntimeError("boom")
    with Session(migrated_engine) as session:
        assert session.get_one(Job, seed.job_id).status == "QUEUED"
        assert session.scalars(select(JobAttempt)).all() == []
    assert _outbox(migrated_engine, "job.dispatched") == []

    _assign(migrated_engine, seed)
    [row] = _outbox(migrated_engine, "job.dispatched")
    assert row.status == "pending"


def test_dispatch_outbox_payload_has_ids_only(
    migrated_engine: Engine, seed: Seed
) -> None:
    dispatch_id, lease_id = _assign(migrated_engine, seed)

    [row] = _outbox(migrated_engine, "job.dispatched")
    tenant_id = _tenant_id(migrated_engine, seed)
    assert row.payload == {
        "tenant_id": str(tenant_id),
        "job_id": str(seed.job_id),
        "from_status": "QUEUED",
        "to_status": "DISPATCHED",
        "version": 2,
        "worker_id": str(seed.worker_id),
        "dispatch_id": str(dispatch_id),
        "lease_id": str(lease_id),
    }
    with Session(migrated_engine) as session:
        event = session.scalars(
            select(JobEvent).where(JobEvent.event_type == "job.dispatched")
        ).one()
    # What an API client reads does not change (D47).
    assert set(event.payload) == {"from_status", "to_status", "version"}


def test_drain_and_disable_write_a_worker_row_in_their_transaction(
    migrated_engine: Engine, seed: Seed
) -> None:
    factory = create_session_factory(migrated_engine)
    tenant_id = _tenant_id(migrated_engine, seed)

    request_worker_drain(
        factory, tenant_id=tenant_id, worker_id=seed.worker_id, actor=SYSTEM
    )
    [drain] = _outbox(migrated_engine, "worker.drain_requested")
    assert drain.aggregate_type == "worker"
    assert drain.aggregate_id == seed.worker_id
    assert drain.payload == {
        "tenant_id": str(tenant_id),
        "worker_id": str(seed.worker_id),
    }

    set_worker_enabled(
        factory,
        tenant_id=tenant_id,
        worker_id=seed.worker_id,
        enabled=False,
        actor=SYSTEM,
    )
    assert len(_outbox(migrated_engine, "worker.disabled")) == 1
    # Enabling needs no message (D46).
    set_worker_enabled(
        factory,
        tenant_id=tenant_id,
        worker_id=seed.worker_id,
        enabled=True,
        actor=SYSTEM,
    )
    assert len(_outbox(migrated_engine, "worker.disabled")) == 1
    assert len(_outbox(migrated_engine)) == 2


class _WatchingBroker(FakeBroker):
    """Reads the row from another connection at the moment of the publish."""

    def __init__(self, engine: Engine) -> None:
        super().__init__()
        self._engine = engine
        self.seen_during: list[str] = []

    async def publish(self, *args: Any, **kwargs: Any) -> bool:
        def read() -> str:
            with Session(self._engine) as session:
                return session.scalars(
                    select(OutboxEvent.status).where(
                        OutboxEvent.event_type == "job.dispatched"
                    )
                ).one()

        self.seen_during.append(await asyncio.to_thread(read))
        return await super().publish(*args, **kwargs)


def test_publisher_marks_rows_published_only_after_confirm(
    migrated_engine: Engine, seed: Seed
) -> None:
    _add_event(migrated_engine)
    _assign(migrated_engine, seed)
    factory = create_session_factory(migrated_engine)
    broker = _WatchingBroker(migrated_engine)
    # No queue holds the worker yet: the dispatch is unroutable and stays pending.
    asyncio.run(publish_pass(factory, broker))
    assert broker.seen_during == ["pending", "pending"]  # both rows: still pending
    assert _outbox(migrated_engine, "job.dispatched")[0].status == "pending"

    # The event was confirmed, so it is marked; the dispatch is not.
    assert {r.event_type: r.status for r in _outbox(migrated_engine)} == {
        "job.queued": "published",
        "job.dispatched": "pending",
    }
    assert _outbox(migrated_engine, "job.queued")[0].published_at is not None

    # With no confirm at all, nothing changes.
    _add_event(migrated_engine, "job.completed")
    broker.up = False
    with pytest.raises(BrokerUnavailable):
        asyncio.run(publish_pass(factory, broker))
    assert _outbox(migrated_engine, "job.completed")[0].status == "pending"


def test_old_job_dispatched_rows_are_published_as_events(
    migrated_engine: Engine, seed: Seed
) -> None:
    with Session(migrated_engine) as session, session.begin():
        session.add(
            OutboxEvent(
                aggregate_type="job",
                aggregate_id=seed.job_id,
                event_type="job.dispatched",
                payload={"tenant_id": str(uuid4()), "job_id": str(seed.job_id)},
                status="pending",
            )
        )
    broker = FakeBroker()

    asyncio.run(publish_pass(create_session_factory(migrated_engine), broker))

    targets = {(t, k) for t, k, _, _ in broker.published}
    assert ("events", "job.dispatched") in targets
    assert all(target == "events" for target, *_ in broker.published)
    assert {row.status for row in _outbox(migrated_engine)} == {"published"}


def test_unroutable_dispatch_is_retried_then_failed(
    migrated_engine: Engine, seed: Seed
) -> None:
    _assign(migrated_engine, seed)
    factory = create_session_factory(migrated_engine)
    broker = FakeBroker()

    asyncio.run(publish_pass(factory, broker))
    asyncio.run(publish_pass(factory, broker))
    [dispatch] = _outbox(migrated_engine, "job.dispatched")
    assert dispatch.status == "pending"  # young: retried
    mandatory = [m for _, _, _, m in broker.published if m]
    assert len(mandatory) == 2

    with Session(migrated_engine) as session, session.begin():
        session.execute(
            text("UPDATE outbox_events SET created_at = now() - interval '11 seconds'")
        )
    asyncio.run(publish_pass(factory, broker))
    [dispatch] = _outbox(migrated_engine, "job.dispatched")
    assert dispatch.status == "failed"
    assert dispatch.published_at is None


def test_a_full_batch_of_young_unroutable_rows_does_not_spin_the_loop(
    migrated_engine: Engine, seed: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from browserfleet_api.broker import publisher as publisher_module

    _assign(migrated_engine, seed)
    [template] = _outbox(migrated_engine, "job.dispatched")
    with Session(migrated_engine) as session, session.begin():
        for _ in range(publisher_module.BATCH_SIZE - 1):
            session.add(
                OutboxEvent(
                    aggregate_type=template.aggregate_type,
                    aggregate_id=template.aggregate_id,
                    event_type=template.event_type,
                    payload=dict(template.payload),
                    status="pending",
                )
            )
    factory = create_session_factory(migrated_engine)
    broker = FakeBroker()
    passes = 0
    real_pass = publisher_module.publish_pass

    async def counting_pass(*args: Any, **kwargs: Any) -> int:
        nonlocal passes
        passes += 1
        return await real_pass(*args, **kwargs)

    monkeypatch.setattr(publisher_module, "publish_pass", counting_pass)

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(run_publisher(factory, broker, stop, interval=0.25))
        await asyncio.sleep(1.0)
        stop.set()
        await asyncio.wait_for(task, 5)

    asyncio.run(scenario())
    assert {row.status for row in _outbox(migrated_engine)} == {"pending"}
    assert passes <= 6  # one per poll interval, not back to back


def test_a_row_with_an_unreadable_payload_is_failed_and_does_not_block_the_rest(
    migrated_engine: Engine, seed: Seed, caplog: pytest.LogCaptureFixture
) -> None:
    from browserfleet_api.scheduler.dispatch import DispatchState, run_dispatch_pass

    with Session(migrated_engine) as session, session.begin():
        bad_id = session.execute(
            text(
                "INSERT INTO outbox_events (id, aggregate_type, aggregate_id, "
                "event_type, payload, status, created_at) VALUES "
                "(gen_random_uuid(), 'job', gen_random_uuid(), 'job.dispatched', "
                "'[1]'::jsonb, 'pending', now() - interval '60 seconds') RETURNING id"
            )
        ).scalar_one()
    _add_event(migrated_engine)
    factory = create_session_factory(migrated_engine)
    broker = FakeBroker()

    state = DispatchState()
    assert run_dispatch_pass(factory, state) == 0
    assert state.paused  # the unsent row is old enough to pause placement

    with caplog.at_level("WARNING", logger="browserfleet_api.broker.publisher"):
        assert asyncio.run(publish_pass(factory, broker)) == 2
    assert str(bad_id) in caplog.text
    rows = {row.id: row.status for row in _outbox(migrated_engine)}
    assert rows.pop(bad_id) == "failed"
    assert set(rows.values()) == {"published"}
    assert [target for target, *_ in broker.published] == ["events"]

    run_dispatch_pass(factory, state)
    assert not state.paused


def test_a_pass_reports_how_many_rows_it_decided(
    migrated_engine: Engine, seed: Seed
) -> None:
    _assign(migrated_engine, seed)
    _add_event(migrated_engine)
    factory = create_session_factory(migrated_engine)
    broker = FakeBroker()

    # The dispatch is young and unroutable (left pending); the event is published.
    assert asyncio.run(publish_pass(factory, broker)) == 1
    assert asyncio.run(publish_pass(factory, broker)) == 0


def test_an_unroutable_drain_is_marked_published(
    migrated_engine: Engine, seed: Seed
) -> None:
    tenant_id = _tenant_id(migrated_engine, seed)
    request_worker_drain(
        create_session_factory(migrated_engine),
        tenant_id=tenant_id,
        worker_id=seed.worker_id,
        actor=SYSTEM,
    )
    broker = FakeBroker()

    asyncio.run(publish_pass(create_session_factory(migrated_engine), broker))

    [drain] = _outbox(migrated_engine, "worker.drain_requested")
    assert drain.status == "published"
    [(target, key, body, mandatory)] = [
        item for item in broker.published if item[0] == "dispatch"
    ]
    assert (target, key, mandatory) == ("dispatch", str(seed.worker_id), True)
    assert json.loads(body) == {
        "kind": "drain",
        "tenant_id": str(tenant_id),
        "worker_id": str(seed.worker_id),
    }


def test_two_publishers_never_claim_the_same_row(
    migrated_engine: Engine, seed: Seed
) -> None:
    factory = create_session_factory(migrated_engine)
    with Session(migrated_engine) as session, session.begin():
        for _ in range(6):
            session.add(
                OutboxEvent(
                    aggregate_type="job",
                    aggregate_id=uuid4(),
                    event_type="job.completed",
                    payload={},
                    status="pending",
                )
            )
    first = claim_batch(factory, limit=4)  # the six rows added above
    second = claim_batch(factory, limit=4)
    try:
        assert len(first.rows) == 4
        first_ids = {row.id for row in first.rows}
        second_ids = {row.id for row in second.rows}
        assert first_ids.isdisjoint(second_ids)
        assert len(first_ids | second_ids) == 6
    finally:
        first.abandon()
        second.abandon()


def test_the_publisher_loop_survives_an_outage_and_stops_on_request(
    migrated_engine: Engine, seed: Seed
) -> None:
    factory = create_session_factory(migrated_engine)
    broker = FakeBroker()
    broker.up = False
    _add_event(migrated_engine)

    async def scenario() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(run_publisher(factory, broker, stop, interval=0.05))
        await asyncio.sleep(0.4)
        assert {row.status for row in _outbox(migrated_engine)} == {"pending"}
        broker.up = True
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if {r.status for r in _outbox(migrated_engine)} == {"published"}:
                break
            await asyncio.sleep(0.1)
        stop.set()
        await asyncio.wait_for(task, 5)

    asyncio.run(scenario())
    assert {row.status for row in _outbox(migrated_engine)} == {"published"}


def test_publisher_process_stops_cleanly_on_sigterm(
    migrated_engine: Engine, seed: Seed
) -> None:
    _add_event(migrated_engine)
    with Session(migrated_engine) as session:
        search_path = cast(str, session.execute(text("SHOW search_path")).scalar_one())
    env = {
        **os.environ,
        "BROWSERFLEET_DATABASE_URL": os.environ["BROWSERFLEET_TEST_DATABASE_URL"],
        "PGOPTIONS": f"-csearch_path={search_path.replace(' ', '')}",
        # Nothing listens here: the process must start and stop with the broker down.
        "BROWSERFLEET_RABBITMQ_URL": "amqp://u:p@127.0.0.1:1/",
        "BROWSERFLEET_PUBLISHER_POLL_SECONDS": "0.1",
    }
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0  # type: ignore[attr-defined]
    process = subprocess.Popen(
        [sys.executable, "-m", "browserfleet_api.broker"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        creationflags=flags,
        cwd=API_ROOT,
    )
    try:
        assert process.stdout is not None
        deadline = time.monotonic() + 30
        started = ""
        while "publisher started" not in started:
            assert time.monotonic() < deadline, f"did not start: {started}"
            line = process.stdout.readline()
            assert line, f"exited early: {started}"
            started += line
        time.sleep(1)  # let it try the broker at least once
        if sys.platform == "win32":
            process.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
        else:
            process.terminate()
        rest, _ = process.communicate(timeout=20)
        output = started + rest
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()

    assert process.returncode == 0, output
    assert "publisher stopped" in output
    assert "broker unavailable" in output
    assert "u:p" not in output


def test_publisher_refuses_to_start_without_a_broker_url(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from browserfleet_api.broker.main import main

    monkeypatch.delenv("BROWSERFLEET_RABBITMQ_URL", raising=False)

    assert main() == 2
    assert "BROWSERFLEET_RABBITMQ_URL" in caplog.text
