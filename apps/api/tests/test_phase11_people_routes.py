# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slice 13d part 2: what a person who has logged in may do on each route.

``OPEN`` and ``KEYS_ONLY`` hold one decision for every route that takes a credential. A
new route belongs in one of them. Not sure? ``KEYS_ONLY``, with ``require_api_key``.
"""

import re
from dataclasses import replace
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.audit.actions import Action
from browserfleet_api.db.models import Artifact, Job, User, WorkflowFamily
from browserfleet_api.db.session import create_session_factory
from database_support import migrated_engine  # noqa: F401  (fixture)
from fastapi.testclient import TestClient
from login_session_support import add_person, ask, turn_login_on
from retention_support import RecordingStore, make_run
from sqlalchemy import Engine, select, update
from starlette.websockets import WebSocketDisconnect
from test_phase11_access_rules import _in_thread
from test_phase11_audit import (
    HTTP_CASES,
    World,
    _add_tenant,
    _wait_for_blocked,
    world,  # noqa: F401  (fixture)
)
from test_phase11_tenant_isolation import (
    CASES,
    SHARED_WORKFLOW,
    VERSION,
    Hidden,
    Listed,
    Side,
    _answer,
    _ids,
    _path_ids,
    _request,
    _routes,
    _rows,
    _seed,
    _submission,
    client,  # noqa: F401  (fixture)
)

ROLES = ("viewer", "operator", "admin")
# The lowest role that may use the route; those after it in ``ROLES`` may too. Written
# out and not read from ``ROLE_SCOPES``, so that a change there has to be made here too.
OPEN = {
    "GET /api/v1/workflows": "viewer",
    "GET /api/v1/workflows/{workflow_id}": "viewer",
    "POST /api/v1/workflows": "admin",
    "POST /api/v1/workflows/{workflow_id}/versions": "admin",
    "POST /api/v1/workflows/{workflow_id}/disable": "admin",
    "GET /api/v1/jobs": "viewer",
    "GET /api/v1/jobs/stats": "viewer",
    "GET /api/v1/jobs/timeline": "viewer",
    "GET /api/v1/jobs/{job_id}": "viewer",
    "GET /api/v1/jobs/{job_id}/result": "viewer",  # says so if it is restricted
    "GET /api/v1/jobs/{job_id}/events": "viewer",
    "GET /api/v1/jobs/{job_id}/attempts": "viewer",
    "GET /api/v1/jobs/{job_id}/artifacts": "viewer",
    "GET /api/v1/artifacts/{artifact_id}/download-url": "viewer",  # not a trace, nor what is restricted
    "POST /api/v1/jobs": "operator",
    "POST /api/v1/jobs/{job_id}/cancel": "operator",
    "POST /api/v1/jobs/{job_id}/retry": "operator",
    "GET /api/v1/workers": "viewer",
    "GET /api/v1/workers/{worker_id}": "viewer",
    "GET /api/v1/workers/{worker_id}/usage-history": "viewer",
    "GET /api/v1/workers/{worker_id}/credentials": "viewer",  # never a secret
    "POST /api/v1/workers/{worker_id}/disable": "operator",
    "POST /api/v1/workers/{worker_id}/enable": "operator",
    "POST /api/v1/workers/{worker_id}/drain": "operator",
    "PUT /api/v1/workers/{worker_id}/pool": "admin",
    "GET /api/v1/worker-pools": "viewer",
    "GET /api/v1/worker-pools/{pool_id}": "viewer",
    "POST /api/v1/worker-pools": "admin",
    "PATCH /api/v1/worker-pools/{pool_id}": "admin",
    "GET /api/v1/tenant/settings": "viewer",
    "GET /api/v1/audit-logs": "admin",
    "GET /api/v1/api-keys": "admin",
    "GET /api/v1/api-keys/{api_key_id}": "admin",
    # Under the rules of ADR-0014 for people: test_phase11_people_keys.py.
    "POST /api/v1/api-keys": "admin",
    "POST /api/v1/api-keys/{api_key_id}/revoke": "admin",
    "GET /api/v1/sessions": "viewer",
    "GET /api/v1/sessions/{session_id}": "viewer",
    "GET /api/v1/sessions/{session_id}/history": "viewer",
    "POST /api/v1/sessions": "admin",
    "POST /api/v1/sessions/{session_id}/revoke": "admin",
    "POST /api/v1/sessions/{session_id}/reset": "admin",
}
# Each makes or ends a secret, and has no rules for people (ADR-0017).
KEYS_ONLY = {
    "POST /api/v1/api-keys/{api_key_id}/rotate",
    "POST /api/v1/workers/register",
    "POST /api/v1/workers/{worker_id}/credentials/rotate",
    "POST /api/v1/workers/{worker_id}/credentials/{credential_id}/revoke",
}
# No key is asked for, or not one alone. Everything else needs a decision above.
OTHER = {
    "GET /health",
    "GET /ready",
    "GET /openapi.json",
    "GET /docs",
    "GET /docs/oauth2-redirect",
    "GET /redoc",
    "WEBSOCKET /api/v1/workers/connect",  # a worker's credential only
    "POST /api/v1/auth/login/start",
    "POST /api/v1/auth/login/complete",
    "GET /api/v1/auth/session",  # people only
    "DELETE /api/v1/auth/session",
}
KEYS_ONLY_ACTIONS = {
    Action.API_KEY_ROTATED,
    Action.WORKER_REGISTERED,
    Action.WORKER_CREDENTIAL_ROTATED,
    Action.WORKER_CREDENTIAL_REVOKED,
}


@pytest.fixture(autouse=True)
def login_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    turn_login_on(monkeypatch)


def as_person(world: World, role: str) -> tuple[World, UUID]:
    """The same tenant, asked by somebody who is logged in to it."""
    token, user_id = add_person(world.factory, world.tenant_id, role)
    return replace(world, key=token), user_id


def as_admin(engine: Engine, side: Side) -> Side:
    token, _ = add_person(create_session_factory(engine), side.tenant_id, "admin")
    return replace(side, auth={"Authorization": f"Bearer {token}"})


def _url(route: str) -> tuple[str, str]:
    method, path = route.split(" ")
    return method, re.sub(r"{[^}]*}", lambda _: str(uuid4()), path)


# ------------------------------------------------------------------------- the roles


def test_every_route_has_a_decision_about_people() -> None:
    """For every route of the real app, whatever other tests say about it."""
    routes, decided = _routes(), OPEN.keys() | KEYS_ONLY | OTHER
    missing = sorted(routes - decided)
    assert not missing, (
        "nobody has decided whether people may use these routes. Add each to OPEN or "
        f"KEYS_ONLY in test_phase11_people_routes.py: {missing}"
    )
    gone = sorted(decided - routes)
    assert not gone, f"these decisions are for routes the app does not have: {gone}"
    assert len(decided) == len(OPEN) + len(KEYS_ONLY) + len(OTHER)  # once each
    # The tests below take the requests from there.
    assert OPEN.keys() | KEYS_ONLY == CASES.keys()
    assert set(OPEN.values()) <= set(ROLES)


def test_every_route_allows_exactly_the_roles_of_its_scope(world: World) -> None:
    """The role is checked before the rest of the request. So random IDs and no body are
    enough, and change nothing where a wrong role lets the request through."""
    wrong: list[str] = []
    for role in (*ROLES, "owner"):  # nobody has said what an owner may do
        token, _ = add_person(world.factory, world.tenant_id, role)
        for route in CASES:
            answer = ask(world, token, *_url(route))
            if route in KEYS_ONLY:
                right = answer == (403, "API_KEY_REQUIRED")
            elif role in ROLES and ROLES.index(role) >= ROLES.index(OPEN[route]):
                right = answer[0] not in (401, 403, 500)
            else:
                right = answer == (403, "INSUFFICIENT_SCOPE")
            if not right:
                wrong.append(f"{role}, {route}: {answer[0]}")
    assert wrong == []


def test_a_role_change_counts_at_the_next_request(world: World) -> None:
    person, user_id = as_person(world, "viewer")
    refused = person.http("POST", f"/workers/{uuid4()}/drain", 403).json()["error"]
    # The code is that of a key, and the text fits a person.
    assert refused["code"] == "INSUFFICIENT_SCOPE"
    assert "role" in refused["message"] and "key" not in refused["message"]
    with world.factory.begin() as session:
        session.execute(update(User).where(User.id == user_id).values(role="operator"))
    person.http("POST", f"/workers/{uuid4()}/drain", 404)


@pytest.mark.parametrize("role", ROLES)
def test_no_role_opens_a_trace(world: World, role: str) -> None:
    """It holds what the job typed, and its cookies: ``trace:read`` is in no role. An
    access rule can give it: ``test_phase12_result_access.py``."""
    run = make_run(world.factory, world.tenant_id)
    run.record(world.factory, RecordingStore())
    person, _ = as_person(world, role)
    path = f"/artifacts/{run.artifact_id}/download-url"
    person.http("GET", path, 200)
    with world.factory.begin() as session:
        session.execute(update(Artifact).values(artifact_type="trace"))
    refused = person.http("GET", path, 403).json()["error"]
    assert refused["code"] == "INSUFFICIENT_SCOPE"


def test_the_worker_socket_takes_no_session(world: World) -> None:
    token, _ = add_person(world.factory, world.tenant_id, "admin")
    world.worker()
    for scheme in ("Worker", "Bearer"):
        with (
            pytest.raises(WebSocketDisconnect),
            world.client.websocket_connect(
                "/api/v1/workers/connect",
                headers={"Authorization": f"{scheme} {token}"},
            ),
        ):
            pytest.fail("it was let in")


# ------------------------------------------------------------------------ the tenants


def test_a_person_never_sees_another_tenant(
    client: TestClient, migrated_engine: Engine
) -> None:
    """An administrator of B, with everything of A named in the request."""
    a = _seed(migrated_engine, "a", extra_jobs=1)
    b = as_admin(migrated_engine, _seed(migrated_engine, "b"))
    before = _rows(migrated_engine, a)
    theirs = _ids(before)
    for route in OPEN:
        case = CASES[route]
        method, path = route.split(" ")
        if isinstance(case, Hidden):
            names = [*_path_ids(route), *case.body_ids]
            ids = {name: a.ids[case.seeded.get(name, name)] for name in names}
            refused = _request(client, route, case, b, ids, a)
            unknown = _request(client, route, case, b, {n: uuid4() for n in names}, a)
            assert refused.status_code == 404, (route, refused.text)
            assert _answer(refused) == _answer(unknown), route
        elif isinstance(case, Listed):
            answer = client.get(path, headers=b.auth)
            assert answer.status_code == 200, (route, answer.text)
            assert not [each for each in theirs if each in answer.text], route
            for name, seeded in case.filters.items():
                asked = {name: str(a.ids[seeded])}
                found = client.get(path, headers=b.auth, params=asked).json()
                assert found.get("items") == [], (route, name)
        else:
            made = client.request(
                method,
                path,
                json=case.json(a),
                headers={**b.auth, **case.headers(a)},
            )
            assert made.is_success, (route, made.text)
            assert not [each for each in theirs if each in made.text], route
        assert _rows(migrated_engine, a) == before, route


# ------------------------------------------------------------------- who did a change


@pytest.mark.parametrize("action", sorted(HTTP_CASES.keys() - KEYS_ONLY_ACTIONS))
def test_a_change_by_a_person_names_the_person(world: World, action: Action) -> None:
    person, user_id = as_person(world, "admin")
    target_id, details = HTTP_CASES[action](person)

    [entry] = world.rows()
    assert (entry.action, entry.target_id) == (action, target_id)
    assert entry.metadata_json == details
    assert entry.actor_type == "user" and entry.actor_user_id == user_id
    assert entry.actor_api_key_id is None and entry.actor_label is None
    assert entry.request_id is not None

    page = person.http("GET", "/audit-logs", 200).json()
    assert page["items"][0]["actor"] == {"type": "user", "user_id": str(user_id)}


def test_the_audit_log_can_be_filtered_by_person(world: World) -> None:
    """Newest first and in pages, together with the other filters, one tenant only."""
    ann, ann_id = as_person(world, "admin")
    bob, bob_id = as_person(world, "admin")
    worker_id = world.worker()
    for who, action in (
        (ann, "drain"),
        (bob, "drain"),
        (world, "drain"),
        (ann, "disable"),
        (ann, "enable"),
    ):
        # Disabling and enabling answer without a body.
        path = f"/workers/{worker_id}/{action}"
        who.http("POST", path, 200 if action == "drain" else 204)
    other = _add_tenant(world.factory, "other", "audit:read")
    stranger = replace(world, tenant_id=other[0], key=other[1], key_id=other[2])

    def read(reader: World, **asked: Any) -> list[str]:
        page = reader.http("GET", "/audit-logs", 200, params=asked).json()
        return [item["action"] for item in page["items"]]

    drained, disabled, enabled = (
        f"worker.{name}" for name in ("drain_requested", "disabled", "enabled")
    )
    assert len(read(world)) == 5
    for reader in (world, bob):  # a key and a person get the same
        assert read(reader, actor_user_id=ann_id) == [enabled, disabled, drained]
    assert read(world, actor_user_id=bob_id) == [drained]
    assert read(world, actor_user_id=ann_id, limit=1, offset=1) == [disabled]
    assert read(world, actor_user_id=ann_id, action=drained) == [drained]
    assert read(world, actor_user_id=ann_id, target_id=worker_id, limit=2) == [
        enabled,
        disabled,
    ]
    # Every filter has to fit, and no change is made by a key and a person.
    assert read(world, actor_user_id=ann_id, actor_api_key_id=world.key_id) == []
    assert read(world, actor_user_id=uuid4()) == []
    assert read(stranger, actor_user_id=ann_id) == []


def test_people_cannot_rotate_keys_or_touch_worker_secrets(world: World) -> None:
    """With requests that a key may make, and with the highest role."""
    person, _ = as_person(world, "admin")
    worker_id = world.worker()
    before = len(world.rows())
    asked: list[tuple[str, dict[str, Any]]] = [
        (f"/api-keys/{world.key_id}/rotate", {"overlap_seconds": 60}),
        (f"/workers/{worker_id}/credentials/rotate", {"overlap_seconds": 0}),
        (f"/workers/{worker_id}/credentials/{uuid4()}/revoke", {}),
        (
            "/workers/register",
            {"worker_name": "w", "platform": "linux", "environment": "docker"},
        ),
    ]
    for path, body in asked:
        refused = person.http("POST", path, 403, json=body).json()["error"]
        assert refused["code"] == "API_KEY_REQUIRED", path
    assert len(world.rows()) == before
    world.http("GET", "/jobs", 200)  # the key was not replaced


def _add_workflow(world: World) -> None:
    """The version that ``_submission`` asks for."""
    body = {"name": SHARED_WORKFLOW, **VERSION, "version": "1.0.0"}
    world.http("POST", "/workflows", 201, json=body)


def _submit(world: World, headers: dict[str, str]) -> UUID:
    answer = world.http("POST", "/jobs", 202, json=_submission(), headers=headers)
    return UUID(answer.json()["id"])


def test_a_job_names_who_submitted_it(world: World) -> None:
    """Stored only: no route shows it. A repeat by somebody else changes nothing."""
    _add_workflow(world)
    ann, ann_id = as_person(world, "operator")
    bob, _ = as_person(world, "operator")
    once = {"Idempotency-Key": "once"}
    job_id = _submit(ann, once)
    # As with two keys of one tenant: the name belongs to the tenant.
    assert _submit(bob, once) == _submit(world, once) == job_id
    by_key = _submit(world, {})
    with world.factory() as session:
        found = dict(session.execute(select(Job.id, Job.created_by)).tuples().all())
    assert found == {job_id: ann_id, by_key: None}


def test_two_people_with_one_idempotency_key_at_once_get_one_job(world: World) -> None:
    _add_workflow(world)
    people = [as_person(world, "operator") for _ in range(2)]
    with world.factory() as holder:
        # Both have looked for the key and found no job when they wait here.
        holder.execute(select(WorkflowFamily.id).with_for_update())
        started = [
            _in_thread(lambda who=who: _submit(who, {"Idempotency-Key": "once"}))
            for who, _ in people
        ]
        _wait_for_blocked(world.engine, 2)
        holder.rollback()
    for thread, _ in started:
        thread.join(15)
    with world.factory() as session:
        [job] = session.scalars(select(Job))
    assert [results for _, results in started] == [[job.id]] * 2
    assert job.created_by in {user_id for _, user_id in people}
