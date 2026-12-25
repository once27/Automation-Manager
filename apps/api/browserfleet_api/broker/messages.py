"""What goes through the broker: identifiers only (D2, D45, D46).

An outbox row becomes one of three things. A ``job.dispatched`` row that has a
``dispatch_id`` is a dispatch; a worker row asking for a drain or a disable or
telling that a credential was revoked or the tenant suspended, and a
``job.cancel_requested`` row that names the run to stop, is a control message;
everything else is an event for later consumers (D48). Rows written before they
carried those identifiers are only ever events (D18).
"""

import json
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

JOB_DISPATCHED = "job.dispatched"
JOB_CANCEL_REQUESTED = "job.cancel_requested"
WORKER_DRAIN_REQUESTED = "worker.drain_requested"
WORKER_DISABLED = "worker.disabled"
WORKER_CREDENTIAL_REVOKED = "worker.credential_revoked"
WORKER_TENANT_SUSPENDED = "worker.tenant_suspended"
_CONTROL_KINDS = {
    WORKER_DRAIN_REQUESTED: "drain",
    WORKER_DISABLED: "disable",
    WORKER_CREDENTIAL_REVOKED: "credential_revoked",
    # The same question for the process that holds the socket: may it stay? It reads
    # the answer from the database, so one kind is enough.
    WORKER_TENANT_SUSPENDED: "credential_revoked",
}


_JOB_KINDS = {JOB_DISPATCHED: "dispatch", JOB_CANCEL_REQUESTED: "cancel"}


class MalformedMessage(ValueError):
    """A message body that is not one this system sends."""


@dataclass(frozen=True, slots=True)
class DispatchMessage:
    tenant_id: UUID
    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    worker_id: UUID


@dataclass(frozen=True, slots=True)
class ControlMessage:
    kind: Literal["drain", "disable", "credential_revoked"]
    tenant_id: UUID
    worker_id: UUID


@dataclass(frozen=True, slots=True)
class CancelMessage:
    """A control message about one run, not about the whole worker."""

    tenant_id: UUID
    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    worker_id: UUID


@dataclass(frozen=True, slots=True)
class Outgoing:
    target: Literal["dispatch", "events"]
    routing_key: str
    body: bytes
    mandatory: bool
    kind: Literal["dispatch", "control", "event"]


def _dumps(value: dict[str, Any]) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _uuid(payload: dict[str, Any], key: str) -> UUID | None:
    value = payload.get(key)
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def classify(
    *,
    row_id: UUID,
    aggregate_type: str,
    aggregate_id: UUID,
    event_type: str,
    payload: dict[str, Any],
) -> Outgoing:
    """Decide where an outbox row goes and build its body."""
    job_kind = _JOB_KINDS.get(event_type)
    if aggregate_type == "job" and job_kind is not None:
        ids = {
            key: _uuid(payload, key)
            for key in ("tenant_id", "job_id", "dispatch_id", "lease_id", "worker_id")
        }
        if all(ids.values()):
            body = _dumps({"kind": job_kind, **{k: str(v) for k, v in ids.items()}})
            return Outgoing(
                "dispatch",
                str(ids["worker_id"]),
                body,
                True,
                "dispatch" if job_kind == "dispatch" else "control",
            )
    kind = _CONTROL_KINDS.get(event_type)
    tenant_id = _uuid(payload, "tenant_id")
    if aggregate_type == "worker" and kind is not None and tenant_id is not None:
        body = _dumps(
            {
                "kind": kind,
                "tenant_id": str(tenant_id),
                "worker_id": str(aggregate_id),
            }
        )
        return Outgoing("dispatch", str(aggregate_id), body, True, "control")
    body = _dumps(
        {
            "event_id": str(row_id),
            "event_type": event_type,
            "aggregate_type": aggregate_type,
            "aggregate_id": str(aggregate_id),
            "payload": payload,
        }
    )
    return Outgoing("events", event_type, body, False, "event")


def parse_message(body: bytes) -> DispatchMessage | ControlMessage | CancelMessage:
    """Read a body from the dispatch exchange; anything else is malformed."""
    try:
        data = json.loads(body)
        if not isinstance(data, dict):
            raise MalformedMessage("not an object")
        fields: dict[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
        kind = fields.get("kind")
        ids = {
            key: _uuid(fields, key)
            for key in ("tenant_id", "worker_id", "job_id", "dispatch_id", "lease_id")
        }
    except (ValueError, UnicodeDecodeError) as error:
        raise MalformedMessage("not valid JSON") from error
    tenant_id, worker_id = ids["tenant_id"], ids["worker_id"]
    if tenant_id is None or worker_id is None:
        raise MalformedMessage("missing identifiers")
    if kind in ("drain", "disable", "credential_revoked"):
        return ControlMessage(kind=kind, tenant_id=tenant_id, worker_id=worker_id)
    job_id, dispatch_id, lease_id = ids["job_id"], ids["dispatch_id"], ids["lease_id"]
    if kind in ("dispatch", "cancel") and job_id and dispatch_id and lease_id:
        message_type = DispatchMessage if kind == "dispatch" else CancelMessage
        return message_type(
            tenant_id=tenant_id,
            job_id=job_id,
            dispatch_id=dispatch_id,
            lease_id=lease_id,
            worker_id=worker_id,
        )
    raise MalformedMessage("unknown message kind")
