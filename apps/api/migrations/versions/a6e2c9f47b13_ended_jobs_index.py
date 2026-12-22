"""Index the jobs that ended by when that was recorded, for the job counts.

Additive only. Building the index holds up writes to ``jobs`` for as long as it takes
(about 0.4 s for 220,000 jobs on a developer machine). Downgrade drops it and loses
no data.

Revision ID: a6e2c9f47b13
Revises: d4f8a1c6e937
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a6e2c9f47b13"
down_revision: str | None = "d4f8a1c6e937"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "ix_jobs_tenant_ended",
        "jobs",
        ["tenant_id", "updated_at"],
        postgresql_include=["status"],
        postgresql_where=sa.text(
            "status IN ('SUCCEEDED', 'FAILED', 'CANCELED', 'CANCELLED', 'TIMED_OUT')"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_jobs_tenant_ended", table_name="jobs")
