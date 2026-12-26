"""Read the audit log of one tenant, newest first; for the route and the admin CLI."""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.audit.actions import Action, TargetType
from browserfleet_api.db.models import AuditLog

MAX_PAGE = 1000


def find_entries(
    session: Session,
    *,
    tenant_id: UUID,
    limit: int,
    offset: int = 0,
    action: Action | None = None,
    target_type: TargetType | None = None,
    target_id: UUID | None = None,
    actor_api_key_id: UUID | None = None,
    actor_user_id: UUID | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
) -> Sequence[AuditLog]:
    """``created_from`` is included, ``created_to`` is not."""
    statement = select(AuditLog).where(AuditLog.tenant_id == tenant_id)
    if action is not None:
        statement = statement.where(AuditLog.action == action.value)
    if target_type is not None:
        statement = statement.where(AuditLog.target_type == target_type.value)
    if target_id is not None:
        statement = statement.where(AuditLog.target_id == target_id)
    if actor_api_key_id is not None:
        statement = statement.where(AuditLog.actor_api_key_id == actor_api_key_id)
    if actor_user_id is not None:
        statement = statement.where(AuditLog.actor_user_id == actor_user_id)
    if created_from is not None:
        statement = statement.where(AuditLog.created_at >= created_from)
    if created_to is not None:
        statement = statement.where(AuditLog.created_at < created_to)
    return session.scalars(
        statement.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
