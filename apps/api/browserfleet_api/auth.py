"""Who is calling: an API key, or a person who has logged in, and what they may do.

``require_access`` lets in both, each by its scopes. ``require_api_key`` lets in keys
only: for what hands out a secret and has no rules for people, and for a new route until
somebody decides.
"""

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.audit.actions import Action, TargetType
from browserfleet_api.audit.log import Actor, record
from browserfleet_api.db.models import ApiKey, AuditLog, Tenant
from browserfleet_api.errors import APIError
from browserfleet_api.login.sessions import (
    LoginRuntime,
    find_session,
    is_session_token,
    record_seen,
)
from browserfleet_api.scopes import scopes_of_person
from browserfleet_api.structured_logs import as_uuid, bind_log_context

_bearer_scheme = HTTPBearer(auto_error=False)
# Bounds the writes a busy key causes; last_used_at is only this precise.
_LAST_USED_RESOLUTION = timedelta(minutes=1)
# Bounds what a refused key can add to the audit log, which is kept for ever.
_REFUSED_KEY_WINDOW = timedelta(hours=1)
# The first of the two integer keys of the advisory lock; see ``workflow_locks``.
REFUSED_KEY_LOCK_NAMESPACE = 0x42465734

logger = logging.getLogger(__name__)
Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_scheme)]


@dataclass(frozen=True, slots=True)
class APIKeyPrincipal:
    """Tenant and key identity derived only from a valid API key."""

    tenant_id: UUID
    api_key_id: UUID
    scopes: frozenset[str]
    # Of the request that presented the key; None in an app without the middleware.
    request_id: UUID | None = None

    @property
    def actor(self) -> Actor:
        """Who the audit log names for what this request changes."""
        return Actor(
            "api_key", api_key_id=self.api_key_id, request_id=self.request_id
        )


@dataclass(frozen=True, slots=True)
class UserPrincipal:
    """A person in the one tenant they logged in to, from a session that goes on."""

    tenant_id: UUID
    user_id: UUID
    session_id: UUID
    # As at this request: of their role, and ``trace:read`` if a rule gave it. A role
    # nobody has given a meaning to has none.
    scopes: frozenset[str]
    request_id: UUID | None = None

    @property
    def actor(self) -> Actor:
        """Who the audit log names for what this request changes."""
        return Actor("user", user_id=self.user_id, request_id=self.request_id)


Principal = APIKeyPrincipal | UserPrincipal


def require_api_key(required_scope: str) -> Callable[..., APIKeyPrincipal]:
    """Build a dependency that validates a bearer key and requires one scope.

    People are refused, whatever their role.
    """

    def dependency(request: Request, credentials: Credentials) -> APIKeyPrincipal:
        principal = _authenticate(request, credentials)
        if isinstance(principal, UserPrincipal):
            raise APIError(
                status_code=403,
                code="API_KEY_REQUIRED",
                message="This is not open to people who logged in. Use an API key.",
            )
        _require_scope(principal, required_scope)
        return principal

    return dependency


def require_access(required_scope: str) -> Callable[..., Principal]:
    """Build a dependency that takes a key or a person who has the scope."""

    def dependency(request: Request, credentials: Credentials) -> Principal:
        principal = _authenticate(request, credentials)
        _require_scope(principal, required_scope)
        return principal

    return dependency


def require_session(request: Request, credentials: Credentials) -> UserPrincipal:
    """A dependency for the routes about a person's own session."""
    principal = _authenticate(request, credentials)
    if isinstance(principal, APIKeyPrincipal):
        raise APIError(
            status_code=403,
            code="SESSION_REQUIRED",
            message="This is about the session of a person. An API key has none.",
        )
    return principal


def _authenticate(
    request: Request, credentials: HTTPAuthorizationCredentials | None
) -> Principal:
    if credentials is None or credentials.scheme.casefold() != "bearer":
        raise APIError(
            status_code=401,
            code="AUTHENTICATION_REQUIRED",
            message="A bearer API key is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    secret = credentials.credentials
    if is_session_token(secret):
        return _person(request, secret)
    return _key(request, secret)


def _person(request: Request, token: str) -> UserPrincipal:
    login: LoginRuntime | None = getattr(request.app.state, "login", None)
    if login is None:  # sessions of a time when it was set up do not count
        raise invalid_session()
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        found = find_session(session, token, idle=login.session_idle)
    if found is not None and found.seen_long_ago:
        with session_factory.begin() as session:
            if not record_seen(session, found.session_id):
                # Another request wrote it first, or the session was ended while this
                # one waited for the row: what was read above may no longer hold.
                found = find_session(session, token, idle=login.session_idle)
    if found is None:
        raise invalid_session()
    bind_log_context(tenant_id=found.tenant_id, user_id=found.user_id)
    return UserPrincipal(
        tenant_id=found.tenant_id,
        user_id=found.user_id,
        session_id=found.session_id,
        scopes=scopes_of_person(found.role, read_traces=found.read_traces),
        request_id=as_uuid(getattr(request.state, "request_id", None)),
    )


def _key(request: Request, raw_key: str) -> APIKeyPrincipal:
    if not raw_key or len(raw_key) > 4096:
        raise invalid_api_key()

    session_factory = request.app.state.session_factory
    key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    now = datetime.now(UTC)
    statement = (
        select(ApiKey, Tenant.status)
        .join(Tenant, Tenant.id == ApiKey.tenant_id)
        .where(
            ApiKey.key_prefix == raw_key[:16],
            ApiKey.secret_hash == key_hash,
        )
    )

    with session_factory() as session:
        row = session.execute(statement).one_or_none()

    if row is None:  # no tenant's key: the request log has it
        raise invalid_api_key()

    api_key, tenant_status = row
    refused = (
        "revoked"
        if api_key.revoked_at is not None
        else "expired"
        if api_key.expires_at is not None and api_key.expires_at <= now
        else "tenant_inactive"
        if tenant_status != "active"
        else None
    )
    if refused is not None:
        _record_refused_key(
            session_factory,
            api_key,
            refused,
            as_uuid(getattr(request.state, "request_id", None)),
        )
        raise invalid_api_key()
    # For the log only. The row's ID says nothing about the key itself.
    bind_log_context(tenant_id=api_key.tenant_id, api_key_id=api_key.id)
    if (
        api_key.last_used_at is None
        or api_key.last_used_at <= now - _LAST_USED_RESOLUTION
    ):
        with session_factory.begin() as session:
            # Re-checked in SQL so concurrent requests write once.
            session.execute(
                update(ApiKey)
                .where(
                    ApiKey.id == api_key.id,
                    or_(
                        ApiKey.last_used_at.is_(None),
                        ApiKey.last_used_at <= now - _LAST_USED_RESOLUTION,
                    ),
                )
                .values(last_used_at=now)
            )
    return APIKeyPrincipal(
        tenant_id=api_key.tenant_id,
        api_key_id=api_key.id,
        scopes=frozenset(api_key.scopes),
        request_id=as_uuid(getattr(request.state, "request_id", None)),
    )


def _record_refused_key(
    session_factory: sessionmaker[Session],
    api_key: ApiKey,
    reason: str,
    request_id: UUID | None,
) -> None:
    """One audit entry per key and hour; the request log has every refusal (ADR-0013).

    Never raises: the key is refused whether or not this can be written.
    """
    try:
        with session_factory.begin() as session:
            # Not waited for: whoever holds it is writing this hour's entry, and
            # refused requests must not queue up for database connections.
            if not session.scalar(
                text("SELECT pg_try_advisory_xact_lock(:namespace, hashtext(:key))"),
                {"namespace": REFUSED_KEY_LOCK_NAMESPACE, "key": str(api_key.id)},
            ):
                return
            recent = session.scalar(
                select(AuditLog.id)
                .where(
                    AuditLog.tenant_id == api_key.tenant_id,
                    AuditLog.target_type == TargetType.API_KEY.value,
                    AuditLog.target_id == api_key.id,
                    AuditLog.action == Action.API_KEY_REFUSED.value,
                    AuditLog.created_at > func.clock_timestamp() - _REFUSED_KEY_WINDOW,
                )
                .limit(1)
            )
            if recent is None:
                record(
                    session,
                    Actor("api_key", api_key_id=api_key.id, request_id=request_id),
                    tenant_id=api_key.tenant_id,
                    action=Action.API_KEY_REFUSED,
                    target_id=api_key.id,
                    reason=reason,
                )
    except Exception:
        logger.exception("could not record that an API key was refused")


def _require_scope(principal: Principal, scope: str) -> None:
    if scope not in principal.scopes:
        raise insufficient_scope(principal)


def insufficient_scope(principal: Principal) -> APIError:
    """The answer for a key that works but lacks a scope the request needs."""
    return APIError(
        status_code=403,
        code="INSUFFICIENT_SCOPE",
        message=(
            "The API key does not have the required permission."
            if isinstance(principal, APIKeyPrincipal)
            else "Your role does not allow this."
        ),
    )


def invalid_api_key() -> APIError:
    """The answer for a key that is unknown, revoked, expired or of no active tenant."""
    return APIError(
        status_code=401,
        code="INVALID_API_KEY",
        message="The API key is invalid or inactive.",
        headers={"WWW-Authenticate": "Bearer"},
    )


def invalid_session() -> APIError:
    """One answer, whatever ended it: time, a logout, the person or the tenant."""
    return APIError(
        status_code=401,
        code="INVALID_SESSION",
        message="The session has ended. Log in again.",
        headers={"WWW-Authenticate": "Bearer"},
    )
