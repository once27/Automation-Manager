"""PostgreSQL persistence models for Phase 1 domain records."""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    REAL,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from browserfleet_api.db.base import Base, CreatedAt, CreatedUpdatedAt, UUIDPrimaryKey

JsonObject = JSONB
StringArray = ARRAY(String())

# Also the longest string a job's requirements can hold (jobs/requirements.py).
MAX_REGION_LENGTH = 100
MAX_ARTIFACT_RETENTION_DAYS = 3650


class Tenant(UUIDPrimaryKey, CreatedUpdatedAt, Base):
    __tablename__ = "tenants"
    __table_args__ = (
        CheckConstraint(
            "max_concurrent_jobs > 0", name="ck_tenants_max_concurrent_jobs"
        ),
        CheckConstraint(
            f"artifact_retention_days BETWEEN 0 AND {MAX_ARTIFACT_RETENTION_DAYS}",
            name="ck_tenants_artifact_retention_days",
        ),
    )

    name: Mapped[str] = mapped_column(String(160), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, server_default="active"
    )
    settings: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    # The most jobs of this tenant on workers at once; null means no limit. Set by an
    # operator (the CLI), enforced by the scheduler when it places a job.
    max_concurrent_jobs: Mapped[int | None] = mapped_column(Integer)
    # How long a new artifact is kept: null means the API's default, 0 forever. Set by
    # an operator (the CLI), written to ``Artifact.retention_until`` when recorded.
    artifact_retention_days: Mapped[int | None] = mapped_column(Integer)
    # Whether jobs may record Playwright traces, which hold passwords and cookies. Set by
    # an operator (the CLI), read by ``artifacts.kinds.artifact_kinds``.
    capture_traces: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )


class User(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_users_tenant_id_id"),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        CheckConstraint(
            "role IN ('owner', 'admin', 'operator', 'viewer')", name="ck_users_role"
        ),
        CheckConstraint(
            "(oidc_issuer IS NULL) = (oidc_subject IS NULL)",
            name="ck_users_oidc_identity",
        ),
        UniqueConstraint(
            "tenant_id",
            "oidc_issuer",
            "oidc_subject",
            name="uq_users_tenant_oidc_identity",
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    # Who this is at the provider; found by nothing else.
    oidc_issuer: Mapped[str | None] = mapped_column(String(2048))
    oidc_subject: Mapped[str | None] = mapped_column(String(255))
    # As of the last login. Only shown: it never decides who somebody is.
    email: Mapped[str | None] = mapped_column(String(320))
    # As of the last login. ``owner`` is given by nothing and allows nothing yet.
    role: Mapped[str] = mapped_column(String(30), nullable=False)
    # As of the last login: whether a rule gives ``trace:read`` beside the role.
    read_traces: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, server_default="active"
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AccessRule(UUIDPrimaryKey, CreatedAt, Base):
    """Who may log in to a tenant, and with which role. No rule, no access."""

    __tablename__ = "access_rules"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        UniqueConstraint(
            "tenant_id", "kind", "value", name="uq_access_rules_tenant_kind_value"
        ),
        CheckConstraint("kind IN ('group', 'subject')", name="ck_access_rules_kind"),
        CheckConstraint("value <> ''", name="ck_access_rules_value"),
        CheckConstraint(
            "role IN ('admin', 'operator', 'viewer')", name="ck_access_rules_role"
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    # A value of the groups claim, or one person's ``sub``; compared exactly.
    value: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(30), nullable=False)
    # Also gives ``trace:read``, which no role has.
    read_traces: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )


class UserSession(UUIDPrimaryKey, CreatedAt, Base):
    """One login of a person to one tenant."""

    __tablename__ = "user_sessions"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["tenant_id", "user_id"],
            ["users.tenant_id", "users.id"],
            ondelete="RESTRICT",
            name="fk_user_sessions_tenant_user",
        ),
        UniqueConstraint("token_hash", name="uq_user_sessions_token_hash"),
        # A token stored by mistake does not fit.
        CheckConstraint(
            "token_hash ~ '^[0-9a-f]{64}$'", name="ck_user_sessions_token_hash"
        ),
        CheckConstraint(
            "tenant_id = ANY (tenant_ids)", name="ck_user_sessions_tenant_ids"
        ),
        Index("ix_user_sessions_tenant_user", "tenant_id", "user_id"),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    user_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    # The tenants the person could enter at this login, this one too. Only for offering
    # a switch: it gives no access, which is checked again at every login.
    tenant_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(Uuid(as_uuid=True)), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class ApiKey(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "api_keys"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_api_keys_tenant_id_id"),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        CheckConstraint(
            "length(key_prefix) BETWEEN 1 AND 16", name="ck_api_keys_prefix_length"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "replaced_by_id"],
            ["api_keys.tenant_id", "api_keys.id"],
            ondelete="RESTRICT",
            name="fk_api_keys_replaced_by",
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    secret_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    scopes: Mapped[list[str]] = mapped_column(
        StringArray, nullable=False, default=list, server_default=text("'{}'::text[]")
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The key that a rotation issued in place of this one.
    replaced_by_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))


Index("ix_api_keys_tenant_prefix", ApiKey.tenant_id, ApiKey.key_prefix)


class WorkerPool(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "worker_pools"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_worker_pools_tenant_id_id"),
        UniqueConstraint("tenant_id", "name", name="uq_worker_pools_tenant_name"),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        CheckConstraint("max_concurrency > 0", name="ck_worker_pools_max_concurrency"),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    labels: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    max_concurrency: Mapped[int] = mapped_column(Integer, nullable=False)


class Worker(UUIDPrimaryKey, CreatedUpdatedAt, Base):
    __tablename__ = "workers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_workers_tenant_id_id"),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["tenant_id", "pool_id"],
            ["worker_pools.tenant_id", "worker_pools.id"],
            ondelete="RESTRICT",
            name="fk_workers_tenant_pool",
        ),
        CheckConstraint("max_concurrency > 0", name="ck_workers_max_concurrency"),
        CheckConstraint("active_jobs >= 0", name="ck_workers_active_jobs"),
        CheckConstraint(
            "status IN ('REGISTERING', 'ONLINE', 'BUSY', 'DRAINING', "
            "'OFFLINE', 'DISABLED', 'ERROR')",
            name="ck_workers_status",
        ),
        CheckConstraint(
            f"length(region) BETWEEN 1 AND {MAX_REGION_LENGTH}",
            name="ck_workers_region_length",
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    pool_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    hostname: Mapped[str | None] = mapped_column(String(255))
    platform: Mapped[str] = mapped_column(String(30), nullable=False)
    environment: Mapped[str] = mapped_column(String(40), nullable=False)
    # Set by an operator, never reported by the worker; null means not known.
    region: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, server_default="OFFLINE"
    )
    capabilities: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    resource_capacity: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    resource_usage: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    max_concurrency: Mapped[int] = mapped_column(Integer, nullable=False)
    active_jobs: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    worker_version: Mapped[str | None] = mapped_column(String(30))
    protocol_version: Mapped[str | None] = mapped_column(String(20))
    connection_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set under this row's lock when a job is assigned: the tie-break between
    # equally loaded workers is "least recently assigned".
    last_assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index("ix_workers_tenant_status", Worker.tenant_id, Worker.status)
Index("ix_workers_pool_status", Worker.tenant_id, Worker.pool_id, Worker.status)
Index("ix_workers_lease_expires", Worker.lease_expires_at)


class WorkerCredential(UUIDPrimaryKey, CreatedAt, Base):
    """A revocable machine credential bound to exactly one tenant worker.

    The raw credential is generated and displayed only by provisioning code.
    Runtime authentication compares a hash and must derive tenancy from this
    record rather than accepting a worker-supplied tenant identity.
    """

    __tablename__ = "worker_credentials"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_worker_credentials_tenant_id_id"),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["tenant_id", "worker_id"],
            ["workers.tenant_id", "workers.id"],
            ondelete="RESTRICT",
            name="fk_worker_credentials_tenant_worker",
        ),
        CheckConstraint(
            "length(key_prefix) BETWEEN 1 AND 16",
            name="ck_worker_credentials_prefix_length",
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    worker_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    secret_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index("ix_worker_credentials_prefix", WorkerCredential.key_prefix)
Index(
    # One without an end; older ones may overlap with it until ``expires_at``.
    "uq_worker_credentials_current_worker",
    WorkerCredential.worker_id,
    unique=True,
    postgresql_where=WorkerCredential.revoked_at.is_(None)
    & WorkerCredential.expires_at.is_(None),
)


class WorkflowFamily(UUIDPrimaryKey, CreatedAt, Base):
    """Stable tenant-scoped identity shared by immutable workflow versions."""

    __tablename__ = "workflow_families"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "id", name="uq_workflow_families_tenant_id_id"
        ),
        UniqueConstraint(
            "tenant_id", "name", name="uq_workflow_families_tenant_name"
        ),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )


class Workflow(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "workflows"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_workflows_tenant_id_id"),
        UniqueConstraint(
            "tenant_id",
            "workflow_family_id",
            "version",
            name="uq_workflows_tenant_family_version",
        ),
        UniqueConstraint(
            "tenant_id", "name", "version", name="uq_workflows_tenant_name_version"
        ),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["tenant_id", "workflow_family_id"],
            ["workflow_families.tenant_id", "workflow_families.id"],
            ondelete="RESTRICT",
            name="fk_workflows_tenant_family",
        ),
        CheckConstraint(
            "result_access IN ('job_readers', 'restricted')",
            name="ck_workflows_result_access",
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    workflow_family_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    version: Mapped[str] = mapped_column(String(40), nullable=False)
    package_ref: Mapped[str] = mapped_column(Text, nullable=False)
    entrypoint: Mapped[str] = mapped_column(String(255), nullable=False)
    checksum: Mapped[str] = mapped_column(String(128), nullable=False)
    config_schema: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    # The author's statement that a run may be repeated, even one whose outcome is
    # not known (ADR-0010). Set when the version is registered and never changed.
    retry_safe: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    # Who may see its results (``result_access.py``). Null: nobody has said.
    result_access: Mapped[str | None] = mapped_column(String(30))


class Job(UUIDPrimaryKey, CreatedUpdatedAt, Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_jobs_tenant_id_id"),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["tenant_id", "workflow_id"],
            ["workflows.tenant_id", "workflows.id"],
            ondelete="RESTRICT",
            name="fk_jobs_tenant_workflow",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "assigned_worker_id"],
            ["workers.tenant_id", "workers.id"],
            ondelete="RESTRICT",
            name="fk_jobs_tenant_assigned_worker",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "created_by"],
            ["users.tenant_id", "users.id"],
            ondelete="RESTRICT",
            name="fk_jobs_tenant_created_by",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "session_id"],
            ["browser_sessions.tenant_id", "browser_sessions.id"],
            ondelete="RESTRICT",
            name="fk_jobs_tenant_session",
        ),
        CheckConstraint(
            "priority BETWEEN -32768 AND 32767", name="ck_jobs_priority_range"
        ),
        CheckConstraint("attempt_count >= 0", name="ck_jobs_attempt_count"),
        CheckConstraint("max_attempts > 0", name="ck_jobs_max_attempts"),
        CheckConstraint("timeout_seconds > 0", name="ck_jobs_timeout_seconds"),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    workflow_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    workflow_version: Mapped[str] = mapped_column(String(40), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, server_default="QUEUED"
    )
    priority: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default="0"
    )
    requirements: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    execution_config: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    artifact_policy: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    input_payload: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    # Names only, never values: the workflow's name to the one on the worker (ADR-0019).
    secret_refs: Mapped[dict[str, str]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    result_payload: Mapped[dict[str, Any] | None] = mapped_column(JsonObject)
    retry_policy: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )
    timeout_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="300"
    )
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assigned_worker_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    current_lease_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    # A requeued job is not dispatched before this time; the scheduler honours it.
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Dispatches that reached a worker and were never accepted; five fail the job.
    dispatch_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    # Why the scheduler has not placed this job yet; null unless it is queued.
    # Written without bumping ``version``, so it never breaks a client's ETag.
    scheduling_reason: Mapped[str | None] = mapped_column(String(40))
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="1")
    created_by: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    # The persistent browser session the job runs with (ADR-0020); null for none.
    session_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index(
    "uq_jobs_tenant_idempotency_key",
    Job.tenant_id,
    Job.idempotency_key,
    unique=True,
    postgresql_where=Job.idempotency_key.is_not(None),
)
Index(
    "ix_jobs_tenant_status_priority_created",
    Job.tenant_id,
    Job.status,
    Job.priority.desc(),
    Job.created_at,
)
Index(
    "ix_jobs_assigned_worker_status", Job.tenant_id, Job.assigned_worker_id, Job.status
)
Index(
    "ix_jobs_tenant_session",
    Job.tenant_id,
    Job.session_id,
    postgresql_where=Job.session_id.is_not(None),
)
Index("ix_jobs_tenant_created", Job.tenant_id, Job.created_at)
# What the scheduler reads across all tenants.
Index(
    "ix_jobs_queued_claim",
    Job.priority.desc(),
    Job.created_at,
    postgresql_where=Job.status == "QUEUED",
)
# What the scheduler's promotion and deadline passes read, every second.
Index(
    "ix_jobs_retry_due",
    Job.available_at,
    postgresql_where=Job.status == "RETRY_PENDING",
)
Index(
    "ix_jobs_waiting_deadline",
    Job.deadline_at,
    postgresql_where=Job.status.in_(("QUEUED", "RETRY_PENDING", "DISPATCHED"))
    & Job.deadline_at.is_not(None),
)
Index(
    "ix_jobs_nonterminal_created",
    Job.tenant_id,
    Job.created_at,
    postgresql_where=Job.status.not_in(
        ("SUCCEEDED", "FAILED", "CANCELED", "CANCELLED", "TIMED_OUT")
    ),
)
# What the job counts read for throughput (``jobs/stats.py``). The drift check does
# not compare INCLUDE or the condition: change them here and in a migration together.
Index(
    "ix_jobs_tenant_ended",
    Job.tenant_id,
    Job.updated_at,
    postgresql_include=["status"],
    postgresql_where=Job.status.in_(
        ("SUCCEEDED", "FAILED", "CANCELED", "CANCELLED", "TIMED_OUT")
    ),
)


class JobAttempt(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "job_attempts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_job_attempts_tenant_id_id"),
        UniqueConstraint(
            "tenant_id", "job_id", "attempt_number", name="uq_job_attempts_number"
        ),
        UniqueConstraint("dispatch_id", name="uq_job_attempts_dispatch_id"),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["tenant_id", "job_id"], ["jobs.tenant_id", "jobs.id"], ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "worker_id"],
            ["workers.tenant_id", "workers.id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint("attempt_number > 0", name="ck_job_attempts_number"),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    job_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    worker_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    dispatch_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    lease_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    execution_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    # Database clock. Null on attempts made before leases were stored.
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when the dispatch was handed to a connected worker.
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(Text)
    outcome_unknown: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    metrics: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    # Only for a result reported after the run was declared lost: the job does not
    # take it. A result reported in time is on the job.
    result_payload: Mapped[dict[str, Any] | None] = mapped_column(JsonObject)


Index(
    "ix_job_attempts_active_lease",
    JobAttempt.lease_expires_at,
    postgresql_where=JobAttempt.status.in_(("DISPATCHED", "RUNNING")),
)
# Read after each busy heartbeat: was a run the worker still holds declared lost?
Index(
    "ix_job_attempts_lost",
    JobAttempt.tenant_id,
    JobAttempt.worker_id,
    postgresql_where=JobAttempt.status == "LOST",
)


class JobEvent(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "job_events"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_job_events_tenant_id_id"),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["tenant_id", "job_id"], ["jobs.tenant_id", "jobs.id"], ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "attempt_id"],
            ["job_attempts.tenant_id", "job_attempts.id"],
            ondelete="RESTRICT",
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    job_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    attempt_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    message_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    payload: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )


Index(
    "uq_job_events_tenant_message_id",
    JobEvent.tenant_id,
    JobEvent.message_id,
    unique=True,
    postgresql_where=JobEvent.message_id.is_not(None),
)
Index(
    "ix_job_events_tenant_job_created",
    JobEvent.tenant_id,
    JobEvent.job_id,
    JobEvent.created_at,
)
# What PostgreSQL looks up in both tables when an attempt is deleted
# (``jobs/retention.py``).
Index("ix_job_events_tenant_attempt", JobEvent.tenant_id, JobEvent.attempt_id)


class BrowserSession(UUIDPrimaryKey, CreatedUpdatedAt, Base):
    __tablename__ = "browser_sessions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_browser_sessions_tenant_id_id"),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["tenant_id", "worker_pool_id"],
            ["worker_pools.tenant_id", "worker_pools.id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "pinned_worker_id"],
            ["workers.tenant_id", "workers.id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "created_by"],
            ["users.tenant_id", "users.id"],
            ondelete="RESTRICT",
            name="fk_browser_sessions_tenant_created_by",
        ),
        UniqueConstraint("tenant_id", "name", name="uq_browser_sessions_tenant_name"),
        CheckConstraint(
            "status IN ('available', 'revoked', 'expired')",
            name="ck_browser_sessions_status",
        ),
        CheckConstraint("generation > 0", name="ck_browser_sessions_generation"),
        CheckConstraint(
            "idle_timeout_seconds > 0", name="ck_browser_sessions_idle_timeout"
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    browser: Mapped[str] = mapped_column(String(30), nullable=False)
    session_mode: Mapped[str] = mapped_column(String(30), nullable=False)
    storage_ref: Mapped[str | None] = mapped_column(Text)
    storage_version: Mapped[str | None] = mapped_column(String(100))
    worker_pool_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    pinned_worker_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, server_default="available"
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The end of its maximum lifetime.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    idle_timeout_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("604800")
    )
    # Raised by a reset and a revocation; a state is bound to the one it was made in.
    generation: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    # Workflow families and website origins that may use the state. Empty: nothing may.
    allowed_workflows: Mapped[list[str]] = mapped_column(
        StringArray, nullable=False, default=list, server_default=text("'{}'::text[]")
    )
    allowed_origins: Mapped[list[str]] = mapped_column(
        StringArray, nullable=False, default=list, server_default=text("'{}'::text[]")
    )
    # Empty: any region.
    allowed_regions: Mapped[list[str]] = mapped_column(
        StringArray, nullable=False, default=list, server_default=text("'{}'::text[]")
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when a run could not restore the state; a reset clears it.
    restore_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Jobs that had to wait because it was in use, for the metrics.
    lease_conflicts: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    created_by: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))


class SessionLease(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "session_leases"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_session_leases_tenant_id_id"),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["tenant_id", "session_id"],
            ["browser_sessions.tenant_id", "browser_sessions.id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "job_id"], ["jobs.tenant_id", "jobs.id"], ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "worker_id"],
            ["workers.tenant_id", "workers.id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "status IN ('active', 'released', 'expired')",
            name="ck_session_leases_status",
        ),
        CheckConstraint(
            "outcome IN ('saved', 'unchanged', 'run_failed', 'not_sent', 'refused', "
            "'superseded', 'lost')",
            name="ck_session_leases_outcome",
        ),
        CheckConstraint(
            "not_saved_reason IN ('shutdown', 'capture_failed', 'too_large', "
            "'upload_failed', 'timeout')",
            name="ck_session_leases_not_saved_reason",
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    session_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    job_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    worker_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # No foreign key to the attempt; the job's one covers it.
    attempt_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    # The state version the run started with, and the one it saved.
    base_version: Mapped[int | None] = mapped_column(Integer)
    saved_version: Mapped[int | None] = mapped_column(Integer)
    outcome: Mapped[str | None] = mapped_column(String(30))
    not_saved_reason: Mapped[str | None] = mapped_column(String(30))


Index("ix_session_leases_tenant_job", SessionLease.tenant_id, SessionLease.job_id)
Index(
    "uq_session_leases_one_active_per_session",
    SessionLease.tenant_id,
    SessionLease.session_id,
    unique=True,
    postgresql_where=SessionLease.status == "active",
)
Index(
    "ix_session_leases_tenant_status_expiry",
    SessionLease.tenant_id,
    SessionLease.status,
    SessionLease.expires_at,
)


class SessionSnapshot(UUIDPrimaryKey, CreatedAt, Base):
    """One sealed state of a session in object storage (ADR-0020).

    No foreign key to jobs or attempts, so that deleting old jobs is not held up.
    """

    __tablename__ = "session_snapshots"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_session_snapshots_tenant_id_id"),
        UniqueConstraint(
            "tenant_id",
            "session_id",
            "generation",
            "version",
            "attempt_id",
            name="uq_session_snapshots_attempt_version",
        ),
        UniqueConstraint("object_key", name="uq_session_snapshots_object_key"),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["tenant_id", "session_id"],
            ["browser_sessions.tenant_id", "browser_sessions.id"],
            ondelete="RESTRICT",
            name="fk_session_snapshots_tenant_session",
        ),
        CheckConstraint(
            "status IN ('pending', 'declared', 'current', 'discarded')",
            name="ck_session_snapshots_status",
        ),
        CheckConstraint("generation > 0", name="ck_session_snapshots_generation"),
        CheckConstraint("version > 0", name="ck_session_snapshots_version"),
        CheckConstraint("size_bytes >= 0", name="ck_session_snapshots_size_bytes"),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    session_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, server_default="pending"
    )
    object_key: Mapped[str] = mapped_column(Text, nullable=False)
    bucket: Mapped[str | None] = mapped_column(Text)
    # Of the sealed bytes, as the worker reported them; null until then.
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    checksum: Mapped[str | None] = mapped_column(String(128))
    # The data key, wrapped by the master key ``key_id``. Null once destroyed.
    key_id: Mapped[str] = mapped_column(String(64), nullable=False)
    wrapped_key: Mapped[bytes | None] = mapped_column(LargeBinary)
    format: Mapped[str] = mapped_column(
        String(40), nullable=False, server_default="BFS1"
    )
    attempt_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)


Index(
    "uq_session_snapshots_one_current",
    SessionSnapshot.tenant_id,
    SessionSnapshot.session_id,
    unique=True,
    postgresql_where=SessionSnapshot.status == "current",
)
# For the clean-up.
Index(
    "ix_session_snapshots_status_created",
    SessionSnapshot.status,
    SessionSnapshot.created_at,
)


class Artifact(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "artifacts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_artifacts_tenant_id_id"),
        UniqueConstraint("object_key", name="uq_artifacts_object_key"),
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["tenant_id", "job_id"], ["jobs.tenant_id", "jobs.id"], ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "attempt_id"],
            ["job_attempts.tenant_id", "job_attempts.id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint("size_bytes >= 0", name="ck_artifacts_size_bytes"),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    job_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    attempt_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    artifact_type: Mapped[str] = mapped_column(String(40), nullable=False)
    object_key: Mapped[str] = mapped_column(Text, nullable=False)
    # The bucket that holds the object; null if it was recorded before this column.
    bucket: Mapped[str | None] = mapped_column(Text)
    content_type: Mapped[str] = mapped_column(String(120), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    checksum: Mapped[str] = mapped_column(String(128), nullable=False)
    # Not shown after this time, and deleted soon after it; null means never.
    retention_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index(
    "ix_artifacts_tenant_job_created",
    Artifact.tenant_id,
    Artifact.job_id,
    Artifact.created_at,
)
Index("ix_artifacts_tenant_attempt", Artifact.tenant_id, Artifact.attempt_id)
# For the metrics exporter, which reads the artifacts of the day (ADR-0011).
Index("ix_artifacts_created_at", Artifact.created_at)
Index(
    "ix_artifacts_retention_until",
    Artifact.retention_until,
    Artifact.id,
    postgresql_where=Artifact.retention_until.is_not(None),
)


class AuditLog(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["tenant_id", "actor_user_id"],
            ["users.tenant_id", "users.id"],
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "actor_api_key_id"],
            ["api_keys.tenant_id", "api_keys.id"],
            ondelete="RESTRICT",
            name="fk_audit_logs_actor_api_key",
        ),
        CheckConstraint(
            "length(actor_label) BETWEEN 1 AND 255",
            name="ck_audit_logs_actor_label_length",
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    actor_user_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    actor_api_key_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    # ``api_key``, ``user``, ``cli`` or ``system``.
    actor_type: Mapped[str] = mapped_column(String(30), nullable=False)
    # ``user@host`` of an admin command. A hint, not proof; never shown over HTTP.
    actor_label: Mapped[str | None] = mapped_column(Text)
    # The request that made the change, as in ``X-Request-ID`` and the log lines.
    request_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    target_type: Mapped[str] = mapped_column(String(50), nullable=False)
    target_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True))
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata",
        JsonObject,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )


Index("ix_audit_logs_tenant_created", AuditLog.tenant_id, AuditLog.created_at)
Index(
    "ix_audit_logs_target", AuditLog.tenant_id, AuditLog.target_type, AuditLog.target_id
)


class OutboxEvent(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'published', 'failed')",
            name="ck_outbox_events_status",
        ),
    )

    aggregate_type: Mapped[str] = mapped_column(String(50), nullable=False)
    aggregate_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JsonObject, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default="pending"
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index("ix_outbox_events_status_created", OutboxEvent.status, OutboxEvent.created_at)


class ApiInstance(Base):
    """One API process, for the scheduler's guard against declaring healthy runs lost.

    Not tenant data. Times are on the database clock.
    """

    __tablename__ = "api_instances"

    instance_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    # Since when the process has written without a gap; a gap starts it again.
    alive_since: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class SchedulerInstance(Base):
    """One scheduler process, for the metrics: when a whole round last worked.

    Not tenant data. The time is on the database clock.
    """

    __tablename__ = "scheduler_instances"

    instance_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True)
    last_pass_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class WorkerUsageSample(Base):
    """What a worker last reported in one minute, kept for 24 hours.

    Written by the API processes, on the database clock (``workers/usage_history.py``).
    """

    __tablename__ = "worker_usage_samples"
    __table_args__ = (
        PrimaryKeyConstraint("worker_id", "sampled_at", name="pk_worker_usage_samples"),
        ForeignKeyConstraint(
            ["tenant_id", "worker_id"],
            ["workers.tenant_id", "workers.id"],
            ondelete="RESTRICT",
            name="fk_worker_usage_samples_worker",
        ),
        CheckConstraint("cpu BETWEEN 0 AND 1", name="ck_worker_usage_samples_cpu"),
        CheckConstraint("memory BETWEEN 0 AND 1", name="ck_worker_usage_samples_memory"),
        CheckConstraint("active_jobs >= 0", name="ck_worker_usage_samples_active_jobs"),
    )

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    worker_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    # A whole minute.
    sampled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The share in use, 0 to 1, of the worker's whole machine; null if not reported.
    cpu: Mapped[float | None] = mapped_column(REAL)
    memory: Mapped[float | None] = mapped_column(REAL)
    active_jobs: Mapped[int] = mapped_column(Integer, nullable=False)


# For the clean-up.
Index("ix_worker_usage_samples_sampled_at", WorkerUsageSample.sampled_at)
