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
    links: JobLinks


class Job(JobSummary):
    execution: dict[str, Any]
    requirements: dict[str, Any]
    input: dict[str, Any]
    retry_policy: dict[str, Any]
    artifacts: dict[str, Any]
    #: What the workflow handed back. None also if ``result_withheld``.
    result: dict[str, Any] | None
    #: There is a result, and this API key may not see it (``result:read``).
    result_withheld: bool = False
    #: Who may see results of this workflow version: ``job_readers``, ``restricted``, or
    #: None if nobody has said.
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


class Page[Item](_Model):
    items: list[Item]
    limit: int
    offset: int
