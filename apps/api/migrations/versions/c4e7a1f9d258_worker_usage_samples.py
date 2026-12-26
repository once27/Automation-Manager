"""Keep a day of CPU, memory and job counts for each worker.

Additive only: one new table, no row rewritten. ``worker_usage_samples`` holds one row
for a worker and a minute, written by the API processes, which also delete rows older
than 24 hours. Downgrade drops the table, and with it only that history.

The foreign key locks ``workers`` against writes for a moment while it is made.

Revision ID: c4e7a1f9d258
Revises: a2d9f4c7b581
Create Date: 2026-12-26
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4e7a1f9d258"
down_revision: str | None = "a2d9f4c7b581"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "worker_usage_samples",
        sa.Column("tenant_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("worker_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("sampled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("cpu", sa.REAL[float](), nullable=True),
        sa.Column("memory", sa.REAL[float](), nullable=True),
        sa.Column("active_jobs", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint(
            "worker_id", "sampled_at", name="pk_worker_usage_samples"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "worker_id"],
            ["workers.tenant_id", "workers.id"],
            name="fk_worker_usage_samples_worker",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("cpu BETWEEN 0 AND 1", name="ck_worker_usage_samples_cpu"),
        sa.CheckConstraint(
            "memory BETWEEN 0 AND 1", name="ck_worker_usage_samples_memory"
        ),
        sa.CheckConstraint(
            "active_jobs >= 0", name="ck_worker_usage_samples_active_jobs"
        ),
    )
    op.create_index(
        "ix_worker_usage_samples_sampled_at", "worker_usage_samples", ["sampled_at"]
    )


def downgrade() -> None:
    op.drop_index(
        "ix_worker_usage_samples_sampled_at", table_name="worker_usage_samples"
    )
    op.drop_table("worker_usage_samples")
