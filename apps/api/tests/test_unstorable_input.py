# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""Client text and JSON that PostgreSQL cannot store is a 422, not a database error."""

import hashlib
import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import ApiKey, Job, Worker, Workflow, WorkflowFamily
from browserfleet_api.main import app
from browserfleet_api.request_body import RequestBody
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import ValidationError
from scheduling_support import (
    make_tenant,
    make_workflow,
    migrated_engine,  # noqa: F401  (fixture)
)
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session, sessionmaker

MARK = "SUBMITTEDMARK"
NUL = f"{MARK}\x00"
SURROGATE = f"{MARK}\ud800"
JOBS = "/api/v1/jobs"
WORKFLOWS = "/api/v1/workflows"
REGISTER = "/api/v1/workers/register"

JOB: dict[str, Any] = {
    "workflow": {"name": "demo_extraction", "version": "1.0.0"},
    "execution": {},
    "requirements": {},
    "input": {},
    "retry_policy": {},
}
VERSION: dict[str, Any] = {
    "version": "2.0.0",
    "package_ref": "registry.example/demo:2",
    "entrypoint": "run",
    "checksum": "sha256:demo",
}
WORKFLOW: dict[str, Any] = {"name": "another", **VERSION}
WORKER: dict[str, Any] = {
    "worker_name": "worker",
    "platform": "linux",
    "environment": "docker",
    "max_concurrency": 1,
}


class Api:
    """The real application with a key that may write everything used here."""

    def __init__(self, engine: Engine) -> None:
        self.factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        self.client = TestClient(app)  # not entered: its lifespan needs a broker
        key = f"bf_{uuid4().hex}"
        with self.factory.begin() as session:
            tenant = make_tenant(session)
            family, _ = make_workflow(session, tenant)
            self.family_id: UUID = family.id
            session.add(
                ApiKey(
                    tenant_id=tenant.id,
                    name="client",
                    key_prefix=key[:16],
                    secret_hash=hashlib.sha256(key.encode()).hexdigest(),
                    scopes=[
                        "job:read",
                        "job:write",
                        "workflow:write",
                        "worker:provision",
                    ],
                )
            )
        self.headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }

    def post(self, path: str, body: Any, headers: dict[str, str] | None = None) -> Any:
        # Encoded here: the client's own encoder refuses a lone surrogate and NaN.
        return self.client.post(
            path, content=json.dumps(body), headers={**self.headers, **(headers or {})}
        )

    def rows(self) -> list[int]:
        with self.factory() as session:
            return [_count(session, m) for m in (Job, WorkflowFamily, Workflow, Worker)]


def _count(session: Session, model: Any) -> int:
    return session.scalar(select(func.count()).select_from(model)) or 0


@pytest.fixture
def api(migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Api:
    api = Api(migrated_engine)
    monkeypatch.setattr(app.state, "session_factory", api.factory, raising=False)
    return api


def _refused(api: Api, path: str, body: Any, location: list[str]) -> None:
    before = api.rows()
    response = api.post(path, body)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert [item["location"] for item in error["details"]["errors"]] == [location]
    assert MARK not in response.text
    assert api.rows() == before


# One test walks through these: each test that uses the database migrates a schema.
UNSTORABLE_JSON: list[dict[str, Any]] = [
    {"a": NUL},
    {NUL: 1},
    {"a": [1, {"b": [NUL]}]},
    {"a": [{"b": {NUL: 1}}]},
    {"a": SURROGATE},
    {SURROGATE: 1},
    {"a": [{"b": f"\udc00{MARK}"}]},
    {"a": {"b": float("nan")}},
    {"a": [float("-inf")]},
]


@pytest.mark.parametrize("field", ["input", "execution", "artifacts"])
def test_job_json_is_refused(api: Api, field: str) -> None:
    for value in UNSTORABLE_JSON:
        _refused(api, JOBS, {**JOB, field: value}, ["body", field])


def test_workflow_schema_is_refused(api: Api) -> None:
    location = ["body", "config_schema"]
    versions = f"{WORKFLOWS}/{api.family_id}/versions"
    for value in UNSTORABLE_JSON:
        _refused(api, WORKFLOWS, {**WORKFLOW, "config_schema": value}, location)
        _refused(api, versions, {**VERSION, "config_schema": value}, location)


@pytest.mark.parametrize("text", [NUL, SURROGATE], ids=["nul", "surrogate"])
def test_text_fields_are_refused(api: Api, text: str) -> None:
    for key in ("platforms", "environments", "workflow_tags"):
        _refused(
            api, JOBS, {**JOB, "requirements": {key: [text]}}, ["body", "requirements"]
        )
    for key in ("name", "version"):
        workflow = {**JOB["workflow"], key: text}
        _refused(api, JOBS, {**JOB, "workflow": workflow}, ["body", "workflow", key])
    for key in ("name", "version", "package_ref", "entrypoint", "checksum"):
        _refused(api, WORKFLOWS, {**WORKFLOW, key: text}, ["body", key])
    versions = f"{WORKFLOWS}/{api.family_id}/versions"
    for key in VERSION:
        _refused(api, versions, {**VERSION, key: text}, ["body", key])
    for key in ("worker_name", "hostname"):
        _refused(api, REGISTER, {**WORKER, key: text}, ["body", key])


def test_a_number_too_large_for_a_float_is_refused(api: Api) -> None:
    body = json.dumps({**JOB, "input": {"a": 77}}).replace("77", "1e400")
    response = api.client.post(JOBS, content=body, headers=api.headers)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_a_nul_in_the_idempotency_key_is_refused(api: Api) -> None:
    # A real server refuses the header first; the route must not depend on that.
    response = api.post(JOBS, JOB, {"Idempotency-Key": "a\x00b"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_IDEMPOTENCY_KEY"


def test_valid_unicode_is_stored_unchanged(api: Api) -> None:
    value = {
        # The six characters of the escape, not the character it stands for.
        "escaped": "\\u0000 \\ud800",
        "\\u0000": "key",
        "emoji": "\U0001f600",  # sent as an escaped surrogate pair
        "text": "é 日本 \x01\x1f\x7f\uffff\ufeff",
        "numbers": [0, -1.5, True, None],
    }
    accepted = api.post(JOBS, {**JOB, "input": value})
    assert accepted.status_code == 202, accepted.text
    detail = api.client.get(
        f"{JOBS}/{accepted.json()['id']}", headers=api.headers
    )
    assert detail.json()["input"] == value

    created = api.post(WORKFLOWS, {**WORKFLOW, "config_schema": value})
    assert created.status_code == 201, created.text
    assert created.json()["versions"][0]["config_schema"] == value


def test_deep_nesting_does_not_break_the_check() -> None:
    deep: Any = NUL
    for _ in range(100_000):
        deep = [deep]
    with pytest.raises(ValidationError) as refused:
        _Deep(value=deep)
    message = refused.value.errors()[0]["msg"]
    assert "cannot be stored" in message
    assert MARK not in message


class _Deep(RequestBody):
    value: Any


def _is_checked(body: Any) -> bool:
    return isinstance(body, type) and issubclass(body, RequestBody)


def test_every_route_body_uses_the_check() -> None:
    bodies: set[Any] = {
        route.body_field.field_info.annotation
        for route in app.routes
        if isinstance(route, APIRoute) and route.body_field is not None
    }
    assert len(bodies) >= 7
    assert [str(body) for body in bodies if not _is_checked(body)] == []
