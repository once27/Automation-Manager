"""Worker CPU and memory readings: storing them, and ranking workers by them."""

import json
import logging
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import Job, Worker
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs.requirements import parse_requirements
from browserfleet_api.scheduler.eligibility import (
    JobNeeds,
    WorkerView,
    match_workers,
    view_of,
)
from browserfleet_api.workers.usage import read_usage
from browserfleet_worker import usage as worker_usage
from browserfleet_worker.protocol import HeartbeatPayload as WorkerHeartbeat
from browserfleet_worker.protocol import WorkerStatus
from fastapi.testclient import TestClient
from scheduling_support import (
    full_capabilities,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    run_dispatch_pass,
)
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from test_phase3_workers import (
    WORKER_CREDENTIAL,
    _envelope,  # pyright: ignore[reportPrivateUsage]
    _registration,  # pyright: ignore[reportPrivateUsage]
    api_client,
    migrated_engine,
    worker_identity,
)

__all__ = ["api_client", "migrated_engine", "worker_identity"]

TENANT = uuid4()
BAD_READINGS: list[Any] = [
    float("nan"),
    float("inf"),
    -0.1,
    1.01,
    10**400,
    "0.5",
    True,
    None,
    [0.5],
    {"value": 0.5},
]


# ---------------------------------------------------------------- reading


@pytest.mark.parametrize("bad", BAD_READINGS)
def test_a_bad_reading_is_dropped_and_the_good_one_kept(bad: Any) -> None:
    assert read_usage({"cpu": bad, "memory": 0.25}) == ({"memory": 0.25}, False)


@pytest.mark.parametrize("value", [None, [], "busy", 7])
def test_usage_that_is_not_an_object_is_unreadable(value: Any) -> None:
    assert read_usage(value) == ({}, False)


def test_usage_may_be_empty_and_other_fields_are_not_kept() -> None:
    assert read_usage({}) == ({}, True)  # a worker from before usage was reported
    assert read_usage({"cpu": 0, "memory": 1, "note": "x"}) == (
        {"cpu": 0.0, "memory": 1.0},
        True,
    )


def test_the_api_accepts_what_the_worker_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_usage, "MIN_INTERVAL_SECONDS", 0)
    reader = worker_usage.UsageReader()
    reader.read()
    sent = WorkerHeartbeat(
        status=WorkerStatus.ONLINE, free_concurrency=1, resource_usage=reader.read()
    )

    usage, readable = read_usage(json.loads(sent.model_dump_json())["resource_usage"])

    assert readable
    assert usage == sent.resource_usage
    assert set(usage) == {"cpu", "memory"}


# ---------------------------------------------------------------- heartbeats


def _age_lease(engine: Engine, worker_id: UUID) -> datetime:
    soon = datetime.now(UTC) + timedelta(seconds=20)
    with Session(engine) as session:
        session.get_one(Worker, worker_id).lease_expires_at = soon
        session.commit()
    return soon


def _wait_for_renewal(engine: Engine, worker_id: UUID, soon: datetime) -> None:
    deadline = time.monotonic() + 5
    while True:
        with Session(engine) as session:
            worker = session.get_one(Worker, worker_id)
            if worker.lease_expires_at is not None and worker.lease_expires_at > soon:
                assert worker.status == "BUSY"
                return
        assert time.monotonic() < deadline, "the heartbeat did not renew the lease"
        time.sleep(0.02)


@pytest.mark.parametrize(
    ("usage", "stored"),
    [
        ({"cpu": 40, "memory": 0.5}, {"memory": 0.5}),
        ({"cpu": "secret-text", "memory": -3}, {}),
        ({"cpu": float("nan")}, {}),
        (["secret-text"], {}),
        (None, {}),
    ],
)
def test_invalid_usage_is_refused(
    api_client: TestClient,
    worker_identity: tuple[UUID, UUID],
    migrated_engine: Engine,
    caplog: pytest.LogCaptureFixture,
    usage: Any,
    stored: dict[str, float],
) -> None:
    """Only the reading is: the heartbeat counts, or a healthy worker loses its lease."""
    _, worker_id = worker_identity
    with (
        caplog.at_level(logging.WARNING),
        api_client.websocket_connect(
            "/api/v1/workers/connect",
            headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"},
        ) as websocket,
    ):
        websocket.send_text(_registration(worker_id))
        websocket.receive_json()
        soon = _age_lease(migrated_engine, worker_id)
        for reported in (usage, usage):
            websocket.send_text(
                _envelope(
                    worker_id,
                    "worker.heartbeat",
                    {
                        "status": "BUSY",
                        "free_concurrency": 1,
                        "resource_usage": reported,
                    },
                )
            )
        _wait_for_renewal(migrated_engine, worker_id, soon)
        # Handled in order, so the second heartbeat has been applied by then too.
        websocket.send_text(_envelope(worker_id, "worker.nonsense", {}))
        assert websocket.receive()["type"] == "websocket.close"

    with Session(migrated_engine) as session:
        worker = session.get_one(Worker, worker_id)
        assert worker.resource_usage == stored
    records = [r for r in caplog.records if "CPU or memory" in r.message]
    assert len(records) == 1, "said once for a connection, not at every heartbeat"
    assert str(worker_id) in records[0].message
    assert "secret-text" not in caplog.text


def test_registering_forgets_the_last_reading(
    api_client: TestClient,
    worker_identity: tuple[UUID, UUID],
    migrated_engine: Engine,
) -> None:
    """It may be from long before, and the next one comes with the first heartbeat."""
    _, worker_id = worker_identity
    with Session(migrated_engine) as session:
        session.get_one(Worker, worker_id).resource_usage = {"cpu": 1.0, "memory": 1.0}
        session.commit()

    with api_client.websocket_connect(
        "/api/v1/workers/connect",
        headers={"Authorization": f"Worker {WORKER_CREDENTIAL}"},
    ) as websocket:
        websocket.send_text(_registration(worker_id))
        websocket.receive_json()
        with Session(migrated_engine) as session:
            assert session.get_one(Worker, worker_id).resource_usage == {}


# ---------------------------------------------------------------- ranking


def _view(usage: Any, *, limit: int = 4, active: int = 0, **extra: Any) -> WorkerView:
    worker = Worker(
        id=uuid4(),
        tenant_id=TENANT,
        name="worker",
        platform="linux",
        environment="docker",
        status="ONLINE",
        max_concurrency=limit,
        capabilities=full_capabilities(),
        resource_capacity={},
        resource_usage=usage,
        connection_id=uuid4(),
        **extra,
    )
    return view_of(worker, active=active, lease_valid=True, pool=None)


def _ranked(*workers: WorkerView) -> list[UUID]:
    requirements = parse_requirements({})
    assert requirements is not None
    needs = JobNeeds(
        tenant_id=TENANT,
        workflow=("demo_extraction", "1.0.0"),
        browser="chromium",
        mode="headless",
        session_mode="ephemeral",
        requirements=requirements,
    )
    return [worker.id for worker in match_workers(needs, workers).ranked]


def test_a_less_loaded_worker_is_preferred() -> None:
    busy = _view({"cpu": 0.9, "memory": 0.9})
    half = _view({"cpu": 0.5, "memory": 0.5})
    idle = _view({"cpu": 0.1, "memory": 0.1})

    assert _ranked(busy, half, idle) == [idle.id, half.id, busy.id]


def test_slots_weigh_more_than_memory_and_memory_more_than_cpu() -> None:
    slots = _view({"cpu": 1, "memory": 1}, active=0)
    memory = _view({"cpu": 1, "memory": 0}, active=3)  # a quarter of its slots free
    cpu = _view({"cpu": 0, "memory": 1}, active=3)

    # 0.4375; 0.4375 / 4 + 0.3125 = 0.421875; 0.4375 / 4 + 0.25 = 0.359375
    assert _ranked(cpu, memory, slots) == [slots.id, memory.id, cpu.id]


@pytest.mark.parametrize("unread", [{}, None, {"cpu": "x", "memory": 9}, ["x"]])
def test_a_worker_without_a_reading_counts_as_half_loaded(unread: Any) -> None:
    lighter = _view({"cpu": 0.4, "memory": 0.4})
    unknown = _view(unread)
    heavier = _view({"cpu": 0.6, "memory": 0.6})

    assert _ranked(heavier, unknown, lighter) == [lighter.id, unknown.id, heavier.id]


def test_a_fully_loaded_worker_is_still_used() -> None:
    full = _view({"cpu": 1.0, "memory": 1.0}, active=3)

    assert _ranked(full) == [full.id]


def test_almost_equal_loads_go_to_the_least_recently_assigned() -> None:
    """Idle workers never read exactly the same, and should usually take turns."""
    now = datetime.now(UTC)
    recent = _view({"cpu": 0.01, "memory": 0.31}, last_assigned_at=now)
    older = _view(
        {"cpu": 0.03, "memory": 0.33}, last_assigned_at=now - timedelta(hours=1)
    )

    assert _ranked(recent, older) == [older.id, recent.id]


def test_similar_loads_astride_a_rounding_edge_do_not_tie() -> None:
    """A known limit of rounding to tenths: the lighter one wins, however recent."""
    now = datetime.now(UTC)
    recent = _view({"cpu": 0.01, "memory": 0.34}, last_assigned_at=now)
    older = _view(
        {"cpu": 0.01, "memory": 0.36}, last_assigned_at=now - timedelta(hours=1)
    )

    assert _ranked(recent, older) == [recent.id, older.id]


@pytest.mark.parametrize(
    ("limit", "jobs", "expected"),
    [
        # Half the load is worth 0.28125, and a slot 0.4375 divided by the limit.
        (2, 2, (2, 0)),
        (2, 3, (2, 1)),
        (4, 4, (3, 1)),
        (100, 64, (64, 0)),
        (100, 80, (72, 8)),
    ],
)
def test_jobs_placed_in_one_pass_move_on_as_slots_fill(
    limit: int, jobs: int, expected: tuple[int, int]
) -> None:
    """The reading stays the same for the whole pass; only the slots change."""
    workers = [
        _view({"cpu": 0.0, "memory": 0.0}, limit=limit),
        _view({"cpu": 0.5, "memory": 0.5}, limit=limit),
    ]
    for _ in range(jobs):
        best = _ranked(*workers)[0]
        workers = [
            replace(w, active=w.active + 1) if w.id == best else w for w in workers
        ]

    assert tuple(worker.active for worker in workers) == expected


def test_the_scheduler_places_a_job_by_the_stored_reading(
    migrated_engine: Engine,
) -> None:
    factory = create_session_factory(migrated_engine)
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        # The tie rule alone would choose the loaded one: it was never assigned a job.
        loaded = make_worker(session, tenant)
        loaded.resource_usage = {"cpu": 0.9, "memory": 0.9}
        idle = make_worker(session, tenant, last_assigned_at=datetime.now(UTC))
        idle.resource_usage = {"cpu": 0.1, "memory": 0.1}
        idle_id, job_id = idle.id, make_job(session, tenant, workflow).id

    assert run_dispatch_pass(factory) == 1
    with factory() as session:
        assert session.get_one(Job, job_id).assigned_worker_id == idle_id
