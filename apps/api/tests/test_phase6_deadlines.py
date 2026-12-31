# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 6 slice 3: a job may carry a deadline (ADR-0010)."""

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import pytest
from browserfleet_api.broker.consumer import plan_dispatch
from browserfleet_api.broker.messages import DispatchMessage
from browserfleet_api.db.models import (
    Job,
    JobAttempt,
    Tenant,
    Worker,
    WorkerCredential,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs.categories import ErrorCategory, categorize
from browserfleet_api.jobs.service import (
    expire_deadline,
    find_due_retries,
    find_overdue_jobs,
    record_job_accepted,
)
from browserfleet_api.scheduler import dispatch as scheduler_dispatch
from browserfleet_api.scheduler import main as scheduler_main
from browserfleet_api.scheduler.deadline import time_out_overdue_jobs
from database_support import fresh_migrated_engine  # noqa: F401  (fixture)
from fastapi.testclient import TestClient
from scheduling_support import credential_of, run_dispatch_pass
from sqlalchemy import Engine, event, select, update
from sqlalchemy.orm import Session, sessionmaker
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    FEATURES,
    Seed,
    _assign,
    _dispatch,
    _register,
    api_client,
    make_schedulable,
    seed,
)
from test_phase5_leases import _accept, _attempts, _job
from test_phase5_scheduler import (  # noqa: F401  (fixtures)
    AUTH,
    _api_with_workflow,
    _setup,
    _submission,
    client,
    factory,
    migrated_engine,
)
from test_phase6_cancellation import _cancel, _connect, _run
from test_phase6_loss import CONFIRM, _lose, _race, _retry, _silent
from test_phase6_retry import (
    _event_rows,
    _fail,
    _make_safe,
    _promote,
    _waiting_retry,
)


def _in(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()


def _set_deadline(engine: Engine, job_id: UUID, seconds: float) -> None:
    """Negative: already past. Set directly, since submitting refuses the past."""
    with Session(engine) as session, session.begin():
        session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(deadline_at=datetime.now(UTC) + timedelta(seconds=seconds))
        )


def _overdue(engine: Engine) -> int:
    return time_out_overdue_jobs(create_session_factory(engine))


def _submit(
    client: TestClient, deadline: Any, key: str | None = None
) -> Any:
    headers = {**AUTH, **({"Idempotency-Key": key} if key else {})}
    return client.post(
        "/api/v1/jobs",
        json={**_submission(), "deadline_at": deadline},
        headers=headers,
    )


# ------------------------------------------------------------------------ submitting


def test_a_deadline_is_stored_and_returned_by_the_detail(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    _api_with_workflow(factory)
    deadline = datetime.now(timezone(timedelta(hours=5))) + timedelta(hours=1)

    accepted = _submit(client, deadline.isoformat())
    without = client.post("/api/v1/jobs", json=_submission(), headers=AUTH)

    assert accepted.status_code == 202, accepted.text
    detail = client.get(f"/api/v1/jobs/{accepted.json()['id']}", headers=AUTH).json()
    assert detail["deadline_at"] == deadline.astimezone(UTC).isoformat().replace(
        "+00:00", "Z"
    )
    other = client.get(f"/api/v1/jobs/{without.json()['id']}", headers=AUTH).json()
    assert other["deadline_at"] is None
    listed = client.get("/api/v1/jobs", headers=AUTH).json()["items"]
    assert all("deadline_at" not in item for item in listed)


@pytest.mark.parametrize(
    "deadline",
    [
        "2999-01-01T00:00:00",  # no time zone
        "2999-01-01",
        32_503_680_000,
        "32503680000",
        "9999-12-31T23:59:59-01:00",  # past the last year once in UTC
        "soon",
    ],
)
def test_a_deadline_needs_a_date_time_with_a_zone(
    factory: sessionmaker[Session], client: TestClient, deadline: Any
) -> None:
    _api_with_workflow(factory)

    response = _submit(client, deadline)

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_a_deadline_in_the_past_is_refused(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    _api_with_workflow(factory)

    response = _submit(client, _in(-1))

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "DEADLINE_PASSED"
    with factory() as session:
        assert session.scalars(select(Job)).all() == []


def test_a_replay_after_the_deadline_returns_the_job(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    _api_with_workflow(factory)
    deadline = _in(3600)
    first = _submit(client, deadline, "key-1")
    assert first.status_code == 202, first.text
    with factory.begin() as session:
        # As if the hour had gone by: the stored deadline is what the replay names.
        past = datetime.now(UTC) - timedelta(seconds=5)
        session.execute(update(Job).values(deadline_at=past))

    replay = _submit(client, past.isoformat(), "key-1")

    assert replay.status_code == 202, replay.text
    assert replay.json()["id"] == first.json()["id"]
    for other in (_in(3600), None):
        conflict = _submit(client, other, "key-1")
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


# -------------------------------------------------------------------- waiting jobs


def _assert_timed_out(engine: Engine, job_id: UUID) -> None:
    job = _job(engine, job_id)
    assert job.status == "TIMED_OUT"
    assert job.finished_at is not None
    assert (job.current_lease_id, job.available_at) == (None, None)
    [event] = _event_rows(engine, job_id, "job.timed_out")
    assert (event.source, event.payload["error_code"]) == (
        "scheduler",
        "DEADLINE_PASSED",
    )
    assert categorize("DEADLINE_PASSED") is ErrorCategory.TIMEOUT


@pytest.mark.parametrize("waiting", ["queued", "retry_pending", "dispatched"])
@pytest.mark.parametrize("blocked", [None, "workflow", "tenant"])
def test_deadline_ends_a_waiting_job(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    waiting: str,
    blocked: str | None,
) -> None:
    """Whether or not the workflow is enabled or the tenant active."""
    if waiting == "retry_pending":
        _waiting_retry(api_client, migrated_engine, seed)
    elif waiting == "dispatched":
        make_schedulable(migrated_engine, seed.worker_id)
        _assign(api_client, seed.job_id)
    with Session(migrated_engine) as session, session.begin():
        if blocked == "workflow":
            session.execute(update(WorkflowFamily).values(enabled=False))
        elif blocked == "tenant":
            session.execute(update(Tenant).values(status="suspended"))
    _set_deadline(migrated_engine, seed.job_id, 3600)
    assert _overdue(migrated_engine) == 0
    _set_deadline(migrated_engine, seed.job_id, -1)

    assert _overdue(migrated_engine) == 1
    assert _overdue(migrated_engine) == 0

    _assert_timed_out(migrated_engine, seed.job_id)
    attempts = _attempts(migrated_engine, seed.job_id)
    if waiting == "dispatched":
        [attempt] = attempts
        assert (attempt.status, attempt.error_code) == ("EXPIRED", "DEADLINE_PASSED")
        assert attempt.outcome_unknown is False
        assert attempt.error_message and attempt.finished_at is not None


def test_deadline_leaves_a_running_and_a_cancelling_job(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with _connect(api_client) as websocket:
        _run(api_client, websocket, seed, features=FEATURES)
        _set_deadline(migrated_engine, seed.job_id, -1)
        assert _overdue(migrated_engine) == 0
        _cancel(api_client, migrated_engine, seed.job_id)
        assert _overdue(migrated_engine) == 0

    assert _job(migrated_engine, seed.job_id).status == "CANCEL_REQUESTED"


def test_deadline_leaves_a_dispatch_with_no_lease(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    make_schedulable(migrated_engine, seed.worker_id)
    _assign(api_client, seed.job_id)
    with Session(migrated_engine) as session, session.begin():
        session.execute(update(JobAttempt).values(lease_expires_at=None))
    _set_deadline(migrated_engine, seed.job_id, -1)

    assert _overdue(migrated_engine) == 0
    assert _job(migrated_engine, seed.job_id).status == "DISPATCHED"


def _expiry_of_deadline(
    engine: Engine, job_id: UUID
) -> Callable[[Session], bool]:
    tenant_id = _job(engine, job_id).tenant_id
    return lambda session: expire_deadline(
        session, tenant_id=tenant_id, job_id=job_id
    )


def test_deadline_is_applied_once(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """Two schedulers find the same job."""
    _set_deadline(migrated_engine, seed.job_id, -1)
    expire = _expiry_of_deadline(migrated_engine, seed.job_id)

    assert _race(migrated_engine, expire, expire) == (True, False)

    assert len(_event_rows(migrated_engine, seed.job_id, "job.timed_out")) == 1


# ---------------------------------------------------------------- no run starts late


def test_a_job_past_its_deadline_is_not_placed(
    factory: sessionmaker[Session],
) -> None:
    _, _, _, job_id = _setup(factory)
    with factory.begin() as session:
        session.execute(
            update(Job).values(deadline_at=datetime.now(UTC) - timedelta(seconds=1))
        )

    assert run_dispatch_pass(factory) == 0
    with factory() as session:
        assert session.get_one(Job, job_id).status == "QUEUED"


def test_a_deadline_that_passes_between_scan_and_claim_stops_the_placement(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, _, job_id = _setup(factory)
    original = scheduler_dispatch.lock_family_shared

    def passes_meanwhile(session: Session, family_id: UUID) -> None:
        original(session, family_id)
        with factory.begin() as other:
            other.execute(
                update(Job).values(deadline_at=datetime.now(UTC))
            )

    monkeypatch.setattr(scheduler_dispatch, "lock_family_shared", passes_meanwhile)

    assert run_dispatch_pass(factory) == 0
    with factory() as session:
        assert session.get_one(Job, job_id).status == "QUEUED"


def test_a_grant_after_the_deadline_is_refused(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=FEATURES)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _set_deadline(migrated_engine, seed.job_id, -1)

        _, answer = _accept(websocket, seed, dispatch)

        assert answer["granted"] is False
    assert _job(migrated_engine, seed.job_id).status == "DISPATCHED"
    assert _overdue(migrated_engine) == 1
    _assert_timed_out(migrated_engine, seed.job_id)


@pytest.mark.parametrize("first", ["grant", "deadline"])
def test_grant_and_deadline_race(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, first: str
) -> None:
    """A granted run or ``TIMED_OUT``, never both."""
    make_schedulable(migrated_engine, seed.worker_id)
    _assign(api_client, seed.job_id)
    [attempt] = _attempts(migrated_engine, seed.job_id)
    _set_deadline(migrated_engine, seed.job_id, 3600 if first == "grant" else -1)
    expire = _expiry_of_deadline(migrated_engine, seed.job_id)

    def grant(session: Session) -> bool:
        return record_job_accepted(
            session,
            tenant_id=attempt.tenant_id,
            worker_id=seed.worker_id,
            credential_id=credential_of(session, seed.worker_id),
            job_id=seed.job_id,
            dispatch_id=attempt.dispatch_id,
            lease_id=attempt.lease_id,
            execution_id=UUID(int=1),
        ).granted

    if first == "grant":

        def grant_then_pass(session: Session) -> bool:
            granted = grant(session)
            # The deadline passes while the grant still holds the job.
            session.execute(
                update(Job)
                .where(Job.id == seed.job_id)
                .values(deadline_at=datetime.now(UTC) - timedelta(seconds=1))
            )
            return granted

        assert _race(migrated_engine, grant_then_pass, expire) == (True, False)
        expected = ("RUNNING", "RUNNING")
    else:
        assert _race(migrated_engine, expire, grant) == (True, False)
        expected = ("TIMED_OUT", "EXPIRED")

    [after] = _attempts(migrated_engine, seed.job_id)
    assert (_job(migrated_engine, seed.job_id).status, after.status) == expected


# ---------------------------------------------------------------------- the indexes


@pytest.mark.parametrize(
    ("find", "index"),
    [
        (find_due_retries, "ix_jobs_retry_due"),
        (find_overdue_jobs, "ix_jobs_waiting_deadline"),
    ],
)
def test_the_pass_reads_its_index(
    fresh_migrated_engine: Engine, find: Callable[[Session], object], index: str
) -> None:
    """Both run every second, so neither may scan all jobs."""
    # A schema of its own: statistics left by other tests' rows change the plan.
    migrated_engine = fresh_migrated_engine
    emitted: list[tuple[str, dict[str, Any]]] = []

    def keep(*args: Any) -> None:
        emitted.append((args[2], args[3]))

    event.listen(migrated_engine, "before_cursor_execute", keep)
    try:
        with Session(migrated_engine) as session:
            find(session)
    finally:
        event.remove(migrated_engine, "before_cursor_execute", keep)
    [(statement, parameters)] = [item for item in emitted if "FROM jobs" in item[0]]

    with migrated_engine.connect() as connection:
        # The tables are empty, where a scan would otherwise be cheapest.
        connection.exec_driver_sql("SET LOCAL enable_seqscan = off")
        plan = connection.exec_driver_sql(f"EXPLAIN {statement}", parameters)
        text = "\n".join(plan.scalars())
    assert index in text, text


# -------------------------------------------------------------------- the run limit


@pytest.mark.parametrize("left", [20.5, 3600.0])
def test_deadline_shortens_a_run(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, left: float
) -> None:
    """To what is left, rounded up; a later deadline changes nothing."""
    _set_deadline(migrated_engine, seed.job_id, left)
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=FEATURES)

        dispatch = _dispatch(api_client, websocket, seed.job_id)

    seconds = dispatch["execution"]["timeout_seconds"]
    if left > 300:
        assert seconds == 300
    else:
        assert 15 <= seconds <= 21


def test_the_consumer_drops_a_dispatch_past_the_deadline(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    make_schedulable(migrated_engine, seed.worker_id)
    _assign(api_client, seed.job_id)
    [attempt] = _attempts(migrated_engine, seed.job_id)
    with Session(migrated_engine) as session, session.begin():
        worker = session.get_one(Worker, seed.worker_id)
        connection_id = worker.connection_id
        worker.capabilities = {**worker.capabilities, "features": FEATURES}
        credential_id = session.scalars(select(WorkerCredential.id)).one()
    assert connection_id is not None
    message = DispatchMessage(
        tenant_id=attempt.tenant_id,
        worker_id=seed.worker_id,
        job_id=seed.job_id,
        dispatch_id=attempt.dispatch_id,
        lease_id=attempt.lease_id,
    )
    factory = create_session_factory(migrated_engine)
    planned = plan_dispatch(
        factory, message, connection_id=connection_id, credential_id=credential_id
    )
    assert not isinstance(planned, str), planned

    _set_deadline(migrated_engine, seed.job_id, -1)
    dropped = plan_dispatch(
        factory, message, connection_id=connection_id, credential_id=credential_id
    )

    assert dropped == "the job's deadline has passed"


# ------------------------------------------------------------- deadline and retries


def test_deadline_beats_backoff(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """A retry that could only start late is not scheduled: the job ends as it did."""
    _make_safe(migrated_engine, seed.job_id)
    # The first backoff is at least 2.5 s.
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _set_deadline(migrated_engine, seed.job_id, 2)
        _fail(websocket, seed, execution, "WORKFLOW_ERROR")

    assert _job(migrated_engine, seed.job_id).status == "FAILED"
    assert _event_rows(migrated_engine, seed.job_id, "job.retry_scheduled") == []


def test_a_deadline_with_room_for_the_backoff_allows_the_retry(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _make_safe(migrated_engine, seed.job_id)
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _set_deadline(migrated_engine, seed.job_id, 3600)
        _fail(websocket, seed, execution, "WORKFLOW_ERROR")

    assert _job(migrated_engine, seed.job_id).status == "RETRY_PENDING"


def test_a_lost_run_past_its_deadline_is_failed(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _make_safe(migrated_engine, seed.job_id)
    with _connect(api_client) as websocket:
        _run(api_client, websocket, seed)
        websocket.close()
    _set_deadline(migrated_engine, seed.job_id, -1)
    _silent(migrated_engine, seed.job_id)

    assert _lose(migrated_engine) == 1
    assert _job(migrated_engine, seed.job_id).status == "FAILED"


def test_overdue_retry_past_deadline_is_not_promoted(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """A scheduler that was down: both are overdue, and no run follows."""
    _waiting_retry(api_client, migrated_engine, seed)
    _set_deadline(migrated_engine, seed.job_id, -1)

    assert _promote(migrated_engine) == 0
    assert _job(migrated_engine, seed.job_id).status == "RETRY_PENDING"
    assert _overdue(migrated_engine) == 1
    _assert_timed_out(migrated_engine, seed.job_id)


def test_the_scheduler_times_out_before_it_promotes(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    order: list[str] = []
    stop = threading.Event()

    def named(name: str) -> Any:
        def work(_: object) -> int:
            order.append(name)
            if name == "dispatch":
                stop.set()
            return 0

        return work

    scheduler_main.run(
        create_session_factory(migrated_engine),
        stop,
        interval=1,
        step=named("expiry"),
        lose=named("loss"),
        deadline=named("deadline"),
        promote=named("promotion"),
        dispatch=named("dispatch"),
    )

    assert order == ["expiry", "loss", "deadline", "promotion", "dispatch"]


# -------------------------------------------------------------------- manual retry


def test_manual_retry_past_the_deadline_is_refused(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """Before the outcome is asked about (confirming cannot help), after the flag."""
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _fail(websocket, seed, execution, "WORKER_SHUTDOWN")
    _set_deadline(migrated_engine, seed.job_id, -1)

    for query in ("", CONFIRM):
        refused = _retry(api_client, migrated_engine, seed.job_id, query)
        assert refused.status_code == 409, refused.text
        assert refused.json()["error"]["code"] == "DEADLINE_PASSED"

    with Session(migrated_engine) as session, session.begin():
        session.execute(update(Workflow).values(enabled=False))
    refused = _retry(api_client, migrated_engine, seed.job_id)
    assert refused.json()["error"]["code"] == "WORKFLOW_DISABLED"
    assert _job(migrated_engine, seed.job_id).status == "FAILED"


def test_manual_retry_keeps_a_deadline_still_ahead(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _fail(websocket, seed, execution, "WORKFLOW_ERROR")
    _set_deadline(migrated_engine, seed.job_id, 3600)
    before = _job(migrated_engine, seed.job_id).deadline_at

    retried = _retry(api_client, migrated_engine, seed.job_id, CONFIRM)

    assert retried.status_code == 202, retried.text
    assert _job(migrated_engine, seed.job_id).deadline_at == before
