"""The session of a person who has logged in: its token, its check and its end (ADR-0017).

Only the SHA-256 of a token is stored. All times are compared on the database clock,
which also wrote them. Making a session is ``login/access.py``; the functions here work
in the caller's transaction and never commit.
"""

import hashlib
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, aliased

from browserfleet_api.db.models import Tenant, User, UserSession
from browserfleet_api.login.provider import ProviderClient

_TOKEN = re.compile(r"bf_session_[A-Za-z0-9_-]{43}")
# Bounds the writes of a busy session; ``last_seen_at`` is only this precise.
SEEN_RESOLUTION = timedelta(minutes=1)


@dataclass(frozen=True, slots=True)
class LoginRuntime:
    """``app.state.login`` of a process with login set up; else that is null."""

    provider: ProviderClient
    session_length: timedelta  # at most this long
    session_idle: timedelta  # and no longer than this without a request


@dataclass(frozen=True, slots=True)
class OpenSession:
    session_id: UUID
    tenant_id: UUID
    user_id: UUID
    role: str  # as it is now, not as it was at the login
    seen_long_ago: bool  # ``record_seen`` is due


@dataclass(frozen=True, slots=True)
class OtherTenant:
    slug: str
    name: str


@dataclass(frozen=True, slots=True)
class SessionDetails:
    """What a person is told about their own session."""

    subject: str = field(repr=False)
    email: str | None = field(repr=False)
    role: str
    tenant_slug: str
    tenant_name: str
    expires_at: datetime
    other_tenants: tuple[OtherTenant, ...]


def new_token() -> tuple[str, str]:
    """A token, and the hash to store in its place."""
    token = f"bf_session_{secrets.token_urlsafe(32)}"
    return token, _hash(token)


def is_session_token(value: str) -> bool:
    """By its form. An API key never has it: it is shorter."""
    return _TOKEN.fullmatch(value) is not None


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def find_session(
    session: Session, token: str, *, idle: timedelta
) -> OpenSession | None:
    """The session, if it goes on and its person and tenant are active. Else null."""
    row = session.execute(
        select(
            UserSession.id,
            UserSession.tenant_id,
            UserSession.user_id,
            User.role,
            UserSession.last_seen_at <= func.now() - SEEN_RESOLUTION,
        )
        .join(User, User.id == UserSession.user_id)
        .join(Tenant, Tenant.id == UserSession.tenant_id)
        .where(
            UserSession.token_hash == _hash(token),
            UserSession.expires_at > func.now(),
            UserSession.last_seen_at > func.now() - idle,
            User.status == "active",
            Tenant.status == "active",
        )
    ).one_or_none()
    return None if row is None else OpenSession(*row)


def record_seen(session: Session, session_id: UUID) -> bool:
    """Move the idle limit. Checked again here, so requests at once write once.

    False: nothing was written, because another request did, or the session is gone.
    """
    written = session.scalars(
        update(UserSession)
        .where(
            UserSession.id == session_id,
            UserSession.last_seen_at <= func.now() - SEEN_RESOLUTION,
        )
        .values(last_seen_at=func.now())
        .returning(UserSession.id)
        .execution_options(synchronize_session=False)
    )
    return written.one_or_none() is not None


def describe_session(session: Session, session_id: UUID) -> SessionDetails | None:
    """Null if it has ended meanwhile.

    The other tenants are those the login found, without the ones that are closed to the
    person now. They are only offered: choosing one is a new login, which checks the
    rules again. The query looks across tenants, but only at this one person's.
    """
    row = session.execute(
        select(UserSession, User, Tenant)
        .join(User, User.id == UserSession.user_id)
        .join(Tenant, Tenant.id == UserSession.tenant_id)
        .where(UserSession.id == session_id)
    ).one_or_none()
    if row is None:
        return None
    stored, user, tenant = row
    there = aliased(User)
    disabled_there = (
        select(there.id)
        .where(
            there.tenant_id == Tenant.id,
            there.oidc_issuer == user.oidc_issuer,
            there.oidc_subject == user.oidc_subject,
            there.status != "active",
        )
        .exists()
    )
    others = session.execute(
        select(Tenant.slug, Tenant.name).where(
            Tenant.id.in_(stored.tenant_ids),
            Tenant.id != stored.tenant_id,
            Tenant.status == "active",
            ~disabled_there,
        )
    )
    return SessionDetails(
        subject=user.oidc_subject or "",  # a session comes from a login, so it has one
        email=user.email,
        role=user.role,
        tenant_slug=tenant.slug,
        tenant_name=tenant.name,
        expires_at=stored.expires_at,
        other_tenants=tuple(
            sorted(
                (OtherTenant(*other) for other in others), key=lambda each: each.slug
            )
        ),
    )


def end_session(session: Session, session_id: UUID) -> None:
    """Log out. One that is gone already is fine."""
    session.execute(
        delete(UserSession)
        .where(UserSession.id == session_id)
        .execution_options(synchronize_session=False)
    )
