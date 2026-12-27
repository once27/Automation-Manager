"""Tenant-scoped routes for listing, creating, rotating and revoking API keys."""

from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    WithJsonSchema,
    field_serializer,
    model_validator,
)
from pydantic_core import PydanticCustomError
from sqlalchemy.orm import Session

from browserfleet_api.api_keys.service import (
    CLI_ONLY_SCOPES,
    MAX_KEY_NAME,
    MAX_OVERLAP_SECONDS,
    MAX_PERSON_KEY_LIFE,
    CallerInactiveError,
    CallerReplacedError,
    ExpiryNotAllowedError,
    IssuedKey,
    KeyAlreadyRotatedError,
    KeyInactiveError,
    KeyInUseError,
    KeyNotFoundError,
    KeyStatus,
    RoleLostError,
    ScopeNotHeldError,
    SessionEndedError,
    create_key,
    get_key,
    key_status,
    list_keys,
    revoke_key,
    rotate_key,
)
from browserfleet_api.auth import (
    APIKeyPrincipal,
    Principal,
    UserPrincipal,
    insufficient_scope,
    invalid_api_key,
    invalid_session,
    require_access,
    require_api_key,
)
from browserfleet_api.db.models import ApiKey
from browserfleet_api.errors import APIError
from browserfleet_api.request_body import RequestBody
from browserfleet_api.scopes import ROLE_SCOPES, SCOPES, Role
from browserfleet_api.workers.pools import check_name

router = APIRouter(prefix="/api/v1/api-keys", tags=["api-keys"])
KeyReader = Annotated[Principal, Depends(require_access("key:read"))]
# Keys, and people under the rules of ``service.py`` (ADR-0014).
KeyWriter = Annotated[Principal, Depends(require_access("key:write"))]
# Keys only: the successor of a key without an end would have to get one.
KeyRotator = Annotated[APIKeyPrincipal, Depends(require_api_key("key:write"))]

# The largest OFFSET that PostgreSQL accepts.
_MAX_OFFSET = 2**63 - 1


def _key_name(value: str) -> str:
    return check_name(value, MAX_KEY_NAME)


def _known_scopes(value: list[str]) -> list[str]:
    if len(value) != len(set(value)):
        raise ValueError("must not repeat a scope")
    if not set(value) <= set(SCOPES):
        raise ValueError("must hold known scopes only")
    return value


def _in_the_future(value: datetime) -> datetime:
    try:
        moment = value.astimezone(UTC)
    except OverflowError:  # beyond year 1 or 9999 once in UTC
        raise ValueError("must be a time that can be stored") from None
    if moment <= datetime.now(UTC):
        raise ValueError("must be in the future")
    return moment


KeyName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_KEY_NAME),
    AfterValidator(_key_name),
]
Scopes = Annotated[
    list[str],
    Field(min_length=1, max_length=len(SCOPES)),
    AfterValidator(_known_scopes),
    WithJsonSchema(
        {
            "type": "array",
            "minItems": 1,
            "uniqueItems": True,
            "items": {
                "type": "string",
                "enum": [scope for scope in SCOPES if scope not in CLI_ONLY_SCOPES],
            },
        }
    ),
]
# ``admin`` is understood too, and refused like a list with ``key:write``.
KeyRole = Annotated[
    Role,
    WithJsonSchema(
        {
            "type": "string",
            "enum": [
                role
                for role, scopes in ROLE_SCOPES.items()
                if not CLI_ONLY_SCOPES.intersection(scopes)
            ],
        }
    ),
]
Expiry = Annotated[AwareDatetime, AfterValidator(_in_the_future)]


class ApiKeyCreate(RequestBody):
    """A new key, with either ``scopes`` or the scopes of a ``role``, never both.

    ``expires_at`` has to be said; null means never.
    """

    model_config = ConfigDict(extra="forbid")

    name: KeyName
    scopes: Scopes | None = None
    role: KeyRole | None = None
    expires_at: Expiry | None

    @model_validator(mode="after")
    def _either_role_or_scopes(self) -> Self:
        if (self.role is None) == (self.scopes is None):
            raise PydanticCustomError("role_or_scopes", "give either scopes or a role")
        return self

    def granted_scopes(self) -> list[str]:
        return list(ROLE_SCOPES[self.role]) if self.role else self.scopes or []


class ApiKeyRotate(RequestBody):
    """How long the old key goes on working; 0 revokes it at once.

    ``expires_at`` is the new key's; left out, it is that of the old key.
    """

    model_config = ConfigDict(extra="forbid")

    overlap_seconds: Annotated[int, Field(strict=True, ge=0, le=MAX_OVERLAP_SECONDS)]
    expires_at: Expiry | None = None


class ApiKeyResponse(BaseModel):
    """One key, without its secret, which nobody can read again."""

    id: UUID
    name: str
    key_prefix: str
    scopes: list[str]
    status: KeyStatus
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None
    replaced_by_id: UUID | None

    @field_serializer(
        "created_at", "last_used_at", "expires_at", "revoked_at", when_used="json"
    )
    def serialize_time(self, value: datetime | None) -> str | None:
        if value is None:
            return None
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class ApiKeyListResponse(BaseModel):
    """One page of the tenant's keys."""

    items: list[ApiKeyResponse]
    limit: int
    offset: int


class IssuedApiKeyResponse(BaseModel):
    """A new key and its secret, which is shown only here."""

    api_key: ApiKeyResponse
    secret: str


def _session(request: Request) -> Generator[Session, None, None]:
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        yield session


DatabaseSession = Annotated[Session, Depends(_session)]


def _key_response(key: ApiKey) -> ApiKeyResponse:
    return ApiKeyResponse(
        id=key.id,
        name=key.name,
        key_prefix=key.key_prefix,
        scopes=key.scopes,
        status=key_status(key, datetime.now(UTC)),
        created_at=key.created_at,
        last_used_at=key.last_used_at,
        expires_at=key.expires_at,
        revoked_at=key.revoked_at,
        replaced_by_id=key.replaced_by_id,
    )


def _issued_response(issued: IssuedKey, response: Response) -> IssuedApiKeyResponse:
    response.headers["Cache-Control"] = "no-store"
    return IssuedApiKeyResponse(api_key=_key_response(issued.key), secret=issued.secret)


def _login_session(principal: Principal) -> UUID | None:
    return principal.session_id if isinstance(principal, UserPrincipal) else None


@contextmanager
def _http_errors(principal: Principal) -> Generator[None]:
    """Turn a refused change into its documented answer, in words that fit the caller."""
    is_person = isinstance(principal, UserPrincipal)
    try:
        yield
    except CallerInactiveError:
        raise invalid_api_key() from None
    except SessionEndedError:
        raise invalid_session() from None
    except RoleLostError:
        raise insufficient_scope(principal) from None
    except CallerReplacedError:
        raise APIError(
            status_code=403,
            code="API_KEY_REPLACED",
            message=(
                "The calling API key has been rotated and can no longer manage API "
                "keys. Use its successor."
            ),
        ) from None
    except KeyNotFoundError:
        raise APIError(
            status_code=404,
            code="API_KEY_NOT_FOUND",
            message="The API key was not found.",
        ) from None
    except ScopeNotHeldError:
        raise APIError(
            status_code=403,
            code="API_KEY_SCOPE_NOT_HELD",
            message=(
                "The change needs a permission that your role does not have or may not "
                "give to a key. Use the admin CLI."
                if is_person
                else "The change needs a permission that the calling API key does not "
                "have. A new key with key:write can only be created with the admin CLI."
            ),
        ) from None
    except KeyInUseError:
        raise APIError(
            status_code=409,
            code="API_KEY_IN_USE",
            message="An API key cannot revoke itself. Rotate it with no overlap.",
        ) from None
    except KeyInactiveError:
        raise APIError(
            status_code=409,
            code="API_KEY_INACTIVE",
            message="The API key is revoked or has expired.",
        ) from None
    except KeyAlreadyRotatedError:
        raise APIError(
            status_code=409,
            code="API_KEY_ALREADY_ROTATED",
            message="The API key has already been rotated.",
        ) from None
    except ExpiryNotAllowedError:
        raise APIError(
            status_code=403,
            code="API_KEY_EXPIRY_NOT_ALLOWED",
            message=(
                "An API key that a person creates must have an end, at most "
                f"{MAX_PERSON_KEY_LIFE.days} days ahead."
                if is_person
                else "The new API key must not outlive the calling API key or, if it has "
                "key:write, the API key that it replaces."
            ),
        ) from None


@router.get("", response_model=ApiKeyListResponse)
def list_api_keys(
    principal: KeyReader,
    session: DatabaseSession,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> ApiKeyListResponse:
    """List the tenant's keys, oldest first; never a secret or its hash."""
    keys = list_keys(session, tenant_id=principal.tenant_id, limit=limit, offset=offset)
    return ApiKeyListResponse(
        items=[_key_response(key) for key in keys], limit=limit, offset=offset
    )


@router.get("/{api_key_id}", response_model=ApiKeyResponse)
def get_api_key(
    api_key_id: UUID, principal: KeyReader, session: DatabaseSession
) -> ApiKeyResponse:
    """Return one key only when it belongs to the authenticated tenant."""
    with _http_errors(principal):
        key = get_key(session, tenant_id=principal.tenant_id, key_id=api_key_id)
    return _key_response(key)


@router.post(
    "", response_model=IssuedApiKeyResponse, status_code=status.HTTP_201_CREATED
)
def create_api_key(
    body: ApiKeyCreate,
    principal: KeyWriter,
    session: DatabaseSession,
    response: Response,
) -> IssuedApiKeyResponse:
    """Create a key with scopes that the caller has too, except ``key:write``.

    A person gives scopes of their role, and an end at most 90 days ahead.
    """
    with _http_errors(principal), session.begin():
        issued = create_key(
            session,
            principal.actor,
            tenant_id=principal.tenant_id,
            name=body.name,
            scopes=body.granted_scopes(),
            expires_at=body.expires_at,
            session_id=_login_session(principal),
        )
    return _issued_response(issued, response)


@router.post(
    "/{api_key_id}/rotate",
    response_model=IssuedApiKeyResponse,
    status_code=status.HTTP_201_CREATED,
)
def rotate_api_key(
    api_key_id: UUID,
    body: ApiKeyRotate,
    principal: KeyRotator,
    session: DatabaseSession,
    response: Response,
) -> IssuedApiKeyResponse:
    """Replace a key with a new one of the same name and scopes.

    A key can rotate itself, and then no longer manages keys. A lost answer cannot be
    asked for again.
    """
    with _http_errors(principal), session.begin():
        issued = rotate_key(
            session,
            principal.actor,
            tenant_id=principal.tenant_id,
            key_id=api_key_id,
            overlap_seconds=body.overlap_seconds,
            new_expiry="expires_at" in body.model_fields_set,
            expires_at=body.expires_at,
        )
    return _issued_response(issued, response)


@router.post("/{api_key_id}/revoke", status_code=status.HTTP_204_NO_CONTENT)
def revoke_api_key(
    api_key_id: UUID, principal: KeyWriter, session: DatabaseSession
) -> None:
    """End a key at once. Repeating it changes nothing."""
    with _http_errors(principal), session.begin():
        revoke_key(
            session,
            principal.actor,
            tenant_id=principal.tenant_id,
            key_id=api_key_id,
            session_id=_login_session(principal),
        )
