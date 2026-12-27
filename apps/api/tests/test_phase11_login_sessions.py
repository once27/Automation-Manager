# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slice 13d: what a person's session is, what ends it, and in which order."""

import asyncio
import re
from collections.abc import Callable
from datetime import timedelta
from typing import Annotated, Any
from uuid import uuid4

import pytest
from browserfleet_api import main
from browserfleet_api.auth import Principal, require_access
from browserfleet_api.db.models import Tenant, User, UserSession
from browserfleet_api.errors import APIError, api_error_handler
from browserfleet_api.login.access import Login
from browserfleet_api.login.sessions import delete_ended_sessions
from browserfleet_api.main import app
from browserfleet_api.scopes import ROLE_SCOPES
from database_support import migrated_engine  # noqa: F401  (fixture)
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from log_support import Lines, clean_logging, lines  # noqa: F401  (fixtures)
from login_provider_support import settings_for
from login_session_support import (
    IDLE,
    SESSION,
    ask,
    person,
    set_state,
    turn_login_on,
)
from sqlalchemy import Engine, delete, event, func, select, update
from test_phase11_access_rules import ANN, STAFF, _in_thread, enter, rule, sessions
from test_phase11_audit import (
    SLUG,
    World,
    _add_tenant,
    _wait_for_blocked,
    world,  # noqa: F401  (fixture)
)
from test_phase11_tenant_isolation import CASES

ENDED = (401, "INVALID_SESSION")


@pytest.fixture(autouse=True)
def login_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    turn_login_on(monkeypatch)


def token_of(token: str | None) -> str:
    assert token is not None, "the login was refused"
    return token


def tenants_with_a_session(world: World) -> list[str]:
    with world.factory() as session:
        return sorted(
            session.scalars(
                select(Tenant.slug).join(
                    UserSession, UserSession.tenant_id == Tenant.id
                )
            )
        )


def age(world: World, **changes: timedelta) -> None:
    """Move times of every session into the past, instead of waiting."""
    with world.factory.begin() as session:
        session.execute(
            update(UserSession).values(
                {name: func.now() - by for name, by in changes.items()}
            )
        )


# ----------------------------------------------------------------- what ends a session


def test_logout_ends_the_session_at_once(world: World, lines: Lines) -> None:
    rule(world, "group", STAFF, "viewer")
    first, second = token_of(person(world, STAFF)), token_of(person(world, STAFF))
    status, shown = ask(world, first)
    assert status == 200
    assert ask(world, first, "DELETE") == (204, None)
    assert ask(world, first) == ask(world, first, "DELETE") == ENDED
    assert ask(world, second)[0] == 200  # the other browser goes on

    [line] = [each for each in lines.all() if each.get("event") == "session.ended"]
    assert line["user_id"] == shown["user"]["id"]
    assert line["tenant_id"] == str(world.tenant_id)
    assert "request_id" in line


def _over(world: World) -> None:
    age(world, expires_at=timedelta(0))


def _idle(world: World) -> None:
    age(world, last_seen_at=IDLE)


def _disable(world: World) -> None:
    with world.factory() as session:
        user_id = session.scalars(select(User.id)).one()
    world.cli("disable-user", "--user-id", str(user_id))


def _disable_with_sql(world: World) -> None:
    with world.factory.begin() as session:
        session.execute(update(User).values(status="disabled"))


def _suspend_with_sql(world: World) -> None:
    with world.factory.begin() as session:
        session.execute(update(Tenant).values(status="suspended"))


def _remove_rule(world: World) -> None:
    rule_id = world.cli("list-access-rules").split()[0]
    world.cli("remove-access-rule", "--rule-id", rule_id)


@pytest.mark.parametrize(
    "end",
    [
        _over,
        _idle,
        _disable,
        _disable_with_sql,
        _suspend_with_sql,
        _remove_rule,
    ],
    ids=["over", "idle", "disabled", "disabled by SQL", "suspended by SQL", "no rule"],
)
def test_a_session_that_has_ended_opens_nothing(
    world: World, end: Callable[[World], None]
) -> None:
    """At the next request, and with one answer whatever the reason."""
    rule(world, "group", STAFF, "admin")
    token = token_of(person(world, STAFF))
    assert ask(world, token)[0] == 200
    end(world)
    for method, path in (
        ("GET", SESSION),
        ("DELETE", SESSION),
        ("GET", "/api/v1/jobs"),
    ):
        assert ask(world, token, method, path) == ENDED


def test_a_session_just_inside_its_limits_goes_on(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    token = token_of(person(world, STAFF))
    age(world, last_seen_at=IDLE - timedelta(minutes=1))
    assert ask(world, token)[0] == 200


def test_a_suspended_tenant_is_closed_to_people(world: World) -> None:
    """Its sessions end for good: the resume does not bring them back."""
    rule(world, "group", STAFF, "viewer")
    token = token_of(person(world, STAFF))
    with world.factory.begin() as under_way:
        # This login found the tenant open. Neither side waits for the other.
        assert enter(under_way, STAFF) is not None
        assert "Sessions ended: 1." in world.cli("suspend-tenant")
    assert ask(world, token) == ENDED
    assert person(world, STAFF, subject="bob") is None
    assert len(sessions(world)) == 1  # the late one, which opens nothing meanwhile

    assert "Sessions ended: 1." in world.cli("resume-tenant")
    assert sessions(world) == []
    token = token_of(person(world, STAFF))
    assert "is already active" in world.cli("resume-tenant")
    assert ask(world, token)[0] == 200


def test_a_resume_ends_the_sessions_of_a_suspension_by_sql(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    token = token_of(person(world, STAFF))
    _suspend_with_sql(world)
    world.cli("resume-tenant")
    assert ask(world, token) == ENDED


def test_a_busy_session_is_written_once_a_minute(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    token = token_of(person(world, STAFF))
    written: list[int] = []

    def count(*arguments: Any) -> None:
        cursor, statement = arguments[1], arguments[2]
        if statement.startswith("UPDATE user_sessions"):
            written.append(cursor.rowcount)

    event.listen(world.engine, "after_cursor_execute", count)
    try:
        assert ask(world, token)[0] == 200
        assert written == []  # it has just begun
        age(world, last_seen_at=timedelta(minutes=2))
        written.clear()
        with world.factory() as holder:
            holder.execute(select(UserSession.id).with_for_update())
            started = [_in_thread(lambda: ask(world, token)[0]) for _ in range(3)]
            _wait_for_blocked(world.engine, 3)
            holder.rollback()
        for thread, _ in started:
            thread.join(15)
        assert [results for _, results in started] == [[200]] * 3
        assert sorted(written) == [0, 0, 1]
        assert ask(world, token)[0] == 200
        assert len(written) == 3
    finally:
        event.remove(world.engine, "after_cursor_execute", count)


def test_a_session_that_ends_while_a_request_waits_lets_nobody_in(world: World) -> None:
    """The request has found the session, and waits for its row to write the time."""
    rule(world, "group", STAFF, "viewer")
    token = token_of(person(world, STAFF))
    age(world, last_seen_at=timedelta(minutes=2))
    with world.factory() as holder:
        holder.execute(delete(UserSession))
        # Not the session's own route: that one reads the session a second time.
        thread, results = _in_thread(lambda: ask(world, token, path="/api/v1/jobs"))
        _wait_for_blocked(world.engine, 1)
        assert results == []
        holder.commit()
    thread.join(15)
    assert results == [ENDED]


# -------------------------------------------------- a login ends what no longer fits


def test_a_lost_group_ends_the_other_sessions(world: World) -> None:
    for name in ("aa", "bb"):
        rule(world, "group", name, "viewer", _add_tenant(world.factory, name)[0])
    rule(world, "group", STAFF, "viewer")
    for name in ("aa", "bb"):
        assert person(world, "aa", "bb", STAFF, tenant=name)
    assert person(world, "aa", "bb", subject="bob", tenant="bb")
    # The same ID at another provider is another person.
    assert person(world, "bb", issuer="https://other.test")
    others = ["bb", "bb"]
    assert tenants_with_a_session(world) == sorted(["aa", "bb", *others])

    assert person(world, "aa", STAFF, tenant=SLUG)
    assert tenants_with_a_session(world) == sorted(["aa", SLUG, *others])

    # Also a login that is refused: here for the wish, then for want of any rule.
    assert person(world, STAFF, tenant="aa") is None
    assert tenants_with_a_session(world) == sorted([SLUG, *others])
    assert person(world) is None
    assert tenants_with_a_session(world) == others


def test_missing_groups_end_no_session(world: World) -> None:
    """The provider left them out, so nobody knows whether the person lost one."""
    rule(world, "group", STAFF, "viewer")
    other = _add_tenant(world.factory, "other")[0]
    rule(world, "subject", ANN, "viewer", other)
    token = token_of(person(world, STAFF, tenant=SLUG))
    assert person(world, groups_left_out=True, tenant=SLUG) is None
    assert ask(world, token)[0] == 200
    assert person(world, groups_left_out=True)  # the rule for the person still counts
    assert ask(world, token)[0] == 200
    assert tenants_with_a_session(world) == ["other", SLUG]


def test_a_login_deletes_the_persons_sessions_that_are_over(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    for changes in ({"expires_at": timedelta(0)}, {"last_seen_at": IDLE}):
        person(world, STAFF)
        person(world, STAFF, subject="bob")
        age(world, **changes)
        assert person(world, STAFF, groups_left_out=True)
        with world.factory.begin() as session:
            ann, bob = (
                session.scalars(
                    select(User.id).where(User.oidc_subject == subject)
                ).one()
                for subject in (ANN, "bob")
            )
        assert sorted(sessions(world)) == sorted([ann, bob])
        world.cli("disable-user", "--user-id", str(bob))
        world.cli("enable-user", "--user-id", str(bob))


def test_ended_sessions_of_people_who_never_return_are_deleted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("browserfleet_api.login.sessions.BATCH_SIZE", 2)
    other = _add_tenant(world.factory, "other")[0]
    for tenant in (world.tenant_id, other):
        rule(world, "group", STAFF, "viewer", tenant)

    def five() -> None:
        for name in ("a", "b", "c", "d"):
            assert person(world, STAFF, subject=name, tenant=SLUG)
        assert person(world, STAFF, subject="a", tenant="other")

    five()
    assert delete_ended_sessions(world.factory, IDLE) == 0
    age(world, last_seen_at=IDLE)
    # Login is off: only the end counts, not the hour without a request.
    assert delete_ended_sessions(world.factory, None) == 0
    assert delete_ended_sessions(world.factory, IDLE) == 5
    five()
    age(world, expires_at=timedelta(0))
    with world.factory() as holder:
        # Somebody holds one: it is left for the next pass, without waiting.
        holder.execute(select(UserSession.id).limit(1).with_for_update())
        assert delete_ended_sessions(world.factory, None) == 4
    assert delete_ended_sessions(world.factory, None) == 1
    assert sessions(world) == []


def test_a_session_used_during_a_clean_up_is_left_alone(world: World) -> None:
    """Its row looks idle to the clean-up until the request has committed."""
    rule(world, "group", STAFF, "viewer")
    token = token_of(person(world, STAFF))
    age(world, last_seen_at=IDLE)
    with world.factory() as request:
        request.execute(update(UserSession).values(last_seen_at=func.now()))
        assert delete_ended_sessions(world.factory, IDLE) == 0
        request.commit()
    assert delete_ended_sessions(world.factory, IDLE) == 0
    assert ask(world, token)[0] == 200


@pytest.mark.parametrize("login", [True, False])
def test_the_api_deletes_ended_sessions_while_it_runs(
    world: World,
    clean_logging: None,
    monkeypatch: pytest.MonkeyPatch,
    login: bool,
) -> None:
    """The real start of the API, with a broker that is down."""
    monkeypatch.setenv("BROWSERFLEET_RABBITMQ_URL", "amqp://u:p@127.0.0.1:1/")
    for name in ("BROWSERFLEET_ARTIFACT_ENDPOINT", "BROWSERFLEET_TRACES_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    settings = settings_for("http://127.0.0.1:9") if login else None
    monkeypatch.setattr(main, "load_login_settings", lambda: settings)
    monkeypatch.setattr(main, "get_database_url", lambda: "unused")

    def engine(_url: str) -> Engine:
        return world.engine

    monkeypatch.setattr(main, "create_engine", engine)
    monkeypatch.setattr(main, "_SESSION_CLEAN_UP_INTERVAL_SECONDS", 0.05)
    rule(world, "group", STAFF, "viewer")
    for subject in ("fresh", "idle", "over"):
        assert person(world, STAFF, subject=subject)

    def whose() -> set[str | None]:
        with world.factory() as session:
            return set(
                session.scalars(
                    select(User.oidc_subject).join(
                        UserSession, UserSession.user_id == User.id
                    )
                )
            )

    def change(subject: str, **values: Any) -> None:
        with world.factory.begin() as session:
            user = select(User.id).where(User.oidc_subject == subject).scalar_subquery()
            session.execute(
                update(UserSession).where(UserSession.user_id == user).values(values)
            )

    change("idle", last_seen_at=func.now() - IDLE)
    change("over", expires_at=func.now())

    async def run() -> None:
        async with main.lifespan(FastAPI()):
            async with asyncio.timeout(15):
                while "over" in await asyncio.to_thread(whose):
                    await asyncio.sleep(0.02)

    asyncio.run(run())
    # Without login nobody has said how long is idle, so only the end counts.
    assert whose() == ({"fresh"} if login else {"fresh", "idle"})


def test_two_logins_that_end_each_others_sessions_do_not_deadlock(world: World) -> None:
    """One statement for all tenants, by ID. Tenant by tenant, they wait in a circle."""
    one, two, home = (
        _add_tenant(world.factory, name)[0] for name in ("one", "two", "home")
    )
    for tenant in (one, two):
        rule(world, "group", "lost", "viewer", tenant)
    for tenant in (world.tenant_id, home):
        rule(world, "group", STAFF, "viewer", tenant)
    for name in ("one", "two"):
        assert person(world, "lost", tenant=name)
    low, middle, high = sorted(uuid4() for _ in range(3))
    with world.factory.begin() as session:
        found = {each.tenant_id: each for each in session.scalars(select(UserSession))}
        for number, (session_id, tenant) in enumerate(
            # The highest is stored first, and shares its tenant with the lowest.
            ((high, one), (middle, two), (low, one))
        ):
            session.add(
                UserSession(
                    id=session_id,
                    tenant_id=tenant,
                    user_id=found[tenant].user_id,
                    tenant_ids=[tenant],
                    token_hash=f"{number:064x}",
                    expires_at=found[tenant].expires_at,
                )
            )
            session.flush()
        for each in found.values():
            session.delete(each)

    def log_in(tenant: str) -> Login | None:
        with world.factory.begin() as session:
            return enter(session, STAFF, tenant=tenant)

    lock = select(UserSession.id).with_for_update(skip_locked=True)
    with world.factory() as holder:
        holder.execute(lock.where(UserSession.id == middle))
        started = [
            _in_thread(lambda name=name: log_in(name)) for name in (SLUG, "home")
        ]
        _wait_for_blocked(world.engine, 2)
        with world.factory() as probe:
            free = probe.scalars(lock).all()
        holder.rollback()
    for thread, _ in started:
        thread.join(15)
    assert free == [high]
    assert all(isinstance(results[0], Login) for _, results in started), started
    assert tenants_with_a_session(world) == sorted([SLUG, "home"])


# --------------------------------------------------------------- what a session shows


def test_only_tenants_open_to_the_person_now_are_offered(world: World) -> None:
    names = ["zz-last", "aa-first", "mm-suspended", "nn-disabled"]
    tenants = {name: _add_tenant(world.factory, name)[0] for name in names}
    _add_tenant(world.factory, "not-theirs")
    for tenant in (*tenants.values(), world.tenant_id):
        rule(world, "group", STAFF, "viewer", tenant)
    assert person(world, STAFF, tenant="nn-disabled")
    assert person(world, STAFF, subject="bob", tenant="aa-first")
    token = token_of(person(world, STAFF, tenant=SLUG))

    def offered() -> list[str]:
        return [each["slug"] for each in ask(world, token)[1]["other_tenants"]]

    assert offered() == sorted(names)
    with world.factory.begin() as session:
        session.get_one(Tenant, tenants["mm-suspended"]).status = "suspended"
        # Bob, who is disabled in another one, is somebody else.
        for subject, name in ((ANN, "nn-disabled"), ("bob", "aa-first")):
            session.execute(
                update(User)
                .where(User.oidc_subject == subject, User.tenant_id == tenants[name])
                .values(status="disabled")
            )
    assert offered() == ["aa-first", "zz-last"]


def test_the_role_is_read_at_each_request(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    token = token_of(person(world, STAFF))
    for role in ("viewer", "operator", "admin", "owner"):
        with world.factory.begin() as session:
            session.execute(update(User).values(role=role))
        shown = ask(world, token)[1]
        # Nobody has said what an owner may do, so it is nothing.
        scopes = {str(name): held for name, held in ROLE_SCOPES.items()}.get(role, ())
        assert (shown["role"], shown["scopes"]) == (role, sorted(scopes))


# --------------------------------------------------------------- which routes are open


def _url(route: str) -> tuple[str, str]:
    method, path = route.split(" ")
    return method, re.sub(r"{[^}]*}", lambda _: str(uuid4()), path)


def test_an_ended_session_opens_no_route(world: World) -> None:
    """Which role opens which route: ``test_phase11_people_routes.py``."""
    rule(world, "group", STAFF, "admin")
    token = token_of(person(world, STAFF))
    assert ask(world, token, "DELETE") == (204, None)
    wrong = {
        route: answer
        for route in CASES
        if (answer := ask(world, token, *_url(route))) != ENDED
    }
    assert wrong == {}


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_a_key_has_no_session(world: World, method: str) -> None:
    assert ask(world, world.key, method) == (403, "SESSION_REQUIRED")
    assert ask(world, None, method) == (401, "AUTHENTICATION_REQUIRED")
    near = f"bf_session_{'a' * 42}"
    for wrong in ("nothing", near, f"{near}aa", f"{near}."):
        assert ask(world, wrong, method) == (401, "INVALID_API_KEY")
    assert ask(world, f"{near}a", method) == ENDED


def test_without_an_issuer_no_session_counts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also one from the time when login was set up. Keys work as always."""
    rule(world, "group", STAFF, "admin")
    token = token_of(person(world, STAFF))
    set_state(monkeypatch, "login", None)
    for path in (SESSION, "/api/v1/jobs"):
        assert ask(world, token, path=path) == ENDED
    assert ask(world, world.key, path="/api/v1/jobs")[0] == 200


def test_a_route_can_be_opened_to_people(world: World) -> None:
    """``require_access`` takes both kinds of caller, and asks both for the scope."""
    small = FastAPI(exception_handlers={APIError: api_error_handler})
    small.state.session_factory = world.factory
    small.state.login = app.state.login

    @small.get("/")
    def who(  # pyright: ignore[reportUnusedFunction]
        caller: Annotated[Principal, Depends(require_access("job:write"))],
    ) -> list[str]:
        return [caller.actor.type, str(caller.tenant_id)]

    client = TestClient(small)

    def call(secret: str) -> tuple[int, Any]:
        answer = client.get("/", headers={"Authorization": f"Bearer {secret}"})
        body = answer.json()
        return answer.status_code, body if answer.is_success else body["error"]["code"]

    rule(world, "subject", ANN, "operator")
    rule(world, "subject", "bob", "viewer")
    tenant = str(world.tenant_id)
    assert call(world.key) == (200, ["api_key", tenant])
    assert call(token_of(person(world))) == (200, ["user", tenant])
    refused = (403, "INSUFFICIENT_SCOPE")
    assert call(token_of(person(world, subject="bob"))) == refused
