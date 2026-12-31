"""The actions the audit log knows, and the details each one carries.

A detail is an ID, a number, a yes or no, a time, a SHA-256 checksum or a word from a
fixed list. Text that somebody typed is refused, so there is nothing to redact later: a name or a
label is read from the row that ``target_id`` names, while there is one.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, cast
from uuid import UUID

from browserfleet_api.jobs.stats import ENDED_STATES
from browserfleet_api.result_access import RESULT_ACCESS
from browserfleet_api.scopes import ROLE_SCOPES, SCOPES
from browserfleet_api.workers.provisioning import (
    WORKER_ENVIRONMENTS,
    WORKER_PLATFORMS,
)
from browserfleet_api.workflow_checksums import is_checksum

# As in ck_workers_status.
WORKER_STATUSES = (
    "REGISTERING",
    "ONLINE",
    "BUSY",
    "DRAINING",
    "OFFLINE",
    "DISABLED",
    "ERROR",
)
ACCESS_RULE_KINDS = ("group", "subject")  # as in ck_access_rules_kind
POOL_FIELDS = ("description", "labels", "max_concurrency")


class Action(StrEnum):
    TENANT_CREATED = "tenant.created"
    TENANT_SUSPENDED = "tenant.suspended"
    TENANT_RESUMED = "tenant.resumed"
    TENANT_JOB_LIMIT_CHANGED = "tenant.job_limit_changed"
    TENANT_ARTIFACT_RETENTION_CHANGED = "tenant.artifact_retention_changed"
    TENANT_ARTIFACT_CAPTURE_CHANGED = "tenant.artifact_capture_changed"
    API_KEY_CREATED = "api_key.created"
    API_KEY_ROTATED = "api_key.rotated"
    API_KEY_REVOKED = "api_key.revoked"
    API_KEY_REFUSED = "api_key.refused"
    WORKER_REGISTERED = "worker.registered"
    WORKER_ENABLED = "worker.enabled"
    WORKER_DISABLED = "worker.disabled"
    WORKER_DRAIN_REQUESTED = "worker.drain_requested"
    WORKER_POOL_CHANGED = "worker.pool_changed"
    WORKER_REGION_CHANGED = "worker.region_changed"
    WORKER_CREDENTIAL_ROTATED = "worker_credential.rotated"
    WORKER_CREDENTIAL_REVOKED = "worker_credential.revoked"
    POOL_CREATED = "worker_pool.created"
    POOL_UPDATED = "worker_pool.updated"
    WORKFLOW_CREATED = "workflow.created"
    WORKFLOW_VERSION_CREATED = "workflow.version_created"
    WORKFLOW_DISABLED = "workflow.disabled"
    WORKFLOW_CHECKSUM_CHANGED = "workflow.checksum_changed"
    WORKFLOW_RESULT_ACCESS_CHANGED = "workflow.result_access_changed"
    JOB_CANCEL_REQUESTED = "job.cancel_requested"
    JOB_RETRY_REQUESTED = "job.retry_requested"
    JOB_DELETED = "job.deleted"
    ARTIFACT_LINK_ISSUED = "artifact.link_issued"
    ACCESS_RULE_CREATED = "access_rule.created"
    ACCESS_RULE_REMOVED = "access_rule.removed"
    USER_CREATED = "user.created"
    USER_ROLE_CHANGED = "user.role_changed"
    USER_TRACE_ACCESS_CHANGED = "user.trace_access_changed"
    USER_SIGNED_IN = "user.signed_in"
    USER_DISABLED = "user.disabled"
    USER_ENABLED = "user.enabled"
    SESSION_CREATED = "session.created"
    SESSION_RESET = "session.reset"
    SESSION_REVOKED = "session.revoked"
    SESSION_EXPIRED = "session.expired"
    SESSION_USED = "session.used"
    SESSION_STATE_SAVED = "session.state_saved"
    SESSION_KEY_REWRAPPED = "session.key_rewrapped"


class TargetType(StrEnum):
    TENANT = "tenant"
    API_KEY = "api_key"
    WORKER = "worker"
    WORKER_POOL = "worker_pool"
    WORKFLOW = "workflow"
    JOB = "job"
    ARTIFACT = "artifact"
    ACCESS_RULE = "access_rule"
    USER = "user"
    SESSION = "session"


class AuditDetailError(TypeError):
    """A detail that the action does not have, lacks, or cannot hold.

    A mistake in the calling code. The message names the detail, never its value.
    """


# Return what the JSON column stores, or raise ``TypeError``.
Check = Callable[[Any], Any]


def _id(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, UUID):
        raise TypeError("must be a UUID")
    return str(value)


def _number(value: Any) -> int | None:
    if value is not None and type(value) is not int:
        raise TypeError("must be an integer")
    return value


def _flag(value: Any) -> bool:
    if type(value) is not bool:
        raise TypeError("must be a boolean")
    return value


def _time(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise TypeError("must be a time with a zone")
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _word(*allowed: str) -> Check:
    def check(value: Any) -> str:
        if not isinstance(value, str) or value not in allowed:
            raise TypeError("must be one of a fixed list of words")
        return str(value)

    return check


def _result_access(value: Any) -> str | None:
    if value is not None and value not in RESULT_ACCESS:
        raise TypeError("must be null or one of a fixed list of words")
    return value


def _checksum(value: Any) -> str | None:
    if value is not None and not is_checksum(value):
        raise TypeError("must be a SHA-256 checksum")
    return value


def _words(*allowed: str) -> Check:
    word = _word(*allowed)

    def check(value: Any) -> list[str]:
        if not isinstance(value, list | tuple):
            raise TypeError("must be a list of words")
        return [word(item) for item in cast(list[Any], value)]

    return check


@dataclass(frozen=True, slots=True)
class ActionSpec:
    target_type: TargetType
    details: Mapping[str, Check]


_PREVIOUS_STATUS: Mapping[str, Check] = {"previous_status": _word(*WORKER_STATUSES)}
_ACCESS_RULE: Mapping[str, Check] = {
    "kind": _word(*ACCESS_RULE_KINDS),
    "role": _word(*ROLE_SCOPES),
    "read_traces": _flag,
}
_WORKFLOW_VERSION: Mapping[str, Check] = {
    "version_id": _id,
    "retry_safe": _flag,
    "result_access": _result_access,  # null: not stated
}

SPECS: Mapping[Action, ActionSpec] = {
    Action.TENANT_CREATED: ActionSpec(TargetType.TENANT, {}),
    # The worker connections that were open, and are closed.
    Action.TENANT_SUSPENDED: ActionSpec(
        TargetType.TENANT, {"open_connections": _number}
    ),
    Action.TENANT_RESUMED: ActionSpec(TargetType.TENANT, {}),
    # Null means no limit.
    Action.TENANT_JOB_LIMIT_CHANGED: ActionSpec(
        TargetType.TENANT, {"old_limit": _number, "new_limit": _number}
    ),
    # Days: null means the platform's default, 0 forever. ``changed`` and ``expired``
    # count existing artifacts, and are null when it was not applied to them.
    Action.TENANT_ARTIFACT_RETENTION_CHANGED: ActionSpec(
        TargetType.TENANT,
        {
            "old_days": _number,
            "new_days": _number,
            "applied_to_existing": _flag,
            "changed": _number,
            "expired": _number,
        },
    ),
    Action.TENANT_ARTIFACT_CAPTURE_CHANGED: ActionSpec(
        TargetType.TENANT, {"old_traces": _flag, "new_traces": _flag}
    ),
    Action.API_KEY_CREATED: ActionSpec(
        TargetType.API_KEY, {"scopes": _words(*SCOPES), "expires_at": _time}
    ),
    # The target is the key that was replaced.
    Action.API_KEY_ROTATED: ActionSpec(
        TargetType.API_KEY, {"new_key_id": _id, "overlap_seconds": _number}
    ),
    Action.API_KEY_REVOKED: ActionSpec(TargetType.API_KEY, {}),
    # A real key of the tenant that no longer works; at most one per key and hour.
    Action.API_KEY_REFUSED: ActionSpec(
        TargetType.API_KEY,
        {"reason": _word("revoked", "expired", "tenant_inactive")},
    ),
    Action.WORKER_REGISTERED: ActionSpec(
        TargetType.WORKER,
        {
            "platform": _word(*WORKER_PLATFORMS),
            "environment": _word(*WORKER_ENVIRONMENTS),
            "max_concurrency": _number,
            "pool_id": _id,
        },
    ),
    Action.WORKER_ENABLED: ActionSpec(TargetType.WORKER, _PREVIOUS_STATUS),
    Action.WORKER_DISABLED: ActionSpec(TargetType.WORKER, _PREVIOUS_STATUS),
    Action.WORKER_DRAIN_REQUESTED: ActionSpec(TargetType.WORKER, _PREVIOUS_STATUS),
    Action.WORKER_POOL_CHANGED: ActionSpec(
        TargetType.WORKER, {"old_pool_id": _id, "new_pool_id": _id}
    ),
    # A region is text that an operator typed, so only whether it was removed.
    Action.WORKER_REGION_CHANGED: ActionSpec(TargetType.WORKER, {"cleared": _flag}),
    # The target is the worker, so its whole history is found with one filter. A
    # rotation ends every earlier credential: at once when the overlap is 0.
    Action.WORKER_CREDENTIAL_ROTATED: ActionSpec(
        TargetType.WORKER, {"new_credential_id": _id, "overlap_seconds": _number}
    ),
    Action.WORKER_CREDENTIAL_REVOKED: ActionSpec(
        TargetType.WORKER, {"credential_id": _id}
    ),
    Action.POOL_CREATED: ActionSpec(
        TargetType.WORKER_POOL, {"max_concurrency": _number}
    ),
    Action.POOL_UPDATED: ActionSpec(
        TargetType.WORKER_POOL,
        {
            "changed_fields": _words(*POOL_FIELDS),
            "old_max_concurrency": _number,
            "new_max_concurrency": _number,
        },
    ),
    # The target is the family; the version is a detail.
    Action.WORKFLOW_CREATED: ActionSpec(TargetType.WORKFLOW, _WORKFLOW_VERSION),
    Action.WORKFLOW_VERSION_CREATED: ActionSpec(TargetType.WORKFLOW, _WORKFLOW_VERSION),
    Action.WORKFLOW_DISABLED: ActionSpec(TargetType.WORKFLOW, {}),
    # The old one is null if it was no checksum: that is text that somebody typed.
    Action.WORKFLOW_CHECKSUM_CHANGED: ActionSpec(
        TargetType.WORKFLOW,
        {"version_id": _id, "old_checksum": _checksum, "new_checksum": _checksum},
    ),
    Action.WORKFLOW_RESULT_ACCESS_CHANGED: ActionSpec(
        TargetType.WORKFLOW,
        {
            "version_id": _id,
            "old_access": _result_access,
            "new_access": _result_access,
        },
    ),
    # Also of a job that no worker had, which is cancelled at once.
    Action.JOB_CANCEL_REQUESTED: ActionSpec(TargetType.JOB, {}),
    # What the caller sent, whether or not the retry needed it.
    Action.JOB_RETRY_REQUESTED: ActionSpec(
        TargetType.JOB, {"confirmed_unknown_outcome": _flag}
    ),
    # By the clean-up of old jobs (``jobs/retention.py``). Nothing the job held: that is
    # what was deleted.
    Action.JOB_DELETED: ActionSpec(
        TargetType.JOB,
        {
            "final_status": _word(*ENDED_STATES),
            "ended_at": _time,
            "retention_days": _number,
        },
    ),
    # The job, because an artifact's row is deleted when it expires. Nothing of the
    # link: whoever has it can fetch the file.
    Action.ARTIFACT_LINK_ISSUED: ActionSpec(TargetType.ARTIFACT, {"job_id": _id}),
    # Not which group or person: that is text of the provider's directory. It is in the
    # rule, until the rule is removed.
    Action.ACCESS_RULE_CREATED: ActionSpec(TargetType.ACCESS_RULE, _ACCESS_RULE),
    Action.ACCESS_RULE_REMOVED: ActionSpec(TargetType.ACCESS_RULE, _ACCESS_RULE),
    # At a login, by the person. The first one is also a ``user.signed_in``.
    Action.USER_CREATED: ActionSpec(
        TargetType.USER, {"role": _word(*ROLE_SCOPES), "read_traces": _flag}
    ),
    Action.USER_ROLE_CHANGED: ActionSpec(
        TargetType.USER,
        {
            # ``users.role`` allows ``owner``, which only SQL can have written.
            "old_role": _word("owner", *ROLE_SCOPES),
            "new_role": _word(*ROLE_SCOPES),
        },
    ),
    # What it is now. Before, it was the opposite.
    Action.USER_TRACE_ACCESS_CHANGED: ActionSpec(
        TargetType.USER, {"read_traces": _flag}
    ),
    Action.USER_SIGNED_IN: ActionSpec(TargetType.USER, {}),
    Action.USER_DISABLED: ActionSpec(TargetType.USER, {}),
    Action.USER_ENABLED: ActionSpec(TargetType.USER, {}),
    # A persistent browser session (ADR-0020). Not its name or websites: that is text
    # that somebody typed.
    Action.SESSION_CREATED: ActionSpec(
        TargetType.SESSION,
        {"expires_at": _time, "idle_timeout_seconds": _number},
    ),
    # The generation it has now.
    Action.SESSION_RESET: ActionSpec(TargetType.SESSION, {"generation": _number}),
    Action.SESSION_REVOKED: ActionSpec(TargetType.SESSION, {"generation": _number}),
    Action.SESSION_EXPIRED: ActionSpec(TargetType.SESSION, {}),
    # At the grant: the run that was given the saved login.
    Action.SESSION_USED: ActionSpec(
        TargetType.SESSION, {"job_id": _id, "worker_id": _id}
    ),
    Action.SESSION_STATE_SAVED: ActionSpec(
        TargetType.SESSION, {"job_id": _id, "version": _number}
    ),
    # One stored data key, by the admin CLI: which state it opens. Not the IDs of the
    # master keys: they are names that somebody typed.
    Action.SESSION_KEY_REWRAPPED: ActionSpec(
        TargetType.SESSION, {"generation": _number, "version": _number}
    ),
}


def checked_details(action: Action, details: Mapping[str, Any]) -> dict[str, Any]:
    """The details as they are stored: exactly those of the action, each checked."""
    checks = SPECS[action].details
    if details.keys() != checks.keys():
        wrong = sorted(details.keys() ^ checks.keys())
        raise AuditDetailError(f"{action}: missing or unknown details {wrong}")
    stored: dict[str, Any] = {}
    for name, check in checks.items():
        try:
            stored[name] = check(details[name])
        except TypeError as error:
            raise AuditDetailError(f"{action}: {name} {error}") from None
    return stored
