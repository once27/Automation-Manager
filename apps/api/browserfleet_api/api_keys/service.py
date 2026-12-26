"""Issue, replace and revoke a tenant's API keys (ADR-0014).

Every function works in the caller's transaction, records its change there and never
commits. A change made with an API key follows rules that the admin CLI does not: the
key can give out, replace and switch off only what it could do itself, and rotation
never adds to the keys that can manage keys, or to how long they can. The key was
checked in an earlier transaction, so it is locked and checked again here. Rows are
locked in the order of their IDs, so two keys that change each other cannot deadlock.
Nobody but a key and the CLI has rules here, so any other actor is refused.
"""

import hashlib
import secrets
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import Actor, record
from browserfleet_api.db.models import ApiKey, Tenant

MAX_KEY_NAME = 120
MAX_OVERLAP_SECONDS = 7 * 24 * 60 * 60
# Only the admin CLI gives this out. A stolen key that has it cannot multiply itself:
# a rotation passes it on, and ends the old key's use of it.
CLI_ONLY_SCOPES = frozenset({"key:write"})

KeyStatus = Literal["active", "expired", "revoked"]


class ApiKeyError(Exception):
    """A refused change to an API key. No message holds a submitted value."""


class CallerKindError(ApiKeyError):
    """Neither an API key nor the admin CLI asks: no rules exist for this caller."""

    def __init__(self) -> None:
        super().__init__("only an API key or the admin CLI can change secrets")


class CallerInactiveError(ApiKeyError):
    """The asking key or its tenant stopped being active after it was accepted."""


class CallerReplacedError(ApiKeyError):
    """The key that asks has a successor, which alone may manage keys now."""


class KeyNotFoundError(ApiKeyError):
    def __init__(self) -> None:
        super().__init__("the API key was not found in this tenant")


class ScopeNotHeldError(ApiKeyError):
    """The change needs a scope that the asking key lacks or may not give out."""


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
    """The new key would outlive the asking key, or prolong ``key:write``."""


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


def create_key(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    name: str,
    scopes: Sequence[str],
    expires_at: datetime | None,
) -> IssuedKey:
    """Issue a key. ``expires_at`` null means that it never expires."""
    caller, _ = _lock(session, actor, tenant_id=tenant_id)
    if caller is not None:
        _require_scopes(caller, scopes)
        if CLI_ONLY_SCOPES.intersection(scopes):
            raise ScopeNotHeldError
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
    if old is None:
        raise KeyNotFoundError
    if caller is not None:
        _require_scopes(caller, old.scopes)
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
    session: Session, actor: Actor, *, tenant_id: UUID, key_id: UUID
) -> bool:
    """End a key at once and for good; false when it was revoked already.

    Only this key: a successor, and keys that were created with it, go on working.
    """
    caller, key = _lock(session, actor, tenant_id=tenant_id, key_id=key_id)
    if key is None:
        raise KeyNotFoundError
    if caller is not None:
        _require_scopes(caller, key.scopes)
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
    things at once. Nothing to check for the CLI; any other kind of actor is refused.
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


def _lock(
    session: Session, actor: Actor, *, tenant_id: UUID, key_id: UUID | None = None
) -> tuple[ApiKey | None, ApiKey | None]:
    """Lock the asking key and the key to change; the first is null for the CLI.

    The asking key is then checked again: it or its tenant may have been ended, or the
    key replaced, while this waited.
    """
    by_key = _asks_with_key(actor)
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
    return caller, locked.get(key_id) if key_id else None


def _require_scopes(caller: ApiKey, scopes: Collection[str]) -> None:
    if not set(scopes) <= set(caller.scopes):
        raise ScopeNotHeldError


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
