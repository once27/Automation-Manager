"""Versioned, bounded WebSocket message contracts for worker connections."""

import math
import re
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, Self, cast
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    field_serializer,
    field_validator,
    model_validator,
)

PROTOCOL_VERSION = "v1"
MAX_MESSAGE_BYTES = 64 * 1024
# What a worker says it understands, in ``worker.register``. The API sends a
# message type only to a connection that declared the feature for it, because a
# worker that does not know a message type stops for good.
FEATURE_JOB_LEASE = "job.lease"  # waits for ``job.lease.renew`` before running
FEATURE_REPORT_ACK = "job.report.ack"  # holds reports until ``job.report.ack``
FEATURE_JOB_CANCEL = "job.cancel"  # stops a job on ``job.cancel``
FEATURE_ARTIFACT_CHECKSUM = "artifact.checksum"  # declares the checksum of an upload
FEATURE_JOB_ARTIFACTS = "job.artifacts"  # uploads files after a job's result
# Takes the IDs of a run in its dispatch, and says how long its steps took if asked.
FEATURE_JOB_CONTEXT = "job.context"
# Restores and saves the state of a persistent session: takes ``session`` in the grant
# and reports ``session_state``. Declared only by a worker configured for sessions,
# and only together with ``FEATURE_JOB_CONTEXT``.
FEATURE_SESSION_STATE = "session.state"
# Has a secrets folder: sends the names in it as ``capabilities.secret_names`` and takes
# ``secrets`` in a dispatch (ADR-0019).
FEATURE_JOB_SECRETS = "job.secrets"
# ``error_code`` of a ``job.failed`` whose workflow never started: the saved state could
# not be restored, or the session cannot be used.
ERROR_SESSION_RESTORE_FAILED = "SESSION_RESTORE_FAILED"
ERROR_SESSION_UNAVAILABLE = "SESSION_UNAVAILABLE"
CANCEL_REQUESTED_REASON = "cancel_requested"
# The run was declared lost while the worker was away.
LEASE_LOST_REASON = "lease_lost"
WORKER_DISABLED_REASON = "worker_disabled"
SUPPORTED_WORKER_MESSAGE_TYPES = frozenset(
    {
        "worker.register",
        "worker.heartbeat",
        "worker.draining",
        "job.accepted",
        "job.rejected",
        "job.started",
        "job.progress",
        "job.steps",
        "job.completed",
        "job.failed",
        "job.cancelled",
        "job.artifacts.ready",
        "job.artifacts.uploaded",
    }
)


_CHECKSUM = re.compile(r"sha256:[0-9a-f]{64}")


def _declared_checksum(value: Any) -> str | None:
    """None, which no file has, for anything that is not a SHA-256.

    Not an error: a bad checksum must not cost a job its outcome.
    """
    if isinstance(value, str) and _CHECKSUM.fullmatch(value):
        return value
    return None


DeclaredChecksum = Annotated[str | None, BeforeValidator(_declared_checksum)]
# By artifact ID. A missing one was not declared; None was, and matches nothing.
ArtifactChecksums = dict[UUID, DeclaredChecksum]

# The longest a job may run, so no launch of a job's browser takes longer.
MAX_BROWSER_LAUNCH_MS = 3_600_000


def _launch_time(value: Any) -> int | None:
    """None for what cannot be a launch time. Not an error, as for a checksum."""
    if type(value) is int and 0 <= value <= MAX_BROWSER_LAUNCH_MS:
        return value
    return None


# How long the browser took to start. Only a number for the metrics (ADR-0011).
BrowserLaunchMs = Annotated[int | None, BeforeValidator(_launch_time)]


class ProtocolValidationError(ValueError):
    """Raised when a worker message does not satisfy the stable protocol."""


def _to_utc(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except OverflowError as error:
        # Pydantic reports only ValueError from a validator as invalid input.
        raise ValueError("timestamp is outside the supported range") from error


class MessageEnvelope(BaseModel):
    """Common protocol metadata carried by every worker WebSocket message."""

    model_config = ConfigDict(extra="forbid")

    protocol_version: Literal["v1"]
    message_id: UUID
    message_type: str = Field(min_length=1, max_length=80)
    timestamp: datetime
    worker_id: UUID | None = None
    correlation_id: UUID | None = None
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("timestamp")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("must include a timezone offset")
        return _to_utc(value)


class WorkflowRef(BaseModel):
    """Approved workflow identifier and version reference."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)
    version: str = Field(min_length=1, max_length=40)


class RegistrationPayload(BaseModel):
    """Capabilities and immutable identity properties reported on connection."""

    model_config = ConfigDict(extra="forbid")

    worker_name: str = Field(min_length=1, max_length=120)
    hostname: str | None = Field(default=None, min_length=1, max_length=255)
    platform: str = Field(min_length=1, max_length=30)
    environment: str = Field(min_length=1, max_length=40)
    worker_version: str = Field(min_length=1, max_length=30)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    resources: dict[str, Any] = Field(default_factory=dict)
    active_execution_ids: list[UUID] = Field(
        default_factory=lambda: list[UUID](), max_length=100
    )
    features: list[Annotated[str, Field(min_length=1, max_length=50)]] = Field(
        default_factory=lambda: list[str](), max_length=20
    )
    workflows: list[WorkflowRef] = Field(
        default_factory=lambda: list[WorkflowRef](), max_length=500
    )

    @field_validator(
        "worker_name", "hostname", "platform", "environment", "worker_version"
    )
    @classmethod
    def require_trimmed_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("must not be blank")
        return normalized


class HeartbeatPayload(BaseModel):
    """Current worker health and capacity state reported by an active connection."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ONLINE", "BUSY", "DRAINING", "ERROR"]
    active_lease_ids: list[UUID] = Field(
        default_factory=lambda: list[UUID](), max_length=100
    )
    # ``cpu`` and ``memory``, the share in use from 0 to 1, or empty if not known.
    # Any value in a valid message is let through, and ``read_usage`` drops a bad one: refusing the
    # message would close the socket of a healthy worker.
    resource_usage: Any = Field(default_factory=dict)
    free_concurrency: int = Field(ge=0)


class DrainingPayload(BaseModel):
    """Explicit acknowledgement that the worker will not accept future work."""

    model_config = ConfigDict(extra="forbid")


class WorkerRegisteredPayload(BaseModel):
    """Authoritative Phase 3 connection configuration sent after registration."""

    model_config = ConfigDict(extra="forbid")

    worker_id: UUID
    connection_id: UUID
    heartbeat_interval_seconds: int = Field(gt=0, le=300)
    lease_duration_seconds: int = Field(gt=0, le=3600)
    protocol_version: Literal["v1"]


# Phase 4 Job Execution Models
class ExecutionSpec(BaseModel):
    """Runtime execution environment requirements for a job."""

    model_config = ConfigDict(extra="forbid")

    browser: str = Field(default="chromium", min_length=1, max_length=30)
    mode: Literal["headless", "headed"] = "headless"
    session_mode: Literal["ephemeral", "persistent"] = "ephemeral"
    timeout_seconds: int = Field(default=300, ge=1, le=3600)


class ArtifactPolicySpec(BaseModel):
    """Artifact collection policy for execution."""

    model_config = ConfigDict(extra="forbid")

    screenshots: Literal["always", "on_failure", "never"] = "on_failure"
    trace: Literal["always", "on_failure", "never"] = "on_failure"
    video: bool = False


class ArtifactUploadSpec(BaseModel):
    """Short-lived URL to which the worker may PUT one artifact."""

    model_config = ConfigDict(extra="forbid")

    artifact_id: UUID
    url: str = Field(min_length=1, max_length=4096)
    # Asks for the file's checksum in the report. Only for a worker that declared
    # ``FEATURE_ARTIFACT_CHECKSUM``, and left out for any other, which would refuse
    # the whole dispatch over a name it does not know, even with null.
    checksum: Literal["sha256"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class JobDispatchPayload(BaseModel):
    """Server job dispatch message payload sent to an eligible worker."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    attempt_number: int = Field(ge=1)
    dispatch_id: UUID
    lease_id: UUID
    lease_expires_at: datetime
    workflow: WorkflowRef
    execution: ExecutionSpec = Field(default_factory=ExecutionSpec)
    input: dict[str, Any] = Field(default_factory=dict)
    artifact_policy: ArtifactPolicySpec = Field(default_factory=ArtifactPolicySpec)
    screenshot_upload: ArtifactUploadSpec | None = None
    # What the server takes after the result (``artifacts/kinds.py``). Left out for a
    # worker that did not declare ``FEATURE_JOB_ARTIFACTS``, which would refuse the name.
    artifact_kinds: list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # For the worker's log lines, and left out for one that did not declare
    # ``FEATURE_JOB_CONTEXT``. ``trace_id`` is there only if the job is traced, and
    # asks for ``job.steps`` (ADR-0015).
    tenant_id: UUID | None = Field(default=None, exclude_if=lambda value: value is None)
    attempt_id: UUID | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    trace_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        exclude_if=lambda value: value is None,
    )

    # Names only: the workflow's name to the one in the worker's secrets folder. Left
    # out when there are none, since an older worker refuses the field. Sent only to a
    # worker that declared ``FEATURE_JOB_SECRETS``.
    secrets: dict[str, str] = Field(
        default_factory=dict, exclude_if=lambda value: not value
    )

    @field_validator("lease_expires_at")
    @classmethod
    def require_utc_expiry(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("lease_expires_at must include a UTC offset")
        return _to_utc(value)

class SessionRestore(BaseModel):
    """Where the saved state is, and the key that opens it."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    url: str = Field(min_length=1, max_length=4096, repr=False)
    key: SecretStr
    version: int = Field(ge=1)

    @field_serializer("key", when_used="json")
    def send_key(self, value: SecretStr) -> str:
        # The one place the key is written out: the message to the worker.
        return value.get_secret_value()


class SessionSave(SessionRestore):
    """Where to upload the new state, the key to seal it with and its version."""


class SessionBinding(BaseModel):
    """With ``session_id`` and a version, what a sealed state is bound to."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    generation: int = Field(ge=1)


class SessionGrant(BaseModel):
    """The session of a granted persistent run (ADR-0020).

    Only websites in ``origins`` are restored and saved. ``restore`` is null when there
    is no state yet.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    session_id: UUID
    associated: SessionBinding
    browser: str = Field(min_length=1, max_length=30)
    origins: list[Annotated[str, Field(min_length=1, max_length=300)]] = Field(
        min_length=1, max_length=20
    )
    restore: SessionRestore | None = None
    save: SessionSave


# Why a successful run did not save its state.
SessionNotSavedReason = Literal[
    "shutdown", "capture_failed", "too_large", "upload_failed", "timeout"
]


class SessionStateReport(BaseModel):
    """What became of the state of a persistent run that succeeded.

    ``version``, ``size_bytes`` and ``checksum`` (of the sealed bytes) name the upload;
    ``reason`` says why there is none.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    saved: bool
    version: int | None = Field(
        default=None, ge=1, exclude_if=lambda value: value is None
    )
    size_bytes: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    checksum: str | None = Field(
        default=None,
        pattern=r"^sha256:[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )
    reason: SessionNotSavedReason | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def require_one_outcome(self) -> Self:
        named = (self.version, self.size_bytes, self.checksum)
        if self.saved and (None in named or self.reason is not None):
            raise ValueError("a saved state is named by version, size and checksum")
        if not self.saved and (self.reason is None or named != (None, None, None)):
            raise ValueError("a state that was not saved has a reason and nothing else")
        return self


def _session_report(value: Any) -> SessionStateReport | None:
    """None for what is no valid report. Not an error, as for a checksum."""
    try:
        return SessionStateReport.model_validate(value)
    except ValueError:
        return None


# A state that cannot be read is treated as not sent: the job keeps its result.
ReportedSessionState = Annotated[
    SessionStateReport | None, BeforeValidator(_session_report)
]


class JobLeaseRenewPayload(BaseModel):
    """Server answer to ``job.accepted``: run the job, or do not.

    ``lease_expires_at`` is the lease's new end when granted, and null when not.
    """

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    granted: bool
    lease_expires_at: datetime | None = None
    # The session of a persistent run. Only in a grant, only to a worker that declared
    # ``FEATURE_SESSION_STATE``; left out otherwise, since an older worker refuses it.
    session: SessionGrant | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def require_grant_for_session(self) -> Self:
        if self.session is not None and not self.granted:
            raise ValueError("only a granted run is given a session")
        return self


class JobReportAckPayload(BaseModel):
    """Server confirmation that a worker's report was dealt with.

    Sent for ``job.rejected``, ``job.completed``, ``job.failed``, ``job.cancelled`` and
    ``job.artifacts.uploaded``, including a report that was ignored because the job had
    moved on. ``message_id`` is the ``message_id`` of the report.
    """

    model_config = ConfigDict(extra="forbid")

    message_id: UUID
    job_id: UUID


class JobCancelPayload(BaseModel):
    """Server request to stop one job. Safe to repeat; a stale one is ignored."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    reason: str = Field(min_length=1, max_length=80)


class JobAcceptedPayload(BaseModel):
    """Worker acknowledgement accepting a dispatched execution lease."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    execution_id: UUID
    accepted: bool = True


class JobRejectedPayload(BaseModel):
    """Worker explicit rejection of a dispatched job."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    reason: str = Field(min_length=1, max_length=500)


class JobStartedPayload(BaseModel):
    """Worker notification that browser context is prepared and execution begun."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    execution_id: UUID
    started_at: datetime

    @field_validator("started_at")
    @classmethod
    def require_utc_started(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("started_at must include a UTC offset")
        return _to_utc(value)


class JobProgressPayload(BaseModel):
    """Periodic execution progress report."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    execution_id: UUID
    percent: int = Field(ge=0, le=100)
    message: str | None = Field(default=None, max_length=500)


class JobStep(BaseModel):
    """One step of a run, in milliseconds from the moment the grant arrived."""

    model_config = ConfigDict(extra="forbid")

    # Text, not a fixed set: one this server does not know is shown as ``other``.
    name: str = Field(min_length=1, max_length=40)
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    ok: bool


class JobStepsPayload(BaseModel):
    """What a run spent its time on, for its trace. Sent once, just before the outcome.

    Only for a dispatch with a ``trace_id``. Advisory: it changes nothing about the job.
    """

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    execution_id: UUID
    steps: list[JobStep] = Field(min_length=1, max_length=20)


class JobCompletedPayload(BaseModel):
    """Worker report of successful workflow execution and structured results."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    execution_id: UUID
    started_at: datetime
    finished_at: datetime
    duration_ms: int = Field(ge=0)
    result: dict[str, Any] = Field(default_factory=dict)
    artifact_ids: list[UUID] = Field(default_factory=lambda: list[UUID]())
    artifact_checksums: ArtifactChecksums = Field(
        default_factory=lambda: ArtifactChecksums(), max_length=10
    )
    browser_launch_ms: BrowserLaunchMs = None
    # What became of the state of a persistent session; absent for any other run.
    session_state: ReportedSessionState = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @field_validator("started_at", "finished_at")
    @classmethod
    def require_utc_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must include a UTC offset")
        return _to_utc(value)


class JobFailedPayload(BaseModel):
    """Worker report of failed workflow execution or unrecoverable error.

    ``workflow_started`` says whether the workflow had begun, and so whether a run
    that was cut short may have done something. Absent (an older worker, or a
    failure of the job's task) is read as "it may have begun".
    """

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    execution_id: UUID
    started_at: datetime | None = None
    finished_at: datetime
    error_code: str = Field(min_length=1, max_length=80)
    error_message: str = Field(min_length=1, max_length=2000)
    artifact_ids: list[UUID] = Field(default_factory=lambda: list[UUID](), max_length=10)
    artifact_checksums: ArtifactChecksums = Field(
        default_factory=lambda: ArtifactChecksums(), max_length=10
    )
    workflow_started: bool | None = None
    browser_launch_ms: BrowserLaunchMs = None

    @field_validator("started_at", "finished_at")
    @classmethod
    def require_utc_timestamp(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must include a UTC offset")
        return _to_utc(value)


class JobCancelledPayload(BaseModel):
    """Worker report that it stopped a granted run on request.

    ``workflow_started`` says whether the workflow had begun, and so whether what
    it did is unknown. ``job.started`` cannot: it is advisory and can be lost.
    """

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    execution_id: UUID
    finished_at: datetime
    workflow_started: bool
    browser_launch_ms: BrowserLaunchMs = None

    @field_validator("finished_at")
    @classmethod
    def require_utc_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must include a UTC offset")
        return _to_utc(value)


class JobArtifactFile(BaseModel):
    """One file of a run, as the worker that made it describes it."""

    model_config = ConfigDict(extra="forbid")

    # Text, not a fixed set: a kind this server does not know is ignored.
    kind: str = Field(min_length=1, max_length=40)
    size_bytes: int = Field(ge=0)
    checksum: DeclaredChecksum


class JobArtifactsPayload(BaseModel):
    """Files of a run that has ended.

    ``job.artifacts.ready`` asks for links to upload them; ``job.artifacts.uploaded``
    says that they were uploaded. Both may be repeated.
    """

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    execution_id: UUID
    files: list[JobArtifactFile] = Field(min_length=1, max_length=10)


class JobArtifactLink(BaseModel):
    """A signed URL to which the worker may PUT the file of this kind."""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(min_length=1, max_length=40)
    url: str = Field(min_length=1, max_length=4096)


class JobArtifactUploadUrlPayload(BaseModel):
    """The answer to ``job.artifacts.ready``, whose ``message_id`` it carries.

    A kind without a link is not wanted: the worker gives that file up.
    """

    model_config = ConfigDict(extra="forbid")

    message_id: UUID
    job_id: UUID
    uploads: list[JobArtifactLink] = Field(max_length=10)


def _storable(value: Any) -> Any:
    """Drop what PostgreSQL cannot store: U+0000 in text, NaN and infinity in JSON."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, float):
        # null is what the shipped worker's encoder sends for these.
        return value if math.isfinite(value) else None
    if isinstance(value, list):
        return [_storable(item) for item in cast(list[Any], value)]
    if isinstance(value, dict):
        return {
            _storable(key): _storable(item)
            for key, item in cast(dict[Any, Any], value).items()
        }
    return value


def parse_worker_message(raw_text: str) -> tuple[MessageEnvelope, BaseModel]:
    """Decode one bounded worker message and its type-specific payload."""
    if len(raw_text.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ProtocolValidationError("message exceeds the maximum allowed size")
    try:
        envelope = MessageEnvelope.model_validate_json(raw_text)
    except ValueError as error:
        raise ProtocolValidationError("message does not match the protocol") from error

    if envelope.message_type not in SUPPORTED_WORKER_MESSAGE_TYPES:
        raise ProtocolValidationError("message type is not supported")
    payload = _storable(envelope.payload)
    # Text that was only NULs must not turn a job's outcome into an invalid report.
    if envelope.message_type == "job.failed":
        if payload.get("error_code") == "":
            payload["error_code"] = "EXECUTION_ERROR"
        if not payload.get("error_message"):
            payload["error_message"] = payload.get("error_code")
    if envelope.message_type == "job.rejected" and payload.get("reason") == "":
        payload["reason"] = "no reason given"
    try:
        if envelope.message_type == "worker.register":
            return envelope, RegistrationPayload.model_validate(payload)
        if envelope.message_type == "worker.heartbeat":
            return envelope, HeartbeatPayload.model_validate(payload)
        if envelope.message_type == "worker.draining":
            return envelope, DrainingPayload.model_validate(payload)
        if envelope.message_type == "job.accepted":
            return envelope, JobAcceptedPayload.model_validate(payload)
        if envelope.message_type == "job.rejected":
            return envelope, JobRejectedPayload.model_validate(payload)
        if envelope.message_type == "job.started":
            return envelope, JobStartedPayload.model_validate(payload)
        if envelope.message_type == "job.progress":
            return envelope, JobProgressPayload.model_validate(payload)
        if envelope.message_type == "job.steps":
            return envelope, JobStepsPayload.model_validate(payload)
        if envelope.message_type == "job.completed":
            return envelope, JobCompletedPayload.model_validate(payload)
        if envelope.message_type == "job.failed":
            return envelope, JobFailedPayload.model_validate(payload)
        if envelope.message_type == "job.cancelled":
            return envelope, JobCancelledPayload.model_validate(payload)
        if envelope.message_type in ("job.artifacts.ready", "job.artifacts.uploaded"):
            return envelope, JobArtifactsPayload.model_validate(payload)
        raise ProtocolValidationError(f"unhandled message type: {envelope.message_type}")
    except ValueError as error:
        raise ProtocolValidationError("message payload does not match the protocol") from error


def server_envelope(
    *,
    message_type: str,
    worker_id: UUID,
    payload: BaseModel | dict[str, Any],
    correlation_id: UUID | None = None,
) -> MessageEnvelope:
    """Build a current-version server-to-worker envelope."""
    serialized_payload = (
        payload.model_dump(mode="json")
        if isinstance(payload, BaseModel)
        else payload
    )
    return MessageEnvelope(
        protocol_version=PROTOCOL_VERSION,
        message_id=uuid4(),
        message_type=message_type,
        timestamp=datetime.now(UTC),
        worker_id=worker_id,
        correlation_id=correlation_id,
        payload=serialized_payload,
    )


def job_cancel_envelope(worker_id: UUID, payload: JobCancelPayload) -> MessageEnvelope:
    """Only for a connection that declared ``FEATURE_JOB_CANCEL``."""
    return server_envelope(
        message_type="job.cancel",
        worker_id=worker_id,
        payload=payload,
        correlation_id=payload.job_id,
    )
