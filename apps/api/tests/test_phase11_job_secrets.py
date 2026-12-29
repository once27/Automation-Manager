# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slice 11b: a job names secrets, and the control plane holds names only."""

import hashlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from browserfleet_api.artifacts.kinds import ArtifactKind, artifact_kinds
from browserfleet_api.artifacts.router import router as artifacts_router
from browserfleet_api.broker.consumer import plan_dispatch
from browserfleet_api.broker.messages import DispatchMessage
from browserfleet_api.db.models import (
    ApiKey,
    Artifact,
    BrowserSession,
    Job,
    JobAttempt,
    Tenant,
    Worker,
    Workflow,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.errors import (
    APIError,
    api_error_handler,
    unhandled_error_handler,
    validation_error_handler,
)
from browserfleet_api.jobs.categories import ErrorCategory, categorize
from browserfleet_api.jobs.router import router as jobs_router
from browserfleet_api.scheduler.dispatch import Outcome
from browserfleet_api.scheduler.eligibility import (
    NO_FREE_CAPACITY,
    SECRET_NOT_AVAILABLE,
)
from browserfleet_api.workers.protocol import FEATURE_JOB_SECRETS
from database_support import (  # noqa: F401  (fixtures)
    ALEMBIC_INI,
    fresh_migrated_engine,
    migrated_engine,
)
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
from sqlalchemy import Engine, inspect, select, text
from sqlalchemy.orm import Session, sessionmaker
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    WORKER_AUTH,
    Seed,
    _dispatch,
    _register,
    api_client,
    seed,
)

Factory = sessionmaker[Session]

CLIENT_KEY = "bf_test_secrets_client_0001"
AUTH = {"Authorization": f"Bearer {CLIENT_KEY}"}
RESULT_KEY = "bf_test_secrets_result_0001"
RESULT_AUTH = {"Authorization": f"Bearer {RESULT_KEY}"}
REFS = {"password": "invoice-portal"}
JOB = {
    "workflow": {"name": "demo_extraction", "version": "1.0.0"},
    "execution": {},
    "requirements": {},
    "input": {"url": "https://example.com"},
    "retry_policy": {},
}
# What a worker without the new features has always been sent.
OLD_DISPATCH_KEYS = {
    "job_id",
    "attempt_number",
    "dispatch_id",
    "lease_id",
    "lease_expires_at",
    "workflow",
    "execution",
    "input",
    "artifact_policy",
    "screenshot_upload",
}


def _holding(*names: str, **extra: Any) -> dict[str, Any]:
    """The capabilities of a worker with these names in its secrets folder."""
    return full_capabilities(
        features=[*FEATURES, FEATURE_JOB_SECRETS], secret_names=list(names), **extra
    )


@pytest.fixture
def factory(migrated_engine: Engine) -> Factory:
    return create_session_factory(migrated_engine)


@pytest.fixture
def client(factory: Factory) -> Iterator[TestClient]:
    application = FastAPI(
        exception_handlers={
            APIError: api_error_handler,
            RequestValidationError: validation_error_handler,
            Exception: unhandled_error_handler,
        }
    )
    application.state.session_factory = factory
    application.include_router(jobs_router)
    application.include_router(artifacts_router)
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_workflow(session, tenant)
        for key, scopes in (
            (CLIENT_KEY, ["job:read", "job:write"]),
            (RESULT_KEY, ["job:read", "result:read"]),
        ):
            session.add(
                ApiKey(
                    tenant_id=tenant.id,
                    name=key,
                    key_prefix=key[:16],
                    secret_hash=hashlib.sha256(key.encode()).hexdigest(),
                    scopes=scopes,
                )
            )
    with TestClient(application, raise_server_exceptions=False) as test_client:
        yield test_client


def _queued(
    factory: Factory, *workers: dict[str, Any], refs: dict[str, str] | None = None
) -> tuple[list[UUID], UUID]:
    """A tenant with one job that waits and a worker for each set of capabilities."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        ids = [
            make_worker(session, tenant, capabilities=capabilities).id
            for capabilities in workers
        ]
        _, workflow = make_workflow(session, tenant)
        job = make_job(session, tenant, workflow)
        job.secret_refs = REFS if refs is None else refs
        return ids, job.id


def _job(factory: Factory, job_id: UUID) -> Job:
    with factory() as session:
        return session.get_one(Job, job_id)


def _count(factory: Factory) -> int:
    with factory() as session:
        return len(session.scalars(select(Job.id)).all())


# ------------------------------------------------------------------------ submission


def test_a_job_stores_and_returns_only_the_reference(
    client: TestClient, factory: Factory
) -> None:
    accepted = client.post("/api/v1/jobs", json={**JOB, "secrets": REFS}, headers=AUTH)
    assert accepted.status_code == 202, accepted.text
    job_id = accepted.json()["id"]

    read = client.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()
    assert read["secrets"] == REFS
    assert _job(factory, UUID(job_id)).secret_refs == REFS

    plain = client.post("/api/v1/jobs", json=JOB, headers=AUTH).json()
    assert (
        client.get(f"/api/v1/jobs/{plain['id']}", headers=AUTH).json()["secrets"] == {}
    )


@pytest.mark.parametrize(
    "secrets",
    [
        {"password": "Hunter2-Very-Secret!"},  # a value where a name belongs
        {"Hunter2-Very-Secret!": "portal"},
        {"password": ""},
        {"password": "a" * 101},
        {"password": ".hidden"},
        {"password": "portal\n"},
        {"password": 7},
        {"password": {"value": "Hunter2-Very-Secret!"}},
        {f"field{number}": "portal" for number in range(21)},
        ["Hunter2-Very-Secret!"],
        "Hunter2-Very-Secret!",
        None,
    ],
)
def test_what_is_not_a_pair_of_names_is_refused_without_being_repeated(
    client: TestClient, factory: Factory, secrets: Any
) -> None:
    response = client.post(
        "/api/v1/jobs", json={**JOB, "secrets": secrets}, headers=AUTH
    )

    assert response.status_code == 422, response.text
    errors = response.json()["error"]["details"]["errors"]
    assert [error["location"] for error in errors] == [["body", "secrets"]]
    assert "Hunter2" not in response.text
    assert _count(factory) == 0


def test_twenty_secrets_and_the_longest_names_are_accepted(
    client: TestClient,
) -> None:
    refs = {f"field{number}": "a" * 100 for number in range(20)}
    response = client.post("/api/v1/jobs", json={**JOB, "secrets": refs}, headers=AUTH)
    assert response.status_code == 202, response.text


def test_another_reference_is_another_request(
    client: TestClient, factory: Factory
) -> None:
    headers = {**AUTH, "Idempotency-Key": "invoice-7"}
    first = client.post("/api/v1/jobs", json={**JOB, "secrets": REFS}, headers=headers)
    assert first.status_code == 202, first.text

    replay = client.post("/api/v1/jobs", json={**JOB, "secrets": REFS}, headers=headers)
    assert replay.json()["id"] == first.json()["id"]
    for other in ({**JOB, "secrets": {"password": "other-portal"}}, JOB):
        refused = client.post("/api/v1/jobs", json=other, headers=headers)
        assert refused.status_code == 409, refused.text
        assert refused.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
        assert "portal" not in refused.text
    assert _count(factory) == 1


# ----------------------------------------------------------------- who may see it


@pytest.mark.parametrize("stated", [None, "job_readers"])
def test_what_a_job_with_secrets_brings_back_needs_result_read(
    client: TestClient, factory: Factory, stated: str | None
) -> None:
    accepted = client.post("/api/v1/jobs", json={**JOB, "secrets": REFS}, headers=AUTH)
    job_id = UUID(accepted.json()["id"])
    with factory.begin() as session:
        job = session.get_one(Job, job_id)
        job.status = "SUCCEEDED"
        job.result_payload = {"invoice": "behind the login"}
        session.get_one(Workflow, job.workflow_id).result_access = stated
        screenshot = Artifact(
            tenant_id=job.tenant_id,
            job_id=job.id,
            artifact_type="screenshot",
            object_key=f"test/{uuid4().hex}",
            content_type="image/png",
            size_bytes=4,
            checksum="sha256:test",
        )
        session.add(screenshot)
        session.flush()
        link = f"/api/v1/artifacts/{screenshot.id}/download-url"
    path = f"/api/v1/jobs/{job_id}"

    for url in (path, f"{path}/result"):
        read = client.get(url, headers=AUTH).json()
        assert (read["result"], read["result_withheld"], read["result_access"]) == (
            None,
            True,
            "restricted",
        )
        allowed = client.get(url, headers=RESULT_AUTH).json()
        assert allowed["result"] == {"invoice": "behind the login"}
    listed = client.get(f"{path}/artifacts", headers=AUTH).json()["items"]
    assert [item["download_withheld"] for item in listed] == [True]
    listed = client.get(f"{path}/artifacts", headers=RESULT_AUTH).json()["items"]
    assert [item["download_withheld"] for item in listed] == [False]
    assert client.get(link, headers=AUTH).status_code == 403
    # Past the rights: this test has no storage to sign a link with.
    assert client.get(link, headers=RESULT_AUTH).status_code == 503


def test_a_job_without_secrets_stays_as_its_version_says(
    client: TestClient, factory: Factory
) -> None:
    job_id = client.post("/api/v1/jobs", json=JOB, headers=AUTH).json()["id"]

    read = client.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()
    assert read["result_access"] is None
    assert (
        client.get(f"/api/v1/jobs/{job_id}/artifacts", headers=AUTH).status_code == 200
    )


def test_a_job_may_use_a_session_and_secrets(factory: Factory) -> None:
    features = [*FEATURES, "session.state", "job.context"]
    ids, job_id = _queued(
        factory,
        full_capabilities(features=features),  # keeps sessions, has no secret
        _holding("invoice-portal"),  # has the secret, keeps no session
        full_capabilities(
            features=[*features, FEATURE_JOB_SECRETS], secret_names=["invoice-portal"]
        ),
    )
    with factory.begin() as session:
        job = session.get_one(Job, job_id)
        browser_session = BrowserSession(
            tenant_id=job.tenant_id,
            name="portal",
            browser="chromium",
            session_mode="persistent",
            expires_at=datetime.now(UTC) + timedelta(days=30),
            allowed_workflows=["demo_extraction"],
            allowed_origins=["https://example.com"],
        )
        session.add(browser_session)
        session.flush()
        job.session_id = browser_session.id
        job.execution_config = {"session": {"mode": "persistent"}}

    assert run_dispatch_pass(factory) == 1

    assert _job(factory, job_id).assigned_worker_id == ids[2]


# ------------------------------------------------------------------------- placement


def test_only_a_worker_with_the_feature_and_every_name_gets_the_job(
    factory: Factory,
) -> None:
    refs = {"user": "portal-user", "password": "portal-password"}
    names = list(refs.values())
    ids, job_id = _queued(
        factory,
        full_capabilities(secret_names=names),  # no feature
        _holding("portal-user"),  # one name short
        _holding(*names, "one-more"),
        refs=refs,
    )

    assert run_dispatch_pass(factory) == 1

    assert _job(factory, job_id).assigned_worker_id == ids[2]


def test_the_reason_says_no_worker_has_the_secret(factory: Factory) -> None:
    _, job_id = _queued(
        factory,
        full_capabilities(),
        _holding("another"),
        full_capabilities(
            features=[*FEATURES, FEATURE_JOB_SECRETS], secret_names="invoice-portal"
        ),
    )

    assert run_dispatch_pass(factory) == 0

    job = _job(factory, job_id)
    assert (job.status, job.scheduling_reason) == ("QUEUED", SECRET_NOT_AVAILABLE)


def test_a_busy_worker_with_the_secret_is_capacity_and_not_a_missing_secret(
    factory: Factory,
) -> None:
    _, job_id = _queued(
        factory,
        _holding("invoice-portal", max_concurrency=1),
        full_capabilities(),
    )
    with factory.begin() as session:
        first = session.get_one(Job, job_id)
        workflow = session.get_one(Workflow, first.workflow_id)
        second = make_job(session, session.get_one(Tenant, first.tenant_id), workflow)
        second.secret_refs = REFS
        second_id = second.id

    assert run_dispatch_pass(factory) == 1

    reasons = {_job(factory, one).scheduling_reason for one in (job_id, second_id)}
    assert reasons == {None, NO_FREE_CAPACITY}


def test_another_tenants_worker_never_makes_a_job_placeable(factory: Factory) -> None:
    _, job_id = _queued(factory, full_capabilities())
    with factory.begin() as session:
        make_worker(
            session, make_tenant(session), capabilities=_holding(*REFS.values())
        )

    assert run_dispatch_pass(factory) == 0

    job = _job(factory, job_id)
    assert (job.status, job.assigned_worker_id) == ("QUEUED", None)
    assert job.scheduling_reason == SECRET_NOT_AVAILABLE


def test_a_job_without_secrets_runs_on_a_worker_that_holds_some(
    factory: Factory,
) -> None:
    ids, job_id = _queued(factory, _holding("invoice-portal"), refs={})

    assert run_dispatch_pass(factory) == 1

    assert _job(factory, job_id).assigned_worker_id == ids[0]


# -------------------------------------------------------------------------- dispatch


def test_the_dispatch_holds_the_reference_only(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session, session.begin():
        session.get_one(Job, seed.job_id).secret_refs = REFS
    capabilities = {
        "browsers": ["chromium"],
        "execution_modes": ["headless"],
        "session_modes": ["ephemeral"],
        "workflow_tags": [],
        "secret_names": ["invoice-portal"],
    }

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(
            websocket,
            seed.worker_id,
            features=[*FEATURES, FEATURE_JOB_SECRETS],
            capabilities=capabilities,
        )
        dispatch = _dispatch(api_client, websocket, seed.job_id)

    assert dispatch["secrets"] == REFS
    assert set(dispatch) == OLD_DISPATCH_KEYS | {"secrets"}


def test_a_worker_without_the_feature_gets_the_same_dispatch(
    api_client: TestClient, seed: Seed
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id, features=FEATURES)
        dispatch = _dispatch(api_client, websocket, seed.job_id)

    # An older worker stops for good at a field it does not know.
    assert set(dispatch) == OLD_DISPATCH_KEYS


@pytest.mark.parametrize(
    "later",
    [
        full_capabilities(),
        full_capabilities(secret_names=["invoice-portal"]),
        _holding("another"),
    ],
    ids=["nothing", "no feature", "another name"],
)
def test_a_dispatch_is_dropped_when_the_secret_has_gone(
    factory: Factory, later: dict[str, Any]
) -> None:
    ids, job_id = _queued(factory, _holding("invoice-portal"))
    assert assign(factory, job_id, ids[0]) is Outcome.PLACED
    with factory.begin() as session:
        worker = session.get_one(Worker, ids[0])
        attempt = session.scalars(
            select(JobAttempt).where(JobAttempt.job_id == job_id)
        ).one()
        assert worker.connection_id is not None
        connection_id = worker.connection_id
        credential_id = credential_of(session, worker.id)
        message = DispatchMessage(
            tenant_id=worker.tenant_id,
            job_id=job_id,
            dispatch_id=attempt.dispatch_id,
            lease_id=attempt.lease_id,  # type: ignore[arg-type]
            worker_id=worker.id,
        )

    def plan() -> object:
        return plan_dispatch(
            factory,
            message,
            connection_id=connection_id,
            credential_id=credential_id,
        )

    assert not isinstance(plan(), str), plan()
    with factory.begin() as session:
        session.get_one(Worker, ids[0]).capabilities = later
    assert plan() == "the worker no longer has the job's secrets"


# -------------------------------------------------------------- recording and retry


def test_a_job_with_secrets_has_no_trace(factory: Factory) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        tenant.capture_traces = True
        _, workflow = make_workflow(session, tenant)
        job = make_job(session, tenant, workflow, artifact_policy={"trace": "always"})
        assert artifact_kinds(session, job) == (ArtifactKind.LOG, ArtifactKind.TRACE)
        job.secret_refs = REFS
        assert artifact_kinds(session, job) == (ArtifactKind.LOG,)


def test_a_missing_secret_may_be_retried_and_a_refused_one_not() -> None:
    assert categorize("SECRET_UNAVAILABLE") is ErrorCategory.EXECUTION
    assert categorize("SECRET_NOT_ALLOWED") is ErrorCategory.UNSUPPORTED


# ------------------------------------------------------------------------- migration


def test_the_downgrade_waits_for_the_jobs_that_use_secrets(
    fresh_migrated_engine: Engine,
) -> None:
    with Session(fresh_migrated_engine) as session, session.begin():
        tenant = Tenant(name="Tenant", slug=f"tenant-{uuid4().hex}")
        session.add(tenant)
        session.flush()
        _, workflow = make_workflow(session, tenant)
        job = make_job(session, tenant, workflow)
        job.secret_refs = REFS
        job_id = job.id

    with fresh_migrated_engine.connect() as connection:
        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
        connection.commit()
        config = Config(str(ALEMBIC_INI))
        config.attributes.update(connection=connection, version_table_schema=schema)

        with pytest.raises(RuntimeError, match="use secrets"):
            command.downgrade(config, "b6f0d3e8a2c5")
        connection.rollback()
        connection.execute(
            text("UPDATE jobs SET status = 'CANCELED' WHERE id = :id"), {"id": job_id}
        )
        connection.commit()

        command.downgrade(config, "b6f0d3e8a2c5")
        connection.commit()
        columns = inspect(connection).get_columns("jobs", schema=schema)
        assert "secret_refs" not in {column["name"] for column in columns}
        connection.commit()

        command.upgrade(config, "head")
        command.check(config)
        connection.commit()
        stored = connection.execute(text("SELECT secret_refs FROM jobs")).scalar_one()
        assert stored == {}
