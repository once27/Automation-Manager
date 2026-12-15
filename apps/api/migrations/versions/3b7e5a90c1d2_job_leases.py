"""Store job lease expiry, delivery time, redispatch delay and failure count.

Additive only: four nullable or defaulted columns and two partial indexes. No row
is rewritten, so attempts and jobs made earlier keep a null lease and are never
expired (ADR-0007).

Revision ID: 3b7e5a90c1d2
Revises: 0d91b6f0c2a4
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3b7e5a90c1d2"
down_revision: str | None = "0d91b6f0c2a4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "job_attempts",
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "job_attempts",
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "jobs", sa.Column("available_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "jobs",
        sa.Column(
            "dispatch_failures", sa.Integer(), server_default="0", nullable=False
        ),
    )
    op.create_index(
        "ix_jobs_queued_claim",
        "jobs",
        [sa.literal_column("priority DESC"), "created_at"],
        postgresql_where=sa.text("status = 'QUEUED'"),
    )
    op.create_index(
        "ix_job_attempts_active_lease",
        "job_attempts",
        ["lease_expires_at"],
        postgresql_where=sa.text("status IN ('DISPATCHED', 'RUNNING')"),
    )


def downgrade() -> None:
    op.drop_index("ix_job_attempts_active_lease", table_name="job_attempts")
    op.drop_index("ix_jobs_queued_claim", table_name="jobs")
    op.drop_column("jobs", "dispatch_failures")
    op.drop_column("jobs", "available_at")
    op.drop_column("job_attempts", "delivered_at")
    op.drop_column("job_attempts", "lease_expires_at")
