# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 10: jobs with a persistent session, from submission to the end of a run."""

import hashlib
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.artifacts.kinds import ArtifactKind, artifact_kinds
from browserfleet_api.db.models import (
    ApiKey,
    AuditLog,
    BrowserSession,
    Job,
    JobAttempt,
    JobEvent,
    SessionLease,
    SessionSnapshot,
    Tenant,
    Worker,
    WorkerPool,
    Workflow,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.errors import (
    APIError,
    api_error_handler,
    validation_error_handler,
)
from browserfleet_api.jobs import service
from browserfleet_api.jobs.router import router as jobs_router
from browserfleet_api.metrics.collect import collect
from browserfleet_api.scheduler.dispatch import (
    Outcome,
    _load_candidates,
    _needs_of,
    attempt_placement,
)
from browserfleet_api.scheduler.eligibility import (
    NO_COMPATIBLE_WORKER,
    SESSION_IN_USE,
    JobNeeds,
)
from browserfleet_api.sessions import leases
from database_support import migrated_engine  # noqa: F401  (fixture)
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from scheduling_support import (
    FEATURES,
    assign,
    credential_of,
    full_capabilities,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    run_dispatch_pass,
)
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, sessionmaker

Factory = sessionmaker[Session]

SESSION_FEATURES = [*FEATURES, "session.state", "job.context"]
KEY = "bf_sessions_key_0123456789abcdef"


@pytest.fixture
def factory(migrated_engine: Engine) -> Iterator[Factory]:
    yield create_session_factory(migrated_engine)


@dataclass(frozen=True, slots=True)
class Seed:
    tenant_id: UUID
    worker_id: UUID
    workflow_id: UUID
    session_id: UUID


def _browser_session(session: Session, tenant_id: UUID, **values: Any) -> UUID:
    row: dict[str, Any] = {
        "name": f"s-{uuid4().hex}",
        "browser": "chromium",
        "session_mode": "persistent",
        "expires_at": datetime.now(UTC) + timedelta(days=30),
        "allowed_workflows": ["demo_extraction"],
        "allowed_origins": ["https://example.com"],
        **values,
    }
    browser_session = BrowserSession(tenant_id=tenant_id, **row)
    session.add(browser_session)
    session.flush()
    return browser_session.id


def _seed(factory: Factory, **session_values: Any) -> Seed:
    with factory.begin() as session:
        tenant = make_tenant(session)
        worker = make_worker(
            session,
            tenant,
            max_concurrency=4,
            capabilities=full_capabilities(features=SESSION_FEATURES),
        )
        _, workflow = make_workflow(session, tenant)
        # So that a failure that may be retried would be.
        workflow.retry_safe = True
        session_id = _browser_session(session, tenant.id, **session_values)
        return Seed(tenant.id, worker.id, workflow.id, session_id)


def _job(factory: Factory, seed: Seed, **values: Any) -> UUID:
    with factory.begin() as session:
        job = make_job(
            session,
            session.get_one(Tenant, seed.tenant_id),
            session.get_one(Workflow, seed.workflow_id),
            execution_config={"session": {"mode": "persistent"}},
        )
        job.session_id = seed.session_id
        for name, value in values.items():
            setattr(job, name, value)
        return job.id


def _change_session(factory: Factory, session_id: UUID, **values: Any) -> None:
    with factory.begin() as session:
        browser_session = session.get_one(BrowserSession, session_id)
        for name, value in values.items():
            setattr(browser_session, name, value)


def _get_job(factory: Factory, job_id: UUID) -> Job:
    with factory() as session:
        return session.get_one(Job, job_id)


def _session_row(factory: Factory, session_id: UUID) -> BrowserSession:
    with factory() as session:
        return session.get_one(BrowserSession, session_id)


def _attempt(factory: Factory, job_id: UUID) -> JobAttempt:
    with factory() as session:
        return session.scalars(
            select(JobAttempt).where(JobAttempt.job_id == job_id)
        ).one()


def _lease(factory: Factory, job_id: UUID) -> SessionLease:
    with factory() as session:
        return session.scalars(
            select(SessionLease).where(SessionLease.job_id == job_id)
        ).one()


def _ids(factory: Factory, seed: Seed, job_id: UUID) -> dict[str, Any]:
    attempt = _attempt(factory, job_id)
    return {
        "tenant_id": seed.tenant_id,
        "worker_id": seed.worker_id,
        "job_id": job_id,
        "dispatch_id": attempt.dispatch_id,
        "lease_id": attempt.lease_id,
    }


def _grant(factory: Factory, seed: Seed, job_id: UUID) -> tuple[bool, UUID]:
    execution_id = uuid4()
    ids = _ids(factory, seed, job_id)
    with factory.begin() as session:
        decision = service.record_job_accepted(
            session,
            **ids,
            credential_id=credential_of(session, seed.worker_id),
            execution_id=execution_id,
        )
    return decision.granted, execution_id


def _fail(factory: Factory, seed: Seed, job_id: UUID, code: str) -> None:
    granted, execution_id = _grant(factory, seed, job_id)
    assert granted
    ids = _ids(factory, seed, job_id)
    with factory.begin() as session:
        service.record_job_failed(
            session,
            **ids,
            execution_id=execution_id,
            started_at=None,
            finished_at=datetime.now(UTC),
            error_code=code,
            error_message="failed",
            workflow_started=False,
        )


def _placement(factory: Factory, job_id: UUID) -> tuple[Any, JobNeeds]:
    with factory() as session:
        candidate = next(c for c in _load_candidates(session) if c.job_id == job_id)
    needs = _needs_of(candidate)
    assert isinstance(needs, JobNeeds)
    return candidate, needs


def _conflicts(factory: Factory) -> float:
    (metric,) = [
        metric
        for metric in collect(factory)
        if metric.name == "browserfleet_session_lease_conflicts"
    ]
    return metric.samples[0].value


# ------------------------------------------------------------------ placement


def test_a_session_is_given_to_one_job_and_the_others_say_why(
    factory: Factory,
) -> None:
    seed = _seed(factory)
    jobs = [_job(factory, seed), _job(factory, seed)]

    assert run_dispatch_pass(factory) == 1
    assert run_dispatch_pass(factory) == 0

    states = [_get_job(factory, job_id) for job_id in jobs]
    assert [job.status for job in states] == ["DISPATCHED", "QUEUED"]
    assert states[1].scheduling_reason == SESSION_IN_USE
    lease = _lease(factory, jobs[0])
    assert (lease.status, lease.attempt_id) == ("active", _attempt(factory, jobs[0]).id)
    # Counted when the job began to wait, not at every pass.
    assert _session_row(factory, seed.session_id).lease_conflicts == 1
    assert _conflicts(factory) == 1


def test_two_schedulers_give_a_session_to_one_job(
    factory: Factory, migrated_engine: Engine
) -> None:
    """The second waits for the session row and then finds the lease."""
    seed = _seed(factory)
    first, second = _job(factory, seed), _job(factory, seed)
    candidate, needs = _placement(factory, second)
    outcomes: list[Outcome] = []
    thread = threading.Thread(
        target=lambda: outcomes.append(
            attempt_placement(factory, candidate, needs, seed.worker_id)
        )
    )
    with factory.begin() as session:
        locked = leases.lock_session(session, seed.tenant_id, seed.session_id)
        assert locked is not None
        thread.start()
        deadline = time.monotonic() + 15
        with migrated_engine.connect() as connection:
            while not connection.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                    "current_database() AND wait_event_type = 'Lock' "
                    "AND query LIKE '%browser_sessions%'"
                )
            ):
                assert time.monotonic() < deadline
                connection.rollback()
                time.sleep(0.02)
        assert leases.take_lease(
            session,
            browser_session=locked,
            job_id=first,
            worker_id=seed.worker_id,
            attempt_id=uuid4(),
            expires_at=datetime.now(UTC) + timedelta(minutes=1),
        )
    thread.join(15)

    assert outcomes == [Outcome.SESSION_BUSY]
    assert _get_job(factory, second).status == "QUEUED"


@pytest.mark.parametrize(
    "missing", ["session.state", "job.context", "persistent", "pool", "region"]
)
def test_only_a_worker_that_fits_the_session_gets_the_job(
    factory: Factory, missing: str
) -> None:
    seed = _seed(factory)
    with factory.begin() as session:
        worker = session.get_one(Worker, seed.worker_id)
        if missing in ("session.state", "job.context"):
            worker.capabilities = full_capabilities(
                features=[item for item in SESSION_FEATURES if item != missing]
            )
        elif missing == "persistent":
            worker.capabilities = full_capabilities(
                features=SESSION_FEATURES, session_modes=["ephemeral"]
            )
        elif missing == "pool":
            pool = WorkerPool(
                tenant_id=seed.tenant_id, name="logins", max_concurrency=5
            )
            session.add(pool)
            session.flush()
            session.get_one(BrowserSession, seed.session_id).worker_pool_id = pool.id
        else:
            session.get_one(BrowserSession, seed.session_id).allowed_regions = ["eu"]
    job_id = _job(factory, seed)

    assert run_dispatch_pass(factory) == 0
    assert _get_job(factory, job_id).scheduling_reason == NO_COMPATIBLE_WORKER


@pytest.mark.parametrize(
    "changed",
    [
        {"status": "revoked"},
        {"status": "expired"},
        {"expires_at": datetime(2020, 1, 1, tzinfo=UTC)},
        {"last_used_at": datetime(2020, 1, 1, tzinfo=UTC)},
        {"restore_failed_at": datetime(2020, 1, 1, tzinfo=UTC)},
    ],
    ids=["revoked", "expired", "lifetime", "idle", "waits-for-a-reset"],
)
def test_a_queued_job_of_an_unusable_session_is_failed(
    factory: Factory, changed: dict[str, Any]
) -> None:
    seed = _seed(factory)
    job_id = _job(factory, seed)
    _change_session(factory, seed.session_id, **changed)

    assert run_dispatch_pass(factory) == 0

    assert _get_job(factory, job_id).status == "FAILED"
    with factory() as session:
        payload = session.scalars(
            select(JobEvent.payload).where(JobEvent.job_id == job_id)
        ).one()
        assert payload["error_code"] == "SESSION_UNAVAILABLE"
        assert session.scalars(select(SessionLease)).all() == []


def test_a_session_in_use_is_not_idle(factory: Factory) -> None:
    seed = _seed(factory)
    first, second = _job(factory, seed), _job(factory, seed)
    assign(factory, first)
    _change_session(
        factory, seed.session_id, last_used_at=datetime(2020, 1, 1, tzinfo=UTC)
    )

    run_dispatch_pass(factory)

    assert _get_job(factory, second).status == "QUEUED"


@pytest.mark.parametrize(
    "changed",
    [{"status": "revoked"}, {"restore_failed_at": datetime(2020, 1, 1, tzinfo=UTC)}],
    ids=["revoked", "waits-for-a-reset"],
)
def test_no_run_is_granted_for_an_unusable_session(
    factory: Factory, changed: dict[str, Any]
) -> None:
    seed = _seed(factory)
    job_id = _job(factory, seed)
    assign(factory, job_id)
    _change_session(factory, seed.session_id, **changed)

    assert not _grant(factory, seed, job_id)[0]
    assert _attempt(factory, job_id).status == "DISPATCHED"


# -------------------------------------------------------- the end of a run


@pytest.mark.parametrize("end", ["rejected", "expired", "failed", "cancelled", "lost"])
def test_every_end_of_an_attempt_ends_its_lease(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    seed = _seed(factory)
    job_id = _job(factory, seed)
    assign(factory, job_id)
    ids = _ids(factory, seed, job_id)
    attempt_id = _attempt(factory, job_id).id
    now = datetime.now(UTC)

    if end == "rejected":
        with factory.begin() as session:
            assert service.record_job_rejected(session, **ids, reason="busy")
    elif end == "expired":
        with factory.begin() as session:
            session.get_one(JobAttempt, attempt_id).lease_expires_at = now - timedelta(
                seconds=1
            )
        with factory.begin() as session:
            assert service.expire_dispatch(
                session,
                tenant_id=seed.tenant_id,
                job_id=job_id,
                attempt_id=attempt_id,
            )
    elif end == "failed":
        _fail(factory, seed, job_id, "WORKFLOW_ERROR")
    else:
        granted, execution_id = _grant(factory, seed, job_id)
        assert granted
        if end == "cancelled":
            with factory.begin() as session:
                service.cancel_job(
                    session,
                    tenant_id=seed.tenant_id,
                    job_id=job_id,
                    expected_version=session.get_one(Job, job_id).version,
                )
            with factory.begin() as session:
                service.record_job_cancelled(
                    session,
                    **ids,
                    execution_id=execution_id,
                    finished_at=now,
                    workflow_started=False,
                )
        else:
            monkeypatch.setattr(service, "an_api_has_been_alive", lambda _: True)  # pyright: ignore[reportUnknownArgumentType, reportUnknownLambdaType]
            with factory.begin() as session:
                session.get_one(JobAttempt, attempt_id).lease_expires_at = (
                    now - timedelta(seconds=1)
                )
            with factory.begin() as session:
                assert service.record_run_lost(
                    session,
                    tenant_id=seed.tenant_id,
                    job_id=job_id,
                    attempt_id=attempt_id,
                )

    lease = _lease(factory, job_id)
    assert (lease.status, lease.outcome) == (
        ("expired", "lost") if end == "lost" else ("released", "run_failed")
    )


def test_a_failed_restore_flags_the_session_until_a_reset(factory: Factory) -> None:
    seed = _seed(factory)
    first, waiting = _job(factory, seed, max_attempts=3), _job(factory, seed)
    with factory.begin() as session:
        session.get_one(Job, first).retry_policy = {"max_attempts": 3}
    assign(factory, first)

    _fail(factory, seed, first, "SESSION_RESTORE_FAILED")

    assert _session_row(factory, seed.session_id).restore_failed_at is not None
    assert _get_job(factory, first).status == "FAILED"  # not retried by itself
    run_dispatch_pass(factory)
    assert _get_job(factory, waiting).status == "FAILED"


def test_an_unavailable_state_does_not_flag_the_session(factory: Factory) -> None:
    """Also what a download that failed is reported as."""
    seed = _seed(factory)
    job_id = _job(factory, seed)
    assign(factory, job_id)

    _fail(factory, seed, job_id, "SESSION_UNAVAILABLE")

    assert _session_row(factory, seed.session_id).restore_failed_at is None


def test_a_job_without_a_session_takes_no_lease(
    factory: Factory,
) -> None:
    seed = _seed(factory)
    job_id = _job(factory, seed, session_id=None, execution_config={})
    assign(factory, job_id)

    assert _grant(factory, seed, job_id)[0]
    with factory() as session:
        assert session.scalars(select(SessionLease)).all() == []
        assert not session.scalars(
            select(AuditLog).where(AuditLog.action == "session.used")
        ).all()


def test_a_session_job_gets_no_trace(factory: Factory) -> None:
    seed = _seed(factory)
    job_id = _job(factory, seed)
    with factory.begin() as session:
        session.get_one(Tenant, seed.tenant_id).capture_traces = True
    with factory() as session:
        job = session.get_one(Job, job_id)
        assert artifact_kinds(session, job) == (ArtifactKind.LOG,)


# ------------------------------------------------------------------- the API


@pytest.fixture
def client(factory: Factory) -> Iterator[TestClient]:
    application = FastAPI(
        exception_handlers={
            APIError: api_error_handler,
            RequestValidationError: validation_error_handler,
        }
    )
    application.state.session_factory = factory
    # The route asks only whether they are there.
    application.state.session_keys = object()
    application.state.artifact_store = object()
    application.include_router(jobs_router)
    with TestClient(application) as test_client:
        yield test_client


def _auth(factory: Factory, seed: Seed, *scopes: str) -> dict[str, str]:
    key = f"{uuid4().hex[:16]}{KEY}"
    with factory.begin() as session:
        session.add(
            ApiKey(
                tenant_id=seed.tenant_id,
                name="client",
                key_prefix=key[:16],
                secret_hash=hashlib.sha256(key.encode()).hexdigest(),
                scopes=list(scopes),
            )
        )
    return {"Authorization": f"Bearer {key}"}


def _body(session_id: object, **session: Any) -> dict[str, Any]:
    spec = {"mode": "persistent", "session_id": str(session_id), **session}
    if session_id is None:
        del spec["session_id"]
    return {
        "workflow": {"name": "demo_extraction", "version": "1.0.0"},
        "execution": {"session": spec},
        "requirements": {},
        "input": {},
        "retry_policy": {},
    }


ALL_SCOPES = ("job:read", "job:write", "session:use")


def test_a_job_is_submitted_with_its_session(
    factory: Factory, client: TestClient
) -> None:
    seed = _seed(factory)
    auth = _auth(factory, seed, *ALL_SCOPES)

    created = client.post("/api/v1/jobs", json=_body(seed.session_id), headers=auth)

    assert created.status_code == 202, created.text
    detail = client.get(f"/api/v1/jobs/{created.json()['id']}", headers=auth).json()
    assert detail["session_id"] == str(seed.session_id)
    assert detail["result_access"] == "restricted"


@pytest.mark.parametrize(
    ("case", "status", "code"),
    [
        ("no-scope", 403, "INSUFFICIENT_SCOPE"),
        ("off", 503, "SESSIONS_DISABLED"),
        ("no-id", 422, "SESSION_ID_REQUIRED"),
        ("unknown", 422, "UNKNOWN_SESSION"),
        ("another-tenant", 422, "UNKNOWN_SESSION"),
        ("revoked", 409, "SESSION_UNAVAILABLE"),
        ("flagged", 409, "SESSION_UNAVAILABLE"),
        ("workflow", 422, "SESSION_WORKFLOW_NOT_ALLOWED"),
        ("browser", 422, "SESSION_BROWSER_MISMATCH"),
        ("ephemeral", 422, "VALIDATION_ERROR"),
    ],
)
def test_a_submission_that_may_not_use_the_session(
    factory: Factory, client: TestClient, case: str, status: int, code: str
) -> None:
    seed = _seed(factory)
    scopes = ALL_SCOPES[:2] if case == "no-scope" else ALL_SCOPES
    auth = _auth(factory, seed, *scopes)
    session_id: UUID | None = seed.session_id
    extra: dict[str, Any] = {}
    if case == "off":
        client.app.state.session_keys = None  # type: ignore[attr-defined]
    elif case == "no-id":
        session_id = None
    elif case == "unknown":
        session_id = uuid4()
    elif case == "another-tenant":
        session_id = _seed(factory).session_id
    elif case == "revoked":
        _change_session(factory, seed.session_id, status="revoked")
    elif case == "flagged":
        _change_session(factory, seed.session_id, restore_failed_at=datetime.now(UTC))
    elif case == "workflow":
        _change_session(factory, seed.session_id, allowed_workflows=[])
    elif case == "browser":
        _change_session(factory, seed.session_id, browser="firefox")
    elif case == "ephemeral":
        extra["mode"] = "ephemeral"

    response = client.post(
        "/api/v1/jobs", json=_body(session_id, **extra), headers=auth
    )

    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    with factory() as session:
        assert session.scalars(select(Job)).all() == []


def test_a_retry_asks_for_the_scope_and_the_session_again(
    factory: Factory, client: TestClient
) -> None:
    seed = _seed(factory)
    job_id = _job(factory, seed, status="FAILED")
    version = _get_job(factory, job_id).version

    def retry(*scopes: str) -> Any:
        headers = {**_auth(factory, seed, *scopes), "If-Match": f'"{version}"'}
        return client.post(f"/api/v1/jobs/{job_id}/retry", headers=headers)

    assert retry("job:write").json()["error"]["code"] == "INSUFFICIENT_SCOPE"
    _change_session(factory, seed.session_id, restore_failed_at=datetime.now(UTC))
    refused = retry(*ALL_SCOPES)
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "SESSION_UNAVAILABLE"
    _change_session(factory, seed.session_id, restore_failed_at=None)
    assert retry(*ALL_SCOPES).status_code == 202


def test_the_result_of_a_session_job_needs_result_read(
    factory: Factory, client: TestClient
) -> None:
    seed = _seed(factory)
    job_id = _job(factory, seed, status="SUCCEEDED", result_payload={"a": 1})
    path = f"/api/v1/jobs/{job_id}/result"

    plain = client.get(path, headers=_auth(factory, seed, "job:read")).json()
    allowed = client.get(
        path, headers=_auth(factory, seed, "job:read", "result:read")
    ).json()

    assert (plain["result"], plain["result_withheld"]) == (None, True)
    assert (allowed["result"], allowed["result_withheld"]) == ({"a": 1}, False)


# ------------------------------------------------------------- after a lost run


def _lose(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, seed: Seed, job_id: UUID
) -> UUID:
    """End the granted run of the job as lost; its execution ID."""
    granted, execution_id = _grant(factory, seed, job_id)
    assert granted
    attempt_id = _attempt(factory, job_id).id
    monkeypatch.setattr(service, "an_api_has_been_alive", lambda _: True)  # pyright: ignore[reportUnknownArgumentType, reportUnknownLambdaType]
    with factory.begin() as session:
        session.get_one(JobAttempt, attempt_id).lease_expires_at = datetime.now(
            UTC
        ) - timedelta(seconds=1)
    with factory.begin() as session:
        assert service.record_run_lost(
            session, tenant_id=seed.tenant_id, job_id=job_id, attempt_id=attempt_id
        )
    return execution_id


def test_a_session_is_held_back_after_a_lost_run(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its worker may be cut off and still be acting with the login."""
    seed = _seed(factory)
    first, second = _job(factory, seed), _job(factory, seed)
    # Read while the session is free, so that only the check under the lock can
    # stop it.
    candidate, needs = _placement(factory, second)
    assign(factory, first)
    _lose(factory, monkeypatch, seed, first)

    assert (
        attempt_placement(factory, candidate, needs, seed.worker_id)
        is Outcome.SESSION_BUSY
    )
    assert run_dispatch_pass(factory) == 0
    waiting = _get_job(factory, second)
    assert (waiting.status, waiting.scheduling_reason) == ("QUEUED", SESSION_IN_USE)

    with factory.begin() as session:
        session.execute(
            text(
                "UPDATE session_leases "
                "SET released_at = released_at - interval '61 seconds'"
            )
        )
    assert assign(factory, second) is Outcome.PLACED


@pytest.mark.parametrize("since", ["nothing", "saved", "reset", "row-gone"])
def test_a_late_report_flags_only_the_state_its_run_was_given(
    factory: Factory, monkeypatch: pytest.MonkeyPatch, since: str
) -> None:
    seed = _seed(factory, storage_version="1")
    job_id = _job(factory, seed)
    assign(factory, job_id)
    attempt_id = _attempt(factory, job_id).id
    if since != "row-gone":
        with factory.begin() as session:
            session.add(
                SessionSnapshot(
                    tenant_id=seed.tenant_id,
                    session_id=seed.session_id,
                    generation=1,
                    version=2,
                    object_key=f"sessions/{uuid4()}",
                    key_id="k1",
                    wrapped_key=b"x",
                    attempt_id=attempt_id,
                )
            )
    ids = _ids(factory, seed, job_id)
    execution_id = _lose(factory, monkeypatch, seed, job_id)
    if since == "saved":
        _change_session(factory, seed.session_id, storage_version="2")
    elif since == "reset":
        # And saved again: versions start again, the generation does not.
        _change_session(factory, seed.session_id, generation=2)

    with factory.begin() as session:
        service.record_job_failed(
            session,
            **ids,
            execution_id=execution_id,
            started_at=None,
            finished_at=datetime.now(UTC),
            error_code="SESSION_RESTORE_FAILED",
            error_message="failed",
            workflow_started=False,
        )

    assert _attempt(factory, job_id).status == "FAILED"
    flagged = _session_row(factory, seed.session_id).restore_failed_at is not None
    assert flagged == (since == "nothing")
