"""Record whether a workflow version is safe to repeat, and index waiting jobs.

Additive only: one column with a default and two partial indexes. Every existing
version becomes ``retry_safe = false``, so nothing already registered is ever
retried automatically. The indexes are what the scheduler's promotion and deadline
passes read; building them blocks writes to ``jobs`` while it runs.
Downgrade drops all three, and with the column which versions were declared safe.

Revision ID: e2b7d4a91f36
Revises: c5e9b1a7d3f4
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e2b7d4a91f36"
down_revision: str | None = "c5e9b1a7d3f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "workflows",
        sa.Column(
            "retry_safe", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )
    op.create_index(
        "ix_jobs_retry_due",
        "jobs",
        ["available_at"],
        postgresql_where=sa.text("status = 'RETRY_PENDING'"),
    )
    op.create_index(
        "ix_jobs_waiting_deadline",
        "jobs",
        ["deadline_at"],
        postgresql_where=sa.text(
            "status IN ('QUEUED', 'RETRY_PENDING', 'DISPATCHED') "
            "AND deadline_at IS NOT NULL"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_jobs_waiting_deadline", table_name="jobs")
    op.drop_index("ix_jobs_retry_due", table_name="jobs")
    op.drop_column("workflows", "retry_safe")
