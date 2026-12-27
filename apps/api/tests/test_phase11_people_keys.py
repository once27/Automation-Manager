# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 12 slice P5: API keys that people make and revoke (ADR-0014, ADR-0017)."""

import hashlib
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.api_keys.service import (
    SessionEndedError,
    create_key,
    revoke_key,
)
from browserfleet_api.audit.log import Actor, cli_actor
from browserfleet_api.db.models import ApiKey, Tenant, User, UserSession
from browserfleet_api.login.access import end_sessions, set_user_enabled
from browserfleet_api.login.sessions import end_session
from browserfleet_api.scopes import ROLE_SCOPES
from database_support import migrated_engine  # noqa: F401  (fixture)
from log_support import Lines, clean_logging, lines  # noqa: F401  (fixtures)
from login_session_support import add_person, turn_login_on
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session
from test_phase11_access_rules import _in_thread
from test_phase11_api_keys import (
    Key,
    _post,
    add_key,
    call,
    issued,
    new,
    refused,
    snapshot,
    soon,
    stored,
    works,
)
from test_phase11_audit import (
    MARK,
    World,
    _add_tenant,
    _wait_for_blocked,
    world,  # noqa: F401  (fixture)
)

ENDED = (401, "INVALID_SESSION")


@pytest.fixture(autouse=True)
def login_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    turn_login_on(monkeypatch)


def log_in_as(world: World, role: str) -> Key:
    """Somebody new: their ID, and the token of their session."""
    token, user_id = add_person(world.factory, world.tenant_id, role)
    return Key(user_id, token)


def near(*scopes: str, **values: Any) -> Any:
    """A new key with an end that a person may give."""
    return new(*scopes, expires_at=soon(days=30), **values)


def make(world: World, person: Key, *scopes: str, **values: Any) -> Key:
    body = near(*scopes, **values)
    return issued(call(world, person, "POST", "/api-keys", 201, json=body))


def session_of(world: World, person: Key) -> UUID:
    with world.factory() as session:
        query = select(UserSession.id).where(UserSession.user_id == person.id)
        return session.scalars(query).one()


def allow_traces(world: World, person: Key) -> None:
    """As a login does when an access rule gives traces."""
    with world.factory.begin() as session:
        session.get_one(User, person.id).read_traces = True


# ------------------------------------------------------------- rule 1: administrators


@pytest.mark.parametrize("role", ["viewer", "operator", "owner"])
def test_only_administrators_make_and_revoke_keys(world: World, role: str) -> None:
    person = log_in_as(world, role)
    other = add_key(world, "job:read")
    code = "INSUFFICIENT_SCOPE"
    refused(world, person, "/api-keys", 403, code, near("job:read"))
    refused(world, person, f"/api-keys/{other.id}/revoke", 403, code)
    assert works(world, other)


# ---------------------------------------------------------- rule 2: scopes of the role


def test_a_person_gives_the_scopes_of_their_role_but_two(world: World) -> None:
    admin = log_in_as(world, "admin")
    refused_ones = {"key:write", "worker:provision"}
    may_give = [scope for scope in ROLE_SCOPES["admin"] if scope not in refused_ones]
    made = make(world, admin, *may_give)
    assert works(world, made) and stored(world, made.id).scopes == may_give

    for role in ("viewer", "operator"):
        body = {"name": "n", "role": role, "expires_at": soon(days=1).isoformat()}
        by_role = issued(call(world, admin, "POST", "/api-keys", 201, json=body))
        assert stored(world, by_role.id).scopes == list(ROLE_SCOPES[role])


@pytest.mark.parametrize("traces", [False, True])
def test_a_person_never_gives_what_would_reach_further(
    world: World, traces: bool
) -> None:
    """``trace:read`` not even if an access rule lets them read traces. The request is
    refused as a whole: no key with fewer scopes is made instead."""
    admin = log_in_as(world, "admin")
    if traces:
        allow_traces(world, admin)
    code = "API_KEY_SCOPE_NOT_HELD"
    for body in (
        near("job:read", "key:write"),
        near("job:read", "trace:read"),
        near("job:read", "worker:provision"),
        {"name": "n", "role": "admin", "expires_at": soon(days=1).isoformat()},
    ):
        refused(world, admin, "/api-keys", 403, code, body)
    answer = call(world, admin, "POST", "/api-keys", 403, json=near("key:write"))
    assert "your role" in answer.json()["error"]["message"]


def test_an_api_key_still_gives_worker_provision(world: World) -> None:
    body = near("job:read", "worker:provision")
    made = issued(world.http("POST", "/api-keys", 201, json=body))
    # And an administrator, whose role has it, may revoke that key.
    admin = log_in_as(world, "admin")
    call(world, admin, "POST", f"/api-keys/{made.id}/revoke", 204)
    assert not works(world, made)


@pytest.mark.parametrize("change", ["create", "revoke"])
def test_a_role_lost_meanwhile_counts(world: World, change: str) -> None:
    admin, other = log_in_as(world, "admin"), add_key(world, "job:read")
    before = snapshot(world)
    with world.factory() as holder:
        # As a login does whose rules give another role now.
        holder.execute(update(User).where(User.id == admin.id).values(role="operator"))
        thread, answers = _in_thread(lambda: _ask(world, admin, change, other))
        _wait_for_blocked(world.engine, 1)
        holder.commit()
    thread.join(15)
    assert answers == [(403, "INSUFFICIENT_SCOPE")]
    assert snapshot(world) == before


# ------------------------------------------------------------------- rule 3: an end


def test_a_key_made_by_a_person_ends_within_90_days(world: World) -> None:
    admin = log_in_as(world, "admin")
    code = "API_KEY_EXPIRY_NOT_ALLOWED"
    for end in (None, soon(days=90, minutes=5)):
        body = new("job:read", expires_at=end)
        refused(world, admin, "/api-keys", 403, code, body)
        # A key without an end of its own still may.
        world.http("POST", "/api-keys", 201, json=body)
    answer = call(world, admin, "POST", "/api-keys", 403, json=new("job:read"))
    assert "90 days" in answer.json()["error"]["message"]
    end = soon(days=90, minutes=-5)
    body = new("job:read", expires_at=end)
    made = issued(call(world, admin, "POST", "/api-keys", 201, json=body))
    assert stored(world, made.id).expires_at == end


# --------------------------------------------- rule 4: checked again in the transaction


def _ask(world: World, person: Key, change: str, other: Key) -> tuple[int, str]:
    if change == "create":
        return _post(world, person, "", near("job:read"))
    return _post(world, person, f"/{other.id}/revoke")


@pytest.mark.parametrize("change", ["create", "revoke"])
def test_a_person_disabled_while_a_key_is_made_gets_none(
    world: World, change: str
) -> None:
    admin, other = log_in_as(world, "admin"), add_key(world, "job:read")
    with world.factory() as session:
        set_user_enabled(
            session,
            cli_actor(),
            tenant_id=world.tenant_id,
            user_id=admin.id,
            enabled=False,
        )
        # The request was let in, and only then waits for the person.
        thread, answers = _in_thread(lambda: _ask(world, admin, change, other))
        _wait_for_blocked(world.engine, 1)
        assert answers == []
        session.commit()
    thread.join(15)
    assert answers == [ENDED]
    assert works(world, other)
    assert [row.action for row in world.rows()] == ["user.disabled"]
    with world.factory() as session:
        assert set(session.scalars(select(ApiKey.id))) == {world.key_id, other.id}


def _log_out(session: Session, world: World, session_id: UUID) -> None:
    end_session(session, session_id)


def _end_all(session: Session, world: World, session_id: UUID) -> None:
    """As the removal of an access rule does."""
    assert end_sessions(session, tenant_id=world.tenant_id) == 1


def _reach_the_end(session: Session, world: World, session_id: UUID) -> None:
    session.get_one(UserSession, session_id).expires_at = soon(seconds=-5)
    session.flush()


@pytest.mark.parametrize("change", ["create", "revoke"])
@pytest.mark.parametrize("end", [_log_out, _end_all, _reach_the_end])
def test_a_session_that_ends_meanwhile_changes_nothing(
    world: World, end: Callable[[Session, World, UUID], None], change: str
) -> None:
    admin, other = log_in_as(world, "admin"), add_key(world, "job:read")
    session_id = session_of(world, admin)
    before = snapshot(world)
    with world.factory() as session:
        end(session, world, session_id)
        thread, answers = _in_thread(lambda: _ask(world, admin, change, other))
        _wait_for_blocked(world.engine, 1)
        session.commit()
    thread.join(15)
    assert answers == [ENDED]
    assert snapshot(world) == before


@pytest.mark.parametrize("change", ["create", "revoke"])
def test_a_tenant_suspended_meanwhile_changes_nothing(
    world: World, change: str
) -> None:
    admin, other = log_in_as(world, "admin"), add_key(world, "job:read")
    before = snapshot(world)
    with world.factory() as holder:
        holder.execute(select(User.id).where(User.id == admin.id).with_for_update())
        thread, answers = _in_thread(lambda: _ask(world, admin, change, other))
        _wait_for_blocked(world.engine, 1)
        with world.factory.begin() as session:
            session.get_one(Tenant, world.tenant_id).status = "suspended"
        holder.rollback()
    thread.join(15)
    assert answers == [ENDED]
    assert snapshot(world) == before


def test_person_session_and_key_are_locked_in_this_order(world: World) -> None:
    """A disable takes them in the same order, so neither waits in a circle."""
    admin, other = log_in_as(world, "admin"), add_key(world, "job:read")
    person = select(User.id).where(User.id == admin.id)
    own = select(UserSession.id).where(UserSession.user_id == admin.id)
    key = select(ApiKey.id).where(ApiKey.id == other.id)

    def free(query: Any) -> bool:
        with world.factory() as probe:
            found = probe.scalars(query.with_for_update(skip_locked=True)).all()
            return bool(found)

    with world.factory() as holder:
        holder.execute(person.with_for_update())
        thread, answers = _in_thread(lambda: _ask(world, admin, "revoke", other))
        _wait_for_blocked(world.engine, 1)
        waiting_for_person = (free(own), free(key))
        holder.rollback()
    thread.join(15)
    assert waiting_for_person == (True, True)
    assert answers == [(204, "")]

    other = add_key(world, "job:read")
    key = select(ApiKey.id).where(ApiKey.id == other.id)
    with world.factory() as holder:
        holder.execute(own.with_for_update())
        thread, answers = _in_thread(lambda: _ask(world, admin, "revoke", other))
        _wait_for_blocked(world.engine, 1)
        waiting_for_session = (free(person), free(key))
        # Not a shared lock: a stream of requests cannot hold up a disable.
        with world.factory() as probe:
            shared = person.with_for_update(read=True, skip_locked=True)
            assert probe.scalars(shared).all() == []
        holder.rollback()
    thread.join(15)
    assert waiting_for_session == (False, True)
    assert answers == [(204, "")]


def test_only_the_persons_own_session_counts(world: World) -> None:
    ann, bob = log_in_as(world, "admin"), log_in_as(world, "admin")
    other = add_key(world, "job:read")
    before = snapshot(world)
    for session_id in (session_of(world, bob), uuid4()):
        actor = Actor("user", user_id=ann.id)
        with pytest.raises(SessionEndedError), world.factory.begin() as session:
            create_key(
                session,
                actor,
                tenant_id=world.tenant_id,
                name="n",
                scopes=["job:read"],
                expires_at=soon(days=1),
                session_id=session_id,
            )
        with pytest.raises(SessionEndedError), world.factory.begin() as session:
            revoke_key(
                session,
                actor,
                tenant_id=world.tenant_id,
                key_id=other.id,
                session_id=session_id,
            )
    assert snapshot(world) == before


# ------------------------------------------------------------------ rule 5: revoking


def test_a_person_revokes_only_keys_whose_scopes_they_have(world: World) -> None:
    admin = log_in_as(world, "admin")
    traces = add_key(world, "job:read", "trace:read")
    path = f"/api-keys/{traces.id}/revoke"
    refused(world, admin, path, 403, "API_KEY_SCOPE_NOT_HELD")
    assert works(world, traces)
    allow_traces(world, admin)  # a rule gives it to them, so now they have it
    call(world, admin, "POST", path, 204)
    assert not works(world, traces)

    managing = add_key(world, "job:read", "key:write")
    path = f"/api-keys/{managing.id}/revoke"
    call(world, admin, "POST", path, 204)
    assert not works(world, managing)
    before = snapshot(world)
    call(world, admin, "POST", path, 204)  # again: nothing changes
    assert snapshot(world) == before


# ------------------------------------------------------------------ rule 6: rotation


def test_a_person_cannot_rotate_even_their_own_key(world: World) -> None:
    admin = log_in_as(world, "admin")
    made = make(world, admin, "job:read")
    body = {"overlap_seconds": 0}
    path = f"/api-keys/{made.id}/rotate"
    refused(world, admin, path, 403, "API_KEY_REQUIRED", body)
    assert works(world, made)


# ---------------------------------------------- rule 7: the secret, and who is named


def test_the_secret_is_in_one_answer_and_the_person_in_the_log(
    world: World, lines: Lines
) -> None:
    admin = log_in_as(world, "admin")
    body = near("job:read", name=f"{MARK} mine")
    answer = call(world, admin, "POST", "/api-keys", 201, json=body)
    assert answer.headers["Cache-Control"] == "no-store"
    made = issued(answer)
    assert made.secret not in str(answer.json()["api_key"])
    call(world, admin, "POST", f"/api-keys/{made.id}/revoke", 204)

    rows = world.rows()
    assert [(row.action, row.target_id) for row in rows] == [
        ("api_key.created", made.id),
        ("api_key.revoked", made.id),
    ]
    for row in rows:
        assert (row.actor_type, row.actor_user_id) == ("user", admin.id)
        assert row.actor_api_key_id is None and row.request_id is not None

    with world.engine.connect() as connection:
        kept = "\n".join(
            connection.execute(text("SELECT a::text FROM audit_logs a")).scalars()
        )
    shown = [
        call(world, admin, "GET", "/api-keys", 200).text,
        call(world, admin, "GET", f"/api-keys/{made.id}", 200).text,
        call(world, admin, "GET", "/audit-logs", 200).text,
        kept,
        lines.text,
    ]
    assert "api_key.created" in lines.text and str(admin.id) in lines.text
    digest = hashlib.sha256(made.secret.encode()).hexdigest()
    for each in shown:
        assert made.secret[16:] not in each and digest not in each
        assert admin.secret not in each
    assert MARK not in lines.text


# ------------------------------------------------- rule 8: what a disabled person made


def test_disable_user_lists_the_keys_that_still_work(world: World) -> None:
    ann, bob = log_in_as(world, "admin"), log_in_as(world, "admin")
    first = make(world, ann, "job:read", name="ci")
    second = make(world, ann, "job:read")
    revoked, expired = make(world, ann, "job:read"), make(world, ann, "job:read")
    call(world, ann, "POST", f"/api-keys/{revoked.id}/revoke", 204)
    with world.factory.begin() as session:
        session.get_one(ApiKey, expired.id).expires_at = soon(seconds=-1)
    make(world, bob, "job:read")
    world.http("POST", "/api-keys", 201, json=new("job:read"))

    for _ in range(2):  # also when they were disabled already
        shown = world.cli("disable-user", "--user-id", str(ann.id)).splitlines()
        assert shown[2] == "API keys this person made in this tenant that still work: 2"
        assert [line.split()[0] for line in shown[3:5]] == [
            str(first.id),
            str(second.id),
        ]
        assert shown[3].endswith("job:read  ci")
        assert "not revoked" in shown[5] and "revoke-api-key" in shown[6]
        assert len(shown) == 7
        assert first.secret[16:] not in "".join(shown)
    assert works(world, first) and works(world, second)
    assert "API keys" not in world.cli("enable-user", "--user-id", str(ann.id))


def test_a_key_made_just_before_the_disable_is_listed(world: World) -> None:
    admin = log_in_as(world, "admin")
    session_id = session_of(world, admin)
    with world.factory() as session:
        made = create_key(
            session,
            Actor("user", user_id=admin.id),
            tenant_id=world.tenant_id,
            name="n",
            scopes=["job:read"],
            expires_at=soon(days=1),
            session_id=session_id,
        )
        thread, results = _in_thread(
            lambda: world.cli("disable-user", "--user-id", str(admin.id))
        )
        _wait_for_blocked(world.engine, 1)
        assert results == []
        session.commit()
    thread.join(15)
    assert len(results) == 1 and str(made.key.id) in str(results[0])
    assert works(world, Key(made.key.id, made.secret))


# --------------------------------------------------------------------- the tenants


def test_a_person_does_not_reach_the_keys_of_another_tenant(world: World) -> None:
    other_tenant, secret, foreign = _add_tenant(world.factory, "other", "job:read")
    admin = log_in_as(world, "admin")
    for key_id in (foreign, uuid4()):
        path = f"/api-keys/{key_id}/revoke"
        refused(world, admin, path, 404, "API_KEY_NOT_FOUND")
    assert works(world, Key(foreign, secret))
    made = make(world, admin, "job:read")
    assert stored(world, made.id).tenant_id == world.tenant_id != other_tenant
