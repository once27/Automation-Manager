"""Store why a queued job waits, and when a worker was last given a job.

Additive only: two nullable columns, no row rewritten, no index. Downgrade drops them.
``jobs.scheduling_reason`` is a short code set by the scheduler while a job is queued.
``workers.last_assigned_at`` is set under the worker's row lock when a job is assigned,
so that equally loaded workers take turns without scanning their attempts.

Revision ID: a4c8e1f6b2d7
Revises: 3b7e5a90c1d2
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4c8e1f6b2d7"
down_revision: str | None = "3b7e5a90c1d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "jobs", sa.Column("scheduling_reason", sa.String(length=40), nullable=True)
    )
    op.add_column(
        "workers",
        sa.Column("last_assigned_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("workers", "last_assigned_at")
    op.drop_column("jobs", "scheduling_reason")
