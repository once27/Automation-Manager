# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slice 1b: listing, creating, rotating and revoking API keys."""

import hashlib
import random
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from browserfleet_api import cli
from browserfleet_api.api_keys.service import (
    CallerInactiveError,
    CallerKindError,
    create_key,
    revoke_key,
    rotate_key,
)
from browserfleet_api.audit.log import SYSTEM, Actor
from browserfleet_api.db.models import ApiKey, Tenant, User
from browserfleet_api.main import app
from browserfleet_api.scopes import SCOPES
from database_support import (  # noqa: F401  (fixtures)
    ALEMBIC_INI,
    fresh_migrated_engine,
    migrated_engine,
)
from log_support import Lines, clean_logging, lines  # noqa: F401  (fixtures)
from sqlalchemy import Engine, inspect, select, text
from test_phase11_audit import (  # noqa: F401  (fixtures)
    MARK,
    SLUG,
    World,
    _add_tenant,
    _wait_for_blocked,
    _world,
    world,
)

REVISION = "c8e3f6b02d49"
UNKNOWN = "00000000-0000-4000-8000-000000000000"


@dataclass(frozen=True, slots=True)
class Key:
    id: UUID
    secret: str


def add_key(world: World, *scopes: str, **values: Any) -> Key:
    """A key made behind the API's back."""
    raw = f"bf_{uuid4().hex}"
    with world.factory.begin() as session:
        key = ApiKey(
            tenant_id=world.tenant_id,
            name=f"{MARK} key",
            key_prefix=raw[:16],
            secret_hash=hashlib.sha256(raw.encode()).hexdigest(),
            scopes=list(scopes),
            **values,
        )
        session.add(key)
        session.flush()
        return Key(key.id, raw)


def call(
    world: World, key: Key | None, method: str, path: str, status: int, **options: Any
) -> Any:
    """Call as ``key``, or as the tenant's key with every scope."""
    if key is not None:
        options["headers"] = {"Authorization": f"Bearer {key.secret}"}
    return world.http(method, path, status, **options)


def refused(
    world: World, key: Key | None, path: str, status: int, code: str, body: Any = None
) -> None:
    """The change is refused with this error, and nothing at all has changed."""
    before = snapshot(world)
    options = {} if body is None else {"json": body}
    answer = call(world, key, "POST", path, status, **options)
    assert answer.json()["error"]["code"] == code
    assert MARK not in answer.text
    assert snapshot(world) == before


def snapshot(world: World) -> list[Any]:
    """Every key and audit row, except when a key was last used."""
    with world.engine.connect() as connection:
        return [
            *connection.execute(
                text("SELECT to_jsonb(k) - 'last_used_at' FROM api_keys k ORDER BY id")
            ).scalars(),
            *connection.execute(
                text("SELECT to_jsonb(a) FROM audit_logs a ORDER BY id")
            ).scalars(),
        ]


def stored(world: World, key_id: UUID | str) -> ApiKey:
    with world.factory() as session:
        return session.get_one(ApiKey, UUID(str(key_id)))


def new(*scopes: str, expires_at: datetime | None = None, **values: Any) -> Any:
    return {
        "name": "n",
        "scopes": list(scopes),
        "expires_at": None if expires_at is None else expires_at.isoformat(),
        **values,
    }


def issued(answer: Any) -> Key:
    body = answer.json()
    return Key(UUID(body["api_key"]["id"]), body["secret"])


def works(world: World, key: Key) -> bool:
    """Whether the key is accepted; it must have ``job:read``."""
    answer = world.client.get(
        "/api/v1/jobs", headers={"Authorization": f"Bearer {key.secret}"}
    )
    assert answer.status_code in (200, 401), answer.text
    if answer.status_code == 401:
        assert answer.json()["error"]["code"] == "INVALID_API_KEY"
    return answer.status_code == 200


def soon(**delta: float) -> datetime:
    return datetime.now(UTC) + timedelta(**delta)


# -------------------------------------------------------------------- create and read


def test_a_created_key_works_and_can_be_read_without_its_secret(world: World) -> None:
    expires = soon(days=30)
    answer = world.http(
        "POST",
        "/api-keys",
        201,
        json=new("job:read", "audit:read", expires_at=expires, name="  CI runner "),
    )
    assert answer.headers["Cache-Control"] == "no-store"
    key = issued(answer)
    row = stored(world, key.id)
    shown = answer.json()["api_key"]
    assert shown == {
        "id": str(row.id),
        "name": "CI runner",
        "key_prefix": key.secret[:16],
        "scopes": ["job:read", "audit:read"],
        "status": "active",
        "created_at": row.created_at.isoformat().replace("+00:00", "Z"),
        "last_used_at": None,
        "expires_at": expires.isoformat().replace("+00:00", "Z"),
        "revoked_at": None,
        "replaced_by_id": None,
    }
    assert row.secret_hash == hashlib.sha256(key.secret.encode()).hexdigest()
    assert world.http("GET", f"/api-keys/{key.id}", 200).json() == shown
    assert works(world, key)
    assert not works(world, Key(key.id, key.secret + "x"))
    read = world.http("GET", f"/api-keys/{key.id}", 200).json()
    assert read["last_used_at"] is not None


def test_the_list_is_paged_oldest_first_with_each_status(world: World) -> None:
    keys = [
        add_key(world, "job:read"),
        add_key(world, "job:read", expires_at=soon(days=1)),
        add_key(world, "job:read", expires_at=soon(seconds=-1)),
        add_key(world, "job:read", revoked_at=soon(seconds=-1)),
        add_key(world, "job:read", revoked_at=soon(days=-1), expires_at=soon(days=-2)),
    ]
    _add_tenant(world.factory, "other", "job:read")
    page = world.http("GET", "/api-keys", 200).json()
    assert (page["limit"], page["offset"]) == (100, 0)
    assert [(item["id"], item["status"]) for item in page["items"]] == [
        (str(world.key_id), "active"),
        *zip(
            [str(key.id) for key in keys],
            ["active", "active", "expired", "revoked", "revoked"],
            strict=True,
        ),
    ]
    # The status says what authentication does.
    assert [works(world, key) for key in keys] == [True, True, False, False, False]
    part = world.http("GET", "/api-keys?limit=2&offset=3", 200).json()["items"]
    assert [item["id"] for item in part] == [str(keys[2].id), str(keys[3].id)]
    for query in ("limit=0", "limit=1001", "offset=-1", f"offset={2**63}"):
        world.http("GET", f"/api-keys?{query}", 422)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"name": "n", "scopes": ["job:read"]},  # never has to be said
        new("job:read", name=""),
        new("job:read", name="   "),
        new("job:read", name="n" * 121),
        new("job:read", name=f"{MARK}\x1b[31m"),
        new("job:read", name=f"{MARK}\x00"),
        new("job:read", name=f"{MARK}\u202e"),
        new(),
        new(MARK),
        new("job:read", "job:read"),
        new("job:read", scopes=[1]),
        new("job:read", scopes="job:read"),
        new("job:read", expires_at=datetime(2020, 1, 1, tzinfo=UTC)),
        {**new("job:read"), "expires_at": "2100-01-01T00:00:00"},  # no zone
        {**new("job:read"), "expires_at": "9999-12-31T23:59:59-12:00"},
        {**new("job:read"), "expires_at": MARK},
        new("job:read", tenant_id=UNKNOWN),
    ],
)
def test_a_bad_new_key_is_refused_without_an_echo(world: World, body: Any) -> None:
    refused(world, None, "/api-keys", 422, "VALIDATION_ERROR", body)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"overlap_seconds": None},
        {"overlap_seconds": -1},
        {"overlap_seconds": 604801},
        {"overlap_seconds": True},
        {"overlap_seconds": "60"},
        {"overlap_seconds": 1.5},
        {"overlap_seconds": 0, "expires_at": "2020-01-01T00:00:00Z"},
        {"overlap_seconds": 0, "name": MARK},
    ],
)
def test_a_bad_rotation_is_refused_without_an_echo(world: World, body: Any) -> None:
    key = add_key(world, "job:read")
    refused(world, None, f"/api-keys/{key.id}/rotate", 422, "VALIDATION_ERROR", body)


def test_the_api_description_offers_only_what_http_can_grant() -> None:
    schema = app.openapi()["components"]["schemas"]["ApiKeyCreate"]
    assert schema["required"] == ["name", "expires_at"]
    assert schema["properties"]["scopes"]["anyOf"][0]["items"]["enum"] == [
        scope for scope in SCOPES if scope != "key:write"
    ]


# -------------------------------------------------------------------- who may do what


def test_the_scopes_are_new_and_never_a_default(world: World) -> None:
    assert {"key:read", "key:write"} <= set(cli._AVAILABLE_SCOPES)
    assert not {"key:read", "key:write"} & set(cli._BOOTSTRAP_SCOPES)
    one = f"/{UNKNOWN}"
    for lacking, routes in (
        ("key:read", [("GET", ""), ("GET", one)]),
        (
            "key:write",
            [("POST", ""), ("POST", f"{one}/rotate"), ("POST", f"{one}/revoke")],
        ),
    ):
        key = add_key(world, *[scope for scope in SCOPES if scope != lacking])
        for method, path in routes:
            unnamed = world.client.request(method, f"/api/v1/api-keys{path}")
            assert unnamed.status_code == 401
            answer = call(world, key, method, f"/api-keys{path}", 403)
            assert answer.json()["error"]["code"] == "INSUFFICIENT_SCOPE"


def test_a_key_cannot_issue_or_obtain_a_scope_it_lacks(world: World) -> None:
    caller = add_key(world, "key:write", "job:read")
    larger = add_key(world, "job:read", "job:write")
    code = "API_KEY_SCOPE_NOT_HELD"
    refused(world, caller, "/api-keys", 403, code, new("job:read", "job:write"))
    refused(world, caller, "/api-keys", 403, code, new("key:read"))
    path = f"/api-keys/{larger.id}"
    refused(world, caller, f"{path}/rotate", 403, code, {"overlap_seconds": 0})
    refused(world, caller, f"{path}/revoke", 403, code)
    assert works(world, larger)

    equal = add_key(world, "job:read")
    call(world, caller, "POST", "/api-keys", 201, json=new("job:read"))
    path = f"/api-keys/{equal.id}"
    made = issued(
        call(world, caller, "POST", f"{path}/rotate", 201, json={"overlap_seconds": 0})
    )
    call(world, caller, "POST", f"/api-keys/{made.id}/revoke", 204)


def test_key_write_is_passed_on_only_by_rotation(world: World) -> None:
    body = new("job:read", "key:write")
    refused(world, None, "/api-keys", 403, "API_KEY_SCOPE_NOT_HELD", body)
    admin = add_key(world, "key:write", "job:read")
    path = f"/api-keys/{admin.id}/rotate"
    successor = issued(world.http("POST", path, 201, json={"overlap_seconds": 0}))
    assert stored(world, successor.id).scopes == ["key:write", "job:read"]
    call(world, successor, "POST", "/api-keys", 201, json=new("job:read"))


def test_a_new_key_cannot_outlive_the_key_that_makes_it(world: World) -> None:
    end = soon(days=2)
    later = end + timedelta(microseconds=1)
    caller = add_key(world, "key:write", "job:read", expires_at=end)
    code = "API_KEY_EXPIRY_NOT_ALLOWED"
    refused(world, caller, "/api-keys", 403, code, new("job:read"))
    refused(world, caller, "/api-keys", 403, code, new("job:read", expires_at=later))
    made = call(
        world, caller, "POST", "/api-keys", 201, json=new("job:read", expires_at=end)
    )
    assert stored(world, issued(made).id).expires_at == end

    # Nor can it obtain one: the secret of the successor goes to the caller.
    for longer in (None, later):
        target = add_key(world, "job:read", expires_at=longer)
        path = f"/api-keys/{target.id}/rotate"
        for given in (
            {},
            {"expires_at": None},
            {"expires_at": later.isoformat()},
        ):
            refused(world, caller, path, 403, code, {"overlap_seconds": 60, **given})
        body = {"overlap_seconds": 60, "expires_at": end.isoformat()}
        successor = issued(call(world, caller, "POST", path, 201, json=body))
        assert stored(world, successor.id).expires_at == end


def test_a_key_cannot_prolong_itself(world: World) -> None:
    end = soon(days=2)
    caller = add_key(world, "key:write", "job:read", expires_at=end)
    path = f"/api-keys/{caller.id}/rotate"
    code = "API_KEY_EXPIRY_NOT_ALLOWED"
    refused(world, caller, path, 403, code, {"overlap_seconds": 0, "expires_at": None})
    successor = issued(
        call(world, caller, "POST", path, 201, json={"overlap_seconds": 60})
    )
    assert stored(world, successor.id).expires_at == end
    body = {"overlap_seconds": 60, "expires_at": None}
    refused(world, successor, f"/api-keys/{successor.id}/rotate", 403, code, body)


def _manages_keys(world: World, key: Key) -> bool:
    """Whether the key still passes every check of the caller; changes nothing."""
    status, code = _post(world, key, f"/{UNKNOWN}/rotate", {"overlap_seconds": 0})
    assert (status, code) in (
        (404, "API_KEY_NOT_FOUND"),
        (403, "API_KEY_REPLACED"),
        (403, "INSUFFICIENT_SCOPE"),
        (401, "INVALID_API_KEY"),
    )
    return status == 404


def test_a_replaced_key_no_longer_manages_keys(world: World) -> None:
    old = add_key(world, "key:read", "key:write", "job:read")
    other = add_key(world, "job:read")
    path = f"/api-keys/{old.id}/rotate"
    body = {"overlap_seconds": 3600}
    successor = issued(call(world, old, "POST", path, 201, json=body))

    code = "API_KEY_REPLACED"
    refused(world, old, "/api-keys", 403, code, new("job:read"))
    for target in (old, successor, other):
        refused(world, old, f"/api-keys/{target.id}/rotate", 403, code, body)
        refused(world, old, f"/api-keys/{target.id}/revoke", 403, code)
    # What else it could do goes on until the overlap ends.
    assert works(world, old)
    call(world, old, "GET", "/api-keys", 200)

    # Losing the successor does not give the old key its powers back.
    call(world, successor, "POST", "/api-keys", 201, json=new("job:read"))
    world.http("POST", f"/api-keys/{successor.id}/revoke", 204)
    refused(world, old, "/api-keys", 403, code, new("job:read"))


def test_rotation_never_prolongs_key_write(world: World) -> None:
    """Not even when the caller itself never expires; the CLI may."""
    end = soon(days=1)
    target = add_key(world, "key:write", "job:read", expires_at=end)
    path = f"/api-keys/{target.id}/rotate"
    code = "API_KEY_EXPIRY_NOT_ALLOWED"
    for longer in (None, (end + timedelta(microseconds=1)).isoformat()):
        body = {"overlap_seconds": 60, "expires_at": longer}
        refused(world, None, path, 403, code, body)
    body = {"overlap_seconds": 60, "expires_at": end.isoformat()}
    successor = issued(world.http("POST", path, 201, json=body))
    assert stored(world, successor.id).expires_at == end
    printed = world.cli(
        "rotate-api-key", "--key-id", str(successor.id), "--now", "--no-expiry"
    )
    assert "Expires: never" in printed


@pytest.mark.parametrize("path", ["chain", "mutual", "other", "create", 1, 2, 3])
def test_no_path_gives_more_keys_that_manage_keys(world: World, path: str | int) -> None:
    """A thief who holds two admin keys tries a path, or 25 random requests."""
    end = soon(days=2)
    scopes = ("key:write", "job:read")
    first = add_key(world, *scopes, expires_at=end)
    second = add_key(world, *scopes, expires_at=soon(days=1))
    with world.factory.begin() as session:  # it would hide a gain in lifetime
        session.get_one(ApiKey, world.key_id).revoked_at = datetime.now(UTC)
    keys = [first, second]
    managing = 2

    def attempt(caller: Key, target: Key | None, body: Any) -> int:
        nonlocal managing
        where = "" if target is None else f"/{target.id}/rotate"
        answer = world.client.post(
            f"/api/v1/api-keys{where}",
            headers={"Authorization": f"Bearer {caller.secret}"},
            json=body,
        )
        if answer.status_code == 201:
            keys.append(issued(answer))
        now = [key for key in keys if _manages_keys(world, key)]
        assert len(now) <= managing
        managing = len(now)
        for key in now:
            expires = stored(world, key.id).expires_at
            assert expires is not None and expires <= end
        return answer.status_code

    overlap = {"overlap_seconds": 3600}
    forever = {**overlap, "expires_at": None}
    child = new("job:read", expires_at=soon(hours=1))
    if path == "chain":
        for _ in range(4):
            assert attempt(keys[-1], keys[-1], forever) == 403
            assert attempt(keys[-1], keys[-1], overlap) == 201
            assert attempt(keys[-2], keys[-1], overlap) == 403
    elif path == "mutual":
        assert attempt(first, second, overlap) == 201
        assert attempt(second, first, overlap) == 403
        assert attempt(keys[-1], first, {**overlap, "expires_at": child["expires_at"]}) == 201
        assert attempt(first, keys[-1], overlap) == 403
    elif path == "other":
        assert attempt(first, second, forever) == 403
        assert attempt(first, second, {**overlap, "expires_at": end.isoformat()}) == 403
        assert attempt(first, second, overlap) == 201
        assert attempt(first, second, overlap) == 409
    elif path == "create":
        assert attempt(first, None, new(*scopes, expires_at=soon(hours=1))) == 403
        assert attempt(first, None, child) == 201
        assert attempt(first, keys[-1], overlap) == 201
        assert attempt(keys[-1], keys[-1], overlap) == 403
    else:
        choose = random.Random(path)
        bodies = (overlap, overlap, forever, {"overlap_seconds": 0})
        for _ in range(25):
            if choose.random() < 0.2:
                attempt(choose.choice(keys), None, child)
            else:
                body = choose.choice(bodies)
                attempt(choose.choice(keys), choose.choice(keys), body)
        assert len(keys) > 4


def test_another_tenants_keys_look_unknown(world: World) -> None:
    _, _, foreign = _add_tenant(world.factory, "other", "job:read")
    code = "API_KEY_NOT_FOUND"
    for key_id in (foreign, UNKNOWN):
        path = f"/api-keys/{key_id}"
        answer = world.http("GET", path, 404)
        assert answer.json()["error"]["code"] == code
        refused(world, None, f"{path}/rotate", 404, code, {"overlap_seconds": 0})
        refused(world, None, f"{path}/revoke", 404, code)
    before = snapshot(world)
    for name, *rest in (("rotate-api-key", "--now"), ("revoke-api-key",)):
        world.cli(name, "--key-id", str(foreign), *rest, code=1)
    assert snapshot(world) == before


def test_errors_come_in_the_documented_order(world: World) -> None:
    """Each request is wrong in every way that is still left."""
    caller = add_key(world, "key:write", "job:read", expires_at=soon(days=1))
    ended = {"revoked_at": soon(seconds=-1)}
    larger = add_key(world, "job:write", **ended)
    late = {"overlap_seconds": 0, "expires_at": None}

    def rotate(key_id: object, status: int, code: str, body: Any = late) -> None:
        refused(world, caller, f"/api-keys/{key_id}/rotate", status, code, body)

    def revoke(key_id: object, status: int, code: str) -> None:
        refused(world, caller, f"/api-keys/{key_id}/revoke", status, code)

    rotate(UNKNOWN, 422, "VALIDATION_ERROR", {})
    rotate(UNKNOWN, 404, "API_KEY_NOT_FOUND")
    rotate(larger.id, 403, "API_KEY_SCOPE_NOT_HELD")
    successor = add_key(world, "job:read")
    replaced = {"replaced_by_id": successor.id}
    both = add_key(world, "job:read", **replaced, **ended)
    rotate(both.id, 409, "API_KEY_INACTIVE")
    rotate(add_key(world, "job:read", **replaced).id, 409, "API_KEY_ALREADY_ROTATED")
    rotate(successor.id, 403, "API_KEY_EXPIRY_NOT_ALLOWED")
    revoke(UNKNOWN, 404, "API_KEY_NOT_FOUND")
    revoke(larger.id, 403, "API_KEY_SCOPE_NOT_HELD")
    revoke(caller.id, 409, "API_KEY_IN_USE")
    body = new("job:write")  # a scope it lacks, and no expiry
    refused(world, caller, "/api-keys", 403, "API_KEY_SCOPE_NOT_HELD", body)

    # That the caller was replaced comes before anything about the target.
    with world.factory.begin() as session:
        session.get_one(ApiKey, caller.id).replaced_by_id = successor.id
    rotate(UNKNOWN, 422, "VALIDATION_ERROR", {})
    for target in (UNKNOWN, larger.id, caller.id):
        rotate(target, 403, "API_KEY_REPLACED")
        revoke(target, 403, "API_KEY_REPLACED")
    refused(world, caller, "/api-keys", 403, "API_KEY_REPLACED", body)
    with world.factory.begin() as session:
        session.get_one(ApiKey, caller.id).revoked_at = datetime.now(UTC)
    # Not ``rotate``: a revoked key that is presented leaves an entry of its own.
    assert _post(world, caller, f"/{UNKNOWN}/rotate", late) == (401, "INVALID_API_KEY")


# ---------------------------------------------------------------------------- rotation


def test_both_keys_work_during_the_overlap(world: World) -> None:
    old = add_key(world, "job:read", "worker:read")
    path = f"/api-keys/{old.id}/rotate"
    before = datetime.now(UTC)
    answer = world.http("POST", path, 201, json={"overlap_seconds": 3600})
    after = datetime.now(UTC)
    assert answer.headers["Cache-Control"] == "no-store"
    successor = issued(answer)
    assert successor.secret != old.secret
    assert works(world, old) and works(world, successor)

    row, made = stored(world, old.id), stored(world, successor.id)
    assert (row.replaced_by_id, row.revoked_at) == (successor.id, None)
    assert row.expires_at is not None
    hour = timedelta(hours=1)
    assert before + hour <= row.expires_at <= after + hour
    assert (made.name, made.scopes) == (f"{MARK} key", ["job:read", "worker:read"])
    assert (made.expires_at, made.replaced_by_id) == (None, None)

    with world.factory.begin() as session:  # an hour later
        session.get_one(ApiKey, old.id).expires_at = datetime.now(UTC)
    assert not works(world, old) and works(world, successor)


def test_no_overlap_revokes_the_old_key_at_once(world: World) -> None:
    end = soon(days=3)
    old = add_key(world, "job:read", expires_at=end)
    path = f"/api-keys/{old.id}/rotate"
    successor = issued(world.http("POST", path, 201, json={"overlap_seconds": 0}))
    assert not works(world, old) and works(world, successor)
    row = stored(world, old.id)
    assert row.revoked_at is not None and row.expires_at == end
    assert stored(world, successor.id).expires_at == end  # as the old key
    refused(world, None, path, 409, "API_KEY_INACTIVE", {"overlap_seconds": 0})


def test_an_overlap_never_prolongs_the_old_key(world: World) -> None:
    end = soon(minutes=5)
    old = add_key(world, "job:read", expires_at=end)
    body = {"overlap_seconds": 604800, "expires_at": None}
    successor = issued(world.http("POST", f"/api-keys/{old.id}/rotate", 201, json=body))
    assert stored(world, old.id).expires_at == end
    assert stored(world, successor.id).expires_at is None  # as asked


def test_a_replaced_key_is_not_rotated_again(world: World) -> None:
    old = add_key(world, "job:read")
    path = f"/api-keys/{old.id}/rotate"
    body = {"overlap_seconds": 60}
    successor = issued(world.http("POST", path, 201, json=body))
    refused(world, None, path, 409, "API_KEY_ALREADY_ROTATED", body)
    world.http("POST", f"/api-keys/{successor.id}/rotate", 201, json=body)


@pytest.mark.parametrize("overlap", [0, 60])
def test_a_key_can_rotate_itself(world: World, overlap: int) -> None:
    caller = add_key(world, "key:write", "job:read")
    path = f"/api-keys/{caller.id}/rotate"
    answer = call(world, caller, "POST", path, 201, json={"overlap_seconds": overlap})
    successor = issued(answer)
    [row] = world.rows()  # before the old key is tried: a refusal adds one
    assert (row.actor_api_key_id, row.target_id) == (caller.id, caller.id)
    assert works(world, successor) and works(world, caller) is (overlap > 0)


# -------------------------------------------------------------------------- revocation


def test_a_revoked_key_is_refused_at_the_next_request(world: World) -> None:
    key = add_key(world, "job:read")
    assert works(world, key)
    world.http("POST", f"/api-keys/{key.id}/revoke", 204)
    assert not works(world, key)


def test_revoking_again_changes_nothing(world: World) -> None:
    key = add_key(world, "job:read")
    path = f"/api-keys/{key.id}/revoke"
    assert world.http("POST", path, 204).content == b""
    before = snapshot(world)
    world.http("POST", path, 204)
    printed = world.cli("revoke-api-key", "--key-id", str(key.id))
    assert "already revoked" in printed
    assert snapshot(world) == before


def test_an_expired_key_can_be_revoked_but_not_rotated(world: World) -> None:
    key = add_key(world, "job:read", expires_at=soon(seconds=-1))
    path = f"/api-keys/{key.id}"
    body = {"overlap_seconds": 0}
    refused(world, None, f"{path}/rotate", 409, "API_KEY_INACTIVE", body)
    world.http("POST", f"{path}/revoke", 204)
    assert world.http("GET", path, 200).json()["status"] == "revoked"


def test_revoking_leaves_the_successor_and_created_keys(world: World) -> None:
    admin = add_key(world, "key:write", "job:read")
    child = issued(call(world, admin, "POST", "/api-keys", 201, json=new("job:read")))
    path = f"/api-keys/{admin.id}"
    body = {"overlap_seconds": 60}
    successor = issued(world.http("POST", f"{path}/rotate", 201, json=body))
    world.http("POST", f"{path}/revoke", 204)
    assert not works(world, admin)
    assert works(world, child) and works(world, successor)
    # How to find what a leaked key has made.
    shown = world.cli(
        "list-audit-log", "--actor-key", str(admin.id), "--action", "api_key.created"
    )
    assert str(child.id) in shown and len(shown.splitlines()) == 1


# ------------------------------------------------------------------------------- races


def _start(work: Callable[[], None]) -> threading.Thread:
    thread = threading.Thread(target=work)
    thread.start()
    return thread


def _post(world: World, key: Key, path: str, body: Any = None) -> tuple[int, str]:
    answer = world.client.post(
        f"/api/v1/api-keys{path}",
        headers={"Authorization": f"Bearer {key.secret}"},
        json=body,
    )
    code = answer.json()["error"]["code"] if answer.status_code >= 400 else ""
    return answer.status_code, code


def _count(world: World) -> int:
    with world.factory() as session:
        return len(session.scalars(select(ApiKey.id)).all())


@pytest.mark.parametrize("change", ["create", "rotate", "revoke", "rotate itself"])
def test_a_key_revoked_meanwhile_changes_nothing(world: World, change: str) -> None:
    # Used a moment ago, so that authentication writes nothing and does not wait.
    caller = add_key(world, "key:write", "job:read", last_used_at=datetime.now(UTC))
    other = add_key(world, "job:read")
    path, body = {
        "create": ("", new("job:read")),
        "rotate": (f"/{other.id}/rotate", {"overlap_seconds": 0}),
        "revoke": (f"/{other.id}/revoke", None),
        "rotate itself": (f"/{caller.id}/rotate", {"overlap_seconds": 60}),
    }[change]
    answers: list[tuple[int, str]] = []
    operator = Actor("cli", label="a@b")
    with world.factory() as session:
        revoke_key(session, operator, tenant_id=world.tenant_id, key_id=caller.id)
        thread = _start(lambda: answers.append(_post(world, caller, path, body)))
        _wait_for_blocked(world.engine, 1)
        session.commit()
    thread.join(15)
    assert answers == [(401, "INVALID_API_KEY")]
    assert _count(world) == 3
    assert stored(world, other.id).revoked_at is None
    assert [row.action for row in world.rows()] == ["api_key.revoked"]


CHANGES = ("create", "rotate", "revoke")


def _change(change: str, other: Key) -> tuple[str, Any]:
    return {
        "create": ("", new("job:read")),
        "rotate": (f"/{other.id}/rotate", {"overlap_seconds": 0}),
        "revoke": (f"/{other.id}/revoke", None),
    }[change]


@pytest.mark.parametrize("change", CHANGES)
def test_a_key_replaced_meanwhile_changes_nothing(world: World, change: str) -> None:
    caller = add_key(world, "key:write", "job:read", last_used_at=datetime.now(UTC))
    other = add_key(world, "job:read")
    answers: list[tuple[int, str]] = []
    with world.factory() as session:
        rotate_key(
            session,
            Actor("api_key", api_key_id=caller.id),
            tenant_id=world.tenant_id,
            key_id=caller.id,
            overlap_seconds=60,
        )
        path, body = _change(change, other)
        thread = _start(lambda: answers.append(_post(world, caller, path, body)))
        _wait_for_blocked(world.engine, 1)
        session.commit()
    thread.join(15)
    assert answers == [(403, "API_KEY_REPLACED")]
    assert stored(world, other.id).revoked_at is None
    assert [row.action for row in world.rows()] == ["api_key.rotated"]


@pytest.mark.parametrize("change", CHANGES)
def test_a_tenant_suspended_meanwhile_changes_nothing(
    world: World, change: str
) -> None:
    caller = add_key(world, "key:write", "job:read", last_used_at=datetime.now(UTC))
    other = add_key(world, "job:read")
    answers: list[tuple[int, str]] = []
    path, body = _change(change, other)
    with world.factory() as holder:
        holder.execute(
            select(ApiKey.id).where(ApiKey.id == caller.id).with_for_update()
        )
        before = snapshot(world)
        thread = _start(lambda: answers.append(_post(world, caller, path, body)))
        _wait_for_blocked(world.engine, 1)
        with world.factory.begin() as session:
            session.get_one(Tenant, world.tenant_id).status = "suspended"
        holder.rollback()
    thread.join(15)
    assert answers == [(401, "INVALID_API_KEY")]
    assert snapshot(world) == before


@pytest.mark.parametrize("change", CHANGES)
def test_a_change_does_not_wait_for_a_tenant_setting(world: World, change: str) -> None:
    """The tenant's status is read without a lock on its row."""
    other = add_key(world, "job:read")
    caller = add_key(world, "key:write", "job:read", last_used_at=datetime.now(UTC))
    path, body = _change(change, other)
    answers: list[tuple[int, str]] = []
    with world.factory() as holder:
        # As ``set-tenant-limit`` and a change of the status hold it.
        holder.execute(
            select(Tenant.id)
            .where(Tenant.id == world.tenant_id)
            .with_for_update(key_share=True)
        )
        thread = _start(lambda: answers.append(_post(world, caller, path, body)))
        thread.join(10)
        waited = thread.is_alive()
        holder.rollback()
    thread.join(15)
    assert not waited
    assert answers == [(204 if change == "revoke" else 201, "")]


def test_a_key_created_before_the_revoke_names_its_maker(world: World) -> None:
    now = datetime.now(UTC)
    caller = add_key(world, "key:write", "job:read", last_used_at=now)
    admin = add_key(world, "key:write", "job:read", last_used_at=now)
    answers: list[tuple[int, str]] = []
    with world.factory() as session:
        made = create_key(
            session,
            Actor("api_key", api_key_id=caller.id),
            tenant_id=world.tenant_id,
            name="n",
            scopes=["job:read"],
            expires_at=None,
        )
        thread = _start(
            lambda: answers.append(_post(world, admin, f"/{caller.id}/revoke"))
        )
        _wait_for_blocked(world.engine, 1)
        session.commit()
    thread.join(15)
    assert answers == [(204, "")]
    rows = [(row.action, row.actor_api_key_id, row.target_id) for row in world.rows()]
    assert not works(world, caller) and works(world, Key(made.key.id, made.secret))
    assert rows == [
        ("api_key.created", caller.id, made.key.id),
        ("api_key.revoked", admin.id, caller.id),
    ]


@pytest.mark.parametrize(
    ("overlap", "code"), [(60, "API_KEY_ALREADY_ROTATED"), (0, "API_KEY_INACTIVE")]
)
def test_two_rotations_at_once_give_one_successor(
    world: World, overlap: int, code: str
) -> None:
    now = datetime.now(UTC)
    old = add_key(world, "job:read")
    answers: list[tuple[int, str]] = []

    def rotate(caller: Key) -> None:
        body = {"overlap_seconds": overlap}
        answers.append(_post(world, caller, f"/{old.id}/rotate", body))

    first = add_key(world, "key:write", "job:read", last_used_at=now)
    second = add_key(world, "key:write", "job:read", last_used_at=now)
    with world.factory() as holder:
        holder.execute(select(ApiKey.id).where(ApiKey.id == old.id).with_for_update())
        threads = [_start(lambda: rotate(first))]
        _wait_for_blocked(world.engine, 1)
        threads.append(_start(lambda: rotate(second)))
        _wait_for_blocked(world.engine, 2)
        holder.rollback()
    for thread in threads:
        thread.join(15)
    assert sorted(answers) == [(201, ""), (409, code)]
    assert _count(world) == 5


def test_keys_are_locked_in_the_order_of_their_ids(world: World) -> None:
    """Whichever of two keys asks, so that they cannot wait for each other."""
    first, second = sorted(
        (add_key(world, "key:write", "job:read") for _ in range(2)),
        key=lambda key: key.id,
    )

    def rotate() -> None:
        with world.factory.begin() as session:
            rotate_key(
                session,
                Actor("api_key", api_key_id=second.id),
                tenant_id=world.tenant_id,
                key_id=first.id,
                overlap_seconds=60,
            )

    lock = select(ApiKey.id).with_for_update(nowait=True)
    with world.factory() as holder:
        holder.execute(lock.where(ApiKey.id == first.id))
        thread = _start(rotate)
        _wait_for_blocked(world.engine, 1)
        # The caller has the higher ID. Had it been locked first, this would fail.
        with world.factory() as probe:
            probe.execute(lock.where(ApiKey.id == second.id))
        holder.rollback()
        thread.join(15)
    assert stored(world, first.id).replaced_by_id is not None


def test_keys_that_rotate_each_other_do_not_deadlock(world: World) -> None:
    for _ in range(20):
        now = datetime.now(UTC)
        left = add_key(world, "key:write", "job:read", last_used_at=now)
        right = add_key(world, "key:write", "job:read", last_used_at=now)
        ready = threading.Barrier(2)
        answers: list[tuple[int, str]] = []

        def rotate(
            caller: Key,
            target: Key,
            ready: threading.Barrier = ready,
            answers: list[tuple[int, str]] = answers,
        ) -> None:
            ready.wait(15)
            body = {"overlap_seconds": 0}
            answers.append(_post(world, caller, f"/{target.id}/rotate", body))

        threads = [
            threading.Thread(target=rotate, args=pair)
            for pair in ((left, right), (right, left))
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(15)
        # The first one revokes the other, whose own request then comes too late.
        assert sorted(answers) == [(201, ""), (401, "INVALID_API_KEY")]


def test_an_actor_without_a_key_is_not_taken_for_the_cli(world: World) -> None:
    _, _, foreign = _add_tenant(world.factory, "other", "job:read")
    for key_id in (None, uuid4(), foreign):
        with pytest.raises(CallerInactiveError), world.factory.begin() as session:
            create_key(
                session,
                Actor("api_key", api_key_id=key_id),
                tenant_id=world.tenant_id,
                name="n",
                scopes=["job:read"],
                expires_at=None,
            )


@pytest.mark.parametrize("kind", ["a person", "the system"])
@pytest.mark.parametrize("change", ["create", "rotate", "revoke"])
def test_only_a_key_or_the_cli_changes_keys(
    world: World, change: str, kind: str
) -> None:
    """Whoever is neither has no limits written for them, so they get nothing."""
    other = add_key(world, "job:read")
    with world.factory.begin() as session:
        person = User(tenant_id=world.tenant_id, role="viewer")
        session.add(person)
        session.flush()
        actor = SYSTEM if kind == "the system" else Actor("user", user_id=person.id)
    before = snapshot(world)
    tenant_id = world.tenant_id
    with pytest.raises(CallerKindError), world.factory.begin() as session:
        if change == "create":
            create_key(
                session,
                actor,
                tenant_id=tenant_id,
                name="n",
                scopes=["key:write"],
                expires_at=None,
            )
        elif change == "rotate":
            rotate_key(
                session, actor, tenant_id=tenant_id, key_id=other.id, overlap_seconds=60
            )
        else:
            revoke_key(session, actor, tenant_id=tenant_id, key_id=other.id)
    assert snapshot(world) == before


# ------------------------------------------------------------------ secrets stay secret


def test_only_the_create_and_rotate_answers_hold_a_secret(
    world: World, lines: Lines
) -> None:
    keys = [Key(world.key_id, world.key)]
    answers: list[str] = []

    def post(path: str, status: int, body: Any = None) -> None:
        answer = world.http("POST", f"/api-keys{path}", status, json=body)
        if status == 201:
            keys.append(issued(answer))
            assert keys[-1].secret not in str(answer.json()["api_key"])
        else:
            answers.append(answer.text)

    post("", 201, new("job:read", name=f"{MARK} one"))
    first = keys[-1]
    post(f"/{first.id}/rotate", 201, {"overlap_seconds": 60})
    post(f"/{first.id}/rotate", 409, {"overlap_seconds": 60})
    post(f"/{first.id}/revoke", 204)
    post("", 422, new(first.secret, name=first.secret))
    post("", 422, {**new("job:read"), "expires_at": first.secret})
    post("", 403, new("key:write", name=first.secret))
    assert not works(world, first)
    printed = world.cli(
        "create-api-key", "--name", f"{MARK} two", "--scope", "job:read", "--no-expiry"
    )
    keys.append(Key(UUID(printed.split()[3]), printed.split()[-1]))
    assert works(world, keys[-1])

    answers += [
        world.http("GET", "/api-keys", 200).text,
        *(world.http("GET", f"/api-keys/{key.id}", 200).text for key in keys),
        world.http("GET", "/audit-logs", 200).text,
        world.cli("list-api-keys"),
        world.cli("list-audit-log"),
    ]
    with world.engine.connect() as connection:
        rows = connection.execute(text("SELECT a::text FROM audit_logs a")).scalars()
        kept = "\n".join(rows)
        rows = connection.execute(text("SELECT k::text FROM api_keys k")).scalars()
        table = "\n".join(rows)
    logged = lines.text
    assert "api_key.rotated" in logged and "api_key.rotated" in kept
    assert len(keys) == 4
    for key in keys:
        digest = hashlib.sha256(key.secret.encode()).hexdigest()
        assert digest in table and key.secret not in table
        for shown in (*answers, kept, logged):
            assert digest not in shown
            assert key.secret[16:] not in shown  # nor what the prefix leaves out
        for quiet in (kept, logged):
            assert key.secret[:16] not in quiet and MARK not in quiet


# --------------------------------------------------------------------------------- CLI


def _printed_key(printed: str) -> Key:
    words = printed.split()
    return Key(UUID(words[3]), words[-1])


def test_the_cli_creates_rotates_lists_and_revokes(world: World) -> None:
    before = datetime.now(UTC)
    scopes = ("--scope", "key:write", "--scope", "job:read")
    printed = world.cli(
        "create-api-key", "--name", "admin", *scopes, "--expires-in-days", "10"
    )
    first = _printed_key(printed)
    row = stored(world, first.id)
    assert row.expires_at is not None
    ten = timedelta(days=10)
    assert before + ten <= row.expires_at <= datetime.now(UTC) + ten
    assert row.expires_at.strftime("Expires: %Y-%m-%dT%H:%M:%SZ") in printed
    assert works(world, first)

    # An admin command may prolong a key, which the key itself may not.
    rotate = ("rotate-api-key", "--key-id", str(first.id))
    printed = world.cli(*rotate, "--overlap-hours", "168", "--no-expiry")
    second = _printed_key(printed)
    assert "Expires: never" in printed
    assert works(world, first) and works(world, second)
    ends = stored(world, first.id).expires_at
    assert ends is not None and ends < row.expires_at

    third = _printed_key(
        world.cli("rotate-api-key", "--key-id", str(second.id), "--now")
    )
    assert not works(world, second) and works(world, third)
    assert stored(world, third.id).expires_at is None

    revoke = ("revoke-api-key", "--key-id", str(third.id))
    assert world.cli(*revoke) == f"API key {third.id} revoked\n"
    assert not works(world, third)

    shown = world.cli("list-api-keys").splitlines()
    assert len(shown) == 4
    for line, key, status, words in zip(
        shown[1:],
        (first, second, third),
        ("active", "revoked", "revoked"),
        (
            ("used 2", f"replaced by {second.id}"),
            ("used 2", "expires never", "revoked 2", f"replaced by {third.id}"),
            ("used 2", "expires never", "revoked 2"),
        ),
        strict=True,
    ):
        assert line.startswith(f"{key.id}  {key.secret[:16]}  {status}  created 2")
        assert line.endswith("  key:write,job:read  admin")
        assert all(word in line for word in words)


def test_the_cli_names_the_successors_that_still_work(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """A thief rotated the leaked key, and its successor twice more."""
    keys = [add_key(world, "key:write", "job:read")]
    for overlap in (3600, 0, 3600):
        path = f"/api-keys/{keys[-1].id}/rotate"
        body = {"overlap_seconds": overlap}
        keys.append(issued(call(world, keys[-1], "POST", path, 201, json=body)))
    leaked, ended, third, last = keys

    rotate = ("rotate-api-key", "--key-id", str(leaked.id), "--now")
    assert world.cli(*rotate, code=1) == ""
    error = capsys.readouterr().err
    assert "already been rotated and works until" in error
    assert "revoke-api-key" in error and str(ended.id) in error
    assert works(world, leaked)

    def revoke(key: Key) -> list[str]:
        return world.cli("revoke-api-key", "--key-id", str(key.id)).splitlines()

    def warning(key: Key) -> str:
        return (
            f"Its successor {key.id} still works. After a leak, revoke that key too."
        )

    first = f"API key {leaked.id} "
    assert revoke(leaked) == [first + "revoked", warning(third), warning(last)]
    # Also when somebody else ended the key.
    assert revoke(ended) == [
        f"API key {ended.id} was already revoked",
        warning(third),
        warning(last),
    ]
    assert revoke(third) == [f"API key {third.id} revoked", warning(last)]
    assert revoke(last) == [f"API key {last.id} revoked"]
    assert revoke(leaked) == [first + "was already revoked"]
    assert not any(works(world, key) for key in keys)


def test_the_cli_can_revoke_any_key_as_the_way_back_in(world: World) -> None:
    world.cli("revoke-api-key", "--key-id", str(world.key_id))
    assert world.client.get("/api/v1/api-keys", headers=world.auth).status_code == 401
    key = _printed_key(
        world.cli(
            "create-api-key", "--name", "admin", "--scope", "key:read", "--no-expiry"
        )
    )
    assert len(call(world, key, "GET", "/api-keys", 200).json()["items"]) == 2


def test_the_cli_on_a_suspended_tenant(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    key = add_key(world, "job:read")
    with world.factory.begin() as session:
        session.get_one(Tenant, world.tenant_id).status = "suspended"
    before = snapshot(world)
    for name, *arguments in (
        ("create-api-key", "--name", "n", "--scope", "job:read", "--no-expiry"),
        ("rotate-api-key", "--key-id", str(key.id), "--now"),
    ):
        assert world.cli(name, *arguments, code=1) == ""
        assert "is not active" in capsys.readouterr().err
    assert snapshot(world) == before
    assert len(world.cli("list-api-keys").splitlines()) == 2
    world.cli("revoke-api-key", "--key-id", str(key.id))
    assert stored(world, key.id).revoked_at is not None


def test_cli_mistakes(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    key = add_key(world, "job:read", revoked_at=soon(seconds=-1))
    before = snapshot(world)
    scope = ("--scope", "job:read")
    create = ("create-api-key", "--name", "n", *scope)
    rotate = ("rotate-api-key", "--key-id", str(key.id))
    for (name, *arguments), slug, words in (
        (("list-api-keys",), "missing", "does not exist"),
        ((*create, "--no-expiry"), "missing", "does not exist"),
        ((*create, *scope, "--no-expiry"), SLUG, "repeated"),
        (("rotate-api-key", "--key-id", UNKNOWN, "--now"), SLUG, "not found"),
        ((*rotate, "--now"), SLUG, "revoked"),
        (("revoke-api-key", "--key-id", UNKNOWN), SLUG, "not found"),
    ):
        assert world.cli(name, *arguments, slug=slug, code=1) == ""
        assert words in capsys.readouterr().err
    for name, *arguments in (
        create,  # never has to be said
        ("create-api-key", "--name", "n", "--no-expiry"),
        (*create, "--no-expiry", "--expires-in-days", "1"),
        (*create, "--expires-in-days", "0"),
        (*create, "--expires-in-days", "3651"),
        ("create-api-key", "--name", "a\x1bb", *scope, "--no-expiry"),
        (*create, "--scope", "nothing", "--no-expiry"),
        rotate,  # so has the overlap
        (*rotate, "--now", "--overlap-hours", "1"),
        (*rotate, "--overlap-hours", "0"),
        (*rotate, "--overlap-hours", "169"),
        ("revoke-api-key", "--key-id", "x"),
    ):
        with pytest.raises(SystemExit):
            world.cli(name, *arguments)
    assert snapshot(world) == before


def test_a_secret_is_shown_only_after_the_commit(
    fresh_migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(fresh_migrated_engine, monkeypatch)
    key = add_key(world, "job:read")
    with fresh_migrated_engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION refuse_commit() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN RAISE EXCEPTION 'refused'; END $$"
            )
        )
        # Runs at the commit, after everything else has succeeded.
        connection.execute(
            text(
                "CREATE CONSTRAINT TRIGGER refuse_commit AFTER INSERT ON audit_logs "
                "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
                "EXECUTE FUNCTION refuse_commit()"
            )
        )
    before = snapshot(world)
    printed: list[str] = []

    def keep(*values: object, **_: object) -> None:
        printed.append(str(values))

    monkeypatch.setattr("builtins.print", keep)
    for name, *arguments in (
        ("create-api-key", "--name", "n", "--scope", "job:read", "--no-expiry"),
        ("rotate-api-key", "--key-id", str(key.id), "--now"),
        ("bootstrap-tenant", "--tenant-name", "n"),
    ):
        with pytest.raises(Exception, match="refused"):
            world.cli(name, *arguments)
    path = f"/api-keys/{key.id}"
    for answer in (
        world.http("POST", "/api-keys", 500, json=new("job:read")),
        world.http("POST", f"{path}/rotate", 500, json={"overlap_seconds": 0}),
        world.http("POST", f"{path}/revoke", 500),
    ):
        assert "bf_" not in answer.text
    assert printed == [] and snapshot(world) == before


def test_a_bootstrapped_name_cannot_steer_the_terminal(world: World) -> None:
    name = "a\x1b[2J\nz\u00e9"
    world.cli("bootstrap-tenant", "--tenant-name", "n", "--key-name", name)
    shown = world.cli("list-api-keys")
    assert len(shown.splitlines()) == 2
    assert shown.endswith("a\\x1b[2J\\nz\\xe9\n")


# --------------------------------------------------------------------------- migration


def test_the_migration_goes_down_and_up_with_keys(
    fresh_migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixture has upgraded an empty schema and checked the models for drift."""
    world = _world(fresh_migrated_engine, monkeypatch)
    old, ended = add_key(world, "job:read"), add_key(world, "job:read")
    body = {"overlap_seconds": 0}
    world.http("POST", f"/api-keys/{ended.id}/rotate", 201, json=body)
    config = Config(str(ALEMBIC_INI))
    kept = text("SELECT id, scopes, expires_at, revoked_at FROM api_keys ORDER BY id")
    with fresh_migrated_engine.connect() as connection:
        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
        config.attributes.update(connection=connection, version_table_schema=schema)
        scripts = ScriptDirectory.from_config(config)
        assert len(scripts.get_heads()) == 1
        revision = scripts.get_revision(REVISION)
        assert revision is not None and isinstance(revision.down_revision, str)

        def columns() -> set[str]:
            return {c["name"] for c in inspect(connection).get_columns("api_keys")}

        assert "replaced_by_id" in columns()
        rows = connection.execute(kept).all()
        command.downgrade(config, revision.down_revision)
        assert "replaced_by_id" not in columns()
        assert connection.execute(kept).all() == rows
        connection.commit()  # a later revision builds an index outside a transaction
        command.upgrade(config, "head")
        command.check(config)
        assert connection.execute(kept).all() == rows
        connection.commit()
    # A key from before the migration works, and a revoked one stays revoked.
    assert works(world, old) and not works(world, ended)
    assert stored(world, old.id).expires_at is None
    assert stored(world, ended.id).replaced_by_id is None


def test_a_successor_is_a_key_of_the_same_tenant(world: World) -> None:
    _, _, foreign = _add_tenant(world.factory, "other", "job:read")
    with pytest.raises(Exception, match="fk_api_keys_replaced_by"):
        add_key(world, "job:read", replaced_by_id=foreign)
