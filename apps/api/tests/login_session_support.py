"""People who are logged in, for tests of what a session is and may do."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import User, UserSession
from browserfleet_api.login.access import log_in
from browserfleet_api.login.provider import ProviderClient
from browserfleet_api.login.sessions import LoginRuntime, new_token
from browserfleet_api.main import app
from login_provider_support import settings_for
from sqlalchemy.orm import Session, sessionmaker
from test_phase11_access_rules import ANN, ISSUER
from test_phase11_audit import World

SESSION = "/api/v1/auth/session"
LENGTH = timedelta(hours=8)
IDLE = timedelta(hours=1)


def set_state(monkeypatch: pytest.MonkeyPatch, name: str, value: object) -> None:
    """Set a value of ``app.state`` for this test, also one that is set already.

    ``monkeypatch.setattr`` does not see that one is there, because it is not an
    attribute of the object. A second call for one name then fails at the end of the
    test, and leaves every patch made before it in place for the tests after it.
    """
    values = cast(dict[str, Any], vars(app.state)["_state"])
    monkeypatch.setitem(values, name, value)


def turn_login_on(
    monkeypatch: pytest.MonkeyPatch, issuer: str = "http://127.0.0.1:9"
) -> LoginRuntime:
    """As the start of the API does it. By default nobody answers as the provider."""
    runtime = LoginRuntime(
        ProviderClient(settings_for(issuer)), session_length=LENGTH, session_idle=IDLE
    )
    set_state(monkeypatch, "login", runtime)
    return runtime


def person(
    world: World,
    *groups: str,
    subject: str = ANN,
    tenant: str | None = None,
    groups_left_out: bool = False,
    issuer: str = ISSUER,
) -> str | None:
    """The token of a new session, or null: refused. The provider is left out."""
    token, token_hash = new_token()
    with world.factory.begin() as session:
        done = log_in(
            session,
            issuer=issuer,
            subject=subject,
            groups=groups,
            groups_left_out=groups_left_out,
            email=None,
            tenant_slug=tenant,
            token_hash=token_hash,
            lifetime=LENGTH,
            idle=IDLE,
            request_id=uuid4(),
        )
    return None if done is None else token


def add_person(
    factory: sessionmaker[Session], tenant_id: UUID, role: str
) -> tuple[str, UUID]:
    """The token and ID of somebody new who is logged in, without a rule or a login."""
    token = new_token()[0]
    with factory.begin() as session:
        user = User(
            tenant_id=tenant_id,
            oidc_issuer=ISSUER,
            oidc_subject=uuid4().hex,
            role=role,
        )
        session.add(user)
        session.flush()
        session.add(
            UserSession(
                tenant_id=tenant_id,
                user_id=user.id,
                tenant_ids=[tenant_id],
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                expires_at=datetime.now(UTC) + LENGTH,
            )
        )
        return token, user.id


def ask(
    world: World, token: str | None, method: str = "GET", path: str = SESSION
) -> tuple[int, Any]:
    """The status, and the body or an error's code."""
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    answer = world.client.request(method, path, headers=headers)
    if not answer.content:
        return answer.status_code, None
    body = cast(dict[str, Any], answer.json())
    return answer.status_code, body if answer.is_success else body["error"]["code"]
