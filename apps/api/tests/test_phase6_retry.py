# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 6 slice 3: a job whose version is safe to repeat is retried (ADR-0010)."""

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import (
    Job,
    JobEvent,
    OutboxEvent,
    Tenant,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs.retry import backoff_seconds
from browserfleet_api.jobs.service import (
    cancel_job,
    find_due_retries,
    promote_retry,
    record_job_failed,
)
from browserfleet_api.scheduler.expiry import expire_dispatches
from browserfleet_api.scheduler.promotion import promote_due_retries
from fastapi.testclient import TestClient
from scheduling_support import (
    make_job,
    make_tenant,
    make_workflow,
    run_dispatch_pass,
)
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.orm import Session, sessionmaker
from test_phase4_dispatch import AUTH as RUN_AUTH
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    FEATURES,
    Seed,
    _dispatch,
    _lease,
    _lock_waiters,
    _register,
    _report,
    _wait_until,
    api_client,
    seed,
)
from test_phase5_leases import _accept, _answer, _attempts, _expire_lease, _job, _send
from test_phase5_scheduler import (  # noqa: F401  (fixtures)
    AUTH,
    _api_key,
    _api_with_workflow,
    _submission,
    client,
    factory,
    migrated_engine,
)
from test_phase6_cancellation import _cancel, _connect, _run
from test_phase6_loss import (
    CONFIRM,
    _backend,
    _cancelled_report,
    _lose,
    _lost,
    _race,
    _retry,
    _silent,
)

# ----------------------------------------------------------------- the workflow flag


def _version_body(version: str, **extra: Any) -> dict[str, Any]:
    return {
        "version": version,
        "package_ref": "registry.example/demo:1.0.0",
        "entrypoint": "run",
        "checksum": "sha256:demo",
        **extra,
    }


def test_workflow_version_retry_safe_defaults_to_false(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    with factory.begin() as session:
        _api_key(session, make_tenant(session))

    created = client.post(
        "/api/v1/workflows",
        json={"name": "demo_extraction", **_version_body("1.0.0")},
        headers=AUTH,
    )
    assert created.status_code == 201, created.text
    workflow_id = created.json()["id"]
    added = client.post(
        f"/api/v1/workflows/{workflow_id}/versions",
        json=_version_body("1.1.0", retry_safe=True),
        headers=AUTH,
    )
    assert added.status_code == 201, added.text

    assert created.json()["versions"][0]["retry_safe"] is False
    assert added.json()["retry_safe"] is True
    versions = client.get(f"/api/v1/workflows/{workflow_id}", headers=AUTH).json()
    assert [item["retry_safe"] for item in versions["versions"]] == [False, True]


@pytest.mark.parametrize("value", ["yes", "true", 1, None])
def test_retry_safe_must_be_a_boolean(
    factory: sessionmaker[Session], client: TestClient, value: Any
) -> None:
    with factory.begin() as session:
        _api_key(session, make_tenant(session))

    response = client.post(
        "/api/v1/workflows",
        json={"name": "demo_extraction", **_version_body("1.0.0", retry_safe=value)},
        headers=AUTH,
    )

    assert response.status_code == 422, response.text


# ----------------------------------------------------------------- the retry policy


@pytest.mark.parametrize(
    "policy",
    [
        {"backoff": "exponential"},
        {"max_attempts": 2, "initial_backoff": 5},
        {"initial_backoff_seconds": 0},
        {"initial_backoff_seconds": 86_401},
        {"initial_backoff_seconds": 1.5},
        {"initial_backoff_seconds": True},
        {"max_backoff_seconds": "60"},
        {"max_backoff_seconds": None},
    ],
)
def test_unknown_retry_policy_key_is_refused(
    factory: sessionmaker[Session], client: TestClient, policy: dict[str, Any]
) -> None:
    """Also a backoff value out of range. Nothing submitted is echoed."""
    _api_with_workflow(factory)

    response = client.post(
        "/api/v1/jobs",
        json={**_submission(), "retry_policy": policy},
        headers=AUTH,
    )

    assert response.status_code == 422, response.text
    assert "exponential" not in response.text
    assert "86401" not in response.text


def test_backoff_keys_are_stored_as_sent_and_defaults_are_not(
    factory: sessionmaker[Session], client: TestClient
) -> None:
    _api_with_workflow(factory)
    given = {
        "max_attempts": 3,
        "initial_backoff_seconds": 86_400,
        "max_backoff_seconds": 1,
    }

    stored: list[dict[str, Any]] = []
    for policy in ({}, given):
        response = client.post(
            "/api/v1/jobs",
            json={**_submission(), "retry_policy": policy},
            headers=AUTH,
        )
        assert response.status_code == 202, response.text
        with factory() as session:
            stored.append(session.get_one(Job, response.json()["id"]).retry_policy)

    assert stored == [{"max_attempts": 1}, given]


def _longest(low: float, high: float) -> float:
    return high


def _shortest(low: float, high: float) -> float:
    return low


def test_backoff_doubles_to_the_maximum() -> None:
    assert [
        backoff_seconds({}, runs, uniform=_longest) for runs in range(1, 9)
    ] == [5, 10, 20, 40, 80, 160, 300, 300]
    assert backoff_seconds({}, 1, uniform=_shortest) == 2.5
    assert backoff_seconds({}, 2_147_483_647, uniform=_longest) == 300


def test_backoff_follows_the_policy_and_never_exceeds_its_maximum() -> None:
    policy = {"initial_backoff_seconds": 10, "max_backoff_seconds": 25}

    assert [
        backoff_seconds(policy, runs, uniform=_longest) for runs in (1, 2, 3)
    ] == [10, 20, 25]
    assert backoff_seconds(
        {"initial_backoff_seconds": 100, "max_backoff_seconds": 7}, 1, uniform=_longest
    ) == 7


@pytest.mark.parametrize("bad", ["soon", -1, 0, True, 10**9, None])
def test_a_backoff_stored_before_it_was_checked_falls_back_to_the_default(
    bad: Any,
) -> None:
    policy = {"initial_backoff_seconds": bad, "max_backoff_seconds": bad}

    assert backoff_seconds(policy, 1, uniform=_longest) == 5


def test_backoff_has_spread_between_half_and_the_whole_delay() -> None:
    delays = {backoff_seconds({}, 3) for _ in range(200)}

    assert len(delays) > 1
    assert all(10 <= delay <= 20 for delay in delays)


# ----------------------------------------------------------------- automatic retry


def _make_safe(engine: Engine, job_id: UUID, *, max_attempts: int = 3) -> None:
    with Session(engine) as session, session.begin():
        session.execute(update(Workflow).values(retry_safe=True))
        session.execute(
            update(Job).where(Job.id == job_id).values(max_attempts=max_attempts)
        )


def _allow(engine: Engine, job_id: UUID, max_attempts: int) -> None:
    with Session(engine) as session, session.begin():
        session.execute(
            update(Job).where(Job.id == job_id).values(max_attempts=max_attempts)
        )


def _database_time(engine: Engine) -> datetime:
    with Session(engine) as session:
        now = session.scalar(select(func.clock_timestamp()))
    assert isinstance(now, datetime)
    return now


def _due(engine: Engine, job_id: UUID) -> None:
    with Session(engine) as session, session.begin():
        session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(available_at=datetime.now(UTC) - timedelta(seconds=1))
        )


def _promote(engine: Engine) -> int:
    return promote_due_retries(create_session_factory(engine))


def _event_rows(engine: Engine, job_id: UUID, event_type: str) -> list[JobEvent]:
    with Session(engine) as session:
        return list(
            session.scalars(
                select(JobEvent).where(
                    JobEvent.job_id == job_id, JobEvent.event_type == event_type
                )
            )
        )


def _fail(
    websocket: Any, seed: Seed, execution: dict[str, Any], error_code: str
) -> str:
    report = {**_report("job.failed", execution), "error_code": error_code}
    message_id = _send(websocket, seed, "job.failed", report)
    _answer(websocket, "job.report.ack")
    return message_id


def _end_run(
    websocket: Any,
    engine: Engine,
    seed: Seed,
    execution: dict[str, Any],
    cause: str,
) -> None:
    """End the granted run badly: a report with this code, or a lost lease."""
    if cause == "WORKER_LOST":
        _silent(engine, seed.job_id)
        assert _lose(engine) == 1
    else:
        _fail(websocket, seed, execution, cause)


RETRIED = [
    "WORKER_LOST",
    "WORKER_SHUTDOWN",
    "JOB_TIMEOUT",
    "EXECUTION_ERROR",
    "WORKFLOW_ERROR",
]


@pytest.mark.parametrize("cause", RETRIED)
def test_safe_job_retries_after_backoff(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, cause: str
) -> None:
    _make_safe(migrated_engine, seed.job_id)
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        before = _database_time(migrated_engine)
        _end_run(websocket, migrated_engine, seed, execution, cause)
        after = _database_time(migrated_engine)

        job = _job(migrated_engine, seed.job_id)
        [attempt] = _attempts(migrated_engine, seed.job_id)
        assert job.status == "RETRY_PENDING"
        assert (job.assigned_worker_id, job.current_lease_id) == (None, None)
        assert job.finished_at is None
        assert job.dispatch_failures == 0
        assert attempt.error_code == cause
        assert attempt.status == {
            "WORKER_LOST": "LOST",
            "JOB_TIMEOUT": "TIMED_OUT",
        }.get(cause, "FAILED")
        # The first delay is the default 5 s, from half of it to all of it.
        assert job.available_at is not None
        assert before + timedelta(seconds=2.5) <= job.available_at
        assert job.available_at <= after + timedelta(seconds=5)
        [event] = _event_rows(migrated_engine, seed.job_id, "job.retry_scheduled")
        assert event.attempt_id == attempt.id
        assert event.payload["to_status"] == "RETRY_PENDING"
        # Only a code the server wrote itself is ever in an event.
        assert event.payload.get("error_code") == (
            "WORKER_LOST" if cause == "WORKER_LOST" else None
        )
        assert _event_rows(migrated_engine, seed.job_id, "job.failed") == []
        assert _event_rows(migrated_engine, seed.job_id, "job.timed_out") == []

        assert _promote(migrated_engine) == 0  # not yet
        assert run_dispatch_pass(create_session_factory(migrated_engine)) == 0
        _due(migrated_engine, seed.job_id)
        assert _promote(migrated_engine) == 1

        job = _job(migrated_engine, seed.job_id)
        assert (job.status, job.available_at) == ("QUEUED", None)
        assert len(_event_rows(migrated_engine, seed.job_id, "job.retry_ready")) == 1

        dispatch = _dispatch(api_client, websocket, seed.job_id)
        second, answer = _accept(websocket, seed, dispatch)
        assert answer["granted"] is True
        _send(websocket, seed, "job.completed", _report("job.completed", second))
        _answer(websocket, "job.report.ack")

    assert _job(migrated_engine, seed.job_id).status == "SUCCEEDED"
    first, last = _attempts(migrated_engine, seed.job_id)
    assert (first.status == "LOST") is (cause == "WORKER_LOST")
    assert last.status == "SUCCEEDED"


@pytest.mark.parametrize(
    "error_code",
    [
        "WORKFLOW_NOT_APPROVED",
        "SESSION_MODE_UNSUPPORTED",
        "RESULT_TOO_LARGE",
        "RESULT_NOT_SERIALIZABLE",
        "A_CODE_NOBODY_LISTED",
    ],
)
def test_these_failures_never_retry(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, error_code: str
) -> None:
    _make_safe(migrated_engine, seed.job_id)
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _fail(websocket, seed, execution, error_code)

    assert _job(migrated_engine, seed.job_id).status == "FAILED"
    assert _event_rows(migrated_engine, seed.job_id, "job.retry_scheduled") == []


@pytest.mark.parametrize("cause", RETRIED)
def test_unsafe_job_is_never_retried(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, cause: str
) -> None:
    _allow(migrated_engine, seed.job_id, 5)
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _end_run(websocket, migrated_engine, seed, execution, cause)

    expected = "TIMED_OUT" if cause == "JOB_TIMEOUT" else "FAILED"
    assert _job(migrated_engine, seed.job_id).status == expected
    assert _event_rows(migrated_engine, seed.job_id, "job.retry_scheduled") == []


@pytest.mark.parametrize("cause", ["WORKFLOW_ERROR", "JOB_TIMEOUT", "WORKER_LOST"])
def test_retries_stop_at_max_attempts(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, cause: str
) -> None:
    """The job ends as its last failure did."""
    _make_safe(migrated_engine, seed.job_id, max_attempts=2)
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _end_run(websocket, migrated_engine, seed, execution, cause)
        _due(migrated_engine, seed.job_id)
        assert _promote(migrated_engine) == 1
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        second, _ = _accept(websocket, seed, dispatch)
        _end_run(websocket, migrated_engine, seed, second, cause)

    job = _job(migrated_engine, seed.job_id)
    assert job.status == ("TIMED_OUT" if cause == "JOB_TIMEOUT" else "FAILED")
    assert job.finished_at is not None
    assert len(_event_rows(migrated_engine, seed.job_id, "job.retry_scheduled")) == 1


def test_rejected_and_expired_dispatches_do_not_count(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _make_safe(migrated_engine, seed.job_id, max_attempts=2)
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=FEATURES)
        rejected = _dispatch(api_client, websocket, seed.job_id)
        _send(websocket, seed, "job.rejected", {**_lease(rejected), "reason": "busy"})
        _answer(websocket, "job.report.ack")
        expired = _dispatch(api_client, websocket, seed.job_id)
        _expire_lease(migrated_engine, seed.job_id)
        assert expire_dispatches(create_session_factory(migrated_engine)) == 1
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        assert dispatch["dispatch_id"] != expired["dispatch_id"]
        execution, _ = _accept(websocket, seed, dispatch)
        _fail(websocket, seed, execution, "WORKFLOW_ERROR")

    job = _job(migrated_engine, seed.job_id)
    assert (job.attempt_count, job.max_attempts) == (3, 2)
    assert job.status == "RETRY_PENDING"


def test_a_run_later_reported_never_started_does_not_count(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _make_safe(migrated_engine, seed.job_id, max_attempts=2)
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _end_run(websocket, migrated_engine, seed, execution, "WORKER_LOST")
        report = _cancelled_report(execution, workflow_started=False)
        _send(websocket, seed, "job.cancelled", report)
        _answer(websocket, "job.report.ack")
        [first] = _attempts(migrated_engine, seed.job_id)
        assert (first.status, first.error_code) == (
            "CANCELLED",
            "CANCELLED_BEFORE_START",
        )

        _due(migrated_engine, seed.job_id)
        assert _promote(migrated_engine) == 1
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        second, _ = _accept(websocket, seed, dispatch)
        _fail(websocket, seed, second, "WORKFLOW_ERROR")

    assert _job(migrated_engine, seed.job_id).status == "RETRY_PENDING"
    assert len(_event_rows(migrated_engine, seed.job_id, "job.retry_scheduled")) == 2


@pytest.mark.parametrize("cause", ["WORKFLOW_ERROR", "WORKER_LOST"])
def test_a_run_with_a_cancel_request_is_never_retried(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, cause: str
) -> None:
    _make_safe(migrated_engine, seed.job_id)
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed, features=FEATURES)
        _cancel(api_client, migrated_engine, seed.job_id)
        _end_run(websocket, migrated_engine, seed, execution, cause)

    expected = "CANCELLED" if cause == "WORKER_LOST" else "FAILED"
    assert _job(migrated_engine, seed.job_id).status == expected
    assert _event_rows(migrated_engine, seed.job_id, "job.retry_scheduled") == []


def test_a_failure_of_a_run_never_granted_is_not_retried(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _make_safe(migrated_engine, seed.job_id)
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=FEATURES)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        _fail(websocket, seed, execution, "EXECUTION_ERROR")

    assert _job(migrated_engine, seed.job_id).status == "FAILED"


def test_a_failure_of_a_run_never_granted_does_not_count(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _make_safe(migrated_engine, seed.job_id, max_attempts=1)
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=FEATURES)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        _fail(websocket, seed, execution, "EXECUTION_ERROR")
        assert _job(migrated_engine, seed.job_id).status == "FAILED"

        response = _retry(api_client, migrated_engine, seed.job_id)
        assert response.status_code == 202, response.text
        assert response.json()["max_attempts"] == 2
        second, _ = _accept(
            websocket, seed, _dispatch(api_client, websocket, seed.job_id)
        )
        _fail(websocket, seed, second, "WORKFLOW_ERROR")

    # One real run of the two allowed.
    assert _job(migrated_engine, seed.job_id).status == "RETRY_PENDING"


def test_a_failure_of_a_run_never_granted_hides_no_unknown_outcome(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """The lost run is still the last one, so a manual retry has to confirm it."""
    _make_safe(migrated_engine, seed.job_id)
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _end_run(websocket, migrated_engine, seed, execution, "WORKER_LOST")
        _due(migrated_engine, seed.job_id)
        assert _promote(migrated_engine) == 1
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        unaccepted = {**_lease(dispatch), "execution_id": str(uuid4())}
        _fail(websocket, seed, unaccepted, "EXECUTION_ERROR")

    refused = _retry(api_client, migrated_engine, seed.job_id)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "OUTCOME_UNKNOWN"
    confirmed = _retry(api_client, migrated_engine, seed.job_id, CONFIRM)
    assert confirmed.status_code == 202, confirmed.text


def test_repeated_failure_schedules_one_retry(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _make_safe(migrated_engine, seed.job_id)
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _fail(websocket, seed, execution, "WORKFLOW_ERROR")
        _fail(websocket, seed, execution, "WORKFLOW_ERROR")  # while it waits
        _due(migrated_engine, seed.job_id)
        assert _promote(migrated_engine) == 1
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _accept(websocket, seed, dispatch)
        _fail(websocket, seed, execution, "WORKFLOW_ERROR")  # after the next one

    job = _job(migrated_engine, seed.job_id)
    assert (job.status, str(job.current_lease_id)) == ("RUNNING", dispatch["lease_id"])
    assert len(_event_rows(migrated_engine, seed.job_id, "job.retry_scheduled")) == 1


def test_late_success_does_not_stop_the_retry(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _make_safe(migrated_engine, seed.job_id)
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _end_run(websocket, migrated_engine, seed, execution, "WORKER_LOST")
        _send(websocket, seed, "job.completed", _report("job.completed", execution))
        _answer(websocket, "job.report.ack")

    job = _job(migrated_engine, seed.job_id)
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (job.status, job.result_payload) == ("RETRY_PENDING", None)
    assert attempt.status == "SUCCEEDED"


def _running(client: TestClient, engine: Engine, seed: Seed) -> dict[str, Any]:
    """A granted run whose socket is closed again, of a version safe to repeat."""
    _make_safe(engine, seed.job_id)
    with _connect(client) as websocket:
        _, execution = _run(client, websocket, seed)
        websocket.close()
    return execution


def _failure(
    engine: Engine, seed: Seed, execution: dict[str, Any]
) -> Any:
    tenant_id = _job(engine, seed.job_id).tenant_id
    now = datetime.now(UTC)

    def record(session: Session) -> None:
        record_job_failed(
            session,
            tenant_id=tenant_id,
            worker_id=seed.worker_id,
            job_id=UUID(execution["job_id"]),
            dispatch_id=UUID(execution["dispatch_id"]),
            lease_id=UUID(execution["lease_id"]),
            execution_id=UUID(execution["execution_id"]),
            started_at=now,
            finished_at=now,
            error_code="WORKFLOW_ERROR",
            error_message="boom",
        )

    return record


def test_retry_decision_is_atomic(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """The failure and the retry are one transaction: both or neither."""
    execution = _running(api_client, migrated_engine, seed)
    record = _failure(migrated_engine, seed, execution)

    with Session(migrated_engine) as session:
        session.begin()
        record(session)
        assert session.get_one(Job, seed.job_id).status == "RETRY_PENDING"
        session.rollback()

    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (_job(migrated_engine, seed.job_id).status, attempt.status) == (
        "RUNNING",
        "RUNNING",
    )
    with Session(migrated_engine) as session:
        assert (
            session.scalars(
                select(OutboxEvent).where(
                    OutboxEvent.event_type == "job.retry_scheduled"
                )
            ).all()
            == []
        )


@pytest.mark.parametrize("first", ["report", "loss"])
def test_report_and_loss_race_schedules_one_retry(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, first: str
) -> None:
    execution = _running(api_client, migrated_engine, seed)
    _silent(migrated_engine, seed.job_id)
    report = _failure(migrated_engine, seed, execution)
    lose = _lost(migrated_engine, seed)

    leader, follower = (report, lose) if first == "report" else (lose, report)
    _race(migrated_engine, leader, follower)

    assert _job(migrated_engine, seed.job_id).status == "RETRY_PENDING"
    assert len(_event_rows(migrated_engine, seed.job_id, "job.retry_scheduled")) == 1


# ------------------------------------------------------------------- the promotion


def _waiting_retry(client: TestClient, engine: Engine, seed: Seed) -> None:
    """A safe job whose lost run is waiting to be retried, and is due."""
    _running(client, engine, seed)
    _silent(engine, seed.job_id)
    assert _lose(engine) == 1
    _due(engine, seed.job_id)


def _promotion(engine: Engine, seed: Seed) -> Callable[[Session], bool]:
    tenant_id = _job(engine, seed.job_id).tenant_id
    return lambda session: promote_retry(
        session, tenant_id=tenant_id, job_id=seed.job_id
    )


def test_promotion_happens_once(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """A second scheduler skips the job the first one holds, and finds it gone after."""
    _waiting_retry(api_client, migrated_engine, seed)
    promote = _promotion(migrated_engine, seed)
    factory = create_session_factory(migrated_engine)

    with factory.begin() as holder:
        assert promote(holder) is True
        with factory.begin() as other:
            # Waiting for the row instead of skipping it fails here, not hangs.
            other.execute(text("SET LOCAL lock_timeout = '2s'"))
            assert promote(other) is False
    with factory.begin() as later:
        assert promote(later) is False

    assert _job(migrated_engine, seed.job_id).status == "QUEUED"
    assert len(_event_rows(migrated_engine, seed.job_id, "job.retry_ready")) == 1


@pytest.mark.parametrize("blocker", ["available_at", "deadline_at"])
def test_promotion_asks_again_whether_the_retry_may_run(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, blocker: str
) -> None:
    """What the scan found may have changed by the time the job is locked."""
    _waiting_retry(api_client, migrated_engine, seed)
    promote = _promotion(migrated_engine, seed)
    factory = create_session_factory(migrated_engine)
    now = datetime.now(UTC)
    hour = timedelta(hours=1)
    blocked, allowed = (
        (now + hour, now - hour)
        if blocker == "available_at"
        else (now - hour, now + hour)
    )

    for value, expected in ((blocked, False), (allowed, True)):
        with factory.begin() as session:
            session.execute(update(Job).values({blocker: value}))
        with factory.begin() as session:
            assert promote(session) is expected


def test_cancel_and_promotion_race(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """A cancel that read the waiting job gets 412 once it is queued, and is repeated."""
    _waiting_retry(api_client, migrated_engine, seed)
    promote = _promotion(migrated_engine, seed)
    version = _job(migrated_engine, seed.job_id).version
    answers: list[Any] = []

    def cancel() -> None:
        answers.append(
            api_client.post(
                f"/api/v1/jobs/{seed.job_id}/cancel",
                headers={**RUN_AUTH, "If-Match": f'"{version}"'},
            )
        )

    with create_session_factory(migrated_engine)() as holder:
        holder.begin()
        assert promote(holder) is True
        pid = _backend(holder)
        thread = threading.Thread(target=cancel)
        thread.start()
        _wait_until(migrated_engine, lambda _: _lock_waiters(migrated_engine, pid) == 1)
        assert answers == []
        holder.commit()
    thread.join(10)

    [answer] = answers
    assert answer.status_code == 412, answer.text
    assert _cancel(api_client, migrated_engine, seed.job_id)["status"] == "CANCELLED"


def test_promotion_leaves_a_job_being_cancelled(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _waiting_retry(api_client, migrated_engine, seed)
    promote = _promotion(migrated_engine, seed)
    job = _job(migrated_engine, seed.job_id)
    factory = create_session_factory(migrated_engine)

    with factory.begin() as holder:
        cancel_job(
            holder,
            tenant_id=job.tenant_id,
            job_id=job.id,
            expected_version=job.version,
        )
        with factory.begin() as other:
            other.execute(text("SET LOCAL lock_timeout = '2s'"))
            assert promote(other) is False

    assert _job(migrated_engine, seed.job_id).status == "CANCELLED"
    assert _promote(migrated_engine) == 0


def test_a_waiting_retry_can_be_cancelled(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _waiting_retry(api_client, migrated_engine, seed)

    body = _cancel(api_client, migrated_engine, seed.job_id)

    assert body["status"] == "CANCELLED"
    job = _job(migrated_engine, seed.job_id)
    assert job.finished_at is not None
    assert _promote(migrated_engine) == 0
    assert len(_event_rows(migrated_engine, seed.job_id, "job.cancelled")) == 1


def test_manual_retry_of_a_waiting_retry_is_refused(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _waiting_retry(api_client, migrated_engine, seed)

    refused = _retry(api_client, migrated_engine, seed.job_id, CONFIRM)

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "INVALID_JOB_TRANSITION"


def test_another_tenants_waiting_retry_is_not_found(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _waiting_retry(api_client, migrated_engine, seed)
    job = _job(migrated_engine, seed.job_id)
    with Session(migrated_engine) as session, session.begin():
        _api_key(session, make_tenant(session), "bf_test_other_tenant_key_0001")
    headers = {
        "Authorization": "Bearer bf_test_other_tenant_key_0001",
        "If-Match": f'"{job.version}"',
    }

    for action in ("cancel", "retry"):
        response = api_client.post(
            f"/api/v1/jobs/{job.id}/{action}", headers=headers
        )
        assert response.status_code == 404, response.text


@pytest.mark.parametrize("disabled", ["family", "version", "tenant"])
def test_a_retry_that_may_not_run_stays_waiting(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, disabled: str
) -> None:
    _waiting_retry(api_client, migrated_engine, seed)
    with Session(migrated_engine) as session, session.begin():
        if disabled == "tenant":
            session.execute(update(Tenant).values(status="suspended"))
        else:
            model = WorkflowFamily if disabled == "family" else Workflow
            session.execute(update(model).values(enabled=False))

    assert _promote(migrated_engine) == 0
    with create_session_factory(migrated_engine).begin() as session:
        assert _promotion(migrated_engine, seed)(session) is False

    assert _job(migrated_engine, seed.job_id).status == "RETRY_PENDING"


def _pending_retry(session: Session, available_at: datetime) -> Job:
    """A waiting retry written directly, in a tenant and family of its own."""
    tenant = make_tenant(session)
    _, workflow = make_workflow(session, tenant)
    job = make_job(session, tenant, workflow, available_at=available_at)
    job.status = "RETRY_PENDING"
    session.flush()
    return job


@pytest.mark.parametrize(
    "blocker",
    ["status", "available_at", "deadline", "tenant", "version", "family"],
)
def test_the_scan_leaves_out_what_may_not_be_queued(
    migrated_engine: Engine, blocker: str
) -> None:
    """So that such jobs never fill a page."""
    factory = create_session_factory(migrated_engine)
    now = datetime.now(UTC)
    hour = timedelta(hours=1)
    with factory.begin() as session:
        control = _pending_retry(session, now - hour).id
        job = _pending_retry(session, now - hour)
        blocked = job.id
    with factory() as session:
        found = {job_id for _, job_id, _ in find_due_retries(session)}
    assert found == {control, blocked}

    with factory.begin() as session:
        job = session.get_one(Job, blocked)
        workflow = session.get_one(Workflow, job.workflow_id)
        if blocker == "status":
            job.status = "QUEUED"
        elif blocker == "available_at":
            job.available_at = now + hour
        elif blocker == "deadline":
            job.deadline_at = now - hour
        elif blocker == "tenant":
            session.get_one(Tenant, job.tenant_id).status = "suspended"
        elif blocker == "version":
            workflow.enabled = False
        else:
            family_id = workflow.workflow_family_id
            session.get_one(WorkflowFamily, family_id).enabled = False

    with factory() as session:
        assert [job_id for _, job_id, _ in find_due_retries(session)] == [control]


def test_the_scan_pages_through_due_retries(migrated_engine: Engine) -> None:
    """Two share a time, so a page can end between them."""
    factory = create_session_factory(migrated_engine)
    earlier = datetime.now(UTC) - timedelta(hours=2)
    with factory.begin() as session:
        for available_at in (earlier, earlier, earlier + timedelta(hours=1)):
            _pending_retry(session, available_at)

    paged: list[UUID] = []
    cursor: tuple[datetime, UUID] | None = None
    with factory() as session:
        everything = [job_id for _, job_id, _ in find_due_retries(session)]
        # Bounded: a cursor that is ignored returns the first row for ever.
        for _ in range(5):
            page = find_due_retries(session, limit=1, after=cursor)
            if not page:
                break
            [(_, job_id, available_at)] = page
            paged.append(job_id)
            cursor = (available_at, job_id)

    assert len(everything) == 3
    assert paged == everything


@pytest.mark.parametrize("cause", ["WORKFLOW_ERROR", "JOB_TIMEOUT"])
def test_manual_retry_of_a_timed_out_job(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, cause: str
) -> None:
    """Also one that used up its automatic retries with its outcome unknown."""
    _make_safe(migrated_engine, seed.job_id, max_attempts=1)
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _fail(websocket, seed, execution, cause)

    unknown = cause == "JOB_TIMEOUT"
    refused = _retry(api_client, migrated_engine, seed.job_id)
    if unknown:
        assert refused.status_code == 409, refused.text
        assert refused.json()["error"]["code"] == "OUTCOME_UNKNOWN"
        refused = _retry(api_client, migrated_engine, seed.job_id, CONFIRM)
    assert refused.status_code == 202, refused.text
    assert refused.json()["status"] == "QUEUED"
    assert refused.json()["max_attempts"] == 2
    assert _job(migrated_engine, seed.job_id).finished_at is None
