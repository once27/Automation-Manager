"""The tenant-scoped, read-only route of the audit log."""

from collections.abc import Generator
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import AwareDatetime, BaseModel, field_serializer
from sqlalchemy.orm import Session

from browserfleet_api.audit.actions import Action, TargetType
from browserfleet_api.audit.reader import MAX_PAGE, find_entries
from browserfleet_api.auth import Principal, require_access
from browserfleet_api.db.models import AuditLog

router = APIRouter(prefix="/api/v1/audit-logs", tags=["audit-logs"])
AuditReader = Annotated[Principal, Depends(require_access("audit:read"))]

# The largest OFFSET that PostgreSQL accepts.
_MAX_OFFSET = 2**63 - 1


class APIKeyActor(BaseModel):
    """A change made with one of the tenant's API keys.

    The ID is null when a downgrade of the database has dropped it.
    """

    type: Literal["api_key"] = "api_key"
    api_key_id: UUID | None


class UserActor(BaseModel):
    """A change made by a person who was logged in."""

    type: Literal["user"] = "user"
    user_id: UUID | None


class OtherActor(BaseModel):
    """The platform's operator at the admin CLI, or BrowserFleet itself.

    Which person or machine it was is the operator's business, not the tenant's.
    """

    type: Literal["cli", "system"]


class AuditLogResponse(BaseModel):
    """One recorded change."""

    id: UUID
    created_at: datetime
    actor: APIKeyActor | UserActor | OtherActor
    action: str
    target_type: str
    target_id: UUID | None
    request_id: UUID | None
    details: dict[str, Any]

    @field_serializer("created_at", when_used="json")
    def serialize_created_at(self, value: datetime) -> str:
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class AuditLogListResponse(BaseModel):
    """One page of the tenant's audit log."""

    items: list[AuditLogResponse]
    limit: int
    offset: int


def _session(request: Request) -> Generator[Session, None, None]:
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        yield session


def _response(entry: AuditLog) -> AuditLogResponse:
    actor: APIKeyActor | UserActor | OtherActor
    if entry.actor_type == "api_key":
        actor = APIKeyActor(api_key_id=entry.actor_api_key_id)
    elif entry.actor_type == "user":
        actor = UserActor(user_id=entry.actor_user_id)
    else:
        actor = OtherActor(type="cli" if entry.actor_type == "cli" else "system")
    return AuditLogResponse(
        id=entry.id,
        created_at=entry.created_at,
        actor=actor,
        action=entry.action,
        target_type=entry.target_type,
        target_id=entry.target_id,
        request_id=entry.request_id,
        details=entry.metadata_json,
    )


@router.get("", response_model=AuditLogListResponse)
def list_audit_logs(
    principal: AuditReader,
    session: Annotated[Session, Depends(_session)],
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 100,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
    action: Annotated[Action | None, Query()] = None,
    target_type: Annotated[TargetType | None, Query()] = None,
    target_id: Annotated[UUID | None, Query()] = None,
    actor_api_key_id: Annotated[
        UUID | None, Query(description="Only changes made with this API key.")
    ] = None,
    actor_user_id: Annotated[
        UUID | None, Query(description="Only changes made by this person.")
    ] = None,
    created_from: Annotated[
        AwareDatetime | None, Query(description="This time or later.")
    ] = None,
    created_to: Annotated[
        AwareDatetime | None, Query(description="Before this time.")
    ] = None,
) -> AuditLogListResponse:
    """List who changed what in the tenant, newest first.

    New entries move the later pages; a fixed ``created_to`` a little in the past
    keeps them still. An entry appears when its change commits, just after its time.
    """
    entries = find_entries(
        session,
        tenant_id=principal.tenant_id,
        limit=limit,
        offset=offset,
        action=action,
        target_type=target_type,
        target_id=target_id,
        actor_api_key_id=actor_api_key_id,
        actor_user_id=actor_user_id,
        created_from=created_from,
        created_to=created_to,
    )
    return AuditLogListResponse(
        items=[_response(entry) for entry in entries], limit=limit, offset=offset
    )
