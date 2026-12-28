"""Tenant-scoped routes for persistent browser sessions (ADR-0020).

No answer holds a saved state, a data key, an object key or a link to either.
"""

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_serializer,
)
from sqlalchemy.orm import Session

from browserfleet_api.auth import Principal, require_access
from browserfleet_api.db.models import MAX_REGION_LENGTH
from browserfleet_api.errors import APIError
from browserfleet_api.request_body import RequestBody
from browserfleet_api.sessions import service
from browserfleet_api.workers.pools import (
    MAX_POOL_NAME,
    PoolNotFoundError,
    check_name,
    check_region,
)

router = APIRouter(prefix="/api/v1/sessions", tags=["sessions"])
SessionReader = Annotated[Principal, Depends(require_access("session:read"))]
# Admin: it decides which approved code may act with a saved login.
SessionWriter = Annotated[Principal, Depends(require_access("session:write"))]

# The largest OFFSET that PostgreSQL accepts.
_MAX_OFFSET = 2**63 - 1


def _name(value: str) -> str:
    return check_name(value, service.MAX_SESSION_NAME)


def _pool_name(value: str) -> str:
    return check_name(value, MAX_POOL_NAME)


def _origin(value: str) -> str:
    if not service.is_exact_origin(value):
        raise ValueError(
            "must be a website as a browser writes it, such as "
            "https://portal.example.com or https://portal.example.com:8443: lower "
            "case, no path, no final slash, no wildcard, no default port"
        )
    return value


def _unique(values: list[str]) -> list[str]:
    if len(values) != len(set(values)):
        raise ValueError("must not name anything twice")
    return values


SessionName = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=service.MAX_SESSION_NAME
    ),
    AfterValidator(_name),
]
# As a family's name is stored: trimmed, at most 160 characters.
WorkflowName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)
]
Origin = Annotated[
    str,
    StringConstraints(max_length=service.MAX_ORIGIN_LENGTH),
    AfterValidator(_origin),
]
PoolName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_POOL_NAME),
    AfterValidator(_pool_name),
]
Region = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=MAX_REGION_LENGTH
    ),
    AfterValidator(check_region),
]


def _seconds(value: timedelta) -> int:
    return int(value.total_seconds())


IdleSeconds = Annotated[
    int,
    Field(
        strict=True,
        ge=_seconds(service.MIN_TIMEOUT),
        le=_seconds(service.MAX_IDLE),
    ),
]
LifetimeSeconds = Annotated[
    int,
    Field(
        strict=True,
        ge=_seconds(service.MIN_TIMEOUT),
        le=_seconds(service.MAX_LIFETIME),
    ),
]


class SessionCreate(RequestBody):
    """A new session with no saved state yet. The tenant comes from the credential."""

    model_config = ConfigDict(extra="forbid")

    name: SessionName
    browser: Literal["chromium"] = "chromium"
    # Names of workflow families that may run with the saved login.
    workflows: Annotated[
        list[WorkflowName],
        Field(min_length=1, max_length=service.MAX_WORKFLOWS),
        AfterValidator(_unique),
    ]
    # Websites whose cookies and storage are restored and saved.
    origins: Annotated[
        list[Origin],
        Field(min_length=1, max_length=service.MAX_ORIGINS),
        AfterValidator(_unique),
    ]
    worker_pool: PoolName | None = None
    # Empty: any region.
    regions: Annotated[
        list[Region],
        Field(max_length=service.MAX_REGIONS),
        AfterValidator(_unique),
    ] = Field(default_factory=list[str])
    idle_timeout_seconds: IdleSeconds = _seconds(service.DEFAULT_IDLE)
    max_lifetime_seconds: LifetimeSeconds = _seconds(service.DEFAULT_LIFETIME)


class _Times(BaseModel):
    @field_serializer(
        "created_at",
        "expires_at",
        "idle_expires_at",
        "last_used_at",
        "revoked_at",
        "restore_failed_at",
        "released_at",
        when_used="json",
        check_fields=False,
    )
    def serialize_time(self, value: datetime | None) -> str | None:
        if value is None:
            return None
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class SessionResponse(_Times):
    """What is known about a session. Never what it holds."""

    id: UUID
    name: str
    browser: str
    status: service.SessionStatus
    workflows: list[str]
    origins: list[str]
    worker_pool: str | None
    regions: list[str]
    idle_timeout_seconds: int
    created_at: datetime
    expires_at: datetime | None
    idle_expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None
    # When a run could not open the saved state: ``needs_reset`` until a reset.
    restore_failed_at: datetime | None
    # Null while there is no saved state.
    state_version: int | None
    # The job whose run has the session now.
    current_job_id: UUID | None


class SessionListResponse(BaseModel):
    items: list[SessionResponse]
    limit: int
    offset: int


class SessionLeaseResponse(_Times):
    """One run that had the session."""

    job_id: UUID
    worker_id: UUID
    status: str
    created_at: datetime
    released_at: datetime | None
    # What became of the state; null while the run has the session.
    outcome: str | None
    not_saved_reason: str | None
    base_version: int | None
    saved_version: int | None


class SessionHistoryResponse(BaseModel):
    items: list[SessionLeaseResponse]
    limit: int
    offset: int


def _session(request: Request) -> Generator[Session, None, None]:
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        yield session


DatabaseSession = Annotated[Session, Depends(_session)]


def _response(view: service.SessionView) -> SessionResponse:
    row = view.row
    return SessionResponse(
        id=row.id,
        name=row.name,
        browser=row.browser,
        status=view.status,
        workflows=row.allowed_workflows,
        origins=row.allowed_origins,
        worker_pool=view.worker_pool,
        regions=row.allowed_regions,
        idle_timeout_seconds=row.idle_timeout_seconds,
        created_at=row.created_at,
        expires_at=row.expires_at,
        idle_expires_at=view.idle_expires_at,
        last_used_at=row.last_used_at,
        revoked_at=row.revoked_at,
        restore_failed_at=row.restore_failed_at,
        # An expired session's state is destroyed, though the row still names it.
        state_version=(
            None
            if view.status in ("revoked", "expired") or row.storage_version is None
            else int(row.storage_version)
        ),
        current_job_id=view.current_job_id,
    )


def _not_found() -> APIError:
    return APIError(
        status_code=404,
        code="SESSION_NOT_FOUND",
        message="The session was not found.",
    )


def _require_sessions_on(request: Request) -> None:
    """A key file to wrap data keys with and storage for the states."""
    if (
        getattr(request.app.state, "session_keys", None) is None
        or getattr(request.app.state, "artifact_store", None) is None
    ):
        raise APIError(
            status_code=503,
            code="SESSIONS_DISABLED",
            message="Persistent sessions are not set up on this server.",
        )


@router.post("", response_model=SessionResponse, status_code=status.HTTP_201_CREATED)
def create_session(
    request: Request,
    body: SessionCreate,
    principal: SessionWriter,
    session: DatabaseSession,
) -> SessionResponse:
    """Make a session. Its lists cannot be changed: make a new one for that."""
    _require_sessions_on(request)
    try:
        with session.begin():
            row = service.create_session(
                session,
                principal.actor,
                tenant_id=principal.tenant_id,
                name=body.name,
                browser=body.browser,
                workflows=body.workflows,
                origins=body.origins,
                worker_pool=body.worker_pool,
                regions=body.regions,
                idle_timeout=timedelta(seconds=body.idle_timeout_seconds),
                max_lifetime=timedelta(seconds=body.max_lifetime_seconds),
            )
            view = service.get_session(
                session, tenant_id=principal.tenant_id, session_id=row.id
            )
            result = _response(view)
    except service.UnknownWorkflowError:
        raise APIError(
            status_code=422,
            code="UNKNOWN_WORKFLOW",
            message="workflows names a workflow that this tenant does not have.",
        ) from None
    except PoolNotFoundError:
        raise APIError(
            status_code=422,
            code="UNKNOWN_WORKER_POOL",
            message="worker_pool names no worker pool of this tenant.",
        ) from None
    except service.SessionNameTakenError:
        raise APIError(
            status_code=409,
            code="SESSION_NAME_TAKEN",
            message="The tenant already has, or had, a session with this name.",
        ) from None
    return result


@router.get("", response_model=SessionListResponse)
def list_sessions(
    principal: SessionReader,
    session: DatabaseSession,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> SessionListResponse:
    """The tenant's sessions, oldest first, also revoked and expired ones."""
    views = service.list_sessions(
        session, tenant_id=principal.tenant_id, limit=limit, offset=offset
    )
    return SessionListResponse(
        items=[_response(view) for view in views], limit=limit, offset=offset
    )


@router.get("/{session_id}", response_model=SessionResponse)
def get_session(
    session_id: UUID, principal: SessionReader, session: DatabaseSession
) -> SessionResponse:
    try:
        view = service.get_session(
            session, tenant_id=principal.tenant_id, session_id=session_id
        )
    except service.SessionNotFoundError:
        raise _not_found() from None
    return _response(view)


@router.get("/{session_id}/history", response_model=SessionHistoryResponse)
def get_session_history(
    session_id: UUID,
    principal: SessionReader,
    session: DatabaseSession,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> SessionHistoryResponse:
    """The runs that had the session, newest first. Those of deleted jobs are gone."""
    try:
        leases = service.history(
            session,
            tenant_id=principal.tenant_id,
            session_id=session_id,
            limit=limit,
            offset=offset,
        )
    except service.SessionNotFoundError:
        raise _not_found() from None
    return SessionHistoryResponse(
        items=[
            SessionLeaseResponse.model_validate(lease, from_attributes=True)
            for lease in leases
        ],
        limit=limit,
        offset=offset,
    )


@router.post("/{session_id}/revoke", response_model=SessionResponse)
def revoke_session(
    session_id: UUID, principal: SessionWriter, session: DatabaseSession
) -> SessionResponse:
    """End the session for good and cancel the run that has it. Safe to repeat.

    This does not log out at the website.
    """
    try:
        with session.begin():
            job_id = service.revoke_session(
                session,
                principal.actor,
                tenant_id=principal.tenant_id,
                session_id=session_id,
            )
    except service.SessionNotFoundError:
        raise _not_found() from None
    # After the commit: a placement locks the job before the session. If this fails,
    # the session stays revoked and a repeat of the request tries again.
    if job_id is not None:
        with session.begin():
            service.cancel_revoked_run(
                session,
                principal.actor,
                tenant_id=principal.tenant_id,
                job_id=job_id,
            )
    return _response(
        service.get_session(
            session, tenant_id=principal.tenant_id, session_id=session_id
        )
    )


@router.post("/{session_id}/reset", response_model=SessionResponse)
def reset_session(
    session_id: UUID, principal: SessionWriter, session: DatabaseSession
) -> SessionResponse:
    """Throw the saved state away; the next run starts without one."""
    try:
        with session.begin():
            service.reset_session(
                session,
                principal.actor,
                tenant_id=principal.tenant_id,
                session_id=session_id,
            )
    except service.SessionNotFoundError:
        raise _not_found() from None
    except service.SessionUnavailableError:
        raise APIError(
            status_code=409,
            code="SESSION_UNAVAILABLE",
            message="The session is revoked or expired. Make a new one.",
        ) from None
    return _response(
        service.get_session(
            session, tenant_id=principal.tenant_id, session_id=session_id
        )
    )
