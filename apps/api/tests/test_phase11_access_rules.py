# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slice 13c: who may log in to a tenant, and people in the audit log."""

import hashlib
import inspect as python_inspect
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import Actor, cli_actor, record
from browserfleet_api.db.models import AccessRule, Tenant, User, UserSession
from browserfleet_api.login import access as access_module
from browserfleet_api.login.access import (
    Access,
    Login,
    RuleKind,
    _find_access,
    add_rule,
    end_sessions,
    log_in,
    remove_rule,
    set_user_enabled,
)
from browserfleet_api.scopes import Role
from database_support import (  # noqa: F401  (fixtures)
    ALEMBIC_INI,
    fresh_migrated_engine,
    migrated_engine,
)
from log_support import Lines, clean_logging, lines  # noqa: F401  (fixtures)
from sqlalchemy import Connection, Engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from test_phase11_audit import (
    MARK,
    SLUG,
    World,
    _add_tenant,
    _wait_for_blocked,
    world,  # noqa: F401  (fixture)
)

REVISION = "a2d9f4c7b581"
ISSUER = "https://login.example.test"
ANN = "ann-1"
STAFF = f"{MARK} staff"


def rule(
    world: World, kind: RuleKind, value: str, role: Role, tenant: UUID | None = None
) -> UUID:
    with world.factory.begin() as session:
        made, _ = add_rule(
            session,
            cli_actor(),
            tenant_id=tenant or world.tenant_id,
            kind=kind,
            value=value,
            role=role,
        )
        return made.id


def access(
    world: World, *groups: str, subject: str = ANN, issuer: str = ISSUER
) -> list[tuple[str, str]]:
    with world.factory.begin() as session:
        found = _find_access(session, issuer=issuer, subject=subject, groups=groups)
        return [(item.slug, item.role) for item in found]


def enter(
    session: Session,
    *groups: str,
    subject: str = ANN,
    email: str | None = None,
    tenant: str | None = None,
    token_hash: str | None = None,
    groups_left_out: bool = False,
) -> Login | None:
    return log_in(
        session,
        issuer=ISSUER,
        subject=subject,
        groups=groups,
        groups_left_out=groups_left_out,
        email=email,
        tenant_slug=tenant,
        token_hash=token_hash or hashlib.sha256(uuid4().bytes).hexdigest(),
        lifetime=timedelta(hours=8),
        idle=timedelta(hours=1),
        request_id=uuid4(),
    )


def login(world: World, *groups: str, **options: Any) -> UUID | None:
    """The person's ID in the tenant that they entered."""
    with world.factory.begin() as session:
        done = enter(session, *groups, **options)
        return None if done is None else done.user_id


def sessions(world: World) -> list[UUID]:
    """Whose sessions there are."""
    with world.factory() as session:
        return list(session.scalars(select(UserSession.user_id)))


# ------------------------------------------------------------------------- the rules


def test_nobody_gets_in_without_a_rule(world: World) -> None:
    assert access(world, STAFF) == []
    rule(world, "group", STAFF, "viewer")
    rule(world, "subject", ANN, "viewer")
    # Compared exactly, and a group never passes for a person or the other way round.
    assert access(world, STAFF.upper(), f" {STAFF}", ANN, subject="bob") == []
    assert access(world, subject=STAFF) == []
    assert access(world, subject=ANN.upper()) == []
    assert login(world, subject="bob") is None
    with world.factory() as session:
        assert session.scalars(select(User)).all() == []


def test_the_highest_role_wins_in_each_tenant(world: World) -> None:
    other, _, _ = _add_tenant(world.factory, "another")
    rule(world, "group", "a", "viewer")
    rule(world, "group", "b", "admin")
    rule(world, "subject", ANN, "operator")
    rule(world, "group", "b", "viewer", other)
    assert access(world) == [(SLUG, "operator")]
    assert access(world, "a", subject="bob") == [(SLUG, "viewer")]
    assert access(world, "a", "b", "unknown") == [
        ("another", "viewer"),
        (SLUG, "admin"),
    ]


def test_the_tenant_used_last_comes_first(world: World) -> None:
    names = ["aa", "bb"]
    tenants = [_add_tenant(world.factory, name)[0] for name in names]
    for tenant in (*tenants, world.tenant_id):
        rule(world, "group", STAFF, "viewer", tenant)
    assert [slug for slug, _ in access(world, STAFF)] == ["aa", "bb", SLUG]
    login(world, STAFF, tenant=SLUG)
    login(world, STAFF, tenant="bb")
    assert [slug for slug, _ in access(world, STAFF)] == ["bb", SLUG, "aa"]
    # Somebody else's logins, or the same ID at another provider, do not count.
    assert access(world, STAFF, subject="bob")[0][0] == "aa"
    assert access(world, STAFF, issuer="https://other.test")[0][0] == "aa"

    # A login says where it went, and where else the person may go.
    with world.factory.begin() as session:
        for asked, entered in ((None, "bb"), ("aa", "aa"), (None, "aa")):
            done = enter(session, STAFF, tenant=asked)
            assert done is not None and done.entered.slug == entered
            assert done.entered in done.tenants
            assert {item.slug for item in done.tenants} == {"aa", "bb", SLUG}

    # A tenant that is not theirs is refused, not swapped for one that is.
    _add_tenant(world.factory, "not-theirs")
    before = len(sessions(world)), len(world.rows())
    for asked in ("not-theirs", "unknown", ""):
        assert login(world, STAFF, tenant=asked) is None
    assert (len(sessions(world)), len(world.rows())) == before


def test_a_suspended_tenant_is_left_out(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    with world.factory.begin() as session:
        session.get_one(Tenant, world.tenant_id).status = "suspended"
    assert access(world, STAFF) == []


def test_a_rule_is_refused_by_the_database_too(world: World) -> None:
    good = {"kind": "group", "value": "x", "role": "viewer"}
    for bad, name in (
        ({"role": "owner"}, "ck_access_rules_role"),
        ({"kind": "email"}, "ck_access_rules_kind"),
        ({"value": ""}, "ck_access_rules_value"),
    ):
        with (
            pytest.raises(IntegrityError, match=name),
            world.factory.begin() as session,
        ):
            session.add(AccessRule(tenant_id=world.tenant_id, **{**good, **bad}))


# -------------------------------------------------------------------------- a login


def test_a_login_makes_the_person_once_and_names_them(
    world: World, lines: Lines
) -> None:
    rule_id = rule(world, "group", STAFF, "viewer")
    user_id = login(world, STAFF, email=f"{MARK}@example.test")
    assert user_id is not None
    assert login(world, STAFF, email=None) == user_id
    with world.factory.begin() as session:
        remove_rule(session, cli_actor(), tenant_id=world.tenant_id, rule_id=rule_id)
    rule(world, "group", STAFF, "admin")
    assert login(world, STAFF, email="new@example.test") == user_id

    with world.factory() as session:
        [user] = session.scalars(select(User))
        assert (user.role, user.email) == ("admin", "new@example.test")
        assert user.last_login_at is not None
    rows = [row for row in world.rows() if row.actor_type == "user"]
    assert [(row.action, row.metadata_json) for row in rows] == [
        ("user.created", {"role": "viewer", "read_traces": False}),
        ("user.signed_in", {}),
        ("user.signed_in", {}),
        ("user.role_changed", {"old_role": "viewer", "new_role": "admin"}),
        ("user.signed_in", {}),
    ]
    for row in rows:
        assert (row.target_type, row.target_id, row.actor_user_id) == (
            "user", user_id, user_id,
        )  # fmt: skip
        assert row.request_id is not None
        assert row.actor_label is None and row.actor_api_key_id is None
    for hidden in (MARK, "example.test", ANN):
        assert hidden not in lines.text
        assert hidden not in str([row.metadata_json for row in world.rows()])


def test_only_one_function_lets_somebody_in() -> None:
    """Its parts trust what they are given, so nobody else may call them."""
    public = {
        name: python_inspect.signature(function)
        for name, function in vars(access_module).items()
        if python_inspect.isfunction(function)
        and function.__module__ == access_module.__name__
        and not name.startswith("_")
    }
    assert set(public) == {
        "check_rule_value", "log_in", "list_rules", "add_rule", "remove_rule",
        "list_users", "set_user_enabled", "end_sessions",
    }  # fmt: skip
    for name, signature in public.items():
        # An answer of another transaction, or for somebody else, cannot be handed in.
        kinds = [each.annotation for each in signature.parameters.values()]
        assert Access not in kinds and Login not in kinds, name


def test_a_login_stores_its_session_in_the_same_transaction(
    world: World, lines: Lines
) -> None:
    rule_id = rule(world, "group", STAFF, "admin")
    before = len(world.rows())
    token_hash = hashlib.sha256(b"token").hexdigest()
    with world.factory() as session:
        assert enter(session, STAFF, token_hash=token_hash) is not None
        session.rollback()
    assert sessions(world) == [] and len(world.rows()) == before
    assert "user.signed_in" not in lines.text
    with world.factory.begin() as session:
        assert session.scalars(select(User)).all() == []
        done = enter(session, STAFF, token_hash=token_hash)
        assert done is not None and done.entered.role == "admin"
    with world.factory() as session:
        [stored] = session.scalars(select(UserSession))
        assert (stored.id, stored.user_id, stored.tenant_id, stored.token_hash) == (
            done.session_id, done.user_id, world.tenant_id, token_hash,
        )  # fmt: skip
        assert stored.expires_at == done.expires_at
        assert stored.expires_at - stored.last_seen_at == timedelta(hours=8)
        assert stored.last_seen_at >= stored.created_at
    # Nothing is left to be stored later, so the removal finds all there is.
    with world.factory.begin() as session:
        ids = {"tenant_id": world.tenant_id, "rule_id": rule_id}
        assert remove_rule(session, cli_actor(), **ids) == 1
    assert sessions(world) == []


def test_a_session_keeps_the_tenants_that_were_open_at_its_login(world: World) -> None:
    """For offering a switch: a first login by group already knows them all."""
    second, disabled, suspended = (
        _add_tenant(world.factory, name)[0] for name in ("zz-2", "zz-3", "zz-4")
    )
    _add_tenant(world.factory, "zz-no-rule")
    for tenant in (disabled, suspended):
        rule(world, "group", STAFF, "viewer", tenant)
    assert login(world, STAFF, tenant="zz-4") is not None
    ann = login(world, STAFF, tenant="zz-3")
    assert ann is not None
    with world.factory.begin() as session:
        session.get_one(Tenant, suspended).status = "suspended"
        ids = {"tenant_id": disabled, "user_id": ann}
        set_user_enabled(session, cli_actor(), **ids, enabled=False)
    rule(world, "group", STAFF, "viewer")
    rule(world, "group", STAFF, "admin", second)

    # Ann and Bob both enter these two for the first time.
    for subject in (ANN, "bob"):
        with world.factory.begin() as session:
            done = enter(session, STAFF, subject=subject, tenant=SLUG)
            assert done is not None
        with world.factory() as session:
            stored = session.get_one(UserSession, done.session_id).tenant_ids
        # Bob is not disabled anywhere; the suspended tenant is closed to him too.
        expected = [world.tenant_id, second] + ([disabled] if subject == "bob" else [])
        assert sorted(stored) == sorted(expected)


def test_a_session_names_its_own_tenant_among_them(world: World) -> None:
    other, _, _ = _add_tenant(world.factory, "other")
    rule(world, "group", STAFF, "viewer")
    user_id = login(world, STAFF)
    for wrong in ([], [other]):
        with (
            pytest.raises(IntegrityError, match="ck_user_sessions_tenant_ids"),
            world.factory.begin() as session,
        ):
            session.add(
                UserSession(
                    tenant_id=world.tenant_id,
                    user_id=user_id,
                    tenant_ids=wrong,
                    token_hash="0" * 64,
                    expires_at=datetime.now(UTC),
                )
            )


def test_an_earlier_login_opens_nothing_after_its_rule_is_gone(world: World) -> None:
    rule_id = rule(world, "subject", ANN, "admin")
    assert login(world, subject="mallory") is None
    user_id = login(world)
    assert user_id is not None and login(world, subject="mallory") is None
    with world.factory.begin() as session:
        remove_rule(session, cli_actor(), tenant_id=world.tenant_id, rule_id=rule_id)
    before = len(world.rows())
    assert login(world) is None and login(world, tenant=SLUG) is None
    assert sessions(world) == [] and len(world.rows()) == before
    with world.factory() as session:
        assert session.scalars(select(User.oidc_subject)).all() == [ANN]


@pytest.mark.parametrize("wrong", [f"bf_session_{'a' * 43}", "A" * 64, "a" * 63, ""])
def test_a_login_takes_no_token(world: World, wrong: str) -> None:
    rule(world, "group", STAFF, "viewer")
    with (
        pytest.raises(ValueError, match="SHA-256") as error,
        world.factory.begin() as session,
    ):
        log_in(
            session,
            issuer=ISSUER,
            subject=ANN,
            groups=[STAFF],
            groups_left_out=False,
            email=None,
            tenant_slug=None,
            token_hash=wrong,
            lifetime=timedelta(hours=8),
            idle=timedelta(hours=1),
            request_id=uuid4(),
        )
    assert not wrong or wrong not in str(error.value)
    assert sessions(world) == []


def test_an_address_never_decides_who_somebody_is(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    ann = login(world, STAFF, email="a@example.test")
    successor = login(world, STAFF, subject="bob", email="A@example.test")
    assert None not in (ann, successor) and ann != successor


def test_a_disabled_person_stays_out_of_that_tenant_only(world: World) -> None:
    other, _, _ = _add_tenant(world.factory, "zz-other")
    rule(world, "group", STAFF, "viewer")
    rule(world, "group", STAFF, "viewer", other)
    ann, bob = login(world, STAFF), login(world, STAFF, subject="bob")
    elsewhere_id = login(world, STAFF, tenant="zz-other")
    assert ann is not None and bob is not None and elsewhere_id is not None

    shown = world.cli("disable-user", "--user-id", str(ann))
    assert shown == (
        f"User {ann} disabled\nSessions ended: 1 (in this tenant only)\n"
        "API keys this person made in this tenant that still work: none\n"
    )
    assert sorted(sessions(world), key=str) == sorted([bob, elsewhere_id], key=str)
    assert access(world, STAFF) == [("zz-other", "viewer")]
    # Asking for it by name does not help.
    assert login(world, STAFF, tenant=SLUG) is None
    assert login(world, STAFF) == elsewhere_id
    before = len(world.rows())
    assert "was already disabled" in world.cli("disable-user", "--user-id", str(ann))
    assert len(world.rows()) == before

    assert world.cli("enable-user", "--user-id", str(ann)) == f"User {ann} enabled\n"
    assert access(world, STAFF) == [("zz-other", "viewer"), (SLUG, "viewer")]


def test_a_role_that_only_sql_can_give_is_replaced(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    user_id = login(world, STAFF)
    with world.factory.begin() as session:
        session.get_one(User, user_id).role = "owner"
    login(world, STAFF)
    [row] = [row for row in world.rows() if row.action == "user.role_changed"]
    assert row.metadata_json == {"old_role": "owner", "new_role": "viewer"}


# --------------------------------------------------------- two things at the same time


def _in_thread(work: Callable[[], object]) -> tuple[threading.Thread, list[object]]:
    results: list[object] = []

    def run() -> None:
        try:
            results.append(work())
        except Exception as error:  # noqa: BLE001  (the test looks at it)
            results.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, results


def test_two_first_logins_make_one_user(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    with world.factory.begin() as first:
        done = enter(first, STAFF)
        assert done is not None
        user_id = done.user_id
        thread, results = _in_thread(lambda: login(world, STAFF))
        _wait_for_blocked(world.engine, 1)
        assert results == []
    thread.join(15)
    assert results == [user_id]
    assert sessions(world) == [user_id, user_id]
    assert [row.action for row in world.rows() if row.actor_type == "user"] == [
        "user.created", "user.signed_in", "user.signed_in",
    ]  # fmt: skip


def test_a_rule_removed_during_a_login_leaves_no_session(world: World) -> None:
    rule_id = rule(world, "group", STAFF, "viewer")
    with world.factory.begin() as first:
        assert enter(first, STAFF) is not None
        thread, results = _in_thread(
            lambda: world.cli("remove-access-rule", "--rule-id", str(rule_id))
        )
        _wait_for_blocked(world.engine, 1)
        assert results == []
    thread.join(15)
    assert len(results) == 1 and "Sessions ended: 1 " in str(results[0])
    assert sessions(world) == [] and access(world, STAFF) == []


def test_a_login_during_the_removal_of_its_rule_is_refused(world: World) -> None:
    rule_id = rule(world, "group", STAFF, "viewer")
    with world.factory.begin() as first:
        remove_rule(first, cli_actor(), tenant_id=world.tenant_id, rule_id=rule_id)
        thread, results = _in_thread(lambda: login(world, STAFF))
        _wait_for_blocked(world.engine, 1)
    thread.join(15)
    assert results == [None] and sessions(world) == []


def test_a_person_disabled_during_a_login_has_no_session(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    user_id = login(world, STAFF)
    with world.factory.begin() as first:
        assert enter(first, STAFF) is not None
        thread, results = _in_thread(
            lambda: world.cli("disable-user", "--user-id", str(user_id))
        )
        _wait_for_blocked(world.engine, 1)
    thread.join(15)
    assert "Sessions ended: 2 " in str(results[0])
    assert sessions(world) == []


def test_a_login_while_the_person_is_being_disabled_is_refused(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    user_id = login(world, STAFF)
    assert user_id is not None
    with world.factory.begin() as first:
        set_user_enabled(
            first,
            cli_actor(),
            tenant_id=world.tenant_id,
            user_id=user_id,
            enabled=False,
        )
        # It finds the tenant still open, and only then waits for the person.
        thread, results = _in_thread(lambda: login(world, STAFF))
        _wait_for_blocked(world.engine, 1)
    thread.join(15)
    assert results == [None] and sessions(world) == []


def test_sessions_are_locked_in_the_order_of_their_ids(world: World) -> None:
    """So two commands that end the same sessions do not wait in a circle."""
    rule(world, "group", STAFF, "viewer")
    user_id = login(world, STAFF)
    low, middle, high = sorted(uuid4() for _ in range(3))
    with world.factory.begin() as session:
        assert end_sessions(session, tenant_id=world.tenant_id) == 1
        # The highest is stored first, so that without an order it is locked first.
        for number, session_id in enumerate((high, middle, low)):
            session.add(
                UserSession(
                    id=session_id,
                    tenant_id=world.tenant_id,
                    user_id=user_id,
                    tenant_ids=[world.tenant_id],
                    token_hash=f"{number:064x}",
                    expires_at=datetime.now(UTC),
                )
            )
            session.flush()

    def end() -> int:
        with world.factory.begin() as session:
            return end_sessions(session, tenant_id=world.tenant_id)

    lock = select(UserSession.id).with_for_update(skip_locked=True)
    with world.factory() as holder:
        holder.execute(lock.where(UserSession.id == middle))
        thread, results = _in_thread(end)
        _wait_for_blocked(world.engine, 1)
        with world.factory() as probe:
            free = probe.scalars(lock).all()
        holder.rollback()
    thread.join(15)
    assert free == [high] and results == [3]


# -------------------------------------------------------------------------- commands


def test_rules_from_the_command_line(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "nobody can log in" in world.cli("list-access-rules")
    assert world.cli("list-users") == "nobody has logged in to this tenant\n"
    add = ("add-access-rule", "--group", "Büro 1", "--role")
    made = world.cli(*add, "viewer")
    again = world.cli(*add, "viewer")
    rule_id = made.split()[2]
    assert again == f"Access rule {rule_id} already says this; nothing changed\n"
    world.cli(*add, "admin", code=1)
    error = capsys.readouterr().err
    assert rule_id in error and "role viewer" in error and "ro 1" not in error
    world.cli("add-access-rule", "--subject", ANN, "--role", "admin")
    first, second = world.cli("list-access-rules").splitlines()
    assert first.startswith(f"{rule_id}  viewer  created ")
    assert first.endswith("  group B\\xfcro 1") and second.endswith(f"  subject {ANN}")
    assert [row.action for row in world.rows()] == ["access_rule.created"] * 2

    user_id = login(world, "Büro 1", email="ann@example.test")
    [line] = world.cli("list-users").splitlines()
    assert line.startswith(f"{user_id}  active  admin  last login 2")
    assert line.endswith(f"  subject {ANN}  email ann@example.test")
    # Everybody is logged out, also who had another rule.
    assert "Sessions ended: 1 " in world.cli("remove-access-rule", "--rule-id", rule_id)
    assert sessions(world) == [] and access(world) == [(SLUG, "admin")]
    world.cli("remove-access-rule", "--rule-id", rule_id, code=1)
    assert "not found in this tenant" in capsys.readouterr().err


@pytest.mark.parametrize(
    "arguments",
    [
        ("--role", "viewer"),
        ("--group", "a", "--subject", "b", "--role", "viewer"),
        ("--group", "a", "--role", "owner"),
        ("--group", "a"),
        ("--group", "", "--role", "viewer"),
        ("--group", " a", "--role", "viewer"),
        ("--group", "a\x00b", "--role", "viewer"),
        ("--group", "a" * 256, "--role", "viewer"),
        ("--subject", "zoë", "--role", "viewer"),
    ],
)
def test_a_rule_that_could_never_match_is_refused(
    world: World, arguments: tuple[str, ...]
) -> None:
    with pytest.raises(SystemExit):
        world.cli("add-access-rule", *arguments)


def test_commands_do_not_reach_another_tenant(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    other, _, _ = _add_tenant(world.factory, "other")
    foreign = rule(world, "group", STAFF, "viewer", other)
    user_id = login(world, STAFF)
    for name, option, target in (
        ("remove-access-rule", "--rule-id", foreign),
        ("disable-user", "--user-id", user_id),
        ("enable-user", "--user-id", user_id),
    ):
        world.cli(name, option, str(target), code=1)
        assert "not found in this tenant" in capsys.readouterr().err
    assert "nobody can log in" in world.cli("list-access-rules")
    assert "nobody has" in world.cli("list-users")
    # A rule removed here ends no session there.
    mine = rule(world, "group", "mine", "viewer")
    world.cli("remove-access-rule", "--rule-id", str(mine))
    assert sessions(world) == [user_id]
    with world.factory.begin() as session:
        assert end_sessions(session, tenant_id=world.tenant_id, user_id=user_id) == 0


def test_the_commands_work_for_a_suspended_tenant(world: World) -> None:
    rule_id = rule(world, "group", STAFF, "viewer")
    user_id = login(world, STAFF)
    with world.factory.begin() as session:
        session.get_one(Tenant, world.tenant_id).status = "suspended"
    world.cli("disable-user", "--user-id", str(user_id))
    world.cli("remove-access-rule", "--rule-id", str(rule_id))
    world.cli("add-access-rule", "--group", STAFF, "--role", "viewer")
    assert STAFF in world.cli("list-access-rules")


# ----------------------------------------------------------------- the tenant's border


def test_rows_of_a_person_stay_in_their_tenant(world: World) -> None:
    other, _, _ = _add_tenant(world.factory, "other")
    rule(world, "group", STAFF, "viewer")
    user_id = login(world, STAFF)
    assert user_id is not None
    with (
        pytest.raises(IntegrityError, match="fk_user_sessions_tenant_user"),
        world.factory.begin() as session,
    ):
        session.add(
            UserSession(
                tenant_id=other,
                user_id=user_id,
                tenant_ids=[other],
                token_hash="0" * 64,
                expires_at=datetime.now(UTC),
            )
        )
        session.flush()
    with (
        pytest.raises(IntegrityError, match="audit_logs"),
        world.factory.begin() as session,
    ):
        record(
            session,
            Actor("user", user_id=user_id),
            tenant_id=other,
            action=Action.USER_SIGNED_IN,
            target_id=user_id,
        )


def test_a_token_itself_cannot_be_stored(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    user_id = login(world, STAFF)
    with (
        pytest.raises(IntegrityError, match="ck_user_sessions_token_hash"),
        world.factory.begin() as session,
    ):
        session.add(
            UserSession(
                tenant_id=world.tenant_id,
                user_id=user_id,
                tenant_ids=[world.tenant_id],
                token_hash=f"bf_session_{'a' * 43}",
                expires_at=datetime.now(UTC),
            )
        )
        session.flush()


# ----------------------------------------------------------------------- the audit log


def test_a_person_is_named_in_the_audit_log(world: World) -> None:
    rule(world, "group", STAFF, "viewer")
    user_id, bob = login(world, STAFF), login(world, STAFF, subject="bob")
    query = f"/audit-logs?action=user.signed_in&target_type=user&target_id={user_id}"
    answer = world.http("GET", query, 200)
    [item] = answer.json()["items"]
    assert item["actor"] == {"type": "user", "user_id": str(user_id)}
    assert (item["target_type"], item["details"]) == ("user", {})

    shown = world.cli("list-audit-log", "--actor-user", str(bob)).splitlines()
    assert [line.split("  ")[1] for line in shown] == ["user.signed_in", "user.created"]
    assert all(f"  by user {bob}  " in line for line in shown)
    with pytest.raises(SystemExit):
        world.cli("list-audit-log", "--actor-user", str(bob), "--actor-key", str(bob))


@pytest.mark.parametrize(
    "make",
    [lambda: Actor("user"), lambda: Actor("cli", user_id=uuid4())],
    ids=["a person without an ID", "an ID that is no person's"],
)
def test_only_a_person_has_a_user_id(make: Callable[[], Actor]) -> None:
    with pytest.raises(ValueError, match="user ID"):
        make()


# ---------------------------------------------------------------------- the migration


def _columns(connection: Connection) -> dict[str, bool]:
    """The columns of ``users``, and whether each may be null."""
    inspector = inspect(connection)
    inspector.clear_cache()
    found = {c["name"]: bool(c["nullable"]) for c in inspector.get_columns("users")}
    connection.commit()
    return found


def test_the_migration_keeps_users_and_refuses_a_lossy_way_back(
    fresh_migrated_engine: Engine,
) -> None:
    new = {"oidc_issuer", "oidc_subject", "last_login_at"}
    tenant, ann, bob = uuid4(), uuid4(), uuid4()
    with fresh_migrated_engine.connect() as connection:

        def run(statement: str, **values: object) -> None:
            connection.execute(text(statement), values)
            connection.commit()

        def users() -> list[Any]:
            found = connection.execute(
                text("SELECT id, email, role, status FROM users ORDER BY email")
            ).all()
            connection.commit()
            return list(found)

        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
        connection.commit()
        config = Config(str(ALEMBIC_INI))
        config.attributes.update(connection=connection, version_table_schema=schema)
        scripts = ScriptDirectory.from_config(config)
        assert len(scripts.get_heads()) == 1
        revision = scripts.get_revision(REVISION)
        assert revision is not None and isinstance(revision.down_revision, str)

        command.downgrade(config, revision.down_revision)
        connection.commit()
        assert not new & _columns(connection).keys()
        assert _columns(connection)["email"] is False
        # Only this schema: ``public`` is on the search path and may be migrated.
        assert not {"access_rules", "user_sessions"} & set(
            inspect(connection).get_table_names(schema=schema)
        )
        connection.commit()
        run("INSERT INTO tenants (id, name, slug) VALUES (:id, 'T', 't')", id=tenant)
        add = (
            "INSERT INTO users (id, tenant_id, email, role) "
            "VALUES (:id, :tenant, :email, 'owner')"
        )
        run(add, id=ann, tenant=tenant, email="ann@example.test")
        with pytest.raises(IntegrityError, match="uq_users_tenant_email_lower"):
            run(add, id=bob, tenant=tenant, email="ANN@example.test")
        connection.rollback()

        kept = [(ann, "ann@example.test", "owner", "active")]
        command.upgrade(config, "head")
        command.check(config)
        connection.commit()
        assert new <= _columns(connection).keys() and _columns(connection)["email"]
        assert users() == kept
        with pytest.raises(IntegrityError, match="ck_users_oidc_identity"):
            run("UPDATE users SET oidc_subject = 's'")
        connection.rollback()

        for email in ("ANN@example.test", None):
            run(add, id=bob, tenant=tenant, email=email)
            with pytest.raises(RuntimeError, match=r"1 (user|address)\("):
                command.downgrade(config, revision.down_revision)
            connection.rollback()
            assert new <= _columns(connection).keys()  # nothing was undone
            run("DELETE FROM users WHERE id = :id", id=bob)
        command.downgrade(config, revision.down_revision)
        connection.commit()
        assert users() == kept
        command.upgrade(config, "head")
        connection.commit()
