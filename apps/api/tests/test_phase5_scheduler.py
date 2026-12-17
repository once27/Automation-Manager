"""The scheduler (Phase 5 slice 4): claim, eligibility, capacity, locks, reasons."""

import hashlib
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import (
    ApiKey,
    Job,
    JobAttempt,
    JobEvent,
    OutboxEvent,
    Tenant,
    Worker,
    WorkerCredential,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.errors import (
    APIError,
    api_error_handler,
    validation_error_handler,
)
from browserfleet_api.jobs import service as job_service
from browserfleet_api.jobs.router import router as jobs_router
from browserfleet_api.scheduler import dispatch as scheduler_dispatch
from browserfleet_api.scheduler.dispatch import (
    Candidate,
    Dispatcher,
    DispatchState,
    Outcome,
)
from browserfleet_api.scheduler.eligibility import (
    NO_COMPATIBLE_WORKER,
    NO_FREE_CAPACITY,
    NO_WORKER_ONLINE,
    REQUIREMENTS_UNSUPPORTED,
    WORKFLOW_DISABLED,
    WORKFLOW_NOT_ADVERTISED,
)
from browserfleet_api.scheduler.promotion import promote_due_retries
from browserfleet_api.workers.router import router as workers_router
from browserfleet_api.workflow_locks import lock_family_exclusive, lock_family_shared
from browserfleet_api.workflows import router as workflows_router
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from scheduling_support import (
    assign,
    full_capabilities,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    migrated_engine,  # noqa: F401  # pyright: ignore[reportUnusedImport]
    run_dispatch_pass,
)
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

CLIENT_KEY = "bf_test_scheduler_client_0001"
AUTH = {"Authorization": f"Bearer {CLIENT_KEY}"}


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:  # noqa: F811
    return create_session_factory(migrated_engine)


@pytest.fixture
def client(factory: sessionmaker[Session]) -> Iterator[TestClient]:
    application = FastAPI(
        exception_handlers={
            APIError: api_error_handler,
            RequestValidationError: validation_error_handler,
        }
    )
    application.state.session_factory = factory
    for router in (jobs_router, workflows_router, workers_router):
        application.include_router(router)
    with TestClient(application) as test_client:
        yield test_client


def _api_key(session: Session, tenant: Tenant, key: str = CLIENT_KEY) -> None:
    session.add(
        ApiKey(
            tenant_id=tenant.id,
            name="client",
            key_prefix=key[:16],
            secret_hash=hashlib.sha256(key.encode()).hexdigest(),
            scopes=[
                "job:read",
                "job:write",
                "workflow:read",
                "workflow:write",
                "worker:read",
            ],
        )
    )


def _job(factory: sessionmaker[Session], job_id: UUID) -> Job:
    with factory() as session:
        return session.get_one(Job, job_id)


def _attempts(factory: sessionmaker[Session], job_id: UUID) -> list[JobAttempt]:
    with factory() as session:
        return list(
            session.scalars(select(JobAttempt).where(JobAttempt.job_id == job_id))
        )


def _setup(
    factory: sessionmaker[Session], **worker: Any
) -> tuple[UUID, UUID, UUID, UUID]:
    """A tenant with one worker, one workflow and one queued job."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        worker_row = make_worker(session, tenant, **worker)
        _, workflow = make_workflow(session, tenant)
        job = make_job(session, tenant, workflow)
        return tenant.id, worker_row.id, workflow.id, job.id


# ---------------------------------------------------------------- the placement itself


def test_a_pass_places_a_job_with_its_attempt_lease_event_and_outbox_row(
    factory: sessionmaker[Session],
) -> None:
    tenant_id, worker_id, _, job_id = _setup(factory)

    assert run_dispatch_pass(factory) == 1

    job = _job(factory, job_id)
    assert job.status == "DISPATCHED"
    assert job.assigned_worker_id == worker_id
    (attempt,) = _attempts(factory, job_id)
    assert attempt.worker_id == worker_id
    assert attempt.status == "DISPATCHED"
    assert attempt.lease_expires_at is not None
    assert attempt.delivered_at is None
    assert job.current_lease_id == attempt.lease_id
    with factory() as session:
        events = list(
            session.scalars(
                select(JobEvent.event_type).where(JobEvent.job_id == job_id)
            )
        )
        outbox = list(
            session.scalars(
                select(OutboxEvent).where(
                    OutboxEvent.aggregate_id == job_id,
                    OutboxEvent.event_type == "job.dispatched",
                )
            )
        )
    assert "job.dispatched" in events
    (row,) = outbox
    assert row.payload["worker_id"] == str(worker_id)
    assert row.payload["dispatch_id"] == str(attempt.dispatch_id)
    assert row.payload["tenant_id"] == str(tenant_id)
    # No job input in the outbox (ADR-0006).
    assert "input" not in row.payload


def test_assignment_and_its_outbox_row_commit_or_roll_back_together(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, _, job_id = _setup(factory)
    real = job_service.dispatch_queued_job

    def fails_after_writing(*args: Any, **kwargs: Any) -> Any:
        real(*args, **kwargs)
        raise RuntimeError("crash between the writes and the commit")

    monkeypatch.setattr(scheduler_dispatch, "dispatch_queued_job", fails_after_writing)
    with pytest.raises(RuntimeError):
        assign(factory, job_id)

    assert _job(factory, job_id).status == "QUEUED"
    assert _attempts(factory, job_id) == []
    with factory() as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.event_type == "job.dispatched")
            )
            == 0
        )


def test_nothing_is_placed_without_a_worker_and_the_reason_says_why(
    factory: sessionmaker[Session],
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(session, tenant, workflow).id

    assert run_dispatch_pass(factory) == 0

    job = _job(factory, job_id)
    assert job.status == "QUEUED"
    assert job.scheduling_reason == NO_WORKER_ONLINE


# ---------------------------------------------------------------- eligibility, one rule each


def _ineligible_cases() -> list[tuple[str, dict[str, Any], dict[str, Any], str]]:
    return [
        ("offline", {"status": "OFFLINE"}, {}, NO_WORKER_ONLINE),
        ("draining", {"status": "DRAINING"}, {}, NO_WORKER_ONLINE),
        ("disabled", {"status": "DISABLED"}, {}, NO_WORKER_ONLINE),
        ("disconnected", {"connected": False}, {}, NO_WORKER_ONLINE),
        ("lease_run_out", {"lease_valid": False}, {}, NO_WORKER_ONLINE),
        (
            "no_lease_feature",
            {"capabilities": full_capabilities(features=[])},
            {},
            NO_WORKER_ONLINE,
        ),
        (
            "wrong_browser",
            {"capabilities": full_capabilities(browsers=["firefox"])},
            {},
            NO_COMPATIBLE_WORKER,
        ),
        (
            "no_headless",
            {"capabilities": full_capabilities(execution_modes=["headed"])},
            {},
            NO_COMPATIBLE_WORKER,
        ),
        (
            "no_ephemeral",
            {"capabilities": full_capabilities(session_modes=["persistent"])},
            {},
            NO_COMPATIBLE_WORKER,
        ),
        ("platform", {}, {"platforms": ["windows"]}, NO_COMPATIBLE_WORKER),
        ("environment", {}, {"environments": ["linux_headed"]}, NO_COMPATIBLE_WORKER),
        ("memory", {"memory_mb": 1024}, {"min_memory_mb": 2048}, NO_COMPATIBLE_WORKER),
        ("memory_unknown", {"memory_mb": None}, {"min_memory_mb": 1}, NO_COMPATIBLE_WORKER),
        ("tags", {}, {"workflow_tags": ["gpu"]}, NO_COMPATIBLE_WORKER),
        (
            "workflow_not_advertised",
            {"capabilities": full_capabilities(workflows=[("other", "1.0.0")])},
            {},
            WORKFLOW_NOT_ADVERTISED,
        ),
        (
            "workflow_version_not_advertised",
            {"capabilities": full_capabilities(workflows=[("demo_extraction", "2.0.0")])},
            {},
            WORKFLOW_NOT_ADVERTISED,
        ),
        ("no_capacity", {"max_concurrency": 1}, {}, NO_FREE_CAPACITY),
    ]


@pytest.mark.parametrize(
    ("label", "worker", "requirements", "reason"),
    _ineligible_cases(),
    ids=[case[0] for case in _ineligible_cases()],
)
def test_ineligible_workers_are_never_chosen(
    factory: sessionmaker[Session],
    label: str,
    worker: dict[str, Any],
    requirements: dict[str, Any],
    reason: str,
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        worker_row = make_worker(session, tenant, **worker)
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(session, tenant, workflow, requirements=requirements).id
        if label == "no_capacity":
            # The only slot is held by a running job.
            holder = make_job(session, tenant, workflow)
            holder.status = "RUNNING"
            session.add(
                JobAttempt(
                    tenant_id=tenant.id,
                    job_id=holder.id,
                    attempt_number=1,
                    worker_id=worker_row.id,
                    dispatch_id=uuid4(),
                    lease_id=uuid4(),
                    status="RUNNING",
                    lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
                )
            )

    assert run_dispatch_pass(factory) == 0

    job = _job(factory, job_id)
    assert job.status == "QUEUED"
    assert job.scheduling_reason == reason
    assert _attempts(factory, job_id) == []


def test_a_compatible_worker_is_chosen_over_one_that_is_not(
    factory: sessionmaker[Session],
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(session, tenant, memory_mb=512, name="small")
        big = make_worker(session, tenant, memory_mb=8192, name="big")
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(
            session, tenant, workflow, requirements={"min_memory_mb": 4096}
        ).id
        big_id = big.id

    assert run_dispatch_pass(factory) == 1
    assert _job(factory, job_id).assigned_worker_id == big_id


def test_malformed_capabilities_do_not_stop_a_pass(
    factory: sessionmaker[Session],
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        for broken in (
            {"browsers": "chromium", "features": ["job.lease"], "workflows": "x"},
            {
                "browsers": [1, None],
                "execution_modes": {"a": 1},
                "features": ["job.lease"],
                "workflows": [1, {"name": 3}],
                "max_concurrency": "many",
            },
        ):
            make_worker(session, tenant, capabilities=broken)
        good = make_worker(session, tenant)
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(session, tenant, workflow).id
        good_id = good.id

    assert run_dispatch_pass(factory) == 1
    assert _job(factory, job_id).assigned_worker_id == good_id


def test_scheduler_never_crosses_tenants(factory: sessionmaker[Session]) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        other = make_tenant(session)
        make_worker(session, other)
        _, other_workflow = make_workflow(session, other)
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(session, tenant, workflow).id
        other_job = make_job(session, other, other_workflow).id

    assert run_dispatch_pass(factory) == 1  # only the other tenant's own job

    assert _job(factory, job_id).status == "QUEUED"
    assert _job(factory, job_id).scheduling_reason == NO_WORKER_ONLINE
    assert _job(factory, other_job).status == "DISPATCHED"


# ---------------------------------------------------------------- ranking


def test_least_loaded_worker_is_preferred(factory: sessionmaker[Session]) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        busy = make_worker(session, tenant, max_concurrency=4, name="busy")
        idle = make_worker(session, tenant, max_concurrency=4, name="idle")
        _, workflow = make_workflow(session, tenant)
        for _ in range(2):
            holder = make_job(session, tenant, workflow)
            holder.status = "RUNNING"
            session.add(
                JobAttempt(
                    tenant_id=tenant.id,
                    job_id=holder.id,
                    attempt_number=1,
                    worker_id=busy.id,
                    dispatch_id=uuid4(),
                    lease_id=uuid4(),
                    status="RUNNING",
                    lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
                )
            )
        job_id = make_job(session, tenant, workflow).id
        idle_id = idle.id

    assert run_dispatch_pass(factory) == 1
    assert _job(factory, job_id).assigned_worker_id == idle_id


def test_ties_go_to_the_least_recently_assigned_worker(
    factory: sessionmaker[Session],
) -> None:
    now = datetime.now(UTC)
    with factory.begin() as session:
        tenant = make_tenant(session)
        recent = make_worker(session, tenant, last_assigned_at=now, name="recent")
        older = make_worker(
            session, tenant, last_assigned_at=now - timedelta(hours=1), name="older"
        )
        never = make_worker(session, tenant, name="never")
        _, workflow = make_workflow(session, tenant)
        ids = (never.id, older.id, recent.id)
        tenant_ref, workflow_ref = tenant.id, workflow.id

    # One job at a time: after each, the worker that took it is less free, so the
    # next tie is among the rest. Order: never assigned, then older, then recent.
    assigned: list[UUID | None] = []
    for _ in range(3):
        with factory.begin() as session:
            job_id = make_job(
                session,
                session.get_one(Tenant, tenant_ref),
                session.get_one(Workflow, workflow_ref),
            ).id
        assert run_dispatch_pass(factory) == 1
        assigned.append(_job(factory, job_id).assigned_worker_id)

    assert assigned == list(ids)


def test_the_tie_rule_holds_on_a_scheduler_host_with_a_slow_clock(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Within a pass too, "assigned longest ago" compares times of one clock."""

    class SlowClock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime.now(tz) - timedelta(minutes=10)

    # Not there at all once the scheduler stops using the host clock.
    monkeypatch.setattr(scheduler_dispatch, "datetime", SlowClock, raising=False)
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        earlier = make_worker(session, tenant, name="earlier").id
        first = make_job(session, tenant, workflow).id
        tenant_ref, workflow_ref = tenant.id, workflow.id
    assert assign(factory, first, earlier) is Outcome.PLACED
    with factory.begin() as session:
        tenant = session.get_one(Tenant, tenant_ref)
        workflow = session.get_one(Workflow, workflow_ref)
        make_worker(session, tenant, name="new")
        for _ in range(2):
            make_job(session, tenant, workflow)

    # The free worker first. Then both are half free: the one assigned earlier.
    assert run_dispatch_pass(factory) == 2
    with factory() as session:
        taken = session.scalar(
            select(func.count())
            .select_from(JobAttempt)
            .where(JobAttempt.worker_id == earlier)
        )
    assert taken == 2


# ---------------------------------------------------------------- what is claimed


def test_job_in_backoff_is_not_claimed(factory: sessionmaker[Session]) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(session, tenant)
        _, workflow = make_workflow(session, tenant)
        waiting = make_job(
            session, tenant, workflow, available_at=datetime.now(UTC) + timedelta(hours=1)
        ).id
        due = make_job(
            session, tenant, workflow, available_at=datetime.now(UTC) - timedelta(seconds=1)
        ).id

    assert run_dispatch_pass(factory) == 1

    assert _job(factory, waiting).status == "QUEUED"
    assert _job(factory, due).status == "DISPATCHED"


def test_suspended_tenant_jobs_are_not_dispatched(
    factory: sessionmaker[Session],
) -> None:
    _, _, _, job_id = _setup(factory)
    with factory.begin() as session:
        for tenant in session.scalars(select(Tenant)):
            tenant.status = "suspended"

    assert run_dispatch_pass(factory) == 0
    assert _job(factory, job_id).status == "QUEUED"


def test_priority_then_age_decide_the_order(factory: sessionmaker[Session]) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(session, tenant, max_concurrency=1)
        _, workflow = make_workflow(session, tenant)
        make_job(session, tenant, workflow, priority=0)
        urgent = make_job(session, tenant, workflow, priority=5).id

    assert run_dispatch_pass(factory) == 1
    assert _job(factory, urgent).status == "DISPATCHED"


def test_scheduler_skips_disabled_workflow(factory: sessionmaker[Session]) -> None:
    _, _, workflow_id, job_id = _setup(factory)
    with factory.begin() as session:
        workflow = session.get_one(Workflow, workflow_id)
        family = session.get_one(WorkflowFamily, workflow.workflow_family_id)
        family.enabled = False

    assert run_dispatch_pass(factory) == 0

    job = _job(factory, job_id)
    assert job.status == "QUEUED"
    assert job.scheduling_reason == WORKFLOW_DISABLED
    assert _attempts(factory, job_id) == []


def test_workflow_disabled_between_scan_and_claim(
    factory: sessionmaker[Session],
) -> None:
    _, _, workflow_id, job_id = _setup(factory)
    with factory() as session:
        candidate = scheduler_dispatch._load_candidates(session)[0]  # pyright: ignore[reportPrivateUsage]
        workers = scheduler_dispatch._load_workers(session)  # pyright: ignore[reportPrivateUsage]
    with factory.begin() as session:
        version = session.get_one(Workflow, workflow_id)
        version.enabled = False
    needs = scheduler_dispatch._needs_of(candidate)  # pyright: ignore[reportPrivateUsage]
    assert not isinstance(needs, str)
    worker_id = next(iter(workers.values()))[0].id

    outcome = scheduler_dispatch.attempt_placement(factory, candidate, needs, worker_id)

    assert outcome is Outcome.WORKFLOW_DISABLED
    assert _job(factory, job_id).status == "QUEUED"
    assert _attempts(factory, job_id) == []


def test_worker_state_changes_after_the_snapshot(
    factory: sessionmaker[Session],
) -> None:
    _, worker_id, _, job_id = _setup(factory)
    with factory() as session:
        candidate = scheduler_dispatch._load_candidates(session)[0]  # pyright: ignore[reportPrivateUsage]
    needs = scheduler_dispatch._needs_of(candidate)  # pyright: ignore[reportPrivateUsage]
    assert not isinstance(needs, str)
    for change in (
        {"status": "DRAINING"},
        {"status": "DISABLED"},
        {"connection_id": None},
    ):
        with factory.begin() as session:
            worker = session.get_one(Worker, worker_id)
            for key, value in change.items():
                setattr(worker, key, value)
        assert (
            scheduler_dispatch.attempt_placement(factory, candidate, needs, worker_id)
            is Outcome.WORKER_UNFIT
        )
        with factory.begin() as session:
            worker = session.get_one(Worker, worker_id)
            worker.status = "ONLINE"
            worker.connection_id = uuid4()
    assert _job(factory, job_id).status == "QUEUED"


def test_tenants_without_capacity_cost_no_locks(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        for _ in range(20):
            make_job(session, tenant, workflow)
    calls: list[UUID] = []
    real = scheduler_dispatch.attempt_placement

    def counting(*args: Any, **kwargs: Any) -> Outcome:
        calls.append(args[1].job_id)
        return real(*args, **kwargs)

    monkeypatch.setattr(scheduler_dispatch, "attempt_placement", counting)

    assert run_dispatch_pass(factory) == 0
    assert calls == []


# ---------------------------------------------------------------- the pause


def _pending_dispatch_row(factory: sessionmaker[Session], age_seconds: int) -> UUID:
    with factory.begin() as session:
        row = OutboxEvent(
            aggregate_type="job",
            aggregate_id=uuid4(),
            event_type="job.dispatched",
            payload={},
            status="pending",
        )
        session.add(row)
        session.flush()
        session.execute(
            text("UPDATE outbox_events SET created_at = now() - make_interval(secs => :s) WHERE id = :id"),
            {"s": age_seconds, "id": row.id},
        )
        return row.id


def test_scheduler_pauses_when_dispatches_go_unsent(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    _, _, _, job_id = _setup(factory)
    row_id = _pending_dispatch_row(factory, 31)
    state = DispatchState()

    assert run_dispatch_pass(factory, state) == 0
    assert run_dispatch_pass(factory, state) == 0
    assert _job(factory, job_id).status == "QUEUED"
    assert caplog.text.count("not being published") == 1  # logged once

    with factory.begin() as session:
        session.execute(
            text("UPDATE outbox_events SET status = 'published' WHERE id = :id"),
            {"id": row_id},
        )

    assert run_dispatch_pass(factory, state) == 1
    assert _job(factory, job_id).status == "DISPATCHED"


def test_a_young_pending_dispatch_does_not_pause_the_scheduler(
    factory: sessionmaker[Session],
) -> None:
    _, _, _, job_id = _setup(factory)
    _pending_dispatch_row(factory, 5)

    assert run_dispatch_pass(factory) == 1
    assert _job(factory, job_id).status == "DISPATCHED"


# ---------------------------------------------------------------- jobs that cannot run


def test_stored_job_with_unsupported_requirements_stays_queued(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(session, tenant)
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(
            session, tenant, workflow, requirements={"worker_pool": "linux-general"}
        ).id
    state = DispatchState()

    assert run_dispatch_pass(factory, state) == 0
    assert run_dispatch_pass(factory, state) == 0

    job = _job(factory, job_id)
    assert job.status == "QUEUED"
    assert job.scheduling_reason == REQUIREMENTS_UNSUPPORTED
    assert _attempts(factory, job_id) == []
    assert caplog.text.count(f"job {job_id} has requirements") == 1


def test_unsendable_job_is_failed_not_looped(
    factory: sessionmaker[Session],
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(session, tenant)
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(
            session, tenant, workflow, input_payload={"blob": "x" * 70_000}
        ).id
        broken_id = make_job(
            session, tenant, workflow, execution_config={"mode": "no-such-mode"}
        ).id

    assert run_dispatch_pass(factory) == 0
    assert run_dispatch_pass(factory) == 0

    for failed in (job_id, broken_id):
        job = _job(factory, failed)
        assert job.status == "FAILED"
        assert job.finished_at is not None
        assert _attempts(factory, failed) == []
    with factory() as session:
        failed_events = list(
            session.scalars(
                select(JobEvent).where(
                    JobEvent.job_id == job_id, JobEvent.event_type == "job.failed"
                )
            )
        )
        outbox = session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.event_type == "job.dispatched")
        )
    assert len(failed_events) == 1
    assert failed_events[0].payload["error_code"] == "JOB_NOT_DISPATCHABLE"
    assert outbox == 0


@pytest.mark.parametrize("worker_online", [False, True])
def test_unsendable_job_fails_even_when_no_worker_could_take_it(
    factory: sessionmaker[Session], worker_online: bool
) -> None:
    """With no worker at all, or only an incompatible one, an unsendable job is
    failed instead of waiting for a worker; a sendable job still waits."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        if worker_online:
            make_worker(
                session,
                tenant,
                capabilities=full_capabilities(browsers=["firefox"]),
            )
        _, workflow = make_workflow(session, tenant)
        big_id = make_job(
            session, tenant, workflow, input_payload={"blob": "x" * 70_000}
        ).id
        broken_id = make_job(
            session, tenant, workflow, execution_config={"mode": "no-such-mode"}
        ).id
        fine_id = make_job(session, tenant, workflow).id

    assert run_dispatch_pass(factory) == 0

    for failed in (big_id, broken_id):
        assert _job(factory, failed).status == "FAILED"
        assert _attempts(factory, failed) == []
    assert _job(factory, fine_id).status == "QUEUED"
    assert _job(factory, fine_id).scheduling_reason is not None


def test_unsendable_job_with_unsupported_requirements_fails(
    factory: sessionmaker[Session],
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(
            session,
            tenant,
            workflow,
            requirements={"worker_pool": "x"},
            input_payload={"blob": "x" * 70_000},
        ).id
        kept_id = make_job(
            session, tenant, workflow, requirements={"worker_pool": "x"}
        ).id

    assert run_dispatch_pass(factory) == 0

    assert _job(factory, job_id).status == "FAILED"
    assert _job(factory, kept_id).status == "QUEUED"
    assert _job(factory, kept_id).scheduling_reason == REQUIREMENTS_UNSUPPORTED


def test_a_sendable_job_without_a_worker_is_checked_once_and_not_claimed(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(session, tenant, workflow).id
    claims: list[object] = []
    checks: list[object] = []
    real = scheduler_dispatch.check_sendable

    def claim(_session: Session, candidate: Candidate) -> object:
        claims.append(candidate.job_id)
        return Outcome.SKIPPED

    def check(**values: Any) -> None:
        checks.append(values["job_id"])
        real(**values)

    monkeypatch.setattr(scheduler_dispatch, "_claim", claim)
    monkeypatch.setattr(scheduler_dispatch, "check_sendable", check)
    state = DispatchState()

    assert run_dispatch_pass(factory, state) == 0
    assert run_dispatch_pass(factory, state) == 0

    assert claims == []
    assert checks == [job_id]
    assert state.sendable_checked == {job_id}


def test_the_claim_step_never_asks_the_artifact_store(
    factory: sessionmaker[Session],
) -> None:
    """A job that wants screenshots is placed with no store at all: the upload URL is
    only reserved when it is placed and made when it is sent, so a store error cannot
    make a job unsendable (the plan's transient-error case does not arise)."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(session, tenant)
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(
            session, tenant, workflow, artifact_policy={"screenshots": "always"}
        ).id

    assert run_dispatch_pass(factory) == 1
    assert _job(factory, job_id).status == "DISPATCHED"


# ---------------------------------------------------------------- capacity


def test_attempt_without_a_lease_is_not_expired_and_not_counted(
    factory: sessionmaker[Session],
) -> None:
    from browserfleet_api.scheduler.capacity import count_active
    from browserfleet_api.scheduler.expiry import expire_dispatches

    tenant_id, worker_id, workflow_id, job_id = _setup(factory, max_concurrency=1)
    with factory.begin() as session:
        old_job = make_job(
            session,
            session.get_one(Tenant, tenant_id),
            session.get_one(Workflow, workflow_id),
        )
        old_job.status = "DISPATCHED"
        old_job.assigned_worker_id = worker_id
        old_job.current_lease_id = uuid4()
        session.add(
            JobAttempt(
                tenant_id=tenant_id,
                job_id=old_job.id,
                attempt_number=1,
                worker_id=worker_id,
                dispatch_id=uuid4(),
                lease_id=old_job.current_lease_id,
                status="DISPATCHED",
                lease_expires_at=None,
            )
        )

    assert expire_dispatches(factory) == 0
    with factory() as session:
        assert count_active(session, tenant_id=tenant_id, worker_id=worker_id) == 0
    assert run_dispatch_pass(factory) == 1  # the one slot is free
    assert _job(factory, job_id).status == "DISPATCHED"


def test_an_expired_lease_frees_the_slot(factory: sessionmaker[Session]) -> None:
    tenant_id, worker_id, workflow_id, job_id = _setup(factory, max_concurrency=1)
    with factory.begin() as session:
        old = make_job(
            session,
            session.get_one(Tenant, tenant_id),
            session.get_one(Workflow, workflow_id),
        )
        old.status = "RUNNING"
        session.add(
            JobAttempt(
                tenant_id=tenant_id,
                job_id=old.id,
                attempt_number=1,
                worker_id=worker_id,
                dispatch_id=uuid4(),
                lease_id=uuid4(),
                status="RUNNING",
                lease_expires_at=datetime.now(UTC) - timedelta(seconds=5),
            )
        )

    assert run_dispatch_pass(factory) == 1
    assert _job(factory, job_id).status == "DISPATCHED"


def test_a_pass_never_gives_a_worker_more_than_its_limit(
    factory: sessionmaker[Session],
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        worker = make_worker(session, tenant, max_concurrency=3)
        _, workflow = make_workflow(session, tenant)
        jobs = [make_job(session, tenant, workflow).id for _ in range(8)]
        worker_id = worker.id

    assert run_dispatch_pass(factory) == 3
    assert run_dispatch_pass(factory) == 0

    with factory() as session:
        statuses = [session.get_one(Job, job_id).status for job_id in jobs]
        assert session.get_one(Worker, worker_id).last_assigned_at is not None
    assert statuses.count("DISPATCHED") == 3
    assert statuses.count("QUEUED") == 5
    with factory() as session:
        reasons = {session.get_one(Job, j).scheduling_reason for j in jobs}
    assert reasons == {None, NO_FREE_CAPACITY}


def test_the_advertised_limit_is_used_when_lower_and_capped_at_100(
    factory: sessionmaker[Session],
) -> None:
    from browserfleet_api.scheduler.capacity import capacity_limit

    assert capacity_limit(10, {"max_concurrency": 2}) == 2
    assert capacity_limit(2, {"max_concurrency": 10}) == 2
    assert capacity_limit(500, {"max_concurrency": 400}) == 100
    assert capacity_limit(5, {"max_concurrency": "many"}) == 5
    assert capacity_limit(5, {"max_concurrency": True}) == 5
    assert capacity_limit(5, {"max_concurrency": 0}) == 5
    assert capacity_limit(5, {}) == 5


def _blocked_waiters(engine: Engine) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text(
                    "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a "
                    "ON a.pid = l.pid WHERE NOT l.granted "
                    "AND a.datname = current_database()"
                )
            ).scalar_one()
        )


def _wait_for_waiters(engine: Engine, at_least: int) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _blocked_waiters(engine) >= at_least:
            return
        time.sleep(0.02)
    pytest.fail("no session is waiting for a lock")


def test_concurrent_schedulers_cannot_exceed_worker_capacity(
    factory: sessionmaker[Session],
    migrated_engine: Engine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two schedulers race for the last slot: the second waits on the worker row,
    then counts again and finds it taken."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        worker = make_worker(session, tenant, max_concurrency=1)
        _, workflow = make_workflow(session, tenant)
        first = make_job(session, tenant, workflow).id
        second = make_job(session, tenant, workflow).id
        worker_id = worker.id
    holding = threading.Event()
    release = threading.Event()
    real = scheduler_dispatch.dispatch_queued_job

    def slow(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        if threading.current_thread().name == "scheduler-one":
            holding.set()
            assert release.wait(15)
        return result

    monkeypatch.setattr(scheduler_dispatch, "dispatch_queued_job", slow)
    outcomes: dict[str, Outcome] = {}

    def place(name: str, job_id: UUID) -> None:
        outcomes[name] = assign(factory, job_id, worker_id)

    one = threading.Thread(target=place, args=("one", first), name="scheduler-one")
    two = threading.Thread(target=place, args=("two", second), name="scheduler-two")
    one.start()
    assert holding.wait(15)
    two.start()
    _wait_for_waiters(migrated_engine, 1)  # the second is really blocked
    assert "two" not in outcomes
    release.set()
    one.join(15)
    two.join(15)

    assert outcomes == {"one": Outcome.PLACED, "two": Outcome.WORKER_FULL}
    assert len(_attempts(factory, first)) == 1
    assert _attempts(factory, second) == []


@pytest.mark.parametrize("round_number", range(20))
def test_two_schedulers_never_claim_the_same_job(
    factory: sessionmaker[Session], round_number: int
) -> None:
    del round_number
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(session, tenant, max_concurrency=50)
        make_worker(session, tenant, max_concurrency=50)
        _, workflow = make_workflow(session, tenant)
        jobs = [make_job(session, tenant, workflow).id for _ in range(12)]
    placed: list[int] = []
    barrier = threading.Barrier(2)

    def schedule() -> None:
        barrier.wait(10)
        placed.append(run_dispatch_pass(factory))

    threads = [threading.Thread(target=schedule) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    # A job the other holds is left for the next pass.
    while run_dispatch_pass(factory):
        pass

    assert sum(placed) <= len(jobs)
    for job_id in jobs:
        assert _job(factory, job_id).status == "DISPATCHED"
        assert len(_attempts(factory, job_id)) == 1
    with factory() as session:
        dispatched = session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.event_type == "job.dispatched")
        )
    assert dispatched == len(jobs)


def test_heartbeat_during_assignment_does_not_deadlock(
    factory: sessionmaker[Session],
    migrated_engine: Engine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from browserfleet_api.workers.protocol import HeartbeatPayload
    from browserfleet_api.workers.service import WorkerPrincipal, record_heartbeat

    tenant_id, worker_id, _, job_id = _setup(factory)
    with factory.begin() as session:
        connection_id = session.get_one(Worker, worker_id).connection_id
        credential = WorkerCredential(
            tenant_id=tenant_id,
            worker_id=worker_id,
            key_prefix="bfw_test_hb_cred",
            secret_hash=hashlib.sha256(b"bfw_test_hb_cred_0001").hexdigest(),
        )
        session.add(credential)
        session.flush()
        credential_id = credential.id
    holding = threading.Event()
    release = threading.Event()
    real = scheduler_dispatch.dispatch_queued_job

    def slow(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        holding.set()
        assert release.wait(15)
        return result

    monkeypatch.setattr(scheduler_dispatch, "dispatch_queued_job", slow)
    outcome: list[Outcome] = []
    placer = threading.Thread(target=lambda: outcome.append(assign(factory, job_id)))
    placer.start()
    assert holding.wait(15)
    done = threading.Event()
    principal = WorkerPrincipal(
        tenant_id=tenant_id, worker_id=worker_id, credential_id=credential_id
    )
    assert connection_id is not None

    def beat() -> None:
        record_heartbeat(
            factory,
            principal,
            connection_id,
            HeartbeatPayload(status="ONLINE", free_concurrency=0),
        )
        done.set()

    heartbeat = threading.Thread(target=beat)
    heartbeat.start()
    _wait_for_waiters(migrated_engine, 1)  # the heartbeat waits for the assignment
    assert not done.is_set()
    release.set()
    placer.join(15)
    heartbeat.join(15)

    assert outcome == [Outcome.PLACED]
    assert done.is_set()


# ---------------------------------------------------------------- the family lock


def test_disable_is_not_starved_by_steady_dispatching(
    factory: sessionmaker[Session], migrated_engine: Engine  # noqa: F811
) -> None:
    """A pending disable is ahead of every shared request that arrives after it."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        family, _ = make_workflow(session, tenant)
        family_id = family.id
    first_held = threading.Event()
    release_first = threading.Event()
    order: list[str] = []

    def shared(name: str, hold: threading.Event | None) -> None:
        with factory.begin() as session:
            lock_family_shared(session, family_id)
            order.append(name)
            if hold is not None:
                first_held.set()
                assert release_first.wait(15)

    def exclusive() -> None:
        with factory.begin() as session:
            lock_family_exclusive(session, family_id)
            order.append("disable")

    holder = threading.Thread(target=shared, args=("first", release_first))
    holder.start()
    assert first_held.wait(15)
    disable = threading.Thread(target=exclusive)
    disable.start()
    _wait_for_waiters(migrated_engine, 1)  # the disable is queued
    later = threading.Thread(target=shared, args=("later", None))
    later.start()
    _wait_for_waiters(migrated_engine, 2)  # the later shared request queues behind it
    assert order == ["first"]
    release_first.set()
    for thread in (holder, disable, later):
        thread.join(15)

    assert order == ["first", "disable", "later"]


def test_disable_completes_promptly_while_jobs_are_submitted_and_placed(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(session, tenant, max_concurrency=100)
        family, workflow = make_workflow(session, tenant)
        _api_key(session, tenant)
        family_id, workflow_name = family.id, family.name
    stop = threading.Event()

    def submitter() -> None:
        body = {
            "workflow": {"name": workflow_name, "version": "1.0.0"},
            "execution": {},
            "requirements": {},
            "input": {},
            "retry_policy": {},
        }
        while not stop.is_set():
            client.post("/api/v1/jobs", json=body, headers=AUTH)

    def scheduler() -> None:
        while not stop.is_set():
            run_dispatch_pass(factory)

    threads = [threading.Thread(target=submitter) for _ in range(3)] + [
        threading.Thread(target=scheduler) for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    try:
        time.sleep(1)
        started = time.monotonic()
        response = client.post(f"/api/v1/workflows/{family_id}/disable", headers=AUTH)
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        for thread in threads:
            thread.join(30)

    assert response.status_code == 204
    assert elapsed < 5
    rejected = client.post(
        "/api/v1/jobs",
        json={
            "workflow": {"name": workflow_name, "version": "1.0.0"},
            "execution": {},
            "requirements": {},
            "input": {},
            "retry_policy": {},
        },
        headers=AUTH,
    )
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "WORKFLOW_DISABLED"
    del workflow


def test_retry_and_scheduler_do_not_deadlock(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    """Retries of failed jobs against a scheduler placing queued ones, same workflow."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(session, tenant, max_concurrency=100)
        _, workflow = make_workflow(session, tenant)
        _api_key(session, tenant)
        failed: list[UUID] = []
        for _ in range(15):
            job = make_job(session, tenant, workflow)
            job.status = "FAILED"
            failed.append(job.id)
    stop = threading.Event()
    errors: list[BaseException] = []

    def scheduler() -> None:
        try:
            while not stop.is_set():
                run_dispatch_pass(factory)
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    thread = threading.Thread(target=scheduler)
    thread.start()
    try:
        for job_id in failed:
            version = _job(factory, job_id).version
            response = client.post(
                f"/api/v1/jobs/{job_id}/retry",
                headers={**AUTH, "If-Match": f'"{version}"'},
            )
            assert response.status_code == 202, response.text
    finally:
        stop.set()
        thread.join(30)

    assert errors == []
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and not all(
        _job(factory, job_id).status == "DISPATCHED" for job_id in failed
    ):
        run_dispatch_pass(factory)
    assert all(_job(factory, job_id).status == "DISPATCHED" for job_id in failed)


# ---------------------------------------------------------------- the reason field


def test_reason_is_set_without_bumping_the_version(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        _api_key(session, tenant)
        job_id = make_job(session, tenant, workflow).id
    before = _job(factory, job_id)
    with factory() as session:
        events_before = session.scalar(
            select(func.count()).select_from(JobEvent).where(JobEvent.job_id == job_id)
        )

    run_dispatch_pass(factory)

    after = _job(factory, job_id)
    assert after.scheduling_reason == NO_WORKER_ONLINE
    assert after.version == before.version
    assert after.updated_at == before.updated_at
    detail = client.get(f"/api/v1/jobs/{job_id}", headers=AUTH)
    assert detail.json()["scheduling_reason"] == NO_WORKER_ONLINE
    assert detail.headers["ETag"] == f'"{before.version}"'
    listed = client.get("/api/v1/jobs", headers=AUTH).json()["items"]
    assert listed[0]["scheduling_reason"] == NO_WORKER_ONLINE
    with factory() as session:
        events = session.scalar(
            select(func.count()).select_from(JobEvent).where(JobEvent.job_id == job_id)
        )
    assert events == events_before  # no event, no outbox row


def test_reason_is_cleared_when_the_job_is_dispatched(
    factory: sessionmaker[Session],
) -> None:
    tenant_id, worker_id, _, job_id = _setup(factory)
    with factory.begin() as session:
        session.get_one(Worker, worker_id).status = "OFFLINE"
    run_dispatch_pass(factory)
    assert _job(factory, job_id).scheduling_reason == NO_WORKER_ONLINE
    with factory.begin() as session:
        session.get_one(Worker, worker_id).status = "ONLINE"

    assert run_dispatch_pass(factory) == 1

    job = _job(factory, job_id)
    assert job.status == "DISPATCHED"
    assert job.scheduling_reason is None
    del tenant_id


def test_reason_is_null_unless_the_job_is_queued(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        _api_key(session, tenant)
        job = make_job(session, tenant, workflow)
        job.status = "FAILED"
        job.scheduling_reason = NO_WORKER_ONLINE  # stale, as after an old release
        job_id = job.id

    assert client.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()[
        "scheduling_reason"
    ] is None


def test_cancel_with_the_etag_still_works_while_the_reason_changes(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        _api_key(session, tenant)
        job_id = make_job(session, tenant, workflow).id
    etag = client.get(f"/api/v1/jobs/{job_id}", headers=AUTH).headers["ETag"]
    run_dispatch_pass(factory)  # writes a reason
    assert _job(factory, job_id).scheduling_reason == NO_WORKER_ONLINE

    response = client.post(
        f"/api/v1/jobs/{job_id}/cancel", headers={**AUTH, "If-Match": etag}
    )

    assert response.status_code == 202, response.text
    cancelled = _job(factory, job_id)
    assert cancelled.status == "CANCELLED"
    assert cancelled.scheduling_reason is None


def test_a_reason_write_never_waits_for_a_job_someone_else_holds(
    factory: sessionmaker[Session],
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(session, tenant, workflow).id
    holder = factory()
    holder.begin()
    holder.execute(select(Job).where(Job.id == job_id).with_for_update())
    try:
        started = time.monotonic()
        scheduler_dispatch.write_reasons(
            factory, {(tenant.id, job_id): NO_WORKER_ONLINE}
        )
        assert time.monotonic() - started < 2
    finally:
        holder.rollback()
        holder.close()
    assert _job(factory, job_id).scheduling_reason is None


def test_reason_writes_name_the_tenant_of_each_job(
    factory: sessionmaker[Session],
) -> None:
    with factory.begin() as session:
        mine = make_tenant(session)
        other = make_tenant(session)
        _, workflow = make_workflow(session, other)
        job_id = make_job(session, other, workflow).id

    # The right job id under the wrong tenant changes nothing.
    scheduler_dispatch.write_reasons(factory, {(mine.id, job_id): NO_WORKER_ONLINE})
    assert _job(factory, job_id).scheduling_reason is None

    scheduler_dispatch.write_reasons(factory, {(other.id, job_id): NO_WORKER_ONLINE})
    assert _job(factory, job_id).scheduling_reason == NO_WORKER_ONLINE


def test_disabled_workflow_marking_is_per_tenant_and_skips_inactive_tenants(
    factory: sessionmaker[Session],
) -> None:
    jobs: dict[str, UUID] = {}
    with factory.begin() as session:
        for name, status in (("active", "active"), ("suspended", "suspended")):
            tenant = make_tenant(session, status=status)
            family, workflow = make_workflow(session, tenant)
            family.enabled = False
            jobs[name] = make_job(session, tenant, workflow).id
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        jobs["enabled"] = make_job(session, tenant, workflow).id

    scheduler_dispatch._mark_disabled_workflows(factory)  # pyright: ignore[reportPrivateUsage]

    assert _job(factory, jobs["active"]).scheduling_reason == WORKFLOW_DISABLED
    assert _job(factory, jobs["suspended"]).scheduling_reason is None
    assert _job(factory, jobs["enabled"]).scheduling_reason is None


# ---------------------------------------------------------------- the API around it


def test_dispatch_route_is_gone(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        _api_key(session, tenant)
        job_id = make_job(session, tenant, workflow).id

    response = client.post(f"/api/v1/jobs/{job_id}/dispatch", headers=AUTH)

    assert response.status_code == 404
    assert _job(factory, job_id).status == "QUEUED"


def _submission(**requirements: Any) -> dict[str, Any]:
    return {
        "workflow": {"name": "demo_extraction", "version": "1.0.0"},
        "execution": {},
        "requirements": requirements,
        "input": {},
        "retry_policy": {},
    }


def _api_with_workflow(factory: sessionmaker[Session]) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_workflow(session, tenant)
        _api_key(session, tenant)


@pytest.mark.parametrize(
    "requirements",
    [
        {"worker_pool": "linux-general"},
        {"region": "eu"},
        {"platforms": "linux"},
        {"platforms": [1]},
        {"environments": {"a": 1}},
        {"min_memory_mb": "2048"},
        {"min_memory_mb": True},
        {"min_memory_mb": -1},
        {"workflow_tags": [None]},
    ],
)
def test_unsupported_requirements_are_rejected_at_submit(
    factory: sessionmaker[Session], client: TestClient, requirements: dict[str, Any]
) -> None:
    _api_with_workflow(factory)

    response = client.post(
        "/api/v1/jobs", json=_submission(**requirements), headers=AUTH
    )

    assert response.status_code == 422
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == 0


def test_supported_requirements_are_accepted(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    _api_with_workflow(factory)

    response = client.post(
        "/api/v1/jobs",
        json=_submission(
            platforms=["linux"],
            environments=["docker"],
            min_memory_mb=2048,
            workflow_tags=["gpu"],
        ),
        headers=AUTH,
    )

    assert response.status_code == 202, response.text


def test_validation_error_does_not_echo_requirements(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    _api_with_workflow(factory)
    secret = "very-secret-pool-name"

    response = client.post(
        "/api/v1/jobs", json=_submission(worker_pool=secret), headers=AUTH
    )

    assert response.status_code == 422
    assert secret not in response.text


def test_worker_api_reports_active_jobs(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    tenant_id, worker_id, _, job_id = _setup(factory)
    with factory.begin() as session:
        _api_key(session, session.get_one(Tenant, tenant_id))
    before = client.get(f"/api/v1/workers/{worker_id}", headers=AUTH).json()
    assert before["active_jobs"] == 0

    assert run_dispatch_pass(factory) == 1

    detail = client.get(f"/api/v1/workers/{worker_id}", headers=AUTH).json()
    listed = client.get("/api/v1/workers", headers=AUTH).json()["items"]
    assert detail["active_jobs"] == 1
    assert listed[0]["active_jobs"] == 1
    del job_id


# ---------------------------------------------------------------- a stale scan costs nothing


def test_dispatcher_object_keeps_its_state_between_passes(
    factory: sessionmaker[Session],
) -> None:
    _setup(factory)
    dispatcher = Dispatcher()

    assert dispatcher(factory) == 1
    assert dispatcher(factory) == 0


def test_a_job_the_scan_saw_but_someone_else_took_is_left_alone(
    factory: sessionmaker[Session],
) -> None:
    _, worker_id, _, job_id = _setup(factory)
    with factory() as session:
        candidate = scheduler_dispatch._load_candidates(session)[0]  # pyright: ignore[reportPrivateUsage]
    needs = scheduler_dispatch._needs_of(candidate)  # pyright: ignore[reportPrivateUsage]
    assert not isinstance(needs, str)
    assert scheduler_dispatch.attempt_placement(
        factory, candidate, needs, worker_id
    ) is Outcome.PLACED

    again = scheduler_dispatch.attempt_placement(factory, candidate, needs, worker_id)

    assert again is Outcome.SKIPPED
    assert len(_attempts(factory, job_id)) == 1


# ---------------------------------------------------------------- the process loop and expiry


def _lapsed_dispatch(
    session: Session, tenant: Tenant, workflow: Workflow, worker: Worker, *, ago: int
) -> UUID:
    """A dispatched job whose lease ran out ``ago`` seconds ago."""
    job = make_job(session, tenant, workflow)
    lease_id = uuid4()
    job.status = "DISPATCHED"
    job.attempt_count = 1
    job.assigned_worker_id = worker.id
    job.current_lease_id = lease_id
    session.add(
        JobAttempt(
            tenant_id=tenant.id,
            job_id=job.id,
            attempt_number=1,
            worker_id=worker.id,
            dispatch_id=uuid4(),
            lease_id=lease_id,
            status="DISPATCHED",
            lease_expires_at=datetime.now(UTC) - timedelta(seconds=ago),
        )
    )
    return job.id


def test_failing_rows_do_not_starve_expiry(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from browserfleet_api.scheduler import expiry

    with factory.begin() as session:
        tenant = make_tenant(session)
        worker = make_worker(session, tenant, max_concurrency=100)
        _, workflow = make_workflow(session, tenant)
        bad = {
            _lapsed_dispatch(session, tenant, workflow, worker, ago=10_000 - n)
            for n in range(100)
        }
        good = _lapsed_dispatch(session, tenant, workflow, worker, ago=5)
    real = expiry.expire_dispatch

    def failing(session: Session, **kwargs: Any) -> bool:
        if kwargs["job_id"] in bad:
            raise RuntimeError("this row always fails")
        return real(session, **kwargs)

    monkeypatch.setattr(expiry, "expire_dispatch", failing)

    assert expiry.expire_dispatches(factory) == 1  # the good row, behind 100 bad ones

    assert _job(factory, good).status == "QUEUED"
    assert all(_job(factory, job_id).status == "DISPATCHED" for job_id in list(bad)[:5])


def test_expiry_pages_walk_past_rows_in_order(factory: sessionmaker[Session]) -> None:
    from browserfleet_api.jobs.service import find_expired_dispatches

    with factory.begin() as session:
        tenant = make_tenant(session)
        worker = make_worker(session, tenant, max_concurrency=100)
        _, workflow = make_workflow(session, tenant)
        for n in range(5):
            _lapsed_dispatch(session, tenant, workflow, worker, ago=100 - n)
    with factory() as session:
        first = find_expired_dispatches(session, limit=2)
        second = find_expired_dispatches(session, limit=2, after=(first[-1][3], first[-1][2]))
        third = find_expired_dispatches(session, limit=2, after=(second[-1][3], second[-1][2]))

    seen = [row[2] for row in first + second + third]
    assert len(seen) == 5
    assert len(set(seen)) == 5


@pytest.mark.parametrize("busy_pass", ["expiry", "dispatch"])
def test_expiry_cannot_starve_dispatch_and_back(busy_pass: str) -> None:
    from browserfleet_api.scheduler import main as scheduler_main

    stop = threading.Event()
    calls = {"expiry": 0, "dispatch": 0}

    def counted(name: str, full: int) -> Callable[[object], int]:
        def run_pass(_: object) -> int:
            calls[name] += 1
            if calls["expiry"] >= 5 and calls["dispatch"] >= 5:
                stop.set()
            return full if busy_pass == name else 0

        return run_pass

    scheduler_main.run(
        Any,  # type: ignore[arg-type]
        stop,
        interval=60,
        step=counted("expiry", scheduler_main.PASS_LIMIT),
        dispatch=counted("dispatch", scheduler_main.PLACE_LIMIT),
    )

    # The loop never waited (interval 60 s), yet each pass ran as often as the other.
    assert calls["expiry"] >= 5
    assert calls["dispatch"] >= 5


def test_a_dispatch_pass_that_keeps_failing_does_not_stop_expiry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from browserfleet_api.scheduler import main as scheduler_main

    stop = threading.Event()
    expired = [0]

    def step(_: object) -> int:
        expired[0] += 1
        if expired[0] >= 3:
            stop.set()
        return 0

    def broken(_: object) -> int:
        raise ConnectionError("database briefly unavailable")

    scheduler_main.run(
        Any, stop, interval=0.01, step=step, dispatch=broken  # type: ignore[arg-type]
    )

    assert expired[0] >= 3
    assert "scheduler pass failed" in caplog.text


def test_a_worker_row_held_too_long_skips_the_job_for_this_pass(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, worker_id, _, job_id = _setup(factory)
    monkeypatch.setattr(scheduler_dispatch, "LOCK_TIMEOUT", "300ms")
    holder = factory()
    holder.begin()
    holder.execute(select(Worker).where(Worker.id == worker_id).with_for_update())
    try:
        started = time.monotonic()
        outcome = assign(factory, job_id, worker_id)
        waited = time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()

    assert outcome is Outcome.SKIPPED
    assert 0.25 < waited < 5
    assert _job(factory, job_id).status == "QUEUED"
    assert _attempts(factory, job_id) == []
    assert run_dispatch_pass(factory) == 1  # the next pass places it


@pytest.mark.parametrize("path", ["submit", "placement", "retry", "promotion"])
def test_every_path_into_the_queue_waits_for_a_pending_disable(
    factory: sessionmaker[Session],
    client: TestClient,
    migrated_engine: Engine,  # noqa: F811
    path: str,
) -> None:
    """Hold only the exclusive family lock (no row lock): each path must queue behind it."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(session, tenant)
        family, workflow = make_workflow(session, tenant)
        _api_key(session, tenant)
        queued = make_job(session, tenant, workflow).id
        failed_job = make_job(session, tenant, workflow)
        failed_job.status = "FAILED"
        failed_id = failed_job.id
        waiting_job = make_job(
            session,
            tenant,
            workflow,
            available_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        waiting_job.status = "RETRY_PENDING"
        family_id, family_name = family.id, family.name
    version = _job(factory, failed_id).version
    done = threading.Event()

    def run_path() -> None:
        if path == "submit":
            client.post("/api/v1/jobs", json=_submission(), headers=AUTH)
        elif path == "placement":
            assign(factory, queued, skip_backoff=False)
        elif path == "promotion":
            assert promote_due_retries(factory) == 1
        else:
            client.post(
                f"/api/v1/jobs/{failed_id}/retry",
                headers={**AUTH, "If-Match": f'"{version}"'},
            )
        done.set()

    del family_name
    with factory() as disable:
        blocker_pid = disable.execute(text("SELECT pg_backend_pid()")).scalar_one()
        lock_family_exclusive(disable, family_id)
        thread = threading.Thread(target=run_path)
        thread.start()
        deadline = time.monotonic() + 10
        while _waiters_behind(migrated_engine, blocker_pid) < 1:
            assert time.monotonic() < deadline, f"{path} never reached the family lock"
            time.sleep(0.02)
        assert not done.is_set()
        disable.rollback()
    thread.join(15)

    assert done.is_set()


def _waiters_behind(engine: Engine, blocker_pid: int) -> int:
    with engine.connect() as connection:
        return int(
            connection.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE :blocker = ANY(pg_blocking_pids(pid))"
                ),
                {"blocker": blocker_pid},
            ).scalar_one()
        )
