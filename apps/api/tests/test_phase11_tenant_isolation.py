# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11: no route shows, changes or gives away another tenant's data, and each
needs exactly one scope.

The routes come from the real app, and each one needs a line in ``CASES``. A new
route without one fails ``test_every_route_has_a_case``, which says what to add:

* ``Hidden``: the request names something by id, in the path or in the body. With an
  id of tenant A, tenant B gets the 404 a random id gets, and A's rows stay as they are.
* ``Listed``: a list, a count or the tenant's own settings. B's answer is the same
  before and after A exists.
* ``Created``: makes something. B can use A's names and keys, and A's rows stay as
  they are.

Each kind starts with the scope the route needs. Take it from the decision (the API
guide, ADR-0014), not from the route's code, which it is there to check.

Every case is also sent for tenant A, where it has to work: a request that is wrong
for everyone would prove nothing. An id a new route needs goes into ``Side.ids``
(``_seed``). Tenant B's key holds every scope, so only the tenant can refuse it.
"""

import hashlib
import re
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from io import BytesIO
from itertools import combinations
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from artifact_support import PNG, Bucket, bucket, put  # noqa: F401  (fixture)
from browserfleet_api.artifacts.keys import (
    artifact_object_key,
    screenshot_artifact_id,
    upload_key,
)
from browserfleet_api.artifacts.storage import ArtifactStore
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import Actor, record
from browserfleet_api.cli import _AVAILABLE_SCOPES
from browserfleet_api.db.base import Base
from browserfleet_api.db.models import (
    ApiKey,
    Artifact,
    BrowserSession,
    Job,
    JobAttempt,
    User,
    WorkerCredential,
    WorkerPool,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs.service import (
    cancel_job,
    create_queued_job,
    dispatch_queued_job,
    record_job_accepted,
    record_job_failed,
)
from browserfleet_api.main import app
from browserfleet_api.sessions.keys import KeyringFile
from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.pools import pool_version
from browserfleet_api.workers.protocol import SUPPORTED_WORKER_MESSAGE_TYPES
from browserfleet_api.workers.service import (
    WorkerPrincipal,
    authenticate_worker,
    record_uploaded_screenshot,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from scheduling_support import (  # noqa: F401  (fixture)
    credential_of,
    make_tenant,
    make_worker,
    make_workflow,
    migrated_engine,
)
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect
from test_phase4_dispatch import _envelope

SHARED_WORKFLOW = "demo_extraction"  # both tenants have one of this name
VERSION = {
    "version": "2.0.0",
    "package_ref": "registry.example/demo:2.0.0",
    "entrypoint": "run",
    "checksum": "sha256:demo",
}


@dataclass(frozen=True, slots=True)
class Side:
    """One tenant and what it owns."""

    name: str
    tenant_id: UUID
    auth: dict[str, str]
    worker_credential: str
    idempotency_key: str
    # By the name a route gives the id. ``_seed`` fills them.
    ids: dict[str, UUID]
    etags: dict[str, str]
    # What a worker names in a report, by the state of the job.
    runs: dict[str, dict[str, str]]

    @property
    def only_workflow(self) -> str:
        return f"{self.name}-workflow"

    @property
    def pool_name(self) -> str:
        return f"{self.name}-pool"

    @property
    def worker_name(self) -> str:
        return f"{self.name}-worker"

    @property
    def session_name(self) -> str:
        return f"{self.name}-session"


@dataclass(frozen=True, slots=True)
class Hidden:
    """The request names resources by id. The ids in the path are found by name."""

    scope: str
    # Where a name in the request is another one in ``Side.ids``.
    seeded: Mapping[str, str] = field(default_factory=dict[str, str])
    body_ids: tuple[str, ...] = ()
    json: Mapping[str, Any] = field(default_factory=dict[str, Any])
    if_match: str | None = None  # the name in ``Side.etags``


@dataclass(frozen=True, slots=True)
class Listed:
    """A list, a count or the tenant's settings: nothing in the path names it."""

    scope: str
    # Every filter that takes an id, with the name in ``Side.ids``.
    filters: Mapping[str, str] = field(default_factory=dict[str, str])
    ignore: tuple[str, ...] = ()  # answer fields that differ each time


@dataclass(frozen=True, slots=True)
class Created:
    """Makes something. ``json`` and ``headers`` get tenant A, to reuse its names."""

    scope: str
    json: Callable[[Side], dict[str, Any]]
    headers: Callable[[Side], dict[str, str]] = lambda _: {}


Case = Hidden | Listed | Created


def _submission(**changes: Any) -> dict[str, Any]:
    return {
        "workflow": {"name": SHARED_WORKFLOW, "version": "1.0.0"},
        "execution": {},
        "requirements": {},
        "input": {"url": "https://example.com"},
        "retry_policy": {},
        "artifacts": {},
        **changes,
    }


CASES: dict[str, Case] = {
    "GET /api/v1/workflows": Listed("workflow:read"),
    "POST /api/v1/workflows": Created(
        "workflow:write", lambda a: {"name": a.only_workflow, **VERSION}
    ),
    "GET /api/v1/workflows/{workflow_id}": Hidden("workflow:read"),
    "POST /api/v1/workflows/{workflow_id}/versions": Hidden(
        "workflow:write", json=VERSION
    ),
    "POST /api/v1/workflows/{workflow_id}/disable": Hidden("workflow:write"),
    "GET /api/v1/jobs": Listed(
        "job:read",
        filters={"workflow_id": "workflow_id", "active_worker_id": "worker_id"},
    ),
    "POST /api/v1/jobs": Created(
        "job:write",
        lambda _: _submission(),
        lambda a: {"Idempotency-Key": a.idempotency_key},
    ),
    "GET /api/v1/jobs/stats": Listed("job:read", ignore=("as_of",)),
    "GET /api/v1/jobs/timeline": Listed("job:read", ignore=("as_of", "since")),
    "GET /api/v1/jobs/{job_id}": Hidden("job:read"),
    "GET /api/v1/jobs/{job_id}/result": Hidden("job:read"),
    "GET /api/v1/jobs/{job_id}/events": Hidden("job:read"),
    "GET /api/v1/jobs/{job_id}/attempts": Hidden("job:read"),
    "GET /api/v1/jobs/{job_id}/artifacts": Hidden("job:read"),
    "POST /api/v1/jobs/{job_id}/cancel": Hidden("job:write", if_match="job_id"),
    "POST /api/v1/jobs/{job_id}/retry": Hidden(
        "job:write", seeded={"job_id": "failed_job_id"}, if_match="failed_job_id"
    ),
    "GET /api/v1/artifacts/{artifact_id}/download-url": Hidden("job:read"),
    "GET /api/v1/workers": Listed("worker:read"),
    "POST /api/v1/workers/register": Created(
        "worker:provision",
        lambda a: {
            "worker_name": a.worker_name,
            "platform": "linux",
            "environment": "docker",
            "max_concurrency": 1,
        },
    ),
    "GET /api/v1/workers/{worker_id}": Hidden("worker:read"),
    "GET /api/v1/workers/{worker_id}/usage-history": Hidden("worker:read"),
    "POST /api/v1/workers/{worker_id}/disable": Hidden("worker:write"),
    "POST /api/v1/workers/{worker_id}/enable": Hidden("worker:write"),
    "POST /api/v1/workers/{worker_id}/drain": Hidden("worker:write"),
    "GET /api/v1/workers/{worker_id}/credentials": Hidden("worker:read"),
    "POST /api/v1/workers/{worker_id}/credentials/rotate": Hidden(
        "worker:provision", json={"overlap_seconds": 0}
    ),
    "POST /api/v1/workers/{worker_id}/credentials/{credential_id}/revoke": Hidden(
        "worker:provision"
    ),
    "PUT /api/v1/workers/{worker_id}/pool": Hidden("pool:write", body_ids=("pool_id",)),
    "GET /api/v1/worker-pools": Listed("worker:read"),
    "POST /api/v1/worker-pools": Created(
        "pool:write", lambda a: {"name": a.pool_name, "max_concurrency": 1}
    ),
    "GET /api/v1/worker-pools/{pool_id}": Hidden("worker:read"),
    "PATCH /api/v1/worker-pools/{pool_id}": Hidden(
        "pool:write", json={"max_concurrency": 9}, if_match="pool_id"
    ),
    "GET /api/v1/tenant/settings": Listed("worker:read"),
    "GET /api/v1/audit-logs": Listed(
        "audit:read",
        filters={
            "target_id": "worker_id",
            "actor_api_key_id": "api_key_id",
            "actor_user_id": "user_id",
        },
    ),
    "GET /api/v1/api-keys": Listed("key:read"),
    # With an end that a person may give too (test_phase11_people_routes.py).
    "POST /api/v1/api-keys": Created(
        "key:write",
        lambda _: {
            "name": "k",
            "scopes": ["job:read"],
            "expires_at": (datetime.now(UTC) + timedelta(days=30)).isoformat(),
        },
    ),
    "GET /api/v1/api-keys/{api_key_id}": Hidden("key:read"),
    "POST /api/v1/api-keys/{api_key_id}/rotate": Hidden(
        "key:write", json={"overlap_seconds": 0}
    ),
    # A key cannot revoke itself.
    "POST /api/v1/api-keys/{api_key_id}/revoke": Hidden(
        "key:write", seeded={"api_key_id": "other_api_key_id"}
    ),
    "GET /api/v1/sessions": Listed("session:read"),
    # With A's session name, and the workflow that both tenants have.
    "POST /api/v1/sessions": Created(
        "session:write",
        lambda a: {
            "name": a.session_name,
            "workflows": [SHARED_WORKFLOW],
            "origins": ["https://example.com"],
        },
    ),
    "GET /api/v1/sessions/{session_id}": Hidden("session:read"),
    "GET /api/v1/sessions/{session_id}/history": Hidden("session:read"),
    "POST /api/v1/sessions/{session_id}/revoke": Hidden("session:write"),
    "POST /api/v1/sessions/{session_id}/reset": Hidden("session:write"),
}

# Routes that hold no tenant's data, and those with tests of their own.
EXCEPTIONS = {
    "GET /health": "says only that the process answers",
    "GET /ready": "says only whether the database answers",
    "GET /openapi.json": "the API's description",
    "GET /docs": "the API's description",
    "GET /docs/oauth2-redirect": "the API's description",
    "GET /redoc": "the API's description",
    "WEBSOCKET /api/v1/workers/connect": "the worker socket tests below",
    # No key has a use for these four: test_phase11_login_routes.py and
    # test_phase11_login_sessions.py.
    "POST /api/v1/auth/login/start": "holds nothing",
    "POST /api/v1/auth/login/complete": "the access rules choose the tenant",
    "GET /api/v1/auth/session": "the caller's own session",
    "DELETE /api/v1/auth/session": "the caller's own session",
}


# ------------------------------------------------------------------------- the routes


def _routes() -> set[str]:
    """Every route of the real app. One of an unknown kind is listed by its type."""
    found: set[str] = set()
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = cast(set[str] | None, getattr(route, "methods", None))
        if path is not None and methods:
            # Starlette adds HEAD to each GET.
            found |= {
                f"{m} {path}" for m in methods if m != "HEAD" or "GET" not in methods
            }
        elif path is not None and "WebSocket" in type(route).__name__:
            found.add(f"WEBSOCKET {path}")
        else:
            found.add(f"{type(route).__name__} {path}")
    return found


def _path_ids(route: str) -> list[str]:
    return re.findall(r"{(\w+)", route)


def _suggestion(route: str) -> str:
    if _path_ids(route):
        return f'    "{route}": Hidden("<scope>"),'
    if route.startswith("GET "):
        return f'    "{route}": Listed("<scope>"),'
    return f'    "{route}": Created("<scope>", lambda a: {{...}}),'


def test_every_route_has_a_case() -> None:
    routes = _routes()
    known = CASES.keys() | EXCEPTIONS.keys()
    missing = sorted(routes - known)
    assert not missing, (
        "these routes have no tenant isolation case. Add a line for each to CASES in "
        "test_phase11_tenant_isolation.py (its docstring explains the three kinds and "
        "the scope):\n" + "\n".join(_suggestion(route) for route in missing)
    )
    gone = sorted(known - routes)
    assert not gone, f"these cases are for routes the app does not have: {gone}"
    unknown = {r: c.scope for r, c in CASES.items() if c.scope not in _AVAILABLE_SCOPES}
    assert not unknown, f"these cases name a scope that does not exist: {unknown}"


def _uuid_fields(schema: Any, components: dict[str, Any], name: str = "") -> set[str]:
    """The names of the fields in an OpenAPI schema that take a UUID."""
    if isinstance(schema, list):
        return {
            found
            for item in cast(list[Any], schema)
            for found in _uuid_fields(item, components, name)
        }
    if not isinstance(schema, dict):
        return set()
    fields = cast(dict[str, Any], schema)
    if "$ref" in fields:
        target = components[fields["$ref"].rsplit("/", 1)[-1]]
        return _uuid_fields(target, components, name)
    found = {name} if fields.get("format") == "uuid" else set[str]()
    for key in ("anyOf", "allOf", "oneOf", "items", "additionalProperties"):
        found |= _uuid_fields(fields.get(key), components, name)
    for key, value in cast(dict[str, Any], fields.get("properties", {})).items():
        found |= _uuid_fields(value, components, key)
    return found


def test_every_id_a_request_takes_is_in_its_case() -> None:
    """Ids in the query and the body, which are easier to forget than a path."""
    specification = app.openapi()
    components = specification["components"]["schemas"]
    missing: list[str] = []
    for route, case in CASES.items():
        method, path = route.split(" ")
        operation = specification["paths"][path][method.lower()]
        taken = {
            parameter["name"]
            for parameter in operation.get("parameters", [])
            if parameter["in"] == "query"
            and _uuid_fields(parameter["schema"], components, "id")
        }
        for content in operation.get("requestBody", {}).get("content", {}).values():
            taken |= _uuid_fields(content["schema"], components)
        covered = set[str]()
        if isinstance(case, Listed):
            covered = set(case.filters)
        elif isinstance(case, Hidden):
            covered = set(case.body_ids)
        missing += [f"{route}: {name}" for name in sorted(taken - covered)]
    assert not missing, (
        "these ids are not in the route's case. Name each in Listed(filters=...) or "
        f"Hidden(body_ids=...): {missing}"
    )


# ------------------------------------------------------------------------ two tenants


@pytest.fixture
def client(
    migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    """The real app on the test schema, without its background tasks and broker."""

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        yield

    state = {
        "session_factory": create_session_factory(migrated_engine),
        "worker_connections": WorkerConnectionRegistry(),
        "worker_bindings": None,
        "screenshot_checks": None,
        "job_artifacts": None,
        "session_keys": KeyringFile("k1", {"k1": bytes(32)}),
        # Links are signed locally: nothing is sent to this address.
        "artifact_store": ArtifactStore(
            endpoint="http://127.0.0.1:9",
            worker_endpoint="http://127.0.0.1:9",
            access_key="test",
            secret_key="test-secret",
            bucket="test",
        ),
    }
    for name, value in state.items():
        monkeypatch.setattr(app.state, name, value, raising=False)
    monkeypatch.setattr(app.router, "lifespan_context", lifespan)
    with TestClient(app) as test_client:
        yield test_client


def _digest(secret: str) -> dict[str, str]:
    return {
        "key_prefix": secret[:16],
        "secret_hash": hashlib.sha256(secret.encode()).hexdigest(),
    }


def _run(
    session: Session,
    tenant_id: UUID,
    worker_id: UUID,
    job_id: UUID,
    *,
    granted: bool = True,
) -> dict[str, str]:
    """Give the job to the worker, and by default let the run begin."""
    dispatch_id, lease_id, execution_id = uuid4(), uuid4(), uuid4()
    dispatch_queued_job(
        session,
        tenant_id=tenant_id,
        job_id=job_id,
        worker_id=worker_id,
        dispatch_id=dispatch_id,
        lease_id=lease_id,
        lease_expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    if granted:
        assert record_job_accepted(
            session,
            tenant_id=tenant_id,
            worker_id=worker_id,
            credential_id=credential_of(session, worker_id),
            job_id=job_id,
            dispatch_id=dispatch_id,
            lease_id=lease_id,
            execution_id=execution_id,
        ).granted
    return {
        "job_id": str(job_id),
        "dispatch_id": str(dispatch_id),
        "lease_id": str(lease_id),
        "execution_id": str(execution_id),
    }


def _seed(engine: Engine, name: str, *, extra_jobs: int = 0) -> Side:
    """A tenant with one of everything. ``extra_jobs`` makes its counts its own."""
    key = f"bf_{uuid4().hex}"
    credential = f"bfw_{uuid4().hex}"
    idempotency_key = f"{name}-key"
    with Session(engine, expire_on_commit=False) as session, session.begin():
        tenant = make_tenant(session)
        tenant.max_concurrent_jobs = 100 + extra_jobs  # never reached
        pool = WorkerPool(tenant_id=tenant.id, name=f"{name}-pool", max_concurrency=5)
        session.add(pool)
        session.flush()
        worker = make_worker(session, tenant, name=f"{name}-worker", max_concurrency=5)
        worker.pool_id = pool.id
        family, workflow = make_workflow(session, tenant, name=SHARED_WORKFLOW)
        make_workflow(session, tenant, name=f"{name}-workflow")
        api_key = ApiKey(
            tenant_id=tenant.id,
            name=f"{name}-client",
            scopes=list(_AVAILABLE_SCOPES),
            **_digest(key),
        )
        other_key = ApiKey(
            tenant_id=tenant.id,
            name=f"{name}-other",
            scopes=["job:read"],
            **_digest(f"bf_{uuid4().hex}"),
        )
        worker_credential = WorkerCredential(
            tenant_id=tenant.id, worker_id=worker.id, **_digest(credential)
        )
        user = User(tenant_id=tenant.id, role="admin")
        session.add_all([api_key, other_key, worker_credential, user])
        session.flush()
        for actor in (
            Actor("api_key", api_key_id=api_key.id),
            Actor("user", user_id=user.id),
        ):
            record(
                session,
                actor,
                tenant_id=tenant.id,
                action=Action.WORKER_DRAIN_REQUESTED,
                target_id=worker.id,
                previous_status="ONLINE",
            )

        def job(key: str | None = None) -> Job:
            """What ``_submission`` asks for, as the route stores it."""
            return create_queued_job(
                session,
                Job(
                    tenant_id=tenant.id,
                    workflow_id=workflow.id,
                    workflow_version=workflow.version,
                    idempotency_key=key,
                    requirements={},
                    execution_config={"timeout_seconds": 300},
                    artifact_policy={},
                    input_payload={"url": "https://example.com"},
                    retry_policy={"max_attempts": 1},
                    timeout_seconds=300,
                ),
            )

        job(idempotency_key)
        for _ in range(extra_jobs):
            job()
        jobs = {
            state: job() for state in ("running", "failed", "dispatched", "cancelling")
        }
        runs = {
            state: _run(
                session,
                tenant.id,
                worker.id,
                jobs[state].id,
                granted=state != "dispatched",
            )
            for state in jobs
        }
        now = datetime.now(UTC)
        record_job_failed(
            session,
            tenant_id=tenant.id,
            worker_id=worker.id,
            job_id=jobs["failed"].id,
            dispatch_id=UUID(runs["failed"]["dispatch_id"]),
            lease_id=UUID(runs["failed"]["lease_id"]),
            execution_id=UUID(runs["failed"]["execution_id"]),
            started_at=now,
            finished_at=now,
            error_code="EXECUTION_ERROR",
            error_message=f"{name} broke",
            workflow_started=False,  # else a retry has to be confirmed
        )
        session.refresh(jobs["cancelling"])
        cancel_job(
            session,
            tenant_id=tenant.id,
            job_id=jobs["cancelling"].id,
            expected_version=jobs["cancelling"].version,
        )
        artifact = Artifact(
            tenant_id=tenant.id,
            job_id=jobs["running"].id,
            artifact_type="screenshot",
            object_key=f"{name}/{uuid4()}",
            content_type="image/png",
            size_bytes=8,
            checksum="sha256:demo",
        )
        session.add(artifact)
        browser_session = BrowserSession(
            tenant_id=tenant.id,
            name=f"{name}-session",
            browser="chromium",
            session_mode="persistent",
            allowed_workflows=[SHARED_WORKFLOW],
            allowed_origins=["https://example.com"],
        )
        session.add(browser_session)
        session.flush()
        for each in (*jobs.values(), pool):
            session.refresh(each)
        return Side(
            name=name,
            tenant_id=tenant.id,
            auth={"Authorization": f"Bearer {key}"},
            worker_credential=credential,
            idempotency_key=idempotency_key,
            ids={
                "workflow_id": family.id,
                "job_id": jobs["running"].id,
                "failed_job_id": jobs["failed"].id,
                "artifact_id": artifact.id,
                "worker_id": worker.id,
                "credential_id": worker_credential.id,
                "pool_id": pool.id,
                "api_key_id": api_key.id,
                "other_api_key_id": other_key.id,
                "user_id": user.id,
                "session_id": browser_session.id,
            },
            etags={
                "job_id": f'"{jobs["running"].version}"',
                "failed_job_id": f'"{jobs["failed"].version}"',
                "pool_id": f'"{pool_version(pool)}"',
            },
            runs=runs,
        )


Rows = dict[str, list[dict[str, Any]]]


def _rows(engine: Engine, side: Side) -> Rows:
    """Every row of the tenant, and every other row that mentions one of its ids."""
    found: Rows = {}
    others: Rows = {}
    with engine.connect() as connection:
        for table in Base.metadata.sorted_tables:
            query = select(table).order_by(*table.primary_key.columns)
            owned = "tenant_id" in table.columns
            if owned:
                query = query.where(table.columns["tenant_id"] == side.tenant_id)
            rows = [dict(row) for row in connection.execute(query).mappings()]
            (found if owned else others)[table.name] = rows
    ids = _ids(found) | {str(side.tenant_id)}
    for name, rows in others.items():
        found[name] = [row for row in rows if any(id_ in repr(row) for id_ in ids)]
    return found


def _ids(rows: Rows) -> set[str]:
    return {str(row["id"]) for table in rows.values() for row in table}


def _without(value: Any, names: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        fields = cast(dict[str, Any], value)
        return {k: _without(v, names) for k, v in fields.items() if k not in names}
    if isinstance(value, list):
        return [_without(item, names) for item in cast(list[Any], value)]
    return value


def _answer(response: Any, *ignore: str) -> tuple[int, Any, dict[str, str]]:
    """All of a response that must not differ: not the request's own id."""
    headers = {k: v for k, v in response.headers.items() if k != "x-request-id"}
    if ignore:
        headers.pop("content-length", None)
    return (
        response.status_code,
        _without(response.json(), ("request_id", *ignore)),
        headers,
    )


# --------------------------------------------------------------------- every HTTP route


def _of(kind: type[Case]) -> list[str]:
    return [route for route, case in CASES.items() if isinstance(case, kind)]


def _request(
    client: TestClient,
    route: str,
    case: Hidden,
    caller: Side,
    ids: dict[str, UUID],
    etags: Side,
) -> Any:
    method, path = route.split(" ")
    body = {**case.json, **{name: str(ids[name]) for name in case.body_ids}}
    headers = dict(caller.auth)
    if case.if_match is not None:
        headers["If-Match"] = etags.etags[case.if_match]
    return client.request(
        method,
        re.sub(r"{(\w+)[^}]*}", lambda match: str(ids[match[1]]), path),
        headers=headers,
        json=body or None,
    )


@pytest.mark.parametrize("route", _of(Hidden))
def test_an_id_of_another_tenant_is_not_found(
    client: TestClient, migrated_engine: Engine, route: str
) -> None:
    a, b = _seed(migrated_engine, "a", extra_jobs=1), _seed(migrated_engine, "b")
    case = cast(Hidden, CASES[route])
    names = [*_path_ids(route), *case.body_ids]
    seeded = {name: case.seeded.get(name, name) for name in names}
    unseeded = sorted(set(seeded.values()) - a.ids.keys())
    assert not unseeded, f"add these ids to Side.ids in _seed: {unseeded}"
    before = _rows(migrated_engine, a)

    # With several ids, also B's own worker with A's pool, and the other way round.
    for count in range(1, len(names) + 1):
        for foreign in combinations(names, count):
            own = {name: b.ids[seeded[name]] for name in names}
            theirs = own | {name: a.ids[seeded[name]] for name in foreign}
            random = own | {name: uuid4() for name in foreign}

            refused = _request(client, route, case, b, theirs, a)
            unknown = _request(client, route, case, b, random, a)

            assert refused.status_code == 404, (foreign, refused.text)
            assert _answer(refused) == _answer(unknown), foreign
            assert _rows(migrated_engine, a) == before, foreign

    works = _request(
        client, route, case, a, {name: a.ids[seeded[name]] for name in names}, a
    )
    assert works.is_success, f"the case is wrong for tenant A too: {works.text}"


@pytest.mark.parametrize("route", _of(Listed))
def test_a_list_or_count_does_not_include_another_tenant(
    client: TestClient, migrated_engine: Engine, route: str
) -> None:
    case = cast(Listed, CASES[route])
    path = route.removeprefix("GET ")

    def ask(side: Side, **params: Any) -> tuple[int, Any, dict[str, str]]:
        response = client.get(path, headers=side.auth, params=params)
        assert response.status_code == 200, response.text
        return _answer(response, *case.ignore)

    b = _seed(migrated_engine, "b")
    alone = ask(b)
    a = _seed(migrated_engine, "a", extra_jobs=1)

    assert ask(b) == alone
    assert ask(a) != alone, "both tenants get the same answer: it proves nothing"
    for name, seeded in case.filters.items():
        theirs, random = {name: str(a.ids[seeded])}, {name: str(uuid4())}
        assert ask(b, **theirs) == ask(b, **random), name
        assert ask(a, **theirs) != ask(a, **random), f"{name} finds nothing for A"


@pytest.mark.parametrize("route", _of(Created))
def test_creating_with_another_tenants_names_makes_an_own_resource(
    client: TestClient, migrated_engine: Engine, route: str
) -> None:
    a, b = _seed(migrated_engine, "a", extra_jobs=1), _seed(migrated_engine, "b")
    case = cast(Created, CASES[route])
    method, path = route.split(" ")
    before, own = _rows(migrated_engine, a), _rows(migrated_engine, b)

    response = client.request(
        method, path, json=case.json(a), headers={**b.auth, **case.headers(a)}
    )

    assert response.is_success, response.text
    assert not [id_ for id_ in _ids(before) if id_ in response.text]
    assert _rows(migrated_engine, a) == before
    assert _ids(_rows(migrated_engine, b)) > _ids(own)


# ---------------------------------------------------------------- the scope of a route


def test_every_route_needs_exactly_the_scope_of_its_case(
    client: TestClient, migrated_engine: Engine
) -> None:
    """Refused with every scope but its own, and let through with its own alone.

    The scope is checked before the rest of the request. So random ids and no body are
    enough, and change nothing where a wrong scope lets the request through.
    """
    alone = {scope: f"bf_{uuid4().hex}" for scope in _AVAILABLE_SCOPES}
    others = {scope: f"bf_{uuid4().hex}" for scope in _AVAILABLE_SCOPES}
    with Session(migrated_engine) as session, session.begin():
        tenant_id = make_tenant(session).id
        for scope in _AVAILABLE_SCOPES:
            rest = [other for other in _AVAILABLE_SCOPES if other != scope]
            for key, scopes in ((alone[scope], [scope]), (others[scope], rest)):
                session.add(
                    ApiKey(tenant_id=tenant_id, name="k", scopes=scopes, **_digest(key))
                )

    wrong: list[str] = []
    for route, case in CASES.items():
        method, path = route.split(" ")
        url = re.sub(r"{[^}]*}", lambda _: str(uuid4()), path)

        def ask(key: str, method: str = method, url: str = url) -> tuple[int, Any]:
            headers = {"Authorization": f"Bearer {key}"}
            response = client.request(method, url, headers=headers)
            code = None if response.is_success else response.json()["error"]["code"]
            return response.status_code, code

        refused = ask(others[case.scope])
        if refused != (403, "INSUFFICIENT_SCOPE"):
            wrong.append(f"{route}: {refused} without {case.scope}")
        passed = ask(alone[case.scope])
        if passed[0] in (401, 403):
            wrong.append(f"{route}: {passed} with {case.scope} alone")
    assert not wrong, "these routes do not need exactly their scope:\n" + "\n".join(
        wrong
    )


# ------------------------------------------------------- what a job submission can name


def _names_workflow(name: str) -> dict[str, Any]:
    return _submission(workflow={"name": f"{name}-workflow", "version": "1.0.0"})


def _names_pool(name: str) -> dict[str, Any]:
    return _submission(requirements={"worker_pool": f"{name}-pool"})


@pytest.mark.parametrize(
    ("status", "submission"), [(404, _names_workflow), (422, _names_pool)]
)
def test_a_job_cannot_name_another_tenants_workflow_or_pool(
    client: TestClient,
    migrated_engine: Engine,
    status: int,
    submission: Callable[[str], dict[str, Any]],
) -> None:
    a, b = _seed(migrated_engine, "a"), _seed(migrated_engine, "b")
    before = _rows(migrated_engine, a)

    def submit(side: Side, name: str) -> Any:
        return client.post("/api/v1/jobs", json=submission(name), headers=side.auth)

    refused = submit(b, "a")
    assert refused.status_code == status, refused.text
    assert _answer(refused) == _answer(submit(b, "nobody"))
    assert _rows(migrated_engine, a) == before
    assert submit(a, "a").status_code == 202


def test_an_idempotency_key_belongs_to_one_tenant(
    client: TestClient, migrated_engine: Engine
) -> None:
    a, b = _seed(migrated_engine, "a"), _seed(migrated_engine, "b")

    def submit(side: Side, key: str, **changes: Any) -> Any:
        return client.post(
            "/api/v1/jobs",
            json=_submission(**changes),
            headers={**side.auth, "Idempotency-Key": key},
        )

    first = submit(a, "same")
    before = _rows(migrated_engine, a)
    same, other = submit(b, "same"), submit(b, a.idempotency_key, input={"n": 1})

    # Another body under a key A used is no conflict: that would tell B of the key.
    assert [r.status_code for r in (first, same, other)] == [202, 202, 202], other.text
    assert same.json()["id"] != first.json()["id"]
    assert _rows(migrated_engine, a) == before
    # Each tenant's own key still replays its own job.
    assert submit(a, "same").json()["id"] == first.json()["id"]
    assert submit(b, "same").json()["id"] == same.json()["id"]
    assert submit(a, "same", input={"n": 1}).status_code == 409


# -------------------------------------------------------------------- the worker socket

NOW = datetime.now(UTC).isoformat()
# For each report: the state of the job it is about, and what it says besides the ids.
REPORTS: dict[str, tuple[str, dict[str, Any]]] = {
    "job.accepted": ("dispatched", {}),
    "job.rejected": ("dispatched", {"reason": "busy"}),
    "job.started": ("running", {"started_at": NOW}),
    "job.progress": ("running", {"percent": 50}),
    "job.completed": (
        "running",
        {"started_at": NOW, "finished_at": NOW, "duration_ms": 1, "result": {"n": 1}},
    ),
    "job.failed": (
        "running",
        {"finished_at": NOW, "error_code": "EXECUTION_ERROR", "error_message": "no"},
    ),
    "job.cancelled": ("cancelling", {"finished_at": NOW, "workflow_started": True}),
}
# The ids each report does not take.
NOT_TAKEN = {
    "job.rejected": {"execution_id"},
    "job.progress": {"dispatch_id", "lease_id"},
}


def _report(message_type: str, run: dict[str, str]) -> dict[str, Any]:
    ids = {k: v for k, v in run.items() if k not in NOT_TAKEN.get(message_type, set())}
    return {**ids, **REPORTS[message_type][1]}


def _random_run() -> dict[str, str]:
    return {
        name: str(uuid4())
        for name in ("job_id", "dispatch_id", "lease_id", "execution_id")
    }


def _connect(client: TestClient, side: Side) -> Any:
    return client.websocket_connect(
        "/api/v1/workers/connect",
        headers={"Authorization": f"Worker {side.worker_credential}"},
    )


def _send(
    socket: Any, worker_id: UUID, message_type: str, payload: dict[str, Any]
) -> None:
    socket.send_text(_envelope(worker_id, message_type, payload))


def _registration(side: Side, *execution_ids: str) -> dict[str, Any]:
    return {
        "worker_name": side.worker_name,
        "platform": "linux",
        "environment": "docker",
        "worker_version": "0.1.0",
        "features": ["job.lease", "job.report.ack", "job.cancel"],
        "active_execution_ids": list(execution_ids),
    }


def _answers(socket: Any, side: Side) -> list[dict[str, Any]]:
    """What the server sent so far, once it has dealt with every message so far.

    Messages are applied in order, so the answer to one more (about a run that does
    not exist) comes last.
    """
    last = _random_run()
    _send(socket, side.ids["worker_id"], "job.accepted", last)
    found: list[dict[str, Any]] = []
    while True:
        message = socket.receive_json()
        if message["payload"].get("job_id") == last["job_id"]:
            return found
        found.append(message)


def _said(answers: list[dict[str, Any]]) -> list[Any]:
    """The answers without the ids, which only repeat those of the report."""
    ids = ("message_id", "job_id", "dispatch_id", "lease_id")
    return [(m["message_type"], _without(m["payload"], ids)) for m in answers]


def test_every_job_report_is_tested() -> None:
    reports = {t for t in SUPPORTED_WORKER_MESSAGE_TYPES if t.startswith("job.")}
    # Two are about files, not the job: their test is below. The steps change no row:
    # test_phase9_trace_flow.py, test_steps_of_another_workers_run_are_dropped.
    assert reports == REPORTS.keys() | {
        "job.artifacts.ready",
        "job.artifacts.uploaded",
        "job.steps",
    }, "add the new report to REPORTS"


@pytest.mark.parametrize("message_type", REPORTS)
def test_a_report_about_another_tenants_job_changes_nothing(
    client: TestClient, migrated_engine: Engine, message_type: str
) -> None:
    a, b = _seed(migrated_engine, "a"), _seed(migrated_engine, "b")
    report = _report(message_type, a.runs[REPORTS[message_type][0]])
    before = _rows(migrated_engine, a)

    with _connect(client, b) as socket:
        _send(socket, b.ids["worker_id"], "worker.register", _registration(b))
        _answers(socket, b)
        _send(socket, b.ids["worker_id"], message_type, report)
        refused = _said(_answers(socket, b))
        _send(
            socket,
            b.ids["worker_id"],
            message_type,
            _report(message_type, _random_run()),
        )
        unknown = _said(_answers(socket, b))
        assert _rows(migrated_engine, a) == before

    assert refused == unknown
    if message_type == "job.accepted":
        assert refused == [
            ("job.lease.renew", {"granted": False, "lease_expires_at": None})
        ]

    # The same report from A's own worker is applied.
    with _connect(client, a) as socket:
        _send(socket, a.ids["worker_id"], "worker.register", _registration(a))
        _answers(socket, a)
        before = _rows(migrated_engine, a)
        _send(socket, a.ids["worker_id"], message_type, report)
        _answers(socket, a)
        assert _rows(migrated_engine, a) != before


def test_a_worker_cannot_upload_for_another_tenants_run(
    client: TestClient, migrated_engine: Engine, bucket: Bucket
) -> None:
    """No link for it, and nothing recorded, though the upload is there."""
    cast(Any, client.app).state.artifact_store = bucket.store()
    a, b = _seed(migrated_engine, "a"), _seed(migrated_engine, "b")
    data = b"the log\n"
    checksum = f"sha256:{hashlib.sha256(data).hexdigest()}"
    file = {"kind": "log", "size_bytes": len(data), "checksum": checksum}

    def say(socket: Any, side: Side, what: str, run: dict[str, str]) -> dict[str, Any]:
        """The answer comes from beside the socket, so it is waited for."""
        payload = {**run, "files": [file]}
        _send(socket, side.ids["worker_id"], f"job.artifacts.{what}", payload)
        return socket.receive_json()["payload"]

    with _connect(client, a) as socket:
        _send(socket, a.ids["worker_id"], "worker.register", _registration(a))
        _answers(socket, a)
        [link] = say(socket, a, "ready", a.runs["failed"])["uploads"]
    assert put(link["url"], data) == 200
    before = _rows(migrated_engine, a)

    with _connect(client, b) as socket:
        _send(socket, b.ids["worker_id"], "worker.register", _registration(b))
        _answers(socket, b)
        for run in (a.runs["failed"], _random_run()):
            assert say(socket, b, "ready", run)["uploads"] == []
            assert set(say(socket, b, "uploaded", run)) == {"message_id", "job_id"}
        assert _rows(migrated_engine, a) == before
        assert len(_rows(migrated_engine, b)["artifacts"]) == 1

    with _connect(client, a) as socket:
        _send(socket, a.ids["worker_id"], "worker.register", _registration(a))
        _answers(socket, a)
        say(socket, a, "uploaded", a.runs["failed"])
    assert len(_rows(migrated_engine, a)["artifacts"]) == 2


def test_a_worker_is_not_told_about_another_tenants_cancel_request(
    client: TestClient, migrated_engine: Engine
) -> None:
    a, b = _seed(migrated_engine, "a"), _seed(migrated_engine, "b")
    run = a.runs["cancelling"]
    before = _rows(migrated_engine, a)

    def told(side: Side) -> list[str]:
        """After registering with A's run, and again after a heartbeat with it."""
        with _connect(client, side) as socket:
            worker_id = side.ids["worker_id"]
            _send(
                socket,
                worker_id,
                "worker.register",
                _registration(side, run["execution_id"]),
            )
            _send(
                socket,
                worker_id,
                "worker.heartbeat",
                {
                    "status": "ONLINE",
                    "free_concurrency": 1,
                    "active_lease_ids": [run["lease_id"]],
                },
            )
            return [message["message_type"] for message in _answers(socket, side)]

    assert told(b) == ["worker.registered"]
    assert _rows(migrated_engine, a) == before
    assert told(a) == ["worker.registered", "job.cancel", "job.cancel"]


@pytest.mark.parametrize("message_type", ["worker.register", "worker.draining"])
def test_a_worker_cannot_speak_as_another_tenants_worker(
    client: TestClient, migrated_engine: Engine, message_type: str
) -> None:
    a, b = _seed(migrated_engine, "a"), _seed(migrated_engine, "b")
    before = _rows(migrated_engine, a)

    with _connect(client, b) as socket:
        # Everything but the id is B's own, so that only the id can be refused.
        payload: dict[str, Any] = {}
        if message_type == "worker.register":
            payload = _registration(b)
        else:
            _send(socket, b.ids["worker_id"], "worker.register", _registration(b))
            _answers(socket, b)
        _send(socket, a.ids["worker_id"], message_type, payload)
        with pytest.raises(WebSocketDisconnect) as closed:
            _answers(socket, b)  # not a plain wait: an idle socket is closed too

    assert closed.value.code == 1008
    assert _rows(migrated_engine, a) == before


def test_a_report_cannot_claim_another_tenants_screenshot(
    client: TestClient, migrated_engine: Engine, bucket: Bucket
) -> None:
    """The artifact ids in ``job.completed``, against real storage."""
    a, b = _seed(migrated_engine, "a"), _seed(migrated_engine, "b")
    factory = create_session_factory(migrated_engine)
    run = {name: UUID(value) for name, value in a.runs["running"].items()}
    with factory() as session:
        attempt_id = session.scalars(
            select(JobAttempt.id).where(JobAttempt.dispatch_id == run["dispatch_id"])
        ).one()
    artifact_id = screenshot_artifact_id(attempt_id)
    key = upload_key(
        artifact_object_key(
            tenant_id=a.tenant_id,
            job_id=run["job_id"],
            attempt_id=attempt_id,
            artifact_id=artifact_id,
        )
    )
    bucket.client.put_object(bucket.name, key, BytesIO(PNG), len(PNG))
    before = _rows(migrated_engine, a), _rows(migrated_engine, b)["artifacts"]

    def report(principal: WorkerPrincipal, about: Mapping[str, UUID]) -> None:
        record_uploaded_screenshot(
            factory,
            principal,
            bucket.store(),
            job_id=about["job_id"],
            dispatch_id=about["dispatch_id"],
            lease_id=about["lease_id"],
            artifact_ids=[artifact_id],
        )

    worker_b = authenticate_worker(factory, b.worker_credential)
    report(worker_b, run)
    report(worker_b, {name: UUID(value) for name, value in b.runs["running"].items()})
    assert (_rows(migrated_engine, a), _rows(migrated_engine, b)["artifacts"]) == before
    assert bucket.names() == {key}

    worker_a = authenticate_worker(factory, a.worker_credential)
    report(worker_a, run)
    assert str(artifact_id) in _ids(_rows(migrated_engine, a))
