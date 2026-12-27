"""Issue, replace and revoke a tenant's API keys (ADR-0014).

Every function works in the caller's transaction, records its change there and never
commits. A change made with an API key follows rules that the admin CLI does not: the
key can give out, replace and switch off only what it could do itself, and rotation
never adds to the keys that can manage keys, or to how long they can. The key was
checked in an earlier transaction, so it is locked and checked again here. Rows are
locked in the order of their IDs, so two keys that change each other cannot deadlock.

A person who is logged in has rules of their own, for making and revoking only: the
scopes come from their role as it is now, without ``NOT_FROM_PEOPLE``, and a new key
ends within ``MAX_PERSON_KEY_LIFE``. Person and session are locked, in that order and before any key
(``login/access.py`` has the order), and checked again. Every other actor is refused, and
so is a person wherever no session is passed on.
"""

import hashlib
import secrets
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from browserfleet_api.audit.actions import Action, TargetType
from browserfleet_api.audit.log import Actor, record
from browserfleet_api.db.models import ApiKey, AuditLog, Tenant, User, UserSession
from browserfleet_api.scopes import scopes_of_person

MAX_KEY_NAME = 120
MAX_OVERLAP_SECONDS = 7 * 24 * 60 * 60
# Of a key that a person makes. It outlives their session, and also their account at the
# login provider, so it must end by itself.
MAX_PERSON_KEY_LIFE = timedelta(days=90)
# In the role of an administrator, but not for a key that a person makes: the worker
# credentials it could make never end, so a stolen login would become lasting access.
NOT_FROM_PEOPLE = frozenset({"worker:provision"})
# Only the admin CLI gives this out. A stolen key that has it cannot multiply itself:
# a rotation passes it on, and ends the old key's use of it.
CLI_ONLY_SCOPES = frozenset({"key:write"})

KeyStatus = Literal["active", "expired", "revoked"]


class ApiKeyError(Exception):
    """A refused change to an API key. No message holds a submitted value."""


class CallerKindError(ApiKeyError):
    """No rules exist for this kind of caller here, so nothing is allowed."""

    def __init__(self) -> None:
        super().__init__("this caller cannot change secrets")


class CallerInactiveError(ApiKeyError):
    """The asking key or its tenant stopped being active after it was accepted."""


class CallerReplacedError(ApiKeyError):
    """The key that asks has a successor, which alone may manage keys now."""


class SessionEndedError(ApiKeyError):
    """The asking person, their session or tenant ended after it was accepted."""


class RoleLostError(ApiKeyError):
    """The asking person's role no longer allows changing keys."""


class KeyNotFoundError(ApiKeyError):
    def __init__(self) -> None:
        super().__init__("the API key was not found in this tenant")


class ScopeNotHeldError(ApiKeyError):
    """The change needs a scope that the caller lacks or may not give out."""


class KeyInUseError(ApiKeyError):
    """A key was asked to revoke itself."""


class KeyInactiveError(ApiKeyError):
    def __init__(self) -> None:
        super().__init__("the API key is revoked or has expired; create a new one")


class KeyAlreadyRotatedError(ApiKeyError):
    """The key has a successor, but has not ended yet."""

    def __init__(self, successor_id: UUID) -> None:
        super().__init__(
            "the API key has already been rotated and works until its overlap ends; "
            f"revoke-api-key ends it now. Its successor is {successor_id}"
        )


class ExpiryNotAllowedError(ApiKeyError):
    """The new key would outlive the asking key, or prolong ``key:write``.

    For a person: it would never end, or later than ``MAX_PERSON_KEY_LIFE`` from now.
    """


@dataclass(frozen=True, slots=True)
class _Person:
    """Somebody who is logged in, as of the moment their row was locked."""

    role_scopes: frozenset[str]
    held: frozenset[str]  # also what an access rule gives beside the role


@dataclass(frozen=True, slots=True)
class IssuedKey:
    """A new key with its secret, which is stored nowhere and cannot be read again."""

    key: ApiKey
    secret: str = field(repr=False)


def key_status(key: ApiKey, now: datetime) -> KeyStatus:
    """Whether the key works at ``now``, by the same rule as ``require_api_key``."""
    if key.revoked_at is not None:
        return "revoked"
    if key.expires_at is not None and key.expires_at <= now:
        return "expired"
    return "active"


def list_keys(
    session: Session, *, tenant_id: UUID, limit: int | None = None, offset: int = 0
) -> Sequence[ApiKey]:
    """The tenant's keys, oldest first, those that no longer work included."""
    return session.scalars(
        select(ApiKey)
        .where(ApiKey.tenant_id == tenant_id)
        .order_by(ApiKey.created_at, ApiKey.id)
        .limit(limit)
        .offset(offset)
    ).all()


def get_key(session: Session, *, tenant_id: UUID, key_id: UUID) -> ApiKey:
    key = session.scalar(
        select(ApiKey).where(ApiKey.tenant_id == tenant_id, ApiKey.id == key_id)
    )
    if key is None:
        raise KeyNotFoundError
    return key


def active_successors(
    session: Session, *, tenant_id: UUID, key_id: UUID
) -> list[ApiKey]:
    """The keys that rotations made from this one, one after the other, and still work."""
    key = get_key(session, tenant_id=tenant_id, key_id=key_id)
    found: list[ApiKey] = []
    while key.replaced_by_id is not None:
        key = get_key(session, tenant_id=tenant_id, key_id=key.replaced_by_id)
        if key_status(key, datetime.now(UTC)) == "active":
            found.append(key)
    return found


def active_keys_made_by(
    session: Session, *, tenant_id: UUID, user_id: UUID
) -> list[ApiKey]:
    """The keys this person made that still work, oldest first, by the audit log.

    Not the successor of one: whoever rotated it got that secret.
    """
    made = (
        select(AuditLog.id)
        .where(
            AuditLog.tenant_id == tenant_id,
            AuditLog.target_type == TargetType.API_KEY.value,
            AuditLog.target_id == ApiKey.id,
            AuditLog.action == Action.API_KEY_CREATED.value,
            AuditLog.actor_user_id == user_id,
        )
        .exists()
    )
    keys = session.scalars(
        select(ApiKey)
        .where(ApiKey.tenant_id == tenant_id, made)
        .order_by(ApiKey.created_at, ApiKey.id)
    )
    now = datetime.now(UTC)
    return [key for key in keys if key_status(key, now) == "active"]


def create_key(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    name: str,
    scopes: Sequence[str],
    expires_at: datetime | None,
    session_id: UUID | None = None,
) -> IssuedKey:
    """Issue a key. ``expires_at`` null means that it never expires.

    ``session_id`` is the login session of a person who asks.
    """
    caller, _ = _lock(session, actor, tenant_id=tenant_id, session_id=session_id)
    if caller is not None:
        if isinstance(caller, _Person):
            # Not what a rule gives them beside the role either: no trace:read.
            _require_scopes(caller.role_scopes - NOT_FROM_PEOPLE, scopes)
        else:
            _require_scopes(caller.scopes, scopes)
        if CLI_ONLY_SCOPES.intersection(scopes):
            raise ScopeNotHeldError
        if isinstance(caller, _Person):
            _require_near_end(expires_at)
        else:
            _require_no_longer_life(caller, expires_at)
    issued = _add_key(
        session, tenant_id=tenant_id, name=name, scopes=scopes, expires_at=expires_at
    )
    record(
        session,
        actor,
        tenant_id=tenant_id,
        action=Action.API_KEY_CREATED,
        target_id=issued.key.id,
        scopes=list(scopes),
        expires_at=expires_at,
    )
    return issued


def rotate_key(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    key_id: UUID,
    overlap_seconds: int,
    new_expiry: bool = False,
    expires_at: datetime | None = None,
) -> IssuedKey:
    """Issue a successor with the same name and scopes, and end the old key.

    The old key works for ``overlap_seconds`` more, but never longer than it would
    have; 0 revokes it at once. The successor gets the old key's expiry, unless
    ``new_expiry`` says to use ``expires_at``.
    """
    if not 0 <= overlap_seconds <= MAX_OVERLAP_SECONDS:
        raise ValueError(f"the overlap must be 0 to {MAX_OVERLAP_SECONDS} seconds")
    caller, old = _lock(session, actor, tenant_id=tenant_id, key_id=key_id)
    if isinstance(caller, _Person):  # not without a session, which this never passes
        raise CallerKindError
    if old is None:
        raise KeyNotFoundError
    if caller is not None:
        _require_scopes(caller.scopes, old.scopes)
    now = datetime.now(UTC)  # after the wait for the locks
    if key_status(old, now) != "active":
        raise KeyInactiveError
    if old.replaced_by_id is not None:
        raise KeyAlreadyRotatedError(old.replaced_by_id)
    if not new_expiry:
        expires_at = old.expires_at
    if caller is not None:
        # An expiry that is only kept counts too: the successor's secret goes to the
        # caller, who would otherwise come out with a key that outlives its own.
        _require_no_longer_life(caller, expires_at)
        if CLI_ONLY_SCOPES.intersection(old.scopes):
            _require_no_longer_life(old, expires_at)

    issued = _add_key(
        session,
        tenant_id=tenant_id,
        name=old.name,
        scopes=old.scopes,
        expires_at=expires_at,
    )
    old.replaced_by_id = issued.key.id
    if overlap_seconds == 0:
        old.revoked_at = now
    else:
        ends = now + timedelta(seconds=overlap_seconds)
        old.expires_at = ends if old.expires_at is None else min(old.expires_at, ends)
    record(
        session,
        actor,
        tenant_id=tenant_id,
        action=Action.API_KEY_ROTATED,
        target_id=old.id,
        new_key_id=issued.key.id,
        overlap_seconds=overlap_seconds,
    )
    return issued


def revoke_key(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    key_id: UUID,
    session_id: UUID | None = None,
) -> bool:
    """End a key at once and for good; false when it was revoked already.

    Only this key: a successor, and keys that were created with it, go on working.
    ``session_id`` is the login session of a person who asks.
    """
    caller, key = _lock(
        session, actor, tenant_id=tenant_id, key_id=key_id, session_id=session_id
    )
    if key is None:
        raise KeyNotFoundError
    if isinstance(caller, _Person):
        _require_scopes(caller.held, key.scopes)
    elif caller is not None:
        _require_scopes(caller.scopes, key.scopes)
        if caller.id == key.id:
            raise KeyInUseError
    if key.revoked_at is not None:
        return False
    key.revoked_at = datetime.now(UTC)
    record(
        session,
        actor,
        tenant_id=tenant_id,
        action=Action.API_KEY_REVOKED,
        target_id=key.id,
    )
    return True


def require_active_caller(session: Session, actor: Actor, *, tenant_id: UUID) -> None:
    """Check the key that asks once more, for a change that hands out another secret.

    The key was accepted in an earlier transaction. It is locked until this one ends:
    either the change commits before the key is revoked, and the audit log names the key,
    or this raises ``CallerInactiveError``. Shared, so that one key can change several
    things at once. Nothing to check for the CLI; any other kind of actor is refused, a
    person too: the rules for people cover API keys only.
    """
    if not _asks_with_key(actor):
        return
    caller = session.scalar(
        select(ApiKey)
        .where(ApiKey.tenant_id == tenant_id, ApiKey.id == actor.api_key_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    _require_active(session, caller, tenant_id=tenant_id)


def _asks_with_key(actor: Actor) -> bool:
    """False for the admin CLI, which has no limits. So nobody else may pass for it."""
    if actor.type not in ("api_key", "cli"):
        raise CallerKindError
    return actor.type == "api_key"


def _require_active(
    session: Session, caller: ApiKey | None, *, tenant_id: UUID
) -> ApiKey:
    if caller is None or key_status(caller, datetime.now(UTC)) != "active":
        raise CallerInactiveError
    # Read after the wait, and without a lock: a suspension that commits later stops
    # the new secret too, because authentication checks the tenant each time.
    tenant_status = session.scalar(select(Tenant.status).where(Tenant.id == tenant_id))
    if tenant_status != "active":
        raise CallerInactiveError
    return caller


def _lock_person(
    session: Session, *, tenant_id: UUID, user_id: UUID | None, session_id: UUID
) -> _Person:
    """Hold the person and then their session until this transaction ends.

    Whatever ends the session (a disable, a removed rule, a logout, a suspension) came
    first and is seen here, or waits for the change. One person's changes run one after
    the other: with a shared lock on their row, a stream of requests that overlap could
    keep a disable waiting. Rows that only name the person do not wait. The idle limit is not checked again: this request was accepted
    and counts as use.
    """
    user = session.scalar(
        select(User)
        .where(User.tenant_id == tenant_id, User.id == user_id)
        .with_for_update(key_share=True)  # NO KEY UPDATE
        .execution_options(populate_existing=True)
    )
    ends = session.scalar(
        select(UserSession.expires_at)
        .where(
            UserSession.tenant_id == tenant_id,
            UserSession.user_id == user_id,
            UserSession.id == session_id,
        )
        .with_for_update(read=True)
    )
    # Read after the waits, on the clock that wrote the end.
    now = session.scalar(select(func.clock_timestamp()))
    tenant_status = session.scalar(select(Tenant.status).where(Tenant.id == tenant_id))
    if (
        user is None
        or user.status != "active"
        or ends is None
        or now is None
        or ends <= now
        or tenant_status != "active"
    ):
        raise SessionEndedError
    role_scopes = scopes_of_person(user.role, read_traces=False)
    if "key:write" not in role_scopes:
        raise RoleLostError
    return _Person(
        role_scopes, scopes_of_person(user.role, read_traces=user.read_traces)
    )


def _lock(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    key_id: UUID | None = None,
    session_id: UUID | None = None,
) -> tuple[ApiKey | _Person | None, ApiKey | None]:
    """Lock who asks and the key to change; the first is null for the CLI.

    Who asks is then checked again: the key, the session or the tenant may have been
    ended, or the key replaced, while this waited.
    """
    person = None
    if actor.type == "user" and session_id is not None:
        person = _lock_person(
            session, tenant_id=tenant_id, user_id=actor.user_id, session_id=session_id
        )
    by_key = person is None and _asks_with_key(actor)
    wanted = {found for found in (actor.api_key_id, key_id) if found is not None}
    # NO KEY UPDATE: a plain FOR UPDATE would also hold up the audit row of every
    # other change made with one of these keys.
    rows = session.scalars(
        select(ApiKey)
        .where(ApiKey.tenant_id == tenant_id, ApiKey.id.in_(wanted))
        .order_by(ApiKey.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).all()
    locked = {row.id: row for row in rows}
    caller = None
    if by_key:
        found = locked.get(actor.api_key_id) if actor.api_key_id else None
        caller = _require_active(session, found, tenant_id=tenant_id)
        if caller.replaced_by_id is not None:
            raise CallerReplacedError
    return person or caller, locked.get(key_id) if key_id else None


def _require_scopes(held: Collection[str], scopes: Collection[str]) -> None:
    if not set(scopes) <= set(held):
        raise ScopeNotHeldError


def _require_near_end(expires_at: datetime | None) -> None:
    if expires_at is None or expires_at > datetime.now(UTC) + MAX_PERSON_KEY_LIFE:
        raise ExpiryNotAllowedError


def _require_no_longer_life(key: ApiKey, expires_at: datetime | None) -> None:
    if key.expires_at is not None and (
        expires_at is None or expires_at > key.expires_at
    ):
        raise ExpiryNotAllowedError


def _add_key(
    session: Session,
    *,
    tenant_id: UUID,
    name: str,
    scopes: Sequence[str],
    expires_at: datetime | None,
) -> IssuedKey:
    secret = f"bf_{secrets.token_urlsafe(32)}"
    key = ApiKey(
        tenant_id=tenant_id,
        name=name,
        key_prefix=secret[:16],
        secret_hash=hashlib.sha256(secret.encode("utf-8")).hexdigest(),
        scopes=list(scopes),
        expires_at=expires_at,
    )
    session.add(key)
    session.flush()
    return IssuedKey(key, secret)
