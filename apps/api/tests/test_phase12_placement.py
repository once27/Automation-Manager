# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 12: ``placement`` on the worker, "can it take a job now, and if not why".

The scheduler decides; the field must say the same.
"""

import itertools
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import Tenant, Worker, WorkerPool
from browserfleet_api.jobs.requirements import parse_requirements
from browserfleet_api.scheduler.dispatch import Outcome
from browserfleet_api.scheduler.eligibility import (
    JobNeeds,
    PoolState,
    WorkerView,
    match_workers,
    view_of,
)
from browserfleet_api.workers.placement import PlacementReason, reason_against
from fastapi.testclient import TestClient
from scheduling_support import (
    assign,
    full_capabilities,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
)
from sqlalchemy.orm import Session, sessionmaker
from test_phase5_scheduler import (  # noqa: F401  (fixtures)
    AUTH,
    _api_key,
    client,
    factory,
    migrated_engine,
)

Factory = sessionmaker[Session]
TENANT = uuid4()


def _view(
    *,
    status: str = "ONLINE",
    connected: bool = True,
    lease_valid: bool = True,
    capabilities: dict[str, Any] | None = None,
    active: int = 0,
    pool_active: int | None = None,
) -> WorkerView:
    """A worker with two slots, in a pool with room for five if it has one."""
    worker = Worker(
        id=uuid4(),
        tenant_id=TENANT,
        name="worker",
        platform="linux",
        environment="docker",
        status=status,
        max_concurrency=2,
        capabilities=full_capabilities() if capabilities is None else capabilities,
        resource_capacity={},
        resource_usage={},
        connection_id=uuid4() if connected else None,
    )
    pool = None
    if pool_active is not None:
        pool = PoolState(
            id=uuid4(), name="pool", labels=frozenset(), limit=5, active=pool_active
        )
    return view_of(worker, active=active, lease_valid=lease_valid, pool=pool)


def _offering(**changes: Any) -> dict[str, Any]:
    return {**full_capabilities(), **changes}


# -------------------------------------------------------- T8: the reasons, in order

# Each is what gives the reason of the same place in the enum, and nothing before it.
FAULTS: list[dict[str, Any]] = [
    {"status": "DISABLED"},
    {"status": "DRAINING"},
    {"status": "ERROR"},
    {"connected": False},
    {"capabilities": _offering(features=[])},
    {"capabilities": _offering(workflows=[])},
    {"active": 2},
    {"pool_active": 5},
    {"tenant_full": True},
]


def _reason(**faults: Any) -> PlacementReason | None:
    tenant_full = faults.pop("tenant_full", False)
    return reason_against(_view(**faults), tenant_full=tenant_full)


def test_a_worker_with_nothing_against_it_can_take_jobs() -> None:
    assert _reason() is None
    assert _reason(status="BUSY", active=1, pool_active=4) is None


def test_each_reason_wins_over_the_ones_after_it() -> None:
    reasons = list(PlacementReason)
    assert len(FAULTS) == len(reasons)
    for index, reason in enumerate(reasons):
        assert _reason(**FAULTS[index]) == reason
        # Merged backwards: where two set the same thing, the earlier one stays.
        together: dict[str, Any] = {}
        for fault in reversed(FAULTS[index:]):
            together |= fault
        assert _reason(**together) == reason


@pytest.mark.parametrize(
    "state",
    [
        {"status": "OFFLINE"},
        {"status": "REGISTERING"},
        {"status": "SOMETHING_NEW"},
        {"connected": False},
        {"lease_valid": False},
    ],
)
def test_a_worker_that_cannot_be_reached_is_not_connected(state: Any) -> None:
    assert _reason(**state) == PlacementReason.NOT_CONNECTED


@pytest.mark.parametrize(
    "missing", ["browsers", "execution_modes", "session_modes", "workflows"]
)
@pytest.mark.parametrize("value", [[], None, "chromium", [7]])
def test_a_worker_without_one_of_the_four_offers_nothing(
    missing: str, value: Any
) -> None:
    capabilities = _offering(**{missing: value})
    assert _reason(capabilities=capabilities) == PlacementReason.OFFERS_NOTHING


# ------------------------------------------------------- T9: the scheduler agrees


def test_the_scheduler_agrees_in_every_state() -> None:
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
    offers = [
        full_capabilities(),
        _offering(features=[]),
        _offering(browsers=[]),
        _offering(execution_modes=[]),
        _offering(session_modes=[]),
        _offering(workflows=[]),
        _offering(max_concurrency=1),
        {},
    ]
    statuses = [
        "REGISTERING", "ONLINE", "BUSY", "DRAINING", "OFFLINE", "DISABLED", "ERROR"
    ]  # fmt: skip
    answers: set[bool] = set()
    for status, connected, lease_valid, capabilities, active, pool in itertools.product(
        statuses, (True, False), (True, False), offers, (0, 1, 2, 3), (None, 4, 5)
    ):
        view = _view(
            status=status,
            connected=connected,
            lease_valid=lease_valid,
            capabilities=capabilities,
            active=active,
            pool_active=pool,
        )
        can = reason_against(view, tenant_full=False) is None
        assert can == bool(match_workers(needs, [view]).ranked), view
        answers.add(can)
    assert answers == {True, False}


# ----------------------------------------------------------------- the API's answer


def _placement(client: TestClient, worker_id: UUID) -> dict[str, Any]:
    response = client.get(f"/api/v1/workers/{worker_id}", headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()["placement"]


def _answer(reason: str | None, job_limit: int = 2) -> dict[str, Any]:
    return {"can_take_jobs": reason is None, "reason": reason, "job_limit": job_limit}


def test_slots_pool_and_tenant_are_counted_from_the_jobs(
    factory: Factory, client: TestClient
) -> None:
    with factory.begin() as session:
        tenant, stranger = make_tenant(session), make_tenant(session)
        _api_key(session, tenant)
        pool = WorkerPool(tenant_id=tenant.id, name="pool", max_concurrency=2)
        session.add(pool)
        session.flush()
        in_pool, beside, outside = (make_worker(session, tenant) for _ in range(3))
        in_pool.pool_id = beside.pool_id = pool.id
        ids = in_pool.id, beside.id, outside.id
        _, workflow = make_workflow(session, tenant)
        jobs = [make_job(session, tenant, workflow).id for _ in range(2)]
        # Another tenant's jobs count for nothing here.
        _, other_workflow = make_workflow(session, stranger)
        theirs = make_worker(session, stranger).id
        their_job = make_job(session, stranger, other_workflow).id
        tenant_id = tenant.id
    assert assign(factory, their_job, theirs) is Outcome.PLACED

    def limit_tenant(limit: int) -> None:
        with factory.begin() as session:
            session.get_one(Tenant, tenant_id).max_concurrent_jobs = limit

    limit_tenant(1)
    assert [_placement(client, one) for one in ids] == [_answer(None)] * 3

    assert assign(factory, jobs[0], ids[0]) is Outcome.PLACED
    assert [_placement(client, one) for one in ids] == [
        _answer("TENANT_LIMIT_REACHED")
    ] * 3

    limit_tenant(3)
    assert [_placement(client, one) for one in ids] == [_answer(None)] * 3

    assert assign(factory, jobs[1], ids[0]) is Outcome.PLACED
    assert [_placement(client, one) for one in ids] == [
        _answer("FULL"),
        _answer("POOL_FULL"),
        _answer(None),
    ]


def test_the_lease_and_the_lower_limit_are_read_from_the_worker(
    factory: Factory, client: TestClient
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _api_key(session, tenant)
        worker = make_worker(
            session,
            tenant,
            max_concurrency=8,
            capabilities=full_capabilities(max_concurrency=3),
        )
        worker_id = worker.id
    assert _placement(client, worker_id) == _answer(None, 3)
    for lease in (datetime.now(UTC) - timedelta(hours=1), None):
        with factory.begin() as session:
            session.get_one(Worker, worker_id).lease_expires_at = lease
        assert _placement(client, worker_id) == _answer("NOT_CONNECTED", 3)


def test_only_the_worker_itself_has_the_field(
    factory: Factory, client: TestClient
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _api_key(session, tenant)
        worker_id = make_worker(session, tenant).id
    one = client.get(f"/api/v1/workers/{worker_id}", headers=AUTH).json()
    [listed] = client.get("/api/v1/workers", headers=AUTH).json()["items"]
    assert one.pop("placement") == _answer(None)
    assert one == listed
