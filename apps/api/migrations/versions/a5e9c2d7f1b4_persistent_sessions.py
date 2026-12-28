"""Persistent browser sessions: their rules, leases and saved states (ADR-0020).

Additive only, and no row is rewritten: nothing wrote ``browser_sessions`` or
``session_leases`` before, their new columns have defaults or are null, and
``jobs.session_id`` is null for every job. The foreign key from ``jobs`` is added
without being checked; the next revision checks it and builds its index. It locks
``jobs``, ``browser_sessions`` and ``session_leases`` for a moment.

Downgrade drops the new table and columns. It refuses while a session has a saved
state: without its row the state cannot be opened again.

Revision ID: a5e9c2d7f1b4
Revises: d8b2f5e0a794
Create Date: 2026-12-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a5e9c2d7f1b4"
down_revision: str | None = "d8b2f5e0a794"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_SESSION_COLUMNS = (
    "idle_timeout_seconds",
    "generation",
    "allowed_workflows",
    "allowed_origins",
    "allowed_regions",
    "revoked_at",
    "restore_failed_at",
    "lease_conflicts",
    "created_by",
)
_NEW_LEASE_COLUMNS = (
    "attempt_id",
    "base_version",
    "saved_version",
    "outcome",
    "not_saved_reason",
)


def upgrade() -> None:
    def required(name: str, kind: object, default: str) -> None:
        op.add_column(
            "browser_sessions",
            sa.Column(name, kind, nullable=False, server_default=sa.text(default)),  # type: ignore[arg-type]
        )

    required("idle_timeout_seconds", sa.Integer(), "604800")
    required("generation", sa.Integer(), "1")
    for name in ("allowed_workflows", "allowed_origins", "allowed_regions"):
        required(name, postgresql.ARRAY(sa.String()), "'{}'::text[]")
    required("lease_conflicts", sa.BigInteger(), "0")
    for name in ("revoked_at", "restore_failed_at"):
        op.add_column(
            "browser_sessions",
            sa.Column(name, sa.DateTime(timezone=True), nullable=True),
        )
    op.add_column("browser_sessions", sa.Column("created_by", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_browser_sessions_tenant_created_by",
        "browser_sessions",
        "users",
        ["tenant_id", "created_by"],
        ["tenant_id", "id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_browser_sessions_tenant_name", "browser_sessions", ["tenant_id", "name"]
    )
    op.create_check_constraint(
        "ck_browser_sessions_status",
        "browser_sessions",
        "status IN ('available', 'revoked', 'expired')",
    )
    op.create_check_constraint(
        "ck_browser_sessions_generation", "browser_sessions", "generation > 0"
    )
    op.create_check_constraint(
        "ck_browser_sessions_idle_timeout",
        "browser_sessions",
        "idle_timeout_seconds > 0",
    )

    op.add_column("session_leases", sa.Column("attempt_id", sa.Uuid(), nullable=True))
    for name in ("base_version", "saved_version"):
        op.add_column("session_leases", sa.Column(name, sa.Integer(), nullable=True))
    for name in ("outcome", "not_saved_reason"):
        op.add_column("session_leases", sa.Column(name, sa.String(30), nullable=True))
    op.create_check_constraint(
        "ck_session_leases_outcome",
        "session_leases",
        "outcome IN ('saved', 'unchanged', 'run_failed', 'not_sent', 'refused', "
        "'superseded', 'lost')",
    )
    op.create_check_constraint(
        "ck_session_leases_not_saved_reason",
        "session_leases",
        "not_saved_reason IN ('shutdown', 'capture_failed', 'too_large', "
        "'upload_failed', 'timeout')",
    )
    op.create_index(
        "ix_session_leases_tenant_job", "session_leases", ["tenant_id", "job_id"]
    )

    op.create_table(
        "session_snapshots",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(30), nullable=False, server_default="pending"),
        sa.Column("object_key", sa.Text(), nullable=False),
        sa.Column("bucket", sa.Text(), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("checksum", sa.String(128), nullable=True),
        sa.Column("key_id", sa.String(64), nullable=False),
        sa.Column("wrapped_key", sa.LargeBinary(), nullable=True),
        sa.Column("format", sa.String(40), nullable=False, server_default="BFS1"),
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id", "id", name="uq_session_snapshots_tenant_id_id"
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "session_id",
            "generation",
            "version",
            "attempt_id",
            name="uq_session_snapshots_attempt_version",
        ),
        sa.UniqueConstraint("object_key", name="uq_session_snapshots_object_key"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "session_id"],
            ["browser_sessions.tenant_id", "browser_sessions.id"],
            ondelete="RESTRICT",
            name="fk_session_snapshots_tenant_session",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'declared', 'current', 'discarded')",
            name="ck_session_snapshots_status",
        ),
        sa.CheckConstraint("generation > 0", name="ck_session_snapshots_generation"),
        sa.CheckConstraint("version > 0", name="ck_session_snapshots_version"),
        sa.CheckConstraint("size_bytes >= 0", name="ck_session_snapshots_size_bytes"),
    )
    op.create_index(
        "uq_session_snapshots_one_current",
        "session_snapshots",
        ["tenant_id", "session_id"],
        unique=True,
        postgresql_where=sa.text("status = 'current'"),
    )
    op.create_index(
        "ix_session_snapshots_status_created",
        "session_snapshots",
        ["status", "created_at"],
    )

    op.add_column("jobs", sa.Column("session_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_jobs_tenant_session",
        "jobs",
        "browser_sessions",
        ["tenant_id", "session_id"],
        ["tenant_id", "id"],
        ondelete="RESTRICT",
        postgresql_not_valid=True,
    )


def downgrade() -> None:
    kept = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM session_snapshots WHERE status = 'current'")
    )
    if kept:
        raise RuntimeError(
            f"{kept} session(s) have a saved state, which this downgrade would make "
            "unopenable; reset or revoke them first"
        )
    # Its foreign key goes with it.
    op.drop_column("jobs", "session_id")
    op.drop_table("session_snapshots")
    op.drop_index("ix_session_leases_tenant_job", table_name="session_leases")
    # Their check constraints go with them.
    for name in _NEW_LEASE_COLUMNS:
        op.drop_column("session_leases", name)
    op.drop_constraint("ck_browser_sessions_status", "browser_sessions")
    op.drop_constraint("uq_browser_sessions_tenant_name", "browser_sessions")
    for name in _NEW_SESSION_COLUMNS:
        op.drop_column("browser_sessions", name)
