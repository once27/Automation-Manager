"""Response models.

A newer server may add states, reasons, artifact types and fields. Those values
are therefore plain strings, and unknown fields are ignored.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class JobStatus(StrEnum):
    """The job states known to this version. ``Job.status`` is a ``str``."""

    QUEUED = "QUEUED"
    DISPATCHED = "DISPATCHED"
    RUNNING = "RUNNING"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    RETRY_PENDING = "RETRY_PENDING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    TIMED_OUT = "TIMED_OUT"


class SessionStatus(StrEnum):
    """The session states known to this version. ``BrowserSession.status`` is a
    ``str``."""

    AVAILABLE = "available"
    IN_USE = "in_use"
    #: A run could not open the saved state: no job is taken until a reset.
    NEEDS_RESET = "needs_reset"
    REVOKED = "revoked"
    EXPIRED = "expired"


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class JobLinks(_Model):
    self: str
    events: str


class JobAccepted(_Model):
    """What ``jobs.create`` returns. A replayed submission may be finished."""

    id: UUID
    status: str
    created_at: datetime
    version: int
    links: JobLinks


class JobSummary(_Model):
    id: UUID
    workflow_family_id: UUID
    workflow_name: str
    workflow_version_id: UUID
    workflow_version: str
    status: str
    attempt_count: int
    max_attempts: int
    created_at: datetime
    updated_at: datetime
    version: int
    #: Why a queued job has not been placed on a worker yet.
    scheduling_reason: str | None = None
    #: How long an ended job's last run took, without waiting. None if not known.
    last_run_duration_ms: int | None = None
    #: When the current run began; only while the job is RUNNING.
    run_started_at: datetime | None = None
    #: The latest attempt's error code, for a FAILED or TIMED_OUT job. May be None.
    last_error_code: str | None = None
    #: The persistent session the job runs with. None for none, or an older API.
    session_id: UUID | None = None
    links: JobLinks


class Job(JobSummary):
    execution: dict[str, Any]
    requirements: dict[str, Any]
    #: None if ``input_withheld``.
    input: dict[str, Any] | None
    #: This API key may not see the input (``result:read``). False from an older API.
    input_withheld: bool = False
    retry_policy: dict[str, Any]
    artifacts: dict[str, Any]
    #: The names of the secrets the job uses, never values. Empty for none, and from an
    #: older API.
    secrets: dict[str, str] = Field(default_factory=dict)
    #: What the workflow handed back. None also if ``result_withheld``.
    result: dict[str, Any] | None
    #: There is a result, and this API key may not see it (``result:read``).
    result_withheld: bool = False
    #: Who may see the results of this job: ``job_readers``, ``restricted``, or None if
    #: nobody has said. Always ``restricted`` with a session or with secrets.
    result_access: str | None = None
    #: The latest moment a run may still be going on; None for no limit.
    deadline_at: datetime | None = None
    #: Orders the tenant's own waiting jobs, highest first.
    priority: int = 0


class JobEvent(_Model):
    id: UUID
    event_type: str
    source: str
    attempt_id: UUID | None
    payload: dict[str, Any]
    created_at: datetime


class JobAttempt(_Model):
    id: UUID
    attempt_number: int
    worker_id: UUID | None
    status: str
    started_at: datetime | None
    finished_at: datetime | None
    error_code: str | None
    error_message: str | None
    outcome_unknown: bool
    #: Only for a success reported after the run was declared lost. The job itself
    #: stays as it ended.
    result: dict[str, Any] | None = None
    #: As in ``Job``.
    result_withheld: bool = False


class Artifact(_Model):
    id: UUID
    attempt_id: UUID | None
    artifact_type: str
    content_type: str
    size_bytes: int
    #: ``sha256:<hex>`` of the stored bytes.
    checksum: str
    created_at: datetime
    #: When it stops being available. ``None`` if it is kept, or the API is older.
    retention_until: datetime | None = None
    #: This API key would be refused a download link.
    download_withheld: bool = False


class ArtifactList(_Model):
    items: list[Artifact]


class DownloadLink(_Model):
    #: Grants access to the artifact by itself: do not log or share it.
    url: str = Field(repr=False)
    expires_in_seconds: int


class Workflow(_Model):
    """A workflow family. Its ``id`` is what ``jobs.list(workflow_id=)`` takes."""

    id: UUID
    name: str
    enabled: bool
    created_at: datetime


class WorkflowVersion(_Model):
    id: UUID
    version: str
    package_ref: str
    entrypoint: str
    checksum: str
    config_schema: dict[str, Any]
    #: Whether the server may run this version's failed jobs again by itself.
    retry_safe: bool = False
    #: Who may see the results of its jobs; see ``Job.result_access``.
    result_access: str | None = None
    enabled: bool
    created_at: datetime


class WorkflowDetail(Workflow):
    versions: list[WorkflowVersion]


class BrowserSession(_Model):
    """What is known about a persistent session. Never what it holds."""

    id: UUID
    name: str
    browser: str
    status: str
    #: Names of the workflows that may act with the saved login.
    workflows: list[str]
    #: Websites whose cookies and storage are kept.
    origins: list[str]
    worker_pool: str | None
    #: Empty for any region.
    regions: list[str]
    idle_timeout_seconds: int
    created_at: datetime
    #: When it ends even if it is used.
    expires_at: datetime | None
    #: When it ends if it is not used; None while in use and once it has ended.
    idle_expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None
    #: When a run could not open the saved state.
    restore_failed_at: datetime | None
    #: None while there is no saved state.
    state_version: int | None
    #: The job whose run has the session now.
    current_job_id: UUID | None


class SessionLease(_Model):
    """One run that had a session."""

    job_id: UUID
    worker_id: UUID
    status: str
    created_at: datetime
    released_at: datetime | None
    #: What became of the state; None while the run has the session.
    outcome: str | None
    not_saved_reason: str | None
    base_version: int | None
    saved_version: int | None


class Page[Item](_Model):
    items: list[Item]
    limit: int
    offset: int
