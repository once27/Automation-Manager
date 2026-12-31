# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 6 slice 4a: priority, fairness between tenants, tenant limits (ADR-0008)."""

import hashlib
import threading
import time
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from browserfleet_api import cli
from browserfleet_api.db.models import (
    Job,
    JobAttempt,
    Tenant,
    Worker,
    WorkerCredential,
    Workflow,
)
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.scheduler import dispatch as scheduler_dispatch
from browserfleet_api.scheduler.dispatch import CANDIDATE_LIMIT, Candidate, Outcome
from browserfleet_api.scheduler.eligibility import (
    NO_COMPATIBLE_WORKER,
    NO_FREE_CAPACITY,
    NO_WORKER_ONLINE,
    TENANT_LIMIT_REACHED,
    WORKFLOW_DISABLED,
    WORKFLOW_NOT_ADVERTISED,
)
from browserfleet_api.workers.protocol import HeartbeatPayload
from browserfleet_api.workers.service import WorkerPrincipal, record_heartbeat
from browserfleet_api.workflow_locks import TENANT_LOCK_NAMESPACE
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
from sqlalchemy import Engine, func, insert, select, text, update
from sqlalchemy.exc import OperationalError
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

Factory = sessionmaker[Session]


def _submit(client: TestClient, key: str | None = None, **body: Any) -> Any:
    headers = {**AUTH, **({"Idempotency-Key": key} if key else {})}
    return client.post("/api/v1/jobs", json={**_submission(), **body}, headers=headers)


def _limit(factory: Factory, tenant_id: UUID, limit: int | None) -> None:
    with factory.begin() as session:
        session.execute(
            update(Tenant)
            .where(Tenant.id == tenant_id)
            .values(max_concurrent_jobs=limit)
        )


def _fleet(
    factory: Factory, *, jobs: int, workers: int = 1, limit: int | None = None
) -> tuple[UUID, list[UUID], list[UUID]]:
    """A tenant with roomy workers: ``(tenant, workers, queued jobs oldest first)``."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        tenant.max_concurrent_jobs = limit
        _, workflow = make_workflow(session, tenant)
        made = [
            make_worker(session, tenant, max_concurrency=10).id for _ in range(workers)
        ]
        start = datetime.now(UTC) - timedelta(hours=1)
        queued: list[UUID] = []
        for number in range(jobs):
            job = make_job(session, tenant, workflow)
            job.created_at = start + timedelta(seconds=number)
            queued.append(job.id)
        return tenant.id, made, queued


def _backlog(
    session: Session, tenant: Tenant, workflow: Workflow, count: int, **values: Any
) -> None:
    session.execute(
        insert(Job),
        [
            {
                "id": uuid4(),
                "tenant_id": tenant.id,
                "workflow_id": workflow.id,
                "workflow_version": workflow.version,
                "input_payload": {"url": "https://example.com"},
                **values,
            }
            for _ in range(count)
        ],
    )


def _active(factory: Factory, tenant_id: UUID) -> int:
    with factory() as session:
        return session.scalar(
            select(func.count())
            .select_from(JobAttempt)
            .where(JobAttempt.tenant_id == tenant_id, JobAttempt.status == "DISPATCHED")
        ) or 0


def _waiting_for_tenant_lock(engine: Engine) -> int:
    """Sessions really blocked on a tenant's lock, not on a row or a family."""
    with engine.connect() as connection:
        return int(
            connection.execute(
                text(
                    "SELECT count(*) FROM pg_locks l JOIN pg_database d "
                    "ON d.oid = l.database WHERE l.locktype = 'advisory' "
                    "AND NOT l.granted AND l.classid = :namespace "
                    "AND d.datname = current_database()"
                ),
                {"namespace": TENANT_LOCK_NAMESPACE},
            ).scalar_one()
        )


def _wait_until_blocked(engine: Engine) -> None:
    deadline = time.monotonic() + 15
    while not _waiting_for_tenant_lock(engine):
        assert time.monotonic() < deadline, "nobody waits for the tenant lock"
        time.sleep(0.02)


def _hold_tenant_lock(session: Session, tenant_id: UUID) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:tenant))"),
        {"namespace": TENANT_LOCK_NAMESPACE, "tenant": str(tenant_id)},
    )


# ------------------------------------------------------------------------ submitting


@pytest.mark.parametrize("priority", [-100, 0, 100])
def test_submit_priority_bounds(
    factory: Factory, client: TestClient, priority: int
) -> None:
    _api_with_workflow(factory)

    accepted = _submit(client, priority=priority)

    assert accepted.status_code == 202, accepted.text
    detail = client.get(f"/api/v1/jobs/{accepted.json()['id']}", headers=AUTH).json()
    assert detail["priority"] == priority


def test_submit_without_a_priority_is_zero(
    factory: Factory, client: TestClient
) -> None:
    _api_with_workflow(factory)
    job_id = _submit(client).json()["id"]
    assert client.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()["priority"] == 0


@pytest.mark.parametrize(
    "priority", [-101, 101, 10**30, True, 7.0, 7.5, "7771", None, [7771]]
)
def test_submit_refuses_another_priority(
    factory: Factory, client: TestClient, priority: Any
) -> None:
    _api_with_workflow(factory)

    refused = _submit(client, priority=priority)

    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "7771" not in refused.text  # what was submitted is not echoed
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == 0


def test_the_same_key_with_another_priority_conflicts(
    factory: Factory, client: TestClient
) -> None:
    _api_with_workflow(factory)
    first = _submit(client, key="one", priority=5)

    assert _submit(client, key="one", priority=5).json()["id"] == first.json()["id"]
    for other in ({"priority": 6}, {}):
        conflict = _submit(client, key="one", **other)
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


# ----------------------------------------------------------- priority and fair order


def test_priority_orders_a_tenants_jobs(
    factory: Factory, client: TestClient
) -> None:
    """From the request to the placement: highest first, then oldest."""
    _api_with_workflow(factory)
    ids = [
        UUID(_submit(client, priority=priority).json()["id"])
        for priority in (-5, 0, 7, 7)
    ]
    with factory() as session:
        order = [c.job_id for c in scheduler_dispatch._load_candidates(session)]
    assert order == [ids[2], ids[3], ids[1], ids[0]]

    with factory.begin() as session:
        tenant = session.scalars(select(Tenant)).one()
        session.execute(update(Worker).values(status="OFFLINE"))
        make_worker(session, tenant, max_concurrency=1)
    assert run_dispatch_pass(factory) == 1
    assert _job(factory, ids[2]).status == "DISPATCHED"


def test_priority_does_not_cross_tenants(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two placements, two tenants: one each, whatever the first one's priority."""
    with factory.begin() as session:
        for priority, count in ((100, 3), (0, 1)):
            tenant = make_tenant(session)
            make_worker(session, tenant, max_concurrency=10)
            _, workflow = make_workflow(session, tenant)
            _backlog(session, tenant, workflow, count, priority=priority)
    monkeypatch.setattr(scheduler_dispatch, "PLACE_LIMIT", 2)

    assert run_dispatch_pass(factory) == 2

    with factory() as session:
        placed = session.execute(
            select(JobAttempt.tenant_id, func.count()).group_by(JobAttempt.tenant_id)
        ).all()
    assert [row[1] for row in placed] == [1, 1]


def test_a_tenant_with_fewer_running_jobs_goes_first(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    busy, _, _ = _fleet(factory, jobs=5)
    monkeypatch.setattr(scheduler_dispatch, "PLACE_LIMIT", 2)
    assert run_dispatch_pass(factory) == 2
    idle, _, _ = _fleet(factory, jobs=5)
    with factory.begin() as session:  # so that age alone would choose the busy tenant
        session.execute(
            update(Job).where(Job.tenant_id == idle).values(created_at=func.now())
        )

    assert run_dispatch_pass(factory) == 2

    assert (_active(factory, busy), _active(factory, idle)) == (2, 2)


def test_a_large_backlog_does_not_starve_another_tenant(factory: Factory) -> None:
    """More jobs than a pass reads, all ahead by priority and age, none placeable."""
    with factory.begin() as session:
        crowd = make_tenant(session)
        _, workflow = make_workflow(session, crowd)
        _backlog(
            session,
            crowd,
            workflow,
            CANDIDATE_LIMIT + 100,
            priority=100,
            created_at=datetime.now(UTC) - timedelta(days=1),
        )
    _, _, [job_id] = _fleet(factory, jobs=1)

    assert run_dispatch_pass(factory) == 1

    assert _job(factory, job_id).status == "DISPATCHED"


def _reasons(factory: Factory) -> dict[str | None, int]:
    with factory() as session:
        rows = session.execute(
            select(Job.scheduling_reason, func.count())
            .where(Job.status == "QUEUED")
            .group_by(Job.scheduling_reason)
        ).all()
    return {row[0]: row[1] for row in rows}


WINDOWS = {"platforms": ["windows"]}
TAGGED = {"workflow_tags": ["gpu"]}


def test_jobs_no_worker_can_run_do_not_hide_their_tenants_other_jobs(
    factory: Factory,
) -> None:
    """More of them than a pass reads, all ahead by priority and age."""
    tenant_id, _, [job_id] = _fleet(factory, jobs=1)
    with factory.begin() as session:
        _backlog(
            session,
            session.get_one(Tenant, tenant_id),
            session.scalars(select(Workflow)).one(),
            CANDIDATE_LIMIT + 100,
            requirements=WINDOWS,
            priority=100,
            created_at=datetime.now(UTC) - timedelta(days=1),
        )

    assert run_dispatch_pass(factory) == 1

    assert _job(factory, job_id).status == "DISPATCHED"
    # They stay queued, and also the ones deeper than a pass reads say why.
    assert _reasons(factory) == {NO_COMPATIBLE_WORKER: CANDIDATE_LIMIT + 100}


def test_jobs_no_worker_can_run_say_why_even_when_no_worker_is_free(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dashboard counts them by that reason, also those deeper than a read."""
    monkeypatch.setattr(scheduler_dispatch, "CANDIDATE_LIMIT", 5)
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        make_worker(session, tenant, status="OFFLINE")
        _backlog(session, tenant, workflow, 12)

    for _ in range(3):  # reasons are written some at a time
        assert run_dispatch_pass(factory) == 0

    assert _reasons(factory) == {NO_WORKER_ONLINE: 12}


def test_reasons_that_no_longer_hold_are_cleared_also_deeper_than_a_read(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dashboard says "no worker can run" for as long as such a reason stays."""
    monkeypatch.setattr(scheduler_dispatch, "CANDIDATE_LIMIT", 5)
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        _backlog(session, tenant, workflow, 17)
    state = scheduler_dispatch.DispatchState()
    for _ in range(5):
        assert run_dispatch_pass(factory, state) == 0
    assert _reasons(factory) == {NO_WORKER_ONLINE: 17}

    with factory.begin() as session:
        make_worker(session, session.scalars(select(Tenant)).one())
    for _ in range(6):
        run_dispatch_pass(factory, state)

    left = _reasons(factory)
    assert set(left) <= {None, NO_FREE_CAPACITY}, left
    assert sum(left.values()) == 15  # the worker has two slots
    assert state.clearing is None  # done: later passes do not scan for it


def test_workflow_disabled_is_cleared_deeper_than_a_read_once_enabled(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler_dispatch, "CANDIDATE_LIMIT", 5)
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        make_worker(session, tenant)
        workflow.enabled = False
        _backlog(session, tenant, workflow, 17)
    state = scheduler_dispatch.DispatchState()
    for _ in range(5):
        assert run_dispatch_pass(factory, state) == 0
    assert _reasons(factory) == {WORKFLOW_DISABLED: 17}

    with factory.begin() as session:
        session.scalars(select(Workflow)).one().enabled = True
    for _ in range(6):
        run_dispatch_pass(factory, state)

    left = _reasons(factory)
    assert set(left) <= {None, NO_FREE_CAPACITY}, left
    assert state.clearing is None


def test_a_pass_stops_reading_when_the_kinds_do_not_end(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler_dispatch, "CANDIDATE_LIMIT", 2)
    monkeypatch.setattr(scheduler_dispatch, "MAX_READS", 3)
    tenant_id, _, [job_id] = _fleet(factory, jobs=1)
    with factory.begin() as session:
        tenant = session.get_one(Tenant, tenant_id)
        workflow = session.scalars(select(Workflow)).one()
        for number in range(10):
            needs = {"min_memory_mb": 100_000 + number}
            make_job(session, tenant, workflow, requirements=needs, priority=1)
    real = scheduler_dispatch._load_candidates
    reads: list[int] = []

    def counting(*args: Any) -> list[Candidate]:
        reads.append(1)
        return real(*args)

    monkeypatch.setattr(scheduler_dispatch, "_load_candidates", counting)

    assert run_dispatch_pass(factory) == 0

    assert len(reads) == 3
    assert _job(factory, job_id).status == "QUEUED"


def test_looking_past_keeps_priority_order_and_takes_back_what_can_run(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Several kinds of job that cannot go, each more than a read, and a busy worker's."""
    monkeypatch.setattr(scheduler_dispatch, "CANDIDATE_LIMIT", 5)
    monkeypatch.setattr(scheduler_dispatch, "PLACE_LIMIT", 1)
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        make_worker(session, tenant, max_concurrency=10)
        full = make_worker(session, tenant, platform="windows", max_concurrency=1)
        held = make_job(session, tenant, workflow, requirements=WINDOWS).id
        full_id = full.id
    assert assign(factory, held, full_id) is Outcome.PLACED
    with factory.begin() as session:
        tenant = session.scalars(select(Tenant)).one()
        workflow = session.scalars(select(Workflow)).one()
        _backlog(session, tenant, workflow, 12, requirements=WINDOWS, priority=9)
        _backlog(session, tenant, workflow, 12, requirements=TAGGED, priority=8)
        low = make_job(session, tenant, workflow, priority=1).id
        high = make_job(session, tenant, workflow, priority=2).id
    state = scheduler_dispatch.DispatchState()

    assert run_dispatch_pass(factory, state) == 1
    assert _job(factory, high).status == "DISPATCHED"
    assert _job(factory, low).status == "QUEUED"
    assert set(_reasons(factory)) >= {NO_FREE_CAPACITY, NO_COMPATIBLE_WORKER}

    # A worker for the tagged jobs arrives: they go before the older low priority one.
    with factory.begin() as session:
        make_worker(
            session,
            session.scalars(select(Tenant)).one(),
            capabilities=full_capabilities(workflow_tags=["gpu"]),
        )
    assert run_dispatch_pass(factory, state) == 1
    assert _job(factory, low).status == "QUEUED"
    with factory() as session:
        placed = session.scalars(
            select(Job.priority).where(Job.status == "DISPATCHED")
        ).all()
    assert sorted(placed) == [0, 2, 8]


def test_more_tenants_with_unrunnable_jobs_than_a_pass_reads(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler_dispatch, "CANDIDATE_LIMIT", 3)
    with factory.begin() as session:
        for _ in range(8):
            tenant = make_tenant(session)
            _, workflow = make_workflow(session, tenant)
            make_worker(session, tenant)
            _backlog(
                session,
                tenant,
                workflow,
                1,
                requirements=WINDOWS,
                created_at=datetime.now(UTC) - timedelta(days=1),
            )
    _, _, [job_id] = _fleet(factory, jobs=1)

    assert run_dispatch_pass(factory) == 1

    assert _job(factory, job_id).status == "DISPATCHED"
    assert run_dispatch_pass(factory) == 0  # reasons are written some at a time
    assert _reasons(factory) == {NO_COMPATIBLE_WORKER: 8}


def test_stalled_tenants_do_not_cap_the_running_jobs_of_another(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every pass looks at some jobs of each tenant, however many it already runs.

    Twenty tenants keep more jobs waiting than their part of the scan, and stay at
    none or one running. The other one must still fill its worker.
    """
    for _ in range(10):
        full, _, _ = _fleet(factory, jobs=13, limit=1)
        assert run_dispatch_pass(factory) == 1
        assert _active(factory, full) == 1
    with factory.begin() as session:
        for _ in range(10):  # no worker
            tenant = make_tenant(session)
            _, workflow = make_workflow(session, tenant)
            _backlog(session, tenant, workflow, 12)
        healthy = make_tenant(session)
        healthy_id = healthy.id
        make_worker(session, healthy, max_concurrency=30)
        _, workflow = make_workflow(session, healthy)
        _backlog(session, healthy, workflow, 30)
    monkeypatch.setattr(scheduler_dispatch, "CANDIDATE_LIMIT", 100)

    running = [0]
    while running[-1] < 30 and len(running) <= 10:
        run_dispatch_pass(factory)
        running.append(_active(factory, healthy_id))

    # A hundred jobs looked at, 21 tenants: at least four of each, every pass.
    assert running[-1] == 30, running
    assert all(b - a >= 4 for a, b in pairwise(running[:-1]))


@pytest.mark.parametrize("limit", [3, 8, 20, 1000])
def test_the_order_is_the_same_however_the_queues_are_cut(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """Against the rule worked out in Python, with more and fewer jobs than a cut.

    Which jobs: by place in the tenant's own queue, whatever the tenant runs. In what
    order: by that place plus what the tenant runs. Ties go to the older job.
    """
    sizes = (1, 2, 3, 4, 9, 15)
    for active, size in enumerate(sizes):
        with factory.begin() as session:
            tenant = make_tenant(session)
            worker = make_worker(session, tenant, max_concurrency=10)
            _, workflow = make_workflow(session, tenant)
            held = [make_job(session, tenant, workflow).id for _ in range(active % 4)]
            worker_id = worker.id
        for job_id in held:
            assert assign(factory, job_id, worker_id) is Outcome.PLACED
        with factory.begin() as session:
            tenant = session.get_one(Tenant, tenant.id)
            workflow = session.get_one(Workflow, workflow.id)
            for number in range(size):
                make_job(session, tenant, workflow, priority=number * 7 % 5)
    with factory() as session:
        queues: list[tuple[int, datetime, UUID, int]] = []
        for tenant in session.scalars(select(Tenant)):
            queued = session.scalars(
                select(Job)
                .where(Job.tenant_id == tenant.id, Job.status == "QUEUED")
                .order_by(Job.priority.desc(), Job.created_at, Job.id)
            )
            busy = _active(factory, tenant.id)
            queues += [
                (place, job.created_at, job.id, busy)
                for place, job in enumerate(queued, 1)
            ]
        assert len(queues) == sum(sizes)
        examined = sorted(queues)[:limit]
        turns = sorted(
            (busy + place, created, job_id) for place, created, job_id, busy in examined
        )
        expected = [job_id for _, _, job_id in turns]
        monkeypatch.setattr(scheduler_dispatch, "CANDIDATE_LIMIT", limit)
        for first_cut in (1, 3, 1000):
            monkeypatch.setattr(scheduler_dispatch, "FIRST_CUT", first_cut)
            found = scheduler_dispatch._load_candidates(session)
            assert [candidate.job_id for candidate in found] == expected


def test_jobs_that_cannot_go_now_take_no_place_in_the_scan(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not due, past the deadline or disabled: skipped before a tenant's share is cut."""
    tenant_id, _, [job_id] = _fleet(factory, jobs=1)
    with factory.begin() as session:
        tenant = session.get_one(Tenant, tenant_id)
        workflow = session.scalars(select(Workflow)).one()
        _, disabled = make_workflow(session, tenant, name="switched_off")
        disabled.enabled = False
        session.flush()
        hour = timedelta(hours=1)
        now = datetime.now(UTC)
        _backlog(session, tenant, workflow, 2, priority=9, available_at=now + hour)
        _backlog(session, tenant, workflow, 2, priority=9, deadline_at=now - hour)
        _backlog(session, tenant, disabled, 2, priority=9)
    monkeypatch.setattr(scheduler_dispatch, "CANDIDATE_LIMIT", 1)

    with factory() as session:
        found = scheduler_dispatch._load_candidates(session)

    assert [candidate.job_id for candidate in found] == [job_id]


# ------------------------------------------------------------------- the tenant limit


def test_a_pass_stops_at_the_tenant_limit_and_says_why(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant_id, _, jobs = _fleet(factory, jobs=5, workers=2, limit=2)
    tried: list[UUID] = []
    real = scheduler_dispatch.attempt_placement

    def counting(*args: Any) -> Outcome:
        tried.append(args[1].job_id)
        return real(*args)

    monkeypatch.setattr(scheduler_dispatch, "attempt_placement", counting)

    assert run_dispatch_pass(factory) == 2
    assert run_dispatch_pass(factory) == 0

    assert _active(factory, tenant_id) == 2
    assert tried == jobs[:2]  # no locks for the jobs the limit keeps back
    assert [_job(factory, j).scheduling_reason for j in jobs] == [None, None] + [
        TENANT_LIMIT_REACHED
    ] * 3


def test_a_worker_reason_is_shown_before_the_tenant_limit(factory: Factory) -> None:
    _, [worker_id], jobs = _fleet(factory, jobs=2, limit=1)
    assert run_dispatch_pass(factory) == 1
    for change, reason in (
        ({"max_concurrency": 1}, NO_FREE_CAPACITY),
        ({"status": "OFFLINE"}, NO_WORKER_ONLINE),
    ):
        with factory.begin() as session:
            session.execute(
                update(Worker).where(Worker.id == worker_id).values(**change)
            )
        assert run_dispatch_pass(factory) == 0
        assert _job(factory, jobs[1]).scheduling_reason == reason


def test_tenant_limit_changes_take_effect(factory: Factory) -> None:
    tenant_id, _, jobs = _fleet(factory, jobs=8)
    with factory.begin() as session:
        for job_id in jobs[4:]:
            session.get_one(Job, job_id).available_at = func.now() + timedelta(hours=1)
    assert run_dispatch_pass(factory) == 4  # empty: no limit
    with factory.begin() as session:
        session.execute(update(Job).values(available_at=None))

    _limit(factory, tenant_id, 2)  # lowered below what runs: nothing is stopped
    assert run_dispatch_pass(factory) == 0
    assert [_job(factory, j).status for j in jobs[:4]] == ["DISPATCHED"] * 4

    _limit(factory, tenant_id, 5)
    assert run_dispatch_pass(factory) == 1

    with factory.begin() as session:  # one run ends, another one's lease runs out
        ended, silent = session.scalars(
            select(JobAttempt).where(JobAttempt.job_id.in_(jobs[:2]))
        )
        ended.status = "SUCCEEDED"
        silent.lease_expires_at = func.now() - timedelta(seconds=1)
    assert run_dispatch_pass(factory) == 2

    _limit(factory, tenant_id, None)
    assert run_dispatch_pass(factory) == 1
    assert all(_job(factory, j).status == "DISPATCHED" for j in jobs)
    assert all(_job(factory, j).scheduling_reason is None for j in jobs)


def test_a_full_tenant_does_not_hold_up_others(factory: Factory) -> None:
    full, _, waiting = _fleet(factory, jobs=4, limit=1)
    other, _, _ = _fleet(factory, jobs=3)

    assert run_dispatch_pass(factory) == 4

    assert (_active(factory, full), _active(factory, other)) == (1, 3)
    assert _job(factory, waiting[-1]).scheduling_reason == TENANT_LIMIT_REACHED


def test_an_unsendable_job_of_a_full_tenant_is_failed(factory: Factory) -> None:
    tenant_id, _, jobs = _fleet(factory, jobs=2, limit=1)
    assert run_dispatch_pass(factory) == 1
    with factory.begin() as session:
        session.get_one(Job, jobs[1]).input_payload = {"x": "y" * 70_000}

    assert run_dispatch_pass(factory) == 0

    assert _job(factory, jobs[1]).status == "FAILED"
    assert _active(factory, tenant_id) == 1


def _claims(monkeypatch: pytest.MonkeyPatch) -> list[UUID]:
    """The jobs claimed from now on: one locked transaction each."""
    claimed: list[UUID] = []
    real = scheduler_dispatch._claim

    def counting(session: Session, candidate: Candidate) -> Any:
        claimed.append(candidate.job_id)
        return real(session, candidate)

    monkeypatch.setattr(scheduler_dispatch, "_claim", counting)
    return claimed


@pytest.mark.parametrize("full_tenant", [False, True])
def test_waiting_jobs_are_checked_without_locks(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, full_tenant: bool
) -> None:
    """A thousand jobs that wait for a worker or for their tenant's limit, one of
    them too large to ever be sent: only that one is claimed, and it fails."""
    tenant_id, workers, _ = _fleet(factory, jobs=1, limit=1)
    assert run_dispatch_pass(factory) == 1
    with factory.begin() as session:
        tenant = session.get_one(Tenant, tenant_id)
        workflow = session.scalars(select(Workflow)).one()
        if not full_tenant:
            session.get_one(Worker, workers[0]).status = "OFFLINE"
        _backlog(session, tenant, workflow, CANDIDATE_LIMIT - 1)
        large = make_job(
            session, tenant, workflow, input_payload={"x": "y" * 70_000}, priority=1
        ).id
    claimed = _claims(monkeypatch)
    state = scheduler_dispatch.DispatchState()

    assert run_dispatch_pass(factory, state) == 0
    assert run_dispatch_pass(factory, state) == 0

    assert claimed == [large]
    assert _job(factory, large).status == "FAILED"
    assert len(state.sendable_checked) == CANDIDATE_LIMIT - 1
    with factory() as session:
        waiting = session.execute(
            select(Job.scheduling_reason, func.count())
            .where(Job.status == "QUEUED")
            .group_by(Job.scheduling_reason)
        ).all()
    reason = TENANT_LIMIT_REACHED if full_tenant else NO_WORKER_ONLINE
    assert [tuple(row) for row in waiting] == [(reason, CANDIDATE_LIMIT - 1)]


def test_one_job_whose_check_breaks_does_not_stop_the_others(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, workers, jobs = _fleet(factory, jobs=3)
    with factory.begin() as session:
        session.get_one(Worker, workers[0]).status = "OFFLINE"
        session.get_one(Job, jobs[2]).input_payload = {"x": "y" * 70_000}
    real = scheduler_dispatch.check_sendable

    def breaking(**values: Any) -> None:
        if values["job_id"] == jobs[0]:
            raise RuntimeError("broken")
        real(**values)

    monkeypatch.setattr(scheduler_dispatch, "check_sendable", breaking)
    state = scheduler_dispatch.DispatchState()

    assert run_dispatch_pass(factory, state) == 0

    assert state.sendable_checked == {jobs[1]}
    assert _job(factory, jobs[2]).status == "FAILED"


def test_a_stored_input_that_cannot_be_loaded_costs_only_itself(
    factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    """Only SQL can write such a number; reading it raises, not checking it."""
    _, workers, jobs = _fleet(factory, jobs=3)
    good, large, unreadable = jobs
    with factory.begin() as session:
        session.get_one(Worker, workers[0]).status = "OFFLINE"
        session.get_one(Job, large).input_payload = {"x": "y" * 70_000}
        session.execute(
            text(
                "UPDATE jobs SET input_payload = CAST(:payload AS jsonb) WHERE id = :id"
            ),
            {"payload": '{"x": 1e5000, "s": "secret-input"}', "id": unreadable},
        )
    state = scheduler_dispatch.DispatchState()

    assert run_dispatch_pass(factory, state) == 0

    assert state.sendable_checked == {good}
    assert _job(factory, large).status == "FAILED"
    with factory() as session:
        status = session.scalar(select(Job.status).where(Job.id == unreadable))
    assert status == "QUEUED"
    assert f"could not check job {unreadable}" in caplog.text
    assert "secret-input" not in caplog.text


def test_unloadable_inputs_do_not_hide_a_later_unsendable_job(
    factory: Factory,
) -> None:
    """Once the good jobs are checked, only the broken ones are read, in a row."""
    tenant_id, workers, jobs = _fleet(factory, jobs=12)
    with factory.begin() as session:
        session.get_one(Worker, workers[0]).status = "OFFLINE"
        session.execute(
            text(
                "UPDATE jobs SET input_payload = CAST(:payload AS jsonb) "
                "WHERE id = ANY(:ids)"
            ),
            {"payload": '{"x": 1e5000}', "ids": jobs[1::2]},
        )
    state = scheduler_dispatch.DispatchState()
    assert run_dispatch_pass(factory, state) == 0
    assert state.sendable_checked == set(jobs[0::2])
    with factory.begin() as session:
        large = make_job(
            session,
            session.get_one(Tenant, tenant_id),
            session.scalars(select(Workflow)).one(),
            input_payload={"x": "y" * 70_000},
        ).id

    assert run_dispatch_pass(factory, state) == 0

    assert _job(factory, large).status == "FAILED"


def test_the_send_check_gives_up_when_the_database_is_down(factory: Factory) -> None:
    _fleet(factory, jobs=12)
    with factory() as session:
        waiting = scheduler_dispatch._load_candidates(session)
    attempts: list[None] = []

    def refuse() -> Any:
        attempts.append(None)
        raise psycopg.OperationalError("connection refused")

    down = create_session_factory(
        create_engine("postgresql+psycopg://", engine_options={"creator": refuse})
    )

    with pytest.raises(OperationalError):
        scheduler_dispatch._fail_unsendable(
            down, scheduler_dispatch.DispatchState(), waiting
        )

    # The chunk, then as many single jobs as are allowed to fail in a row.
    assert len(attempts) == 1 + scheduler_dispatch.MAX_CONSECUTIVE_ERRORS


# ------------------------------------------------- a worker that changed since the scan


def _after_the_scan(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, **changes: dict[str, Any]
) -> list[str]:
    """Change the named workers right after the next pass has read them.

    Returns the names of the workers that placements are tried on from then on.
    """
    real_load = scheduler_dispatch._load_workers
    real_place = scheduler_dispatch.attempt_placement
    tried: list[str] = []

    def load(session: Session) -> Any:
        views = real_load(session)
        with factory.begin() as other:
            for name, values in changes.items():
                other.execute(update(Worker).where(Worker.name == name).values(**values))
        return views

    def place(*args: Any) -> Outcome:
        with factory() as session:
            tried.append(session.get_one(Worker, args[3]).name)
        return real_place(*args)

    monkeypatch.setattr(scheduler_dispatch, "_load_workers", load)
    monkeypatch.setattr(scheduler_dispatch, "attempt_placement", place)
    return tried


def _named_workers(factory: Factory, tenant_id: UUID, *names: str) -> None:
    with factory.begin() as session:
        tenant = session.get_one(Tenant, tenant_id)
        for name in names:
            make_worker(session, tenant, name=name, max_concurrency=10)


FULL = {"max_concurrency": 1}  # below the one job each worker of these tests holds
NO_WORKFLOWS = {"capabilities": full_capabilities([("another", "1.0.0")])}


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"a": {"status": "DRAINING"}}, NO_WORKER_ONLINE),
        ({"a": NO_WORKFLOWS}, WORKFLOW_NOT_ADVERTISED),
        ({"a": FULL}, NO_FREE_CAPACITY),
        ({"a": FULL, "b": {"status": "DRAINING"}}, NO_FREE_CAPACITY),
        ({"a": {"status": "DRAINING"}, "b": {"connection_id": None}}, NO_WORKER_ONLINE),
    ],
)
def test_a_worker_refused_under_its_lock_is_offered_once_and_explained(
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, dict[str, Any]],
    reason: str,
) -> None:
    tenant_id, _, held = _fleet(factory, jobs=len(changes), workers=0)
    _named_workers(factory, tenant_id, *changes)
    assert run_dispatch_pass(factory) == len(held)
    with factory.begin() as session:
        tenant = session.get_one(Tenant, tenant_id)
        workflow = session.scalars(select(Workflow)).one()
        jobs = [make_job(session, tenant, workflow).id for _ in range(4)]
    tried = _after_the_scan(factory, monkeypatch, **changes)

    assert run_dispatch_pass(factory) == 0

    assert sorted(tried) == sorted(changes)
    assert [_job(factory, j).scheduling_reason for j in jobs] == [reason] * 4


def test_a_worker_unfit_for_one_job_is_still_offered_to_another(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It came back with another workflow: wrong for the first job, right for the next."""
    tenant_id, _, [first] = _fleet(factory, jobs=1, workers=0)
    both = [("demo_extraction", "1.0.0"), ("another", "1.0.0")]
    with factory.begin() as session:
        tenant = session.get_one(Tenant, tenant_id)
        make_worker(session, tenant, name="a", capabilities=full_capabilities(both))
        _, workflow = make_workflow(session, tenant, name="another")
        second = make_job(session, tenant, workflow).id
    _after_the_scan(factory, monkeypatch, a=NO_WORKFLOWS)

    assert run_dispatch_pass(factory) == 1

    assert _job(factory, first).scheduling_reason == WORKFLOW_NOT_ADVERTISED
    assert _job(factory, second).status == "DISPATCHED"


@pytest.mark.parametrize("held", ["job", "worker"])
def test_a_lock_someone_holds_does_not_drop_the_worker(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """A locked row says nothing about the worker: the next job still gets it."""
    _, [worker_id], jobs = _fleet(factory, jobs=2)
    monkeypatch.setattr(scheduler_dispatch, "LOCK_TIMEOUT", "300ms")
    real = scheduler_dispatch.attempt_placement
    outcomes: list[Outcome] = []
    with factory() as holder:
        row = select(Job).where(Job.id == jobs[0])
        if held == "worker":
            row = select(Worker).where(Worker.id == worker_id)
        holder.execute(row.with_for_update())

        def place(*args: Any) -> Outcome:
            outcomes.append(real(*args))
            holder.rollback()  # free again for the second job
            return outcomes[-1]

        monkeypatch.setattr(scheduler_dispatch, "attempt_placement", place)
        assert run_dispatch_pass(factory) == 1

    assert outcomes == [Outcome.SKIPPED, Outcome.PLACED]
    assert _job(factory, jobs[0]).scheduling_reason is None
    assert _job(factory, jobs[1]).status == "DISPATCHED"


def _paused_placements(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[threading.Event, threading.Event]:
    """Thread ``one`` stops after writing its attempt, with every lock still held."""
    holding, release = threading.Event(), threading.Event()
    real = scheduler_dispatch.dispatch_queued_job

    def slow(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        if threading.current_thread().name == "one":
            holding.set()
            assert release.wait(20)
        return result

    monkeypatch.setattr(scheduler_dispatch, "dispatch_queued_job", slow)
    return holding, release


@pytest.mark.parametrize("round_number", range(5))
def test_concurrent_schedulers_cannot_exceed_tenant_cap(
    factory: Factory,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    round_number: int,
) -> None:
    """The last slot of a tenant, two schedulers, two workers: no row is shared, so
    only the tenant lock makes the second wait and count again."""
    del round_number
    tenant_id, workers, jobs = _fleet(factory, jobs=3, workers=2, limit=2)
    assert assign(factory, jobs[0], workers[0]) is Outcome.PLACED
    holding, release = _paused_placements(monkeypatch)
    outcomes: dict[str, Outcome] = {}

    def place(job_id: UUID, worker_id: UUID) -> None:
        name = threading.current_thread().name
        outcomes[name] = assign(factory, job_id, worker_id)

    one = threading.Thread(target=place, args=(jobs[1], workers[0]), name="one")
    two = threading.Thread(target=place, args=(jobs[2], workers[1]), name="two")
    one.start()
    try:
        assert holding.wait(15)
        two.start()
        _wait_until_blocked(migrated_engine)
        assert outcomes == {}
    finally:
        release.set()
        one.join(15)
        if two.ident is not None:
            two.join(15)

    assert outcomes == {"one": Outcome.PLACED, "two": Outcome.TENANT_FULL}
    assert _active(factory, tenant_id) == 2
    assert _attempts(factory, jobs[2]) == []


@pytest.mark.parametrize("round_number", range(10))
def test_whole_passes_side_by_side_keep_the_tenant_cap(
    factory: Factory, round_number: int
) -> None:
    del round_number
    tenant_id, _, _ = _fleet(factory, jobs=12, workers=4, limit=1)
    free, _, _ = _fleet(factory, jobs=6, workers=2)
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
    assert (_active(factory, tenant_id), _active(factory, free)) == (1, 6)


def test_a_limit_set_during_the_wait_is_the_one_applied(
    factory: Factory, migrated_engine: Engine
) -> None:
    """The limit is read again once the lock is granted."""
    tenant_id, [worker_id], jobs = _fleet(factory, jobs=2, limit=5)
    assert assign(factory, jobs[0], worker_id) is Outcome.PLACED
    outcomes: list[Outcome] = []
    placer = threading.Thread(
        target=lambda: outcomes.append(assign(factory, jobs[1], worker_id))
    )
    with factory() as holder:
        _hold_tenant_lock(holder, tenant_id)
        placer.start()
        _wait_until_blocked(migrated_engine)
        _limit(factory, tenant_id, 1)  # commits while the placement waits
        holder.rollback()
    placer.join(15)

    assert outcomes == [Outcome.TENANT_FULL]


def test_tenant_lock_wait_does_not_block_heartbeats(
    factory: Factory, migrated_engine: Engine
) -> None:
    tenant_id, [worker_id], [job_id] = _fleet(factory, jobs=1, limit=1)
    with factory.begin() as session:
        connection_id = session.get_one(Worker, worker_id).connection_id
        credential = WorkerCredential(
            tenant_id=tenant_id,
            worker_id=worker_id,
            key_prefix="bfw_test_fl_cred",
            secret_hash=hashlib.sha256(b"bfw_test_fl_cred_0001").hexdigest(),
        )
        session.add(credential)
        session.flush()
        principal = WorkerPrincipal(
            tenant_id=tenant_id, worker_id=worker_id, credential_id=credential.id
        )
    assert connection_id is not None
    outcomes: list[Outcome] = []
    beaten = threading.Event()

    def beat() -> None:
        record_heartbeat(
            factory,
            principal,
            connection_id,
            HeartbeatPayload(status="ONLINE", free_concurrency=1),
        )
        beaten.set()

    placer = threading.Thread(
        target=lambda: outcomes.append(assign(factory, job_id, worker_id))
    )
    heartbeat = threading.Thread(target=beat)
    with factory() as holder:
        _hold_tenant_lock(holder, tenant_id)
        placer.start()
        _wait_until_blocked(migrated_engine)
        heartbeat.start()
        passed = beaten.wait(3)  # less than the 5 s a placement waits for a lock
        still_blocked = _waiting_for_tenant_lock(migrated_engine)
        holder.rollback()
    placer.join(15)
    heartbeat.join(15)

    assert passed
    assert still_blocked == 1
    assert outcomes == [Outcome.PLACED]


def test_tenant_lock_timeout_skips_the_job(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One wait for the whole tenant, not one per job, and other tenants go on."""
    stuck, _, jobs = _fleet(factory, jobs=4, limit=3)
    other, _, _ = _fleet(factory, jobs=2)
    monkeypatch.setattr(scheduler_dispatch, "LOCK_TIMEOUT", "300ms")
    tried: list[UUID] = []
    real = scheduler_dispatch.attempt_placement

    def counting(*args: Any) -> Outcome:
        candidate: Candidate = args[1]
        tried.append(candidate.tenant_id)
        return real(*args)

    monkeypatch.setattr(scheduler_dispatch, "attempt_placement", counting)

    with factory() as holder:
        _hold_tenant_lock(holder, stuck)
        assert run_dispatch_pass(factory) == 2
        holder.rollback()

    assert tried.count(stuck) == 1
    assert (_active(factory, stuck), _active(factory, other)) == (0, 2)
    assert all(_job(factory, job_id).scheduling_reason is None for job_id in jobs)
    assert run_dispatch_pass(factory) == 3  # the next pass places them


def test_an_unlimited_tenant_takes_no_tenant_lock(factory: Factory) -> None:
    tenant_id, _, _ = _fleet(factory, jobs=1)
    with factory() as holder:
        _hold_tenant_lock(holder, tenant_id)
        assert run_dispatch_pass(factory) == 1


# ------------------------------------------------------------------------------ CLI


def _run_cli(monkeypatch: pytest.MonkeyPatch, engine: Engine, *argv: str) -> int:
    """The command itself, on the test's own schema."""


    def use(_url: str) -> Engine:
        return engine

    monkeypatch.setattr(cli, "get_database_url", lambda: "unused")
    monkeypatch.setattr(cli, "create_engine", use)
    monkeypatch.setattr(engine, "dispose", lambda: None)
    return cli.main(["set-tenant-limit", *argv])


def _slug_and_limit(factory: Factory, tenant_id: UUID) -> tuple[str, int | None]:
    with factory() as session:
        tenant = session.get_one(Tenant, tenant_id)
        return tenant.slug, tenant.max_concurrent_jobs


def test_set_tenant_limit_command(
    factory: Factory,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tenant_id, _, _ = _fleet(factory, jobs=0)
    bystander, _, _ = _fleet(factory, jobs=0, limit=9)
    slug, _ = _slug_and_limit(factory, tenant_id)

    args = ("--tenant-slug", slug)
    assert _run_cli(monkeypatch, migrated_engine, *args, "--max-concurrent-jobs", "3") == 0
    assert "unlimited -> 3" in capsys.readouterr().out
    assert _slug_and_limit(factory, tenant_id)[1] == 3
    assert _run_cli(monkeypatch, migrated_engine, *args, "--unlimited") == 0
    assert "3 -> unlimited" in capsys.readouterr().out
    assert _slug_and_limit(factory, tenant_id)[1] is None
    assert _slug_and_limit(factory, bystander)[1] == 9

    unknown = ("--tenant-slug", "no-such-tenant", "--unlimited")
    assert _run_cli(monkeypatch, migrated_engine, *unknown) == 1
    assert "does not exist" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--max-concurrent-jobs", "3", "--unlimited"],
        ["--max-concurrent-jobs", "0"],
        ["--max-concurrent-jobs", "-1"],
        ["--max-concurrent-jobs", "2147483648"],
        ["--max-concurrent-jobs", "many"],
    ],
)
def test_set_tenant_limit_needs_exactly_one_valid_choice(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["set-tenant-limit", "--tenant-slug", "acme", *argv])
    assert stopped.value.code == 2


def test_setting_a_limit_does_not_wait_for_a_placement(
    factory: Factory,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A placement holds the tenant row's key-share lock through its foreign keys."""
    tenant_id, [worker_id], [job_id] = _fleet(factory, jobs=1, limit=1)
    slug, _ = _slug_and_limit(factory, tenant_id)
    holding, release = _paused_placements(monkeypatch)
    placer = threading.Thread(
        target=lambda: assign(factory, job_id, worker_id), name="one"
    )
    codes: list[int] = []
    setter = threading.Thread(
        target=lambda: codes.append(
            _run_cli(
                monkeypatch, migrated_engine, "--tenant-slug", slug, "--unlimited"
            )
        )
    )
    placer.start()
    try:
        assert holding.wait(15)
        setter.start()
        setter.join(10)
        finished_first = codes == [0]
    finally:
        release.set()
        placer.join(15)
        setter.join(15)
    assert finished_first
    assert _slug_and_limit(factory, tenant_id)[1] is None
