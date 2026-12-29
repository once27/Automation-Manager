# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slice 6: roles that stand for a fixed list of scopes of a new API key."""

from typing import Any
from uuid import UUID

import pytest
from browserfleet_api import cli
from browserfleet_api.db.models import Artifact, Job, Tenant, Workflow
from browserfleet_api.main import app
from browserfleet_api.scopes import ROLE_SCOPES, SCOPES, Role
from database_support import migrated_engine  # noqa: F401  (fixture)
from retention_support import RecordingStore, make_run
from scheduling_support import make_workflow
from test_phase11_api_keys import (
    MARK,
    UNKNOWN,
    Key,
    World,
    add_key,
    call,
    issued,
    refused,
    soon,
    stored,
    world,  # noqa: F401  (fixture)
)

ALL = {"viewer", "operator", "admin"}
CHANGERS = {"operator", "admin"}
ADMIN = {"admin"}
# Every scope, and the roles that were decided to have it. A new scope must be added
# here: whether a role gets it is a security decision, not a default.
DECIDED = {
    "workflow:read": ALL,
    "workflow:write": ADMIN,
    "job:read": ALL,
    "job:write": CHANGERS,
    # Results of workflow versions that are restricted (owner, 2026-12-26).
    "result:read": CHANGERS,
    # Passwords and cookies of the sites a job visited: named for each key.
    "trace:read": set[str](),
    "worker:read": ALL,
    "worker:write": CHANGERS,
    "worker:provision": ADMIN,
    "pool:write": ADMIN,
    "audit:read": ADMIN,
    "key:read": ADMIN,
    "key:write": ADMIN,
    # Saved logins (owner, 2026-12-28, ADR-0020).
    "session:read": ALL,
    "session:use": CHANGERS,
    "session:write": ADMIN,
}
# One request for each scope. With the scope it gets past the check, and then fails or
# succeeds without changing anything.
PROBES = {
    "workflow:read": ("GET", "/workflows", 200),
    "workflow:write": ("POST", "/workflows", 422),
    "job:read": ("GET", "/jobs", 200),
    "job:write": ("POST", "/jobs", 422),
    "result:read": ("GET", "/artifacts/{restricted}/download-url", 200),
    "trace:read": ("GET", "/artifacts/{trace}/download-url", 200),
    "worker:read": ("GET", "/workers", 200),
    "worker:write": ("POST", f"/workers/{UNKNOWN}/drain", 404),
    "worker:provision": ("POST", "/workers/register", 422),
    "pool:write": ("POST", "/worker-pools", 422),
    "audit:read": ("GET", "/audit-logs", 200),
    "key:read": ("GET", "/api-keys", 200),
    "key:write": ("POST", "/api-keys", 422),
    "session:read": ("GET", "/sessions", 200),
    # A job that names a session that is not there.
    "session:use": ("POST", "/jobs", 422),
    "session:write": ("POST", f"/sessions/{UNKNOWN}/reset", 404),
}
SESSION_JOB = {
    "workflow": {"name": "demo_extraction", "version": "1.0.0"},
    "execution": {"session": {"mode": "persistent", "session_id": UNKNOWN}},
    "requirements": {},
    "input": {},
    "retry_policy": {},
    "artifacts": {},
}


def by_role(role: Any, **values: Any) -> Any:
    return {"name": "n", "role": role, "expires_at": None, **values}


def made_by_cli(world: World, command: str, *arguments: str) -> Key:
    known = {item["id"] for item in _list(world)}
    names = {
        "create-api-key": ("--name", "n", "--no-expiry"),
        "bootstrap-tenant": ("--tenant-name", "n", "--key-name", "n"),
    }
    printed = world.cli(command, *names[command], *arguments)
    (item,) = [item for item in _list(world) if item["id"] not in known]
    return Key(UUID(item["id"]), printed.split()[-1])


def _trace(world: World) -> UUID:
    run = make_run(world.factory, world.tenant_id)
    run.record(world.factory, RecordingStore())
    with world.factory.begin() as session:
        session.get_one(Artifact, run.artifact_id).artifact_type = "trace"
    return run.artifact_id


def _restricted(world: World) -> UUID:
    """The screenshot of a job whose results are restricted."""
    run = make_run(world.factory, world.tenant_id)
    run.record(world.factory, RecordingStore())
    with world.factory.begin() as session:
        job = session.get_one(Job, run.job_id)
        session.get_one(Workflow, job.workflow_id).result_access = "restricted"
    return run.artifact_id


def _list(world: World) -> Any:
    return world.http("GET", "/api-keys", 200).json()["items"]


def test_every_scope_has_been_decided_for_every_role() -> None:
    assert set(DECIDED) == set(SCOPES), "decide which roles get the new scope"
    assert set(ROLE_SCOPES) == ALL
    for role, scopes in ROLE_SCOPES.items():
        assert len(scopes) == len(set(scopes))
        assert set(scopes) == {s for s, roles in DECIDED.items() if role in roles}


@pytest.mark.parametrize("command", ["create-api-key", "bootstrap-tenant"])
@pytest.mark.parametrize("role", ["viewer", "operator", "admin"])
def test_a_role_from_the_cli_can_do_exactly_its_part(
    world: World, command: str, role: Role
) -> None:
    with world.factory.begin() as session:  # the workflow of ``SESSION_JOB``
        make_workflow(session, session.get_one(Tenant, world.tenant_id))
    key = made_by_cli(world, command, "--role", role)
    assert stored(world, key.id).scopes == list(ROLE_SCOPES[role])
    # The log says what was given out, not the name of the list.
    assert world.rows()[-1].metadata_json["scopes"] == list(ROLE_SCOPES[role])
    assert set(PROBES) == set(SCOPES)
    trace, restricted = _trace(world), _restricted(world)
    for scope, (method, path, status) in PROBES.items():
        allowed = role in DECIDED[scope]
        options: dict[str, Any] = {"json": {}} if status == 422 else {}
        if scope == "session:use":
            options = {"json": SESSION_JOB}
        path = path.format(trace=trace, restricted=restricted)
        # The probe is a good one: the key with every scope gets past the check.
        call(world, None, method, path, status, **options)
        answer = call(world, key, method, path, status if allowed else 403, **options)
        if not allowed:
            assert answer.json()["error"]["code"] == "INSUFFICIENT_SCOPE"


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_a_role_over_http_is_stored_as_its_scopes(world: World, role: Role) -> None:
    answer = world.http("POST", "/api-keys", 201, json=by_role(role))
    shown = answer.json()["api_key"]
    assert shown["scopes"] == list(ROLE_SCOPES[role])
    assert "role" not in shown
    key = issued(answer)
    assert stored(world, key.id).scopes == list(ROLE_SCOPES[role])
    assert world.rows()[-1].metadata_json["scopes"] == list(ROLE_SCOPES[role])
    call(world, key, "GET", "/jobs", 200)


def test_the_admin_role_comes_only_from_the_cli(world: World) -> None:
    """It holds ``key:write``. Nothing smaller is made in its place."""
    code = "API_KEY_SCOPE_NOT_HELD"
    refused(world, None, "/api-keys", 403, code, by_role("admin"))
    admin = made_by_cli(world, "create-api-key", "--role", "admin")
    refused(world, admin, "/api-keys", 403, code, by_role("admin"))
    call(world, admin, "POST", "/api-keys", 201, json=by_role("operator"))


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_a_role_never_gives_a_scope_that_the_caller_lacks(
    world: World, role: Role
) -> None:
    scopes = ROLE_SCOPES[role]
    for missing in scopes:
        held = [scope for scope in SCOPES if scope != missing]
        refused(
            world,
            add_key(world, *held),
            "/api-keys",
            403,
            "API_KEY_SCOPE_NOT_HELD",
            by_role(role),
        )
    caller = add_key(world, "key:write", *scopes)
    call(world, caller, "POST", "/api-keys", 201, json=by_role(role))


def test_an_admin_key_from_before_result_read_cannot_give_out_operator(
    world: World,
) -> None:
    older = add_key(world, *(s for s in ROLE_SCOPES["admin"] if s != "result:read"))
    code = "API_KEY_SCOPE_NOT_HELD"
    refused(world, older, "/api-keys", 403, code, by_role("operator"))
    call(world, older, "POST", "/api-keys", 201, json=by_role("viewer"))
    # The way out that the guide names: the scopes by name, without that one.
    named = [s for s in ROLE_SCOPES["operator"] if s != "result:read"]
    body = {"name": "n", "scopes": named, "expires_at": None}
    call(world, older, "POST", "/api-keys", 201, json=body)


def test_the_rules_for_the_expiry_hold_for_a_role(world: World) -> None:
    caller = add_key(world, *SCOPES, expires_at=soon(days=1))
    code = "API_KEY_EXPIRY_NOT_ALLOWED"
    refused(world, caller, "/api-keys", 403, code, by_role("viewer"))


@pytest.mark.parametrize(
    "body",
    [
        by_role("viewer", scopes=["job:read"]),
        by_role("viewer", scopes=list(ROLE_SCOPES["viewer"])),  # not even the same
        by_role(None),
        by_role(None, scopes=None),
        {"name": "n", "expires_at": None},
        by_role("viewer", scopes=[]),
        by_role("owner"),
        by_role("Viewer"),
        by_role(MARK),
        by_role(["viewer"]),
        {"name": "n", "role": "viewer"},  # never has to be said
    ],
)
def test_a_bad_role_is_refused_without_an_echo(world: World, body: Any) -> None:
    refused(world, None, "/api-keys", 422, "VALIDATION_ERROR", body)


def test_the_error_says_that_role_and_scopes_exclude_each_other(world: World) -> None:
    body = by_role("viewer", scopes=["job:read"])
    answer = world.http("POST", "/api-keys", 422, json=body)
    assert answer.json()["error"]["details"]["errors"] == [
        {"location": ["body"], "code": "role_or_scopes"}
    ]


def test_a_rotation_takes_no_role(world: World) -> None:
    key = add_key(world, "job:read")
    body = {"overlap_seconds": 0, "role": "operator"}
    refused(world, None, f"/api-keys/{key.id}/rotate", 422, "VALIDATION_ERROR", body)


@pytest.mark.parametrize("command", ["create-api-key", "bootstrap-tenant"])
def test_the_cli_refuses_a_role_with_scopes_and_unknown_roles(
    world: World, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    before = _list(world)
    for arguments, words in (
        (("--role", "viewer", "--scope", "job:read"), "not allowed with argument"),
        (("--scope", "job:read", "--role", "viewer"), "not allowed with argument"),
        (("--role", "owner"), "invalid choice"),
    ):
        with pytest.raises(SystemExit):
            made_by_cli(world, command, *arguments)
        assert words in capsys.readouterr().err
    after = _list(world)
    assert [item["id"] for item in after] == [item["id"] for item in before]


def test_a_bootstrapped_key_without_a_choice_is_as_before(world: World) -> None:
    key = made_by_cli(world, "bootstrap-tenant")
    assert stored(world, key.id).scopes == ["workflow:read", "workflow:write"]


@pytest.mark.parametrize("command", ["create-api-key", "bootstrap-tenant"])
def test_the_cli_help_lists_the_scopes_of_each_role(
    capsys: pytest.CaptureFixture[str], command: str
) -> None:
    with pytest.raises(SystemExit):
        cli.main([command, "--help"])
    shown = " ".join(capsys.readouterr().out.split())
    for role, scopes in ROLE_SCOPES.items():
        assert f"{role}: {', '.join(scopes)}" in shown


def test_the_api_description_offers_only_the_roles_http_can_grant() -> None:
    schema = app.openapi()["components"]["schemas"]["ApiKeyCreate"]
    assert schema["required"] == ["name", "expires_at"]
    assert schema["properties"]["role"]["anyOf"][0]["enum"] == ["viewer", "operator"]


def test_trace_read_is_given_by_name_and_only_by_a_key_that_has_it(
    world: World,
) -> None:
    """No role has it, not even ``admin``: that key can neither give it nor take it."""
    trace = _trace(world)
    path = f"/artifacts/{trace}/download-url"
    named = {"name": "n", "scopes": ["job:read", "trace:read"], "expires_at": None}
    code = "API_KEY_SCOPE_NOT_HELD"

    admin = made_by_cli(world, "create-api-key", "--role", "admin")
    refused(world, admin, "/api-keys", 403, code, named)
    call(world, admin, "GET", path, 403)
    reader = made_by_cli(
        world, "create-api-key", "--scope", "job:read", "--scope", "trace:read"
    )
    call(world, reader, "GET", path, 200)
    # Rotating another's key would hand its scopes to the caller.
    rotate = f"/api-keys/{reader.id}/rotate"
    refused(world, admin, rotate, 403, code, {"overlap_seconds": 0})
    refused(world, admin, f"/api-keys/{reader.id}/revoke", 403, code)

    holder = add_key(world, "key:write", "job:read", "trace:read")
    made = issued(call(world, holder, "POST", "/api-keys", 201, json=named))
    call(world, made, "GET", path, 200)
    # Its own rotation keeps what it had and adds nothing.
    own = f"/api-keys/{admin.id}/rotate"
    successor = call(world, admin, "POST", own, 201, json={"overlap_seconds": 0})
    assert "trace:read" not in stored(world, issued(successor).id).scopes
