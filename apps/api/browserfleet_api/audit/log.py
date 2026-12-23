"""Write the audit log: one row for each recorded change or link (ADR-0013).

The row is added to the transaction of the change, so there is never one without the
other: a change that cannot be recorded does not happen. Record it last, while the
change's own locks are held; the row takes only key-share locks, on the tenant and
the key, which hold up neither jobs nor requests.
"""

import getpass
import json
import logging
import socket
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import func
from sqlalchemy.orm import Session

from browserfleet_api.audit.actions import (
    SPECS,
    Action,
    TargetType,
    checked_details,
)
from browserfleet_api.db.models import AuditLog
from browserfleet_api.db.session import run_after_commit

logger = logging.getLogger(__name__)

_MAX_NAME = 127  # of each half of ``user@host``; the column holds 255


@dataclass(frozen=True, slots=True)
class Actor:
    """Who makes a change. Use ``APIKeyPrincipal.actor`` or ``cli_actor``."""

    type: Literal["api_key", "cli", "system"]
    api_key_id: UUID | None = None
    label: str | None = None
    request_id: UUID | None = None


# A change that BrowserFleet makes by itself.
SYSTEM = Actor("system")


def cli_actor() -> Actor:
    """The person at the admin CLI, as the operating system names them.

    A hint, not proof: whoever can reach the database can write any row, and a user
    name can be set in the environment.
    """
    return Actor("cli", label=f"{_name(getpass.getuser)}@{_name(socket.gethostname)}")


def _name(find: Callable[[], str]) -> str:
    try:
        found = find()
    except Exception:  # noqa: BLE001  (which error depends on the system)
        found = ""
    # Not printable: control characters, and what PostgreSQL cannot store.
    text = "".join(character for character in found if character.isprintable())
    return text.strip()[:_MAX_NAME] or "unknown"


def record(
    session: Session,
    actor: Actor,
    *,
    tenant_id: UUID,
    action: Action,
    target_id: UUID,
    **details: Any,
) -> None:
    """Add the row to the caller's transaction, and log it once that has committed.

    Raises ``AuditDetailError`` for details the action does not have. Never commits.
    """
    target_type = SPECS[action].target_type
    stored = checked_details(action, details)
    entry_id = uuid4()
    session.add(
        AuditLog(
            id=entry_id,
            # The clock now: the start of the transaction may be before a wait for
            # the lock, and would put two changes of one worker in the wrong order.
            created_at=func.clock_timestamp(),
            tenant_id=tenant_id,
            actor_type=actor.type,
            actor_api_key_id=actor.api_key_id,
            actor_label=actor.label,
            request_id=actor.request_id,
            action=action.value,
            target_type=target_type.value,
            target_id=target_id,
            metadata_json=stored,
        )
    )
    session.flush()
    run_after_commit(
        session,
        lambda: _log(
            entry_id, actor, tenant_id, action, target_type, target_id, stored
        ),
    )


def _log(
    entry_id: UUID,
    actor: Actor,
    tenant_id: UUID,
    action: Action,
    target_type: TargetType,
    target_id: UUID,
    details: dict[str, Any],
) -> None:
    ids: dict[str, object] = {"event": f"audit.{action}", "tenant_id": tenant_id}
    if actor.api_key_id is not None:
        ids["api_key_id"] = actor.api_key_id
    if actor.request_id is not None:
        ids["request_id"] = actor.request_id
    if target_type is TargetType.WORKER:
        ids["worker_id"] = target_id
    elif target_type is TargetType.JOB:
        ids["job_id"] = target_id
    # Every detail passed ``checked_details``, so none is text that somebody typed.
    logger.info(
        "audit entry %s: %s on %s %s by %s %s",
        entry_id,
        action.value,
        target_type.value,
        target_id,
        actor.type,
        json.dumps(details, separators=(",", ":")),
        extra=ids,
    )
