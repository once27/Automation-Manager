"""Versioned WebSocket protocol envelopes and Phase 3/4 payloads."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Self
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    SerializeAsAny,
    field_serializer,
    field_validator,
    model_validator,
)

from browserfleet_worker.config import WorkerCapabilities, WorkerResources

PROTOCOL_VERSION = "v1"
MAX_MESSAGE_BYTES = 65_536
# What this worker tells the API it understands, in ``worker.register``. The API
# sends the matching message only to a worker that said so.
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
# ``secrets`` in a dispatch (ADR-0019). Declared only by a worker that also approves a
# workflow that uses secrets.
FEATURE_JOB_SECRETS = "job.secrets"
# ``error_code`` of a ``job.failed`` whose workflow never started: the saved state could
# not be restored, or the session cannot be used.
ERROR_SESSION_RESTORE_FAILED = "SESSION_RESTORE_FAILED"
ERROR_SESSION_UNAVAILABLE = "SESSION_UNAVAILABLE"


class ProtocolError(ValueError):
    """Raised for invalid or unsupported peer protocol data."""


class WorkerStatus(StrEnum):
    ONLINE = "ONLINE"
    BUSY = "BUSY"
    DRAINING = "DRAINING"


class MessageType(StrEnum):
    WORKER_REGISTER = "worker.register"
    WORKER_REGISTERED = "worker.registered"
    WORKER_CONFIG = "worker.config"
    WORKER_HEARTBEAT = "worker.heartbeat"
    WORKER_DRAINING = "worker.draining"
    WORKER_DRAIN = "worker.drain"
    WORKER_SHUTDOWN = "worker.shutdown"
    SERVER_PING = "server.ping"

    # Phase 4 Job Execution Messages
    JOB_DISPATCH = "job.dispatch"
    JOB_ACCEPTED = "job.accepted"
    JOB_LEASE_RENEW = "job.lease.renew"
    JOB_REPORT_ACK = "job.report.ack"
    JOB_REJECTED = "job.rejected"
    JOB_STARTED = "job.started"
    JOB_PROGRESS = "job.progress"
    JOB_STEPS = "job.steps"
    JOB_COMPLETED = "job.completed"
    JOB_FAILED = "job.failed"
    JOB_CANCEL = "job.cancel"
    JOB_CANCELLED = "job.cancelled"

    # Files of a run that has ended
    JOB_ARTIFACTS_READY = "job.artifacts.ready"
    JOB_ARTIFACT_UPLOAD_URL = "job.artifact.upload_url"
    JOB_ARTIFACTS_UPLOADED = "job.artifacts.uploaded"


def _to_utc(value: datetime) -> datetime:
    try:
        return value.astimezone(UTC)
    except OverflowError as error:
        # Pydantic reports only ValueError from a validator as invalid input.
        raise ValueError("timestamp is outside the supported range") from error


class MessageEnvelope(BaseModel):
    """Common envelope for all worker protocol messages."""

    model_config = ConfigDict(extra="forbid")

    protocol_version: str
    message_id: UUID
    message_type: MessageType
    timestamp: datetime
    worker_id: UUID
    correlation_id: UUID | None = None
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("protocol_version")
    @classmethod
    def require_supported_protocol(cls, value: str) -> str:
        if value != PROTOCOL_VERSION:
            raise ValueError(f"unsupported protocol version: {value}")
        return value

    @field_validator("timestamp")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamp must include a UTC offset")
        return _to_utc(value)


class WorkflowRef(BaseModel):
    """Approved workflow identifier and version reference."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=160)
    version: str = Field(min_length=1, max_length=40)


class RegistrationCapabilities(WorkerCapabilities):
    """What is registered: the configured capabilities and what the code adds."""

    # ``{name: {version: "sha256:..."}}`` of the approved workflows (ADR-0016).
    workflow_checksums: dict[str, dict[str, str]] = Field(
        default_factory=dict[str, dict[str, str]]
    )
    # The names in the secrets folder, never a value (ADR-0019). Left out when there
    # are none.
    secret_names: list[str] = Field(
        default_factory=list[str], exclude_if=lambda value: not value
    )


class RegistrationPayload(BaseModel):
    """Initial capability and resource declaration from a provisioned worker."""

    model_config = ConfigDict(extra="forbid")

    worker_name: str = Field(min_length=1, max_length=120)
    hostname: str | None = Field(default=None, min_length=1, max_length=255)
    platform: str = Field(min_length=1, max_length=30)
    environment: str = Field(min_length=1, max_length=40)
    worker_version: str = Field(min_length=1, max_length=30)
    # As any: the fields that ``RegistrationCapabilities`` adds are sent too.
    capabilities: SerializeAsAny[WorkerCapabilities]
    resources: WorkerResources
    # Executions still running here, so that a reconnect keeps their leases.
    active_execution_ids: list[UUID] = Field(default_factory=list[UUID], max_length=100)
    features: list[str] = Field(default_factory=list[str], max_length=20)
    workflows: list[WorkflowRef] = Field(
        default_factory=list[WorkflowRef], max_length=500
    )


class RegisteredPayload(BaseModel):
    """Server-confirmed registration parameters."""

    model_config = ConfigDict(extra="forbid")

    worker_id: UUID
    connection_id: UUID
    heartbeat_interval_seconds: int = Field(ge=1, le=3600)
    lease_duration_seconds: int = Field(ge=1, le=86_400)
    protocol_version: str = PROTOCOL_VERSION


class WorkerConfigPayload(RegisteredPayload):
    """Server configuration update applicable to a live connection."""


class HeartbeatPayload(BaseModel):
    """Health observation sent by the connected worker."""

    model_config = ConfigDict(extra="forbid")

    status: WorkerStatus
    active_lease_ids: list[UUID] = Field(default_factory=list[UUID], max_length=100)
    # ``cpu`` and ``memory``, the share in use from 0 to 1, or empty if not known.
    resource_usage: dict[str, Any] = Field(default_factory=dict)
    free_concurrency: int = Field(ge=0)


class WorkerDrainingPayload(BaseModel):
    """Worker acknowledgement that it will not accept future work."""

    model_config = ConfigDict(extra="forbid")


class ServerControlPayload(BaseModel):
    """Optional operator reason supplied with a drain or shutdown command."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=500)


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
    # Set when the server wants the file's checksum in the report.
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
    # What the server takes after the result. Text, not a fixed set: a newer server
    # may name a kind that this worker does not make.
    artifact_kinds: list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # For the log lines of the run. ``trace_id`` is there only if the job is traced, and
    # asks for ``job.steps``.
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

    # The workflow's name of a secret to the name in this worker's secrets folder.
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


class JobLeaseRenewPayload(BaseModel):
    """The server's answer to ``job.accepted``: run the job, or do not."""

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

    @field_validator("lease_expires_at")
    @classmethod
    def require_utc_expiry(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("lease_expires_at must include a UTC offset")
        return _to_utc(value)

    @model_validator(mode="after")
    def require_grant_for_session(self) -> Self:
        if self.session is not None and not self.granted:
            raise ValueError("only a granted run is given a session")
        return self


class JobReportAckPayload(BaseModel):
    """The server dealt with the report whose ``message_id`` this carries."""

    model_config = ConfigDict(extra="forbid")

    message_id: UUID
    job_id: UUID


class JobCancelPayload(BaseModel):
    """The server asks for one job to be stopped. May be repeated, or come late."""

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

    name: str = Field(min_length=1, max_length=40)
    start_ms: int = Field(ge=0)
    duration_ms: int = Field(ge=0)
    ok: bool


class JobStepsPayload(BaseModel):
    """What a run spent its time on, for its trace. Sent once, just before the outcome.

    Only for a dispatch with a ``trace_id``: an older API ends the connection over a
    message type it does not know.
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
    # Only what the server asked for. Left out when empty: an older one refuses the
    # whole report over a name it does not know.
    artifact_checksums: dict[UUID, str] = Field(
        default_factory=lambda: dict[UUID, str](),
        max_length=10,
        exclude_if=lambda value: not value,
    )
    # Only for a server that sent ``attempt_id``: an older one refuses the name.
    browser_launch_ms: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    # Only for a run whose grant had ``session``.
    session_state: SessionStateReport | None = Field(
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
    artifact_ids: list[UUID] = Field(default_factory=lambda: list[UUID]())
    # Only what the server asked for. Left out when empty: an older one refuses the
    # whole report over a name it does not know.
    artifact_checksums: dict[UUID, str] = Field(
        default_factory=lambda: dict[UUID, str](),
        max_length=10,
        exclude_if=lambda value: not value,
    )
    workflow_started: bool | None = None
    browser_launch_ms: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )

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
    it did is unknown.
    """

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    execution_id: UUID
    finished_at: datetime
    workflow_started: bool
    browser_launch_ms: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )

    @field_validator("finished_at")
    @classmethod
    def require_utc_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must include a UTC offset")
        return _to_utc(value)


class JobArtifactFile(BaseModel):
    """One file of a run, as the worker that made it describes it."""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(min_length=1, max_length=40)
    size_bytes: int = Field(ge=0)
    checksum: str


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


def make_envelope(
    *,
    message_type: MessageType,
    worker_id: UUID,
    payload: BaseModel | dict[str, Any],
    correlation_id: UUID | None = None,
) -> MessageEnvelope:
    """Create a protocol envelope using UTC and a fresh id."""

    body = (
        payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload
    )
    return MessageEnvelope(
        protocol_version=PROTOCOL_VERSION,
        message_id=uuid4(),
        message_type=message_type,
        timestamp=datetime.now(UTC),
        worker_id=worker_id,
        correlation_id=correlation_id,
        payload=body,
    )


def encode_message(envelope: MessageEnvelope) -> str:
    """Serialize a validated message after applying the protocol size bound."""

    encoded = envelope.model_dump_json()
    if len(encoded.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ProtocolError("message exceeds maximum protocol size")
    return encoded


def decode_message(raw_message: str) -> MessageEnvelope:
    """Parse an incoming peer message and reject unsupported envelopes."""

    if len(raw_message.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ProtocolError("message exceeds maximum protocol size")
    try:
        return MessageEnvelope.model_validate_json(raw_message)
    except ValueError:
        # Not chained: a validation error quotes what it was given.
        raise ProtocolError("invalid protocol envelope") from None


def parse_payload(envelope: MessageEnvelope) -> BaseModel:
    """Validate the payload for server commands received by the worker."""

    payload_type: type[BaseModel]
    match envelope.message_type:
        case MessageType.WORKER_REGISTERED:
            payload_type = RegisteredPayload
        case MessageType.WORKER_CONFIG:
            payload_type = WorkerConfigPayload
        case MessageType.WORKER_DRAIN | MessageType.WORKER_SHUTDOWN:
            payload_type = ServerControlPayload
        case MessageType.SERVER_PING:
            payload_type = ServerControlPayload
        case MessageType.JOB_DISPATCH:
            payload_type = JobDispatchPayload
        case MessageType.JOB_LEASE_RENEW:
            payload_type = JobLeaseRenewPayload
        case MessageType.JOB_REPORT_ACK:
            payload_type = JobReportAckPayload
        case MessageType.JOB_CANCEL:
            payload_type = JobCancelPayload
        case MessageType.JOB_ARTIFACT_UPLOAD_URL:
            payload_type = JobArtifactUploadUrlPayload
        case _:
            raise ProtocolError(f"unexpected server message: {envelope.message_type}")
    try:
        return payload_type.model_validate(envelope.payload)
    except ValueError:
        # Not chained: a dispatch holds the job's input.
        raise ProtocolError("invalid server message payload") from None
