"""Validated request and response contracts for the job API."""

import re
from datetime import UTC, datetime
from typing import Annotated, Any, cast
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
)

from browserfleet_api.jobs.requirements import parse_requirements
from browserfleet_api.jobs.retry import (
    BACKOFF_KEYS,
    MAX_BACKOFF_SETTING_SECONDS,
    is_backoff_setting,
)
from browserfleet_api.jobs.state_machine import JobState
from browserfleet_api.request_body import RequestBody
from browserfleet_api.workers.protocol import ArtifactPolicySpec, ExecutionSpec


def _utc_string(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _required_text(value: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError("must not be empty")
    return normalized


# A date and a time: Pydantic alone would also read a number as a Unix time.
_DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:")


def execution_spec(config: dict[str, Any], timeout_seconds: Any) -> ExecutionSpec:
    """Turn stored execution settings into what a worker is sent."""
    session: Any = config.get("session", {})
    if not isinstance(session, dict):
        raise ValueError("execution.session must be an object")  # noqa: TRY004
    return ExecutionSpec.model_validate(
        {
            "browser": config.get("browser", "chromium"),
            "mode": config.get("mode", "headless"),
            "session_mode": cast(dict[str, Any], session).get(
                "mode", config.get("session_mode", "ephemeral")
            ),
            "timeout_seconds": timeout_seconds,
        }
    )


def session_reference(config: dict[str, Any]) -> UUID | None:
    """The persistent session that the execution settings name, if any.

    Raises ``ValueError``, without the value, for one that is not an ID.
    """
    session: Any = config.get("session", {})
    if not isinstance(session, dict) or "session_id" not in session:
        return None
    value: Any = cast(dict[str, Any], session)["session_id"]
    if not isinstance(value, str):
        raise ValueError("session.session_id must be a session ID")  # noqa: TRY004
    try:
        return UUID(value)
    except ValueError:
        raise ValueError("session.session_id must be a session ID") from None


MAX_JOB_SECRETS = 20
# The rule of a name in a worker's ``secrets.json``, used for both names of a pair.
_SECRET_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")


def _are_secret_references(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    pairs = cast(dict[object, object], value)
    return len(pairs) <= MAX_JOB_SECRETS and all(
        isinstance(name, str) and _SECRET_NAME.fullmatch(name) is not None
        for pair in pairs.items()
        for name in pair
    )


def artifact_policy_spec(artifacts: dict[str, Any]) -> ArtifactPolicySpec:
    return ArtifactPolicySpec.model_validate(
        {
            key: artifacts[key]
            for key in ("screenshots", "trace", "video")
            if key in artifacts
        }
    )


class WorkflowReference(RequestBody):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=160), AfterValidator(_required_text)]
    version: Annotated[str, Field(min_length=1, max_length=40), AfterValidator(_required_text)]


class JobSubmission(RequestBody):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "workflow": {
                        "name": "invoice_extraction",
                        "version": "1.2.0",
                    },
                    "execution": {
                        "browser": "chromium",
                        "mode": "headless",
                        "session": {"mode": "ephemeral"},
                        "timeout_seconds": 300,
                    },
                    "requirements": {
                        "platforms": ["linux"],
                        "environments": ["docker"],
                        "min_memory_mb": 2048,
                    },
                    "input": {"record_id": "invoice-123"},
                    "retry_policy": {
                        "max_attempts": 2,
                        "initial_backoff_seconds": 10,
                        "max_backoff_seconds": 120,
                    },
                    "artifacts": {
                        "screenshots": "on_failure",
                        "trace": "on_failure",
                        "video": False,
                    },
                }
            ]
        },
    )

    workflow: WorkflowReference
    execution: dict[str, Any]
    requirements: dict[str, Any]
    input: dict[str, Any]
    retry_policy: dict[str, Any]
    artifacts: dict[str, Any] = Field(default_factory=dict)
    # From the name the workflow uses to the name in the worker's secrets folder. The
    # values never reach the control plane (ADR-0019).
    secrets: dict[str, str] = Field(default_factory=dict)
    # The latest moment a run may still be going on; absent means no limit.
    deadline_at: AwareDatetime | None = None
    # Orders the tenant's own waiting jobs, highest first; never against another's.
    priority: Annotated[int, Field(strict=True, ge=-100, le=100)] = 0

    @field_validator("secrets", mode="before")
    @classmethod
    def require_secret_references(cls, value: object) -> object:
        # Checked before the types are, so that no error names what was submitted:
        # someone may have put a value where a name belongs.
        if not _are_secret_references(value):
            raise ValueError(
                f"secrets must be at most {MAX_JOB_SECRETS} pairs of names, each 1 to "
                "100 of a-z, 0-9, '.', '_' and '-', starting with a letter or digit"
            )
        return value

    @field_validator("deadline_at", mode="before")
    @classmethod
    def require_date_time_text(cls, value: object) -> object:
        if value is not None and not (
            isinstance(value, str) and _DATE_TIME.match(value)
        ):
            raise ValueError("must be a date and time with a time zone (RFC 3339)")
        return value

    @field_validator("deadline_at")
    @classmethod
    def require_storable_date_time(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        try:
            return value.astimezone(UTC)
        except OverflowError:
            raise ValueError("is out of range") from None

    @field_validator("execution")
    @classmethod
    def validate_execution(cls, value: dict[str, Any]) -> dict[str, Any]:
        timeout = value.get("timeout_seconds", 300)
        if isinstance(timeout, bool) or not isinstance(timeout, int):
            raise ValueError("timeout_seconds must be an integer")  # noqa: TRY004
        # Accept only what can be dispatched, using the dispatch contract itself.
        spec = execution_spec(value, timeout)
        if session_reference(value) is not None and spec.session_mode != "persistent":
            raise ValueError("session.session_id is only for the mode persistent")
        return value

    @field_validator("requirements")
    @classmethod
    def validate_requirements(cls, value: dict[str, Any]) -> dict[str, Any]:
        # The message must not carry the submitted value (it is not echoed).
        if parse_requirements(value) is None:
            raise ValueError(
                "requirements may only contain platforms, environments, "
                "min_memory_mb, workflow_tags, worker_pool, pool_labels and "
                "regions, with the right types"
            )
        return value

    @field_validator("artifacts")
    @classmethod
    def validate_artifacts(cls, value: dict[str, Any]) -> dict[str, Any]:
        artifact_policy_spec(value)
        return value

    @field_validator("retry_policy")
    @classmethod
    def validate_retry_policy(cls, value: dict[str, Any]) -> dict[str, Any]:
        max_attempts = value.get("max_attempts", 1)
        if (
            isinstance(max_attempts, bool)
            or not isinstance(max_attempts, int)
            or not 1 <= max_attempts <= 2_147_483_647
        ):
            raise ValueError("max_attempts must be a positive 32-bit integer")
        # Neither message carries what was submitted.
        if not value.keys() <= {"max_attempts", *BACKOFF_KEYS}:
            raise ValueError(
                "retry_policy may only contain max_attempts, "
                "initial_backoff_seconds and max_backoff_seconds"
            )
        if not all(is_backoff_setting(value[key]) for key in BACKOFF_KEYS if key in value):
            raise ValueError(
                "backoff seconds must be whole numbers from 1 to "
                f"{MAX_BACKOFF_SETTING_SECONDS}"
            )
        return value


class JobLinks(BaseModel):
    self: str
    events: str


class JobAccepted(BaseModel):
    id: UUID
    status: JobState
    created_at: datetime
    version: int
    links: JobLinks

    @field_serializer("created_at", when_used="json")
    def serialize_created_at(self, value: datetime) -> str:
        return _utc_string(value)


class JobSummary(BaseModel):
    id: UUID
    workflow_family_id: UUID
    workflow_name: str
    workflow_version_id: UUID
    workflow_version: str
    status: JobState
    attempt_count: int
    max_attempts: int
    created_at: datetime
    updated_at: datetime
    version: int
    # Why the scheduler has not placed a queued job yet; null in every other state.
    scheduling_reason: str | None = None
    # Only for an ended job, on its worker's clock, without waiting. Null if not known.
    last_run_duration_ms: int | None = None
    # Only while the job is RUNNING, on the database clock.
    run_started_at: datetime | None = None
    # Only for a FAILED or TIMED_OUT job.
    last_error_code: str | None = None
    # The persistent browser session the job runs with; null for none.
    session_id: UUID | None = None
    links: JobLinks

    @field_serializer("created_at", "updated_at", when_used="json")
    def serialize_timestamps(self, value: datetime) -> str:
        return _utc_string(value)

    @field_serializer("run_started_at", when_used="json")
    def serialize_run_started_at(self, value: datetime | None) -> str | None:
        return None if value is None else _utc_string(value)


class JobListResponse(BaseModel):
    items: list[JobSummary]
    limit: int
    offset: int


class JobReasonCount(BaseModel):
    # Null: the scheduler has not looked at these jobs yet.
    reason: str | None
    count: int


class JobEndedCounts(BaseModel):
    """Jobs whose ending was recorded in the last ``window_seconds``."""

    window_seconds: int
    succeeded: int
    failed: int
    timed_out: int
    cancelled: int


class JobStatsResponse(BaseModel):
    as_of: datetime
    # The nine states and ``other``.
    total: int
    by_status: dict[JobState, int]
    other: int
    queued_by_reason: list[JobReasonCount]
    ended: list[JobEndedCounts]

    @field_serializer("as_of", when_used="json")
    def serialize_as_of(self, value: datetime) -> str:
        return _utc_string(value)


class JobTimelineRun(BaseModel):
    """One attempt of a job, by the worker that had it."""

    job_id: UUID
    attempt_number: int
    worker_id: UUID | None
    workflow_name: str
    # The job as it is now, which a later attempt may have decided.
    job_status: JobState
    status: str
    error_code: str | None
    # On the worker's clock. Null: it has not begun, or its start never arrived.
    started_at: datetime | None
    finished_at: datetime | None
    delivered_at: datetime | None

    @field_serializer("started_at", "finished_at", "delivered_at", when_used="json")
    def serialize_timestamps(self, value: datetime | None) -> str | None:
        return None if value is None else _utc_string(value)


class JobTimelineResponse(BaseModel):
    as_of: datetime
    since: datetime
    # There were more than ``limit``; these are the newest.
    truncated: bool
    items: list[JobTimelineRun]

    @field_serializer("as_of", "since", when_used="json")
    def serialize_timestamps(self, value: datetime) -> str:
        return _utc_string(value)


class JobDetailResponse(JobSummary):
    execution: dict[str, Any]
    requirements: dict[str, Any]
    input_payload: dict[str, Any] | None = Field(serialization_alias="input")
    # This caller may not see the input. ``input`` is then null.
    input_withheld: bool
    retry_policy: dict[str, Any]
    artifacts: dict[str, Any]
    secrets: dict[str, str]
    deadline_at: datetime | None
    priority: int
    result_payload: dict[str, Any] | None = Field(serialization_alias="result")
    # There is a result, and this caller may not see it. ``result`` is then null.
    result_withheld: bool
    # Who may: null if nobody has said, else ``job_readers`` or ``restricted``.
    result_access: str | None

    @field_serializer("deadline_at", when_used="json")
    def serialize_deadline(self, value: datetime | None) -> str | None:
        return None if value is None else _utc_string(value)


class JobResultResponse(BaseModel):
    """The four fields mean what they mean in ``JobDetailResponse``."""

    job_id: UUID
    status: JobState
    result: dict[str, Any] | None
    result_withheld: bool
    result_access: str | None


class JobEventResponse(BaseModel):
    id: UUID
    event_type: str
    source: str
    attempt_id: UUID | None
    payload: dict[str, Any]
    created_at: datetime

    @field_serializer("created_at", when_used="json")
    def serialize_created_at(self, value: datetime) -> str:
        return _utc_string(value)


class JobEventListResponse(BaseModel):
    items: list[JobEventResponse]
    limit: int
    offset: int


class JobAttemptResponse(BaseModel):
    id: UUID
    attempt_number: int
    worker_id: UUID | None
    status: str
    started_at: datetime | None
    finished_at: datetime | None
    error_code: str | None
    error_message: str | None
    outcome_unknown: bool
    # Only for a result reported after the run was declared lost.
    result_payload: dict[str, Any] | None = Field(serialization_alias="result")
    # As in the job's detail.
    result_withheld: bool

    @field_serializer("started_at", "finished_at", when_used="json")
    def serialize_timestamps(self, value: datetime | None) -> str | None:
        return None if value is None else _utc_string(value)


class JobAttemptListResponse(BaseModel):
    items: list[JobAttemptResponse]
    limit: int
    offset: int
