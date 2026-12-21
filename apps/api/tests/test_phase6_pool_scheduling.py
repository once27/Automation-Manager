# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 6 slice 4b, stage 2: pools, labels and regions decide placement (ADR-0008)."""

import hashlib
import threading
from typing import Any
from uuid import UUID

import pytest
from browserfleet_api import workflow_locks
from browserfleet_api.db.models import (
    Job,
    JobAttempt,
    Tenant,
    Worker,
    WorkerCredential,
    WorkerPool,
    Workflow,
)
from browserfleet_api.scheduler import dispatch as scheduler_dispatch
from browserfleet_api.scheduler.dispatch import Outcome
from browserfleet_api.scheduler.eligibility import (
    NO_COMPATIBLE_WORKER,
    NO_FREE_CAPACITY,
    WORKFLOW_NOT_ADVERTISED,
)
from browserfleet_api.workers.protocol import HeartbeatPayload
from browserfleet_api.workers.service import WorkerPrincipal, record_heartbeat
from fastapi.testclient import TestClient
from scheduling_support import (
    assign,
    full_capabilities,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    run_dispatch_pass,
)
from sqlalchemy import Engine, delete, func, select, text, update
from sqlalchemy.orm import Session, sessionmaker
from test_phase5_scheduler import (  # noqa: F401  (fixtures)
    AUTH,
    _api_with_workflow,
    _attempts,
    _job,
    _submission,
    client,
    factory,
    migrated_engine,
)
from test_phase6_fleet import _after_the_scan, _paused_placements

Factory = sessionmaker[Session]
POOL_LIMIT_REACHED = "POOL_LIMIT_REACHED"


class Fleet:
    """One tenant with named pools, workers and one workflow."""

    def __init__(self, factory: Factory, *, tenant_limit: int | None = None) -> None:
        self.factory = factory
        with factory.begin() as session:
            tenant = make_tenant(session)
            tenant.max_concurrent_jobs = tenant_limit
            _, workflow = make_workflow(session, tenant)
            self.tenant_id, self.workflow_id = tenant.id, workflow.id
        self.pools: dict[str, UUID] = {}
        self.workers: dict[str, UUID] = {}

    def pool(self, name: str, limit: int = 100, **labels: str) -> UUID:
        with self.factory.begin() as session:
            pool = WorkerPool(
                tenant_id=self.tenant_id,
                name=name,
                max_concurrency=limit,
                labels=labels,
            )
            session.add(pool)
            session.flush()
            self.pools[name] = pool.id
        return self.pools[name]

    def worker(
        self,
        name: str,
        pool: str | None = None,
        *,
        region: str | None = None,
        **values: Any,
    ) -> UUID:
        with self.factory.begin() as session:
            tenant = session.get_one(Tenant, self.tenant_id)
            values.setdefault("max_concurrency", 10)
            worker = make_worker(session, tenant, name=name, **values)
            worker.pool_id = None if pool is None else self.pools[pool]
            worker.region = region
            self.workers[name] = worker.id
        return self.workers[name]

    def jobs(self, count: int = 1, **requirements: Any) -> list[UUID]:
        with self.factory.begin() as session:
            tenant = session.get_one(Tenant, self.tenant_id)
            workflow = session.get_one(Workflow, self.workflow_id)
            return [
                make_job(session, tenant, workflow, requirements=requirements).id
                for _ in range(count)
            ]

    def placed_on(self, job_id: UUID) -> str | None:
        worker_id = _job(self.factory, job_id).assigned_worker_id
        return next((n for n, i in self.workers.items() if i == worker_id), None)

    def reasons(self, job_ids: list[UUID]) -> list[str | None]:
        return [_job(self.factory, job_id).scheduling_reason for job_id in job_ids]

    def active(self, pool: str) -> int:
        with self.factory() as session:
            return session.scalar(
                select(func.count())
                .select_from(JobAttempt)
                .join(Worker, Worker.id == JobAttempt.worker_id)
                .where(
                    Worker.pool_id == self.pools[pool],
                    JobAttempt.status == "DISPATCHED",
                )
            ) or 0

    def move(self, worker: str, pool: str | None) -> None:
        with self.factory.begin() as session:
            session.execute(
                update(Worker)
                .where(Worker.id == self.workers[worker])
                .values(pool_id=None if pool is None else self.pools[pool])
            )

    def edit(self, pool: str, **values: Any) -> None:
        with self.factory.begin() as session:
            session.execute(
                update(WorkerPool)
                .where(WorkerPool.id == self.pools[pool])
                .values(**values)
            )


def _pool_lock_waiters(engine: Engine) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text(
                    "SELECT count(*) FROM pg_locks l JOIN pg_database d "
                    "ON d.oid = l.database WHERE l.locktype = 'advisory' "
                    "AND NOT l.granted AND l.classid = :namespace "
                    "AND d.datname = current_database()"
                ),
                {"namespace": workflow_locks.POOL_LOCK_NAMESPACE},
            ).scalar_one()
        )


def _wait_until_pool_blocked(engine: Engine) -> None:
    pause = threading.Event()
    for _ in range(500):
        if _pool_lock_waiters(engine):
            return
        pause.wait(0.02)
    raise AssertionError("nothing is waiting for the pool lock")


def _hold_pool_lock(session: Session, pool_id: UUID) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:key))"),
        {"namespace": workflow_locks.POOL_LOCK_NAMESPACE, "key": str(pool_id)},
    )


# ------------------------------------------------------------------------- matching


def test_job_runs_only_in_its_pool(factory: Factory) -> None:
    fleet = Fleet(factory)
    fleet.pool("blue")
    fleet.pool("green")
    fleet.worker("none")
    fleet.worker("blue-1", "blue")
    fleet.worker("green-1", "green")
    jobs = fleet.jobs(4, worker_pool="green")

    assert run_dispatch_pass(factory) == 4

    assert [fleet.placed_on(job) for job in jobs] == ["green-1"] * 4


@pytest.mark.parametrize(
    "requirements",
    [
        {"worker_pool": "green"},
        {"worker_pool": "BLUE"},
        {"pool_labels": {"tier": "silver"}},
        {"pool_labels": {"tier": "gold", "gpu": "yes"}},
        # Both must hold: blue has no such label, though another pool does.
        {"worker_pool": "blue", "pool_labels": {"tier": "bronze"}},
        {"regions": ["eu-central"]},
        {"regions": ["EU-WEST"]},
    ],
)
def test_a_job_waits_for_a_worker_of_its_pool_and_region(
    factory: Factory, requirements: dict[str, Any]
) -> None:
    fleet = Fleet(factory)
    fleet.pool("blue", tier="gold")
    fleet.pool("green", tier="bronze")  # no worker
    fleet.worker("plain")
    fleet.worker("blue-1", "blue", region="eu-west")
    jobs = fleet.jobs(1, **requirements)

    assert run_dispatch_pass(factory) == 0

    assert fleet.reasons(jobs) == [NO_COMPATIBLE_WORKER]


@pytest.mark.parametrize(
    ("requirements", "expected"),
    [
        ({"pool_labels": {"tier": "gold"}}, "blue-1"),
        ({"pool_labels": {"tier": "gold", "os": "linux"}}, "blue-1"),
        ({"worker_pool": "blue", "pool_labels": {"os": "linux"}}, "blue-1"),
        ({"regions": ["us", "eu-west"]}, "blue-1"),
        ({"regions": ["us-east"]}, "plain"),
    ],
)
def test_a_job_goes_to_the_worker_that_matches(
    factory: Factory, requirements: dict[str, Any], expected: str
) -> None:
    fleet = Fleet(factory)
    fleet.pool("blue", tier="gold", os="linux")
    fleet.pool("green", tier="bronze")
    fleet.worker("plain", region="us-east")
    fleet.worker("green-1", "green")
    fleet.worker("blue-1", "blue", region="eu-west")
    jobs = fleet.jobs(1, **requirements)

    assert run_dispatch_pass(factory) == 1

    assert fleet.placed_on(jobs[0]) == expected


def test_a_job_with_no_constraint_may_run_on_any_worker(factory: Factory) -> None:
    fleet = Fleet(factory)
    fleet.pool("blue")
    fleet.worker("blue-1", "blue")
    jobs = fleet.jobs(1) + fleet.jobs(1, pool_labels={}, regions=[])

    assert run_dispatch_pass(factory) == 2
    assert [fleet.placed_on(job) for job in jobs] == ["blue-1"] * 2


def test_jobs_spread_across_eligible_workers(factory: Factory) -> None:
    fleet = Fleet(factory)
    fleet.pool("blue")
    for name in ("a", "b", "c"):
        fleet.worker(name, "blue", max_concurrency=2)
    fleet.worker("outside")
    # Fewer jobs than slots, so that filling one worker first would show.
    jobs = fleet.jobs(3, worker_pool="blue")

    assert run_dispatch_pass(factory) == 3

    placed = sorted(str(fleet.placed_on(job)) for job in jobs)
    assert placed == ["a", "b", "c"]


def test_a_pool_of_another_tenant_with_the_same_name_is_not_used(
    factory: Factory,
) -> None:
    mine, other = Fleet(factory), Fleet(factory)
    mine.pool("blue")
    other.pool("blue")
    other.worker("theirs", "blue")
    mine.worker("plain")
    jobs = mine.jobs(1, worker_pool="blue")

    assert run_dispatch_pass(factory) == 0
    assert mine.reasons(jobs) == [NO_COMPATIBLE_WORKER]


# --------------------------------------------------------------------------- submit


@pytest.mark.parametrize(
    "requirements",
    [
        {"worker_pool": "linux-general"},
        {
            "worker_pool": "linux-general",
            "pool_labels": {"tier": "gold"},
            "regions": ["eu-west"],
        },
        {"pool_labels": {}, "regions": []},
    ],
)
def test_pool_and_region_requirements_are_accepted(
    factory: Factory, client: TestClient, requirements: dict[str, Any]
) -> None:
    _api_with_workflow(factory)
    with factory.begin() as session:
        _pool_for_the_api_tenant(session, "linux-general")

    response = client.post(
        "/api/v1/jobs", json=_submission(**requirements), headers=AUTH
    )

    assert response.status_code == 202, response.text


def _pool_for_the_api_tenant(session: Session, name: str) -> UUID:
    tenant_id = session.scalars(select(Tenant.id)).one()
    pool = WorkerPool(tenant_id=tenant_id, name=name, max_concurrency=1, labels={})
    session.add(pool)
    session.flush()
    return pool.id


@pytest.mark.parametrize(
    "requirements",
    [
        {"worker_pool": None},
        {"worker_pool": ""},
        {"worker_pool": 1},
        {"worker_pool": ["a"]},
        {"worker_pool": "a" * 121},
        {"worker_pool": "a\x00b"},
        {"pool_labels": ["tier"]},
        {"pool_labels": None},
        {"pool_labels": {"tier": 1}},
        {"pool_labels": {"a=b": "c"}},
        {"pool_labels": {"tier": "a\x00"}},
        {"pool_labels": {f"k{n}": "v" for n in range(51)}},
        {"regions": "eu"},
        {"regions": [""]},
        {"regions": [1]},
        {"regions": ["a" * 101]},
        {"regions": ["a\x00"]},
        {"regions": [f"r{n}" for n in range(51)]},
    ],
)
def test_malformed_pool_and_region_requirements_are_refused(
    factory: Factory, client: TestClient, requirements: dict[str, Any]
) -> None:
    _api_with_workflow(factory)

    response = client.post(
        "/api/v1/jobs", json=_submission(**requirements), headers=AUTH
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.parametrize("owner", ["nobody", "another tenant"])
def test_an_unknown_pool_is_refused(
    factory: Factory, client: TestClient, owner: str
) -> None:
    _api_with_workflow(factory)
    name = "very-secret-pool-name"
    if owner == "another tenant":
        Fleet(factory).pool(name)

    response = client.post(
        "/api/v1/jobs", json=_submission(worker_pool=name), headers=AUTH
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "UNKNOWN_WORKER_POOL"
    assert name not in response.text
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == 0


def test_a_replay_is_not_refused_when_the_pool_is_gone(
    factory: Factory, client: TestClient
) -> None:
    """No route deletes a pool; a replay must not depend on that."""
    _api_with_workflow(factory)
    with factory.begin() as session:
        pool_id = _pool_for_the_api_tenant(session, "linux-general")
    headers = {**AUTH, "Idempotency-Key": "once"}
    body = _submission(worker_pool="linux-general")
    first = client.post("/api/v1/jobs", json=body, headers=headers)
    assert first.status_code == 202, first.text
    with factory.begin() as session:
        session.execute(delete(WorkerPool).where(WorkerPool.id == pool_id))

    replay = client.post("/api/v1/jobs", json=body, headers=headers)

    assert replay.status_code == 202, replay.text
    assert replay.json() == first.json()


# ----------------------------------------------------------------------- pool limit


def test_a_full_pool_sends_the_job_elsewhere(factory: Factory) -> None:
    """A job naming no pool: the limit still counts, and others still take it."""
    fleet = Fleet(factory)
    fleet.pool("blue", limit=1)
    fleet.pool("green", limit=1)
    fleet.worker("blue-1", "blue")
    fleet.worker("blue-2", "blue")
    fleet.worker("green-1", "green")
    fleet.worker("plain", last_assigned_at=None, max_concurrency=2)
    jobs = fleet.jobs(5)

    assert run_dispatch_pass(factory) == 4

    assert (fleet.active("blue"), fleet.active("green")) == (1, 1)
    assert fleet.reasons(jobs).count(POOL_LIMIT_REACHED) == 1


@pytest.mark.parametrize("named", [True, False])
def test_a_job_that_only_full_pools_could_take_says_so(
    factory: Factory, named: bool
) -> None:
    fleet = Fleet(factory)
    fleet.pool("blue", limit=2)
    fleet.worker("blue-1", "blue")
    fleet.worker("blue-2", "blue")
    jobs = fleet.jobs(5, **({"worker_pool": "blue"} if named else {}))

    assert run_dispatch_pass(factory) == 2
    assert run_dispatch_pass(factory) == 0

    assert fleet.active("blue") == 2
    assert fleet.reasons(jobs).count(POOL_LIMIT_REACHED) == 3


@pytest.mark.parametrize(
    ("worker", "tenant_limit", "reason"),
    [
        ({"capabilities": full_capabilities([("x", "1.0.0")])}, None, WORKFLOW_NOT_ADVERTISED),
        ({"max_concurrency": 1}, None, NO_FREE_CAPACITY),
        ({}, 1, POOL_LIMIT_REACHED),
    ],
    ids=["workflow first", "capacity first", "before the tenant limit"],
)
def test_pool_limit_is_reported_only_if_a_worker_would_take_the_job(
    factory: Factory,
    worker: dict[str, Any],
    tenant_limit: int | None,
    reason: str,
) -> None:
    fleet = Fleet(factory, tenant_limit=tenant_limit)
    fleet.pool("blue", limit=1)
    holder = fleet.worker("holder", "blue", max_concurrency=1)
    [first] = fleet.jobs(1)
    assert assign(factory, first, holder) is Outcome.PLACED
    if worker.get("max_concurrency") != 1:
        with factory.begin() as session:
            session.execute(
                update(Worker).where(Worker.id == holder).values(status="DRAINING")
            )
        fleet.worker("other", "blue", **worker)
    jobs = fleet.jobs(1)

    assert run_dispatch_pass(factory) == 0

    assert fleet.reasons(jobs) == [reason]


@pytest.mark.parametrize("status", ["DRAINING", "OFFLINE", "DISABLED"])
def test_jobs_of_workers_that_take_no_more_still_count(
    factory: Factory, status: str
) -> None:
    fleet = Fleet(factory)
    fleet.pool("blue", limit=1)
    busy = fleet.worker("busy", "blue")
    [first] = fleet.jobs(1)
    assert assign(factory, first, busy) is Outcome.PLACED
    with factory.begin() as session:
        session.execute(update(Worker).where(Worker.id == busy).values(status=status))
    fleet.worker("idle", "blue")
    jobs = fleet.jobs(1)

    assert run_dispatch_pass(factory) == 0
    assert fleet.reasons(jobs) == [POOL_LIMIT_REACHED]


def _placements_tried(monkeypatch: pytest.MonkeyPatch) -> list[UUID]:
    tried: list[UUID] = []
    real = scheduler_dispatch.attempt_placement

    def counting(*args: Any) -> Outcome:
        tried.append(args[3])
        return real(*args)

    monkeypatch.setattr(scheduler_dispatch, "attempt_placement", counting)
    return tried


def test_a_pool_filled_by_the_pass_is_not_locked_again(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = Fleet(factory)
    fleet.pool("blue", limit=2)
    fleet.worker("blue-1", "blue")
    fleet.worker("blue-2", "blue")
    fleet.jobs(5)
    tried = _placements_tried(monkeypatch)

    assert run_dispatch_pass(factory) == 2

    assert len(tried) == 2


def test_a_pool_found_full_under_the_lock_is_not_tried_through_its_other_workers(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = Fleet(factory)
    fleet.pool("blue", limit=5)
    first_id = fleet.worker("blue-1", "blue")
    fleet.worker("blue-2", "blue")
    [held] = fleet.jobs(1)
    assert assign(factory, held, first_id) is Outcome.PLACED
    jobs = fleet.jobs(3)
    real_load = scheduler_dispatch._load_workers

    def load(session: Session) -> Any:
        views = real_load(session)
        fleet.edit("blue", max_concurrency=1)  # lowered after the scan
        return views

    monkeypatch.setattr(scheduler_dispatch, "_load_workers", load)
    tried = _placements_tried(monkeypatch)

    assert run_dispatch_pass(factory) == 0

    assert len(tried) == 1
    assert fleet.reasons(jobs) == [POOL_LIMIT_REACHED] * 3


def test_pool_limit_changes_take_effect(factory: Factory) -> None:
    fleet = Fleet(factory)
    fleet.pool("blue", limit=3)
    fleet.worker("blue-1", "blue")
    fleet.jobs(5)
    assert run_dispatch_pass(factory) == 3

    fleet.edit("blue", max_concurrency=1)
    assert run_dispatch_pass(factory) == 0
    assert fleet.active("blue") == 3  # nothing is stopped

    fleet.edit("blue", max_concurrency=5)
    assert run_dispatch_pass(factory) == 2


@pytest.mark.parametrize("round_number", range(5))
def test_pool_limit_holds_under_two_schedulers(
    factory: Factory,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    round_number: int,
) -> None:
    """An unlimited tenant and two workers: only the pool lock is shared."""
    del round_number
    fleet = Fleet(factory)
    fleet.pool("blue", limit=2)
    one_id = fleet.worker("blue-1", "blue")
    two_id = fleet.worker("blue-2", "blue")
    jobs = fleet.jobs(3)
    assert assign(factory, jobs[0], one_id) is Outcome.PLACED
    holding, release = _paused_placements(monkeypatch)
    outcomes: dict[str, Outcome] = {}

    def place(job_id: UUID, worker_id: UUID) -> None:
        name = threading.current_thread().name
        outcomes[name] = assign(factory, job_id, worker_id)

    one = threading.Thread(target=place, args=(jobs[1], one_id), name="one")
    two = threading.Thread(target=place, args=(jobs[2], two_id), name="two")
    one.start()
    try:
        assert holding.wait(15)
        two.start()
        _wait_until_pool_blocked(migrated_engine)
        assert outcomes == {}
    finally:
        release.set()
        one.join(15)
        if two.ident is not None:
            two.join(15)

    assert outcomes == {"one": Outcome.PLACED, "two": Outcome.POOL_FULL}
    assert fleet.active("blue") == 2
    assert _attempts(factory, jobs[2]) == []


@pytest.mark.parametrize("round_number", range(10))
def test_whole_passes_side_by_side_keep_the_pool_cap(
    factory: Factory, round_number: int
) -> None:
    del round_number
    fleet = Fleet(factory)
    fleet.pool("blue", limit=1)
    fleet.pool("green", limit=2)
    for number in range(2):
        fleet.worker(f"blue-{number}", "blue")
        fleet.worker(f"green-{number}", "green")
    fleet.jobs(12)
    barrier = threading.Barrier(3)
    errors: list[BaseException] = []

    def schedule() -> None:
        try:
            barrier.wait(10)
            for _ in range(3):
                run_dispatch_pass(factory)
        except BaseException as error:  # noqa: BLE001  (reported by the test)
            errors.append(error)

    threads = [threading.Thread(target=schedule) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)

    assert errors == []
    assert (fleet.active("blue"), fleet.active("green")) == (1, 2)


def _placing_behind_a_held_pool_lock(
    factory: Factory,
    engine: Engine,
    pool_id: UUID,
    job_id: UUID,
    worker_id: UUID,
    meanwhile: Any,
) -> list[Outcome]:
    outcomes: list[Outcome] = []
    placer = threading.Thread(
        target=lambda: outcomes.append(assign(factory, job_id, worker_id))
    )
    with factory() as holder:
        _hold_pool_lock(holder, pool_id)
        placer.start()
        _wait_until_pool_blocked(engine)
        meanwhile()
        holder.rollback()
    placer.join(15)
    return outcomes


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"max_concurrency": 1}, Outcome.POOL_FULL),
        ({"labels": {"tier": "bronze"}}, Outcome.WORKER_UNFIT),
    ],
)
def test_a_pool_edited_during_the_wait_is_the_one_applied(
    factory: Factory,
    migrated_engine: Engine,
    change: dict[str, Any],
    expected: Outcome,
) -> None:
    fleet = Fleet(factory)
    pool_id = fleet.pool("blue", limit=5, tier="gold")
    worker_id = fleet.worker("blue-1", "blue")
    [first] = fleet.jobs(1)
    assert assign(factory, first, worker_id) is Outcome.PLACED
    [second] = fleet.jobs(1, pool_labels={"tier": "gold"})

    outcomes = _placing_behind_a_held_pool_lock(
        factory,
        migrated_engine,
        pool_id,
        second,
        worker_id,
        lambda: fleet.edit("blue", **change),
    )

    assert outcomes == [expected]


@pytest.mark.parametrize("target", [None, "green"])
def test_a_move_while_a_placement_waits_for_the_pool_lock(
    factory: Factory, migrated_engine: Engine, target: str | None
) -> None:
    """The worker row is not held yet, so the move commits and the placement sees it."""
    fleet = Fleet(factory)
    pool_id = fleet.pool("blue")
    fleet.pool("green")
    worker_id = fleet.worker("w", "blue")
    [job_id] = fleet.jobs(1)

    outcomes = _placing_behind_a_held_pool_lock(
        factory,
        migrated_engine,
        pool_id,
        job_id,
        worker_id,
        lambda: fleet.move("w", target),
    )

    assert outcomes == [Outcome.WORKER_UNFIT]
    assert _attempts(factory, job_id) == []


@pytest.mark.parametrize(
    ("start", "end"), [("blue", None), (None, "full"), ("blue", "full")]
)
def test_a_worker_moved_after_the_scan_is_not_used_on_the_old_answer(
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    start: str | None,
    end: str | None,
) -> None:
    fleet = Fleet(factory)
    fleet.pool("blue")
    fleet.pool("full", limit=1)
    holder = fleet.worker("holder", "full")
    [held] = fleet.jobs(1)
    assert assign(factory, held, holder) is Outcome.PLACED
    with factory.begin() as session:
        session.execute(
            update(Worker).where(Worker.id == holder).values(status="DRAINING")
        )
    fleet.worker("w", start)
    jobs = fleet.jobs(1, **({} if start is None else {"worker_pool": start}))
    _after_the_scan(
        factory,
        monkeypatch,
        w={"pool_id": None if end is None else fleet.pools[end]},
    )

    assert run_dispatch_pass(factory) == 0

    assert _attempts(factory, jobs[0]) == []
    assert fleet.active("full") == 1


def test_a_moved_worker_takes_the_next_job_under_its_new_pool(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet = Fleet(factory)
    fleet.pool("blue", limit=1)
    fleet.worker("w")
    jobs = fleet.jobs(3)
    _after_the_scan(factory, monkeypatch, w={"pool_id": fleet.pools["blue"]})

    assert run_dispatch_pass(factory) == 1

    assert fleet.active("blue") == 1
    # The three jobs tie on age, so which is which is not known.
    assert fleet.reasons(jobs).count(POOL_LIMIT_REACHED) == 1


def test_pool_lock_wait_does_not_block_heartbeats(
    factory: Factory, migrated_engine: Engine
) -> None:
    fleet = Fleet(factory)
    pool_id = fleet.pool("blue")
    worker_id = fleet.worker("w", "blue")
    [job_id] = fleet.jobs(1)
    with factory.begin() as session:
        connection_id = session.get_one(Worker, worker_id).connection_id
        credential = WorkerCredential(
            tenant_id=fleet.tenant_id,
            worker_id=worker_id,
            key_prefix="bfw_test_pl_cred",
            secret_hash=hashlib.sha256(b"bfw_test_pl_cred_0001").hexdigest(),
        )
        session.add(credential)
        session.flush()
        principal = WorkerPrincipal(
            tenant_id=fleet.tenant_id,
            worker_id=worker_id,
            credential_id=credential.id,
        )
    assert connection_id is not None
    beaten = threading.Event()

    def beat() -> None:
        record_heartbeat(
            factory,
            principal,
            connection_id,
            HeartbeatPayload(status="ONLINE", free_concurrency=1),
        )
        beaten.set()

    heartbeat = threading.Thread(target=beat)
    seen: list[tuple[bool, int]] = []

    def meanwhile() -> None:
        heartbeat.start()
        passed = beaten.wait(3)  # less than the 5 s a placement waits for a lock
        seen.append((passed, _pool_lock_waiters(migrated_engine)))

    outcomes = _placing_behind_a_held_pool_lock(
        factory, migrated_engine, pool_id, job_id, worker_id, meanwhile
    )
    heartbeat.join(15)

    assert seen == [(True, 1)]
    assert outcomes == [Outcome.PLACED]


def test_pool_lock_timeout_leaves_that_pool_and_uses_the_others(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One wait for the whole pool, not one per job or worker."""
    fleet = Fleet(factory)
    stuck = fleet.pool("stuck")
    fleet.worker("s1", "stuck")
    fleet.worker("s2", "stuck")
    fleet.worker("plain", max_concurrency=2)
    pinned = fleet.jobs(3, worker_pool="stuck")
    free = fleet.jobs(2)
    monkeypatch.setattr(scheduler_dispatch, "LOCK_TIMEOUT", "300ms")
    tried: list[UUID] = []
    real = scheduler_dispatch.attempt_placement

    def counting(*args: Any) -> Outcome:
        tried.append(args[3])
        return real(*args)

    monkeypatch.setattr(scheduler_dispatch, "attempt_placement", counting)

    with factory() as holder:
        _hold_pool_lock(holder, stuck)
        assert run_dispatch_pass(factory) == 2
        holder.rollback()

    assert len([w for w in tried if w != fleet.workers["plain"]]) == 1
    assert [fleet.placed_on(job) for job in free] == ["plain"] * 2
    assert fleet.reasons(pinned) == [None] * 3
    assert run_dispatch_pass(factory) == 3
