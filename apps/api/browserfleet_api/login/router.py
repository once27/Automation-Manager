"""Log in, look at one's own session, log out (ADR-0017).

The answers are fixed in ``apps/dashboard/tests/support/login-contract.json``. Every
route is an ordinary function, because ``ProviderClient`` runs an event loop of its own.
No code, token, subject, group or email goes into a log line; only the answer to a
refused person holds their own subject, to pass on.
"""

import logging
from collections.abc import Callable, Coroutine, Generator
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, StringConstraints

from browserfleet_api.auth import (
    UserPrincipal,
    invalid_session,
    require_session,
)
from browserfleet_api.errors import APIError
from browserfleet_api.login.access import log_in
from browserfleet_api.login.errors import (
    LoginBusy,
    LoginFailed,
    ProviderUnavailable,
)
from browserfleet_api.login.provider import MAX_CODE
from browserfleet_api.login.sessions import (
    LoginRuntime,
    describe_session,
    end_session,
    new_token,
)
from browserfleet_api.request_body import RequestBody
from browserfleet_api.scopes import scopes_of_person
from browserfleet_api.structured_logs import bind_log_context

logger = logging.getLogger(__name__)


class _NotStored(APIRoute):
    """No cache may keep an answer of these routes, and no refusal either."""

    def get_route_handler(
        self,
    ) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handle = super().get_route_handler()

        async def handle_not_stored(request: Request) -> Response:
            try:
                response = await handle(request)
            except APIError as error:
                error.headers = {**(error.headers or {}), "Cache-Control": "no-store"}
                raise
            response.headers["Cache-Control"] = "no-store"
            return response

        return handle_not_stored


router = APIRouter(prefix="/api/v1/auth", tags=["login"], route_class=_NotStored)

OneTimeValue = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{43}$")]


class LoginStartResponse(BaseModel):
    authorization_url: str
    state: str
    nonce: str
    code_verifier: str


class LoginComplete(RequestBody):
    """All five are always sent. The state is not: the dashboard has compared it."""

    model_config = ConfigDict(extra="forbid")

    code: Annotated[str, StringConstraints(min_length=1, max_length=MAX_CODE)]
    nonce: OneTimeValue
    code_verifier: OneTimeValue
    # The callback's ``iss`` as it came (RFC 9207), null if it had none.
    iss: Annotated[str, StringConstraints(max_length=2048)] | None
    # The tenant the person chose, null for no wish.
    tenant: (
        Annotated[
            str,
            StringConstraints(max_length=100, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$"),
        ]
        | None
    )


class LoginCompleteResponse(BaseModel):
    session_token: str
    expires_at: datetime


class SessionUser(BaseModel):
    id: UUID
    subject: str
    email: str | None


class SessionTenant(BaseModel):
    id: UUID
    slug: str
    name: str


class OtherTenantResponse(BaseModel):
    slug: str
    name: str


class SessionResponse(BaseModel):
    user: SessionUser
    tenant: SessionTenant
    role: str
    scopes: list[str]
    expires_at: datetime
    other_tenants: list[OtherTenantResponse]


def _login(request: Request) -> LoginRuntime:
    login: LoginRuntime | None = getattr(request.app.state, "login", None)
    if login is None:
        raise APIError(
            status_code=404,
            code="LOGIN_NOT_CONFIGURED",
            message="Login is not set up in this API.",
        )
    return login


@contextmanager
def _provider_errors() -> Generator[None]:
    """Turn a login that did not work into its documented answer.

    The reason is in the log already, written where it was found.
    """
    try:
        yield
    except LoginFailed:
        raise APIError(
            status_code=400,
            code="LOGIN_FAILED",
            message="The login did not work. Start it again.",
        ) from None
    except ProviderUnavailable:
        raise APIError(
            status_code=503,
            code="PROVIDER_UNAVAILABLE",
            message="The identity provider does not answer properly. Try again later.",
        ) from None
    except LoginBusy:
        raise APIError(
            status_code=503,
            code="LOGIN_BUSY",
            message="Too many people are logging in right now. Try again in a moment.",
        ) from None


@router.post("/login/start")
def start_login(request: Request) -> LoginStartResponse:
    """Give what the browser needs to go to the provider. Nothing is stored."""
    login = _login(request)
    with _provider_errors():
        begun = login.provider.start()
    return LoginStartResponse(
        authorization_url=begun.url,
        state=begun.state,
        nonce=begun.nonce,
        code_verifier=begun.code_verifier,
    )


@router.post("/login/complete")
def complete_login(request: Request, body: LoginComplete) -> LoginCompleteResponse:
    """Check the provider's answer, apply the access rules and store a session."""
    login = _login(request)
    with _provider_errors():  # in no transaction: it can take 20 seconds
        person = login.provider.complete(
            code=body.code,
            nonce=body.nonce,
            code_verifier=body.code_verifier,
            issuer=body.iss,
        )
    token, token_hash = new_token()
    with request.app.state.session_factory.begin() as session:
        done = log_in(
            session,
            issuer=person.issuer,
            subject=person.subject,
            groups=person.groups,
            groups_left_out=person.groups_left_out,
            email=person.email,
            tenant_slug=body.tenant,
            token_hash=token_hash,
            lifetime=login.session_length,
            idle=login.session_idle,
            request_id=UUID(request.state.request_id),
        )
    # Only now: what did not commit must not be given out. A refusal has committed the
    # end of the sessions that the rules no longer allow.
    if done is None:
        logger.warning(
            "a login was refused: no access rule lets this person in, they are "
            "disabled, or the tenant they chose is not open to them",
            extra={"error_code": "no_access"},
        )
        raise APIError(
            status_code=403,
            code="LOGIN_REFUSED",
            message="You have no access. Give your ID to whoever runs BrowserFleet.",
            details={"subject": person.subject},
        )
    bind_log_context(tenant_id=done.entered.tenant_id, user_id=done.user_id)
    return LoginCompleteResponse(session_token=token, expires_at=done.expires_at)


Person = Annotated[UserPrincipal, Depends(require_session)]


@router.get("/session")
def get_session(request: Request, person: Person) -> SessionResponse:
    """Who is logged in, where, and which other tenants they may choose."""
    with request.app.state.session_factory() as session:
        found = describe_session(session, person.session_id)
    if found is None:
        raise invalid_session()
    return SessionResponse(
        user=SessionUser(id=person.user_id, subject=found.subject, email=found.email),
        tenant=SessionTenant(
            id=person.tenant_id, slug=found.tenant_slug, name=found.tenant_name
        ),
        role=found.role,
        scopes=sorted(scopes_of_person(found.role, read_traces=found.read_traces)),
        expires_at=found.expires_at,
        other_tenants=[
            OtherTenantResponse(slug=other.slug, name=other.name)
            for other in found.other_tenants
        ],
    )


@router.delete("/session", status_code=status.HTTP_204_NO_CONTENT)
def delete_session(request: Request, person: Person) -> None:
    """Log out here. The person stays signed in at the provider."""
    with request.app.state.session_factory.begin() as session:
        end_session(session, person.session_id)
    logger.info("a person logged out", extra={"event": "session.ended"})
