"""Who may log in to which tenant, and as what (ADR-0017).

A rule gives everybody in a group of the provider, or one person, a role in a tenant,
and if it says so the right to read traces, which no role has. Of several rules that fit,
the highest role counts, and one that gives traces is enough. Without a rule there is no
access. A person is found again by the provider's address and their fixed ID there
(``issuer`` and ``subject``), never by the email address.

Every function works in the caller's transaction, records its change there and never
commits. ``log_in`` is the only way in. It holds the rules it used and the person until
the login has committed, and stores the session in that same transaction. So a change
that ends the login (``remove_rule``, ``set_user_enabled``) either comes first, or waits
and then finds the session.

Locks are taken in one order: rules, person, sessions, then API keys; within rules,
sessions and keys by ID. The keys are those a person changes (``api_keys/service.py``).
Suspending a tenant (``tenants.py``) changes the tenant's row and then takes its
sessions; a login never waits for that row. A logout and the time of the last request
take one session and nothing else.
"""

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import ColumnElement, and_, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import Actor, record
from browserfleet_api.db.models import AccessRule, Tenant, User, UserSession
from browserfleet_api.jobs.service import database_clock
from browserfleet_api.scopes import Role
from browserfleet_api.workers.pools import check_name

RuleKind = Literal["group", "subject"]

MAX_RULE_VALUE = 255  # also the longest ``sub`` a provider may send

# Of several rules that fit, the last of these wins. A role that is missing here cannot
# be given by a rule either (ck_access_rules_role).
_RANK: tuple[Role, ...] = ("viewer", "operator", "admin")

_SHA256 = re.compile("[0-9a-f]{64}")


class AccessError(ValueError):
    """A refused change to rules or users. No message holds a submitted value."""


@dataclass(frozen=True, slots=True)
class Access:
    """A tenant that a person may enter now, and as what."""

    tenant_id: UUID
    slug: str
    name: str
    role: Role
    read_traces: bool
    last_login_at: datetime | None  # before the login that found this


@dataclass(frozen=True, slots=True)
class Login:
    """A session that was just stored."""

    session_id: UUID
    user_id: UUID  # another one in each tenant
    expires_at: datetime
    entered: Access
    tenants: tuple[Access, ...]  # all that the person may enter, ``entered`` too


def check_rule_value(kind: RuleKind, value: str) -> str:
    """Refuse text that no provider's answer could ever match."""
    check_name(value, MAX_RULE_VALUE)
    if kind == "subject" and not value.isascii():
        raise ValueError("must be plain ASCII text")
    return value


# ------------------------------------------------------------------------- a login


def log_in(
    session: Session,
    *,
    issuer: str,
    subject: str,
    groups: Collection[str],
    groups_left_out: bool,
    email: str | None,
    tenant_slug: str | None,
    token_hash: str,
    lifetime: timedelta,
    idle: timedelta,
    request_id: UUID,
) -> Login | None:
    """Let a person in to one tenant and store their session, or null: no access.

    The person is as the provider's checked answer describes them. They enter
    ``tenant_slug``, and never another tenant when that one is not open to them. Without
    it they enter the one they used last, else the first by slug: look at ``entered``.
    Null does not say why.

    Commit also after null: the login has ended the person's sessions in tenants that
    the rules no longer open to them. Not when ``groups_left_out``, because then nobody
    knows which groups they are in. Sessions that are over, or unused for ``idle``, are
    deleted in any case.

    ``token_hash`` is the SHA-256 of the session's token in hex, never the token. Give
    the token out only after the commit.
    """
    if not _SHA256.fullmatch(token_hash):
        raise ValueError("the hash of the token must be a SHA-256 in lower-case hex")
    tenants = _find_access(session, issuer=issuer, subject=subject, groups=groups)
    asked = (access for access in tenants if tenant_slug in (None, access.slug))
    entered = next(asked, None)
    user = None
    if entered is not None:
        user = _admit(
            session,
            entered,
            issuer=issuer,
            subject=subject,
            email=email,
            request_id=request_id,
        )
    _end_stale_sessions(
        session,
        issuer=issuer,
        subject=subject,
        fitting=None if groups_left_out else [access.tenant_id for access in tenants],
        idle=idle,
    )
    if entered is None or user is None:
        return None
    now = database_clock(session)  # after the waits for the locks
    stored = UserSession(
        tenant_id=entered.tenant_id,
        user_id=user.id,
        tenant_ids=[access.tenant_id for access in tenants],
        token_hash=token_hash,
        expires_at=now + lifetime,
        last_seen_at=now,
    )
    session.add(stored)
    session.flush()
    return Login(stored.id, user.id, now + lifetime, entered, tuple(tenants))


def _find_access(
    session: Session, *, issuer: str, subject: str, groups: Collection[str]
) -> list[Access]:
    """The active tenants whose rules let this person in: the last one used first.

    Empty means no access. The only query that looks across tenants: a login has none
    yet. A tenant where the person is disabled is left out. The rules that fit stay as
    they are until the caller's transaction ends.
    """
    rows = session.execute(
        select(
            AccessRule.tenant_id,
            AccessRule.role,
            AccessRule.read_traces,
            Tenant.slug,
            Tenant.name,
            User.last_login_at,
        )
        .join(Tenant, Tenant.id == AccessRule.tenant_id)
        .outerjoin(
            User,
            and_(
                User.tenant_id == AccessRule.tenant_id,
                User.oidc_issuer == issuer,
                User.oidc_subject == subject,
            ),
        )
        .where(
            Tenant.status == "active",
            or_(User.id.is_(None), User.status == "active"),
            or_(
                and_(AccessRule.kind == "group", AccessRule.value.in_(list(groups))),
                and_(AccessRule.kind == "subject", AccessRule.value == subject),
            ),
        )
        .order_by(AccessRule.id)
        # KEY SHARE: only the removal of a rule waits, and it is waited for.
        .with_for_update(read=True, key_share=True, of=AccessRule)
    ).all()
    found: dict[UUID, Access] = {}
    for tenant_id, role, read_traces, slug, name, last_login_at in rows:
        known = found.get(tenant_id) or Access(
            tenant_id, slug, name, role, read_traces, last_login_at
        )
        found[tenant_id] = replace(
            known,
            role=max(known.role, role, key=_RANK.index),
            read_traces=known.read_traces or read_traces,
        )
    by_slug = sorted(found.values(), key=lambda access: access.slug)
    return sorted(
        by_slug,
        key=lambda access: (
            -access.last_login_at.timestamp() if access.last_login_at else 0.0
        ),
    )


def _admit(
    session: Session,
    access: Access,
    *,
    issuer: str,
    subject: str,
    email: str | None,
    request_id: UUID,
) -> User | None:
    """Record that the person enters this tenant; null if they are disabled there.

    ``access`` comes from ``_find_access`` for the same person in the same transaction:
    this does not look at the rules again. The row of the person is made at the first
    login, and gets the role and the trace right of the rules at each. It is locked
    until the transaction ends.
    """
    created = session.scalar(
        insert(User)
        .values(
            tenant_id=access.tenant_id,
            oidc_issuer=issuer,
            oidc_subject=subject,
            role=access.role,
            read_traces=access.read_traces,
        )
        .on_conflict_do_nothing(constraint="uq_users_tenant_oidc_identity")
        .returning(User.id)
    )
    # Another first login of the same person may have made the row just now.
    user = session.scalars(
        select(User)
        .where(
            User.tenant_id == access.tenant_id,
            User.oidc_issuer == issuer,
            User.oidc_subject == subject,
        )
        # NO KEY UPDATE: rows that only name the person do not wait.
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).one()
    if user.status != "active":
        return None
    actor = Actor("user", user_id=user.id, request_id=request_id)
    old_role, old_traces = user.role, user.read_traces
    user.role = access.role
    user.read_traces = access.read_traces
    user.email = email
    user.last_login_at = func.clock_timestamp()
    if created is not None:
        record(
            session,
            actor,
            tenant_id=access.tenant_id,
            action=Action.USER_CREATED,
            target_id=user.id,
            role=access.role,
            read_traces=access.read_traces,
        )
    if created is None and old_role != access.role:
        record(
            session,
            actor,
            tenant_id=access.tenant_id,
            action=Action.USER_ROLE_CHANGED,
            target_id=user.id,
            old_role=old_role,
            new_role=access.role,
        )
    if created is None and old_traces != access.read_traces:
        record(
            session,
            actor,
            tenant_id=access.tenant_id,
            action=Action.USER_TRACE_ACCESS_CHANGED,
            target_id=user.id,
            read_traces=access.read_traces,
        )
    record(
        session,
        actor,
        tenant_id=access.tenant_id,
        action=Action.USER_SIGNED_IN,
        target_id=user.id,
    )
    return user


# ------------------------------------------------------------------------- the rules


def list_rules(session: Session, *, tenant_id: UUID) -> Sequence[AccessRule]:
    """The tenant's rules, oldest first."""
    return session.scalars(
        select(AccessRule)
        .where(AccessRule.tenant_id == tenant_id)
        .order_by(AccessRule.created_at, AccessRule.id)
    ).all()


def add_rule(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    kind: RuleKind,
    value: str,
    role: Role,
    read_traces: bool = False,
) -> tuple[AccessRule, bool]:
    """Add a rule; false when the tenant had exactly this one already.

    One group or person has one rule in a tenant, so what ``list_rules`` shows for it is
    what counts. It takes effect at the next login. A rule never changes: for another
    role or trace right it is removed, which ends the sessions, and added again.
    """
    created = session.scalar(
        insert(AccessRule)
        .values(
            tenant_id=tenant_id,
            kind=kind,
            value=value,
            role=role,
            read_traces=read_traces,
        )
        .on_conflict_do_nothing(constraint="uq_access_rules_tenant_kind_value")
        .returning(AccessRule.id)
    )
    rule = session.scalar(
        select(AccessRule).where(
            AccessRule.tenant_id == tenant_id,
            AccessRule.kind == kind,
            AccessRule.value == value,
        )
    )
    if rule is None:
        raise AccessError("the rule was removed just now; run the command again")
    if created is None:
        if (rule.role, rule.read_traces) != (role, read_traces):
            traces = "with" if rule.read_traces else "without"
            raise AccessError(
                f"rule {rule.id} already gives this {kind} the role {rule.role} "
                f"{traces} traces; remove that rule first"
            )
        return rule, False
    record(
        session,
        actor,
        tenant_id=tenant_id,
        action=Action.ACCESS_RULE_CREATED,
        target_id=rule.id,
        kind=kind,
        role=role,
        read_traces=read_traces,
    )
    return rule, True


def remove_rule(
    session: Session, actor: Actor, *, tenant_id: UUID, rule_id: UUID
) -> int:
    """Delete a rule and end every session of the tenant; returns how many ended.

    All of them, because a session does not know which rules it came from. Everybody who
    still has a rule logs in again.
    """
    rule = session.scalar(
        select(AccessRule)
        .where(AccessRule.tenant_id == tenant_id, AccessRule.id == rule_id)
        .with_for_update()
    )
    if rule is None:
        raise AccessError("the access rule was not found in this tenant")
    kind, role, read_traces = rule.kind, rule.role, rule.read_traces
    session.delete(rule)
    session.flush()
    ended = end_sessions(session, tenant_id=tenant_id)
    record(
        session,
        actor,
        tenant_id=tenant_id,
        action=Action.ACCESS_RULE_REMOVED,
        target_id=rule_id,
        kind=kind,
        role=role,
        read_traces=read_traces,
    )
    return ended


# ------------------------------------------------------------------------ the people


def list_users(session: Session, *, tenant_id: UUID) -> Sequence[User]:
    """The people who have entered the tenant, by their first login."""
    return session.scalars(
        select(User)
        .where(User.tenant_id == tenant_id)
        .order_by(User.created_at, User.id)
    ).all()


def set_user_enabled(
    session: Session, actor: Actor, *, tenant_id: UUID, user_id: UUID, enabled: bool
) -> tuple[bool, int]:
    """Whether this changed anything, and how many sessions ended.

    Disabling ends the person's sessions in this tenant and refuses later logins to it,
    whatever the rules say. Enabling only lifts that: the rules decide again.
    """
    user = session.scalar(
        select(User)
        .where(User.tenant_id == tenant_id, User.id == user_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if user is None:
        raise AccessError("the user was not found in this tenant")
    ended = (
        0 if enabled else end_sessions(session, tenant_id=tenant_id, user_id=user_id)
    )
    status = "active" if enabled else "disabled"
    if user.status == status:
        return False, ended
    user.status = status
    record(
        session,
        actor,
        tenant_id=tenant_id,
        action=Action.USER_ENABLED if enabled else Action.USER_DISABLED,
        target_id=user_id,
    )
    return True, ended


def end_sessions(
    session: Session, *, tenant_id: UUID, user_id: UUID | None = None
) -> int:
    """Delete the sessions of one person in a tenant, or of everybody in it."""
    chosen = [UserSession.tenant_id == tenant_id]
    if user_id is not None:
        chosen.append(UserSession.user_id == user_id)
    return _delete_sessions(session, *chosen)


def _end_stale_sessions(
    session: Session,
    *,
    issuer: str,
    subject: str,
    fitting: Collection[UUID] | None,
    idle: timedelta,
) -> int:
    """Delete a person's sessions that are over, and those outside ``fitting``.

    In all tenants at once: going from tenant to tenant, two logins of one person could
    wait for each other in a circle.
    """
    person = select(User.id).where(
        User.oidc_issuer == issuer, User.oidc_subject == subject
    )
    stale = [
        UserSession.expires_at <= func.now(),
        UserSession.last_seen_at <= func.now() - idle,
    ]
    if fitting is not None:
        stale.append(UserSession.tenant_id.not_in(fitting))
    return _delete_sessions(session, UserSession.user_id.in_(person), or_(*stale))


def _delete_sessions(session: Session, *chosen: ColumnElement[bool]) -> int:
    """Lock them in the order of their IDs, then delete exactly those.

    Whoever ends several sessions comes through here, so two of them never wait for
    each other in a circle. A session stored in between belongs to a login that was let
    in by what holds now, and is left alone: deleting it would take a lock out of order.
    """
    locked = session.scalars(
        select(UserSession.id).where(*chosen).order_by(UserSession.id).with_for_update()
    ).all()
    if locked:
        session.execute(delete(UserSession).where(UserSession.id.in_(locked)))
    return len(locked)
