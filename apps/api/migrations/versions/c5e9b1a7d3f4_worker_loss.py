"""Record which API processes are alive, and the result a lost run reports late.

Additive only: one new table, one nullable column and one index, no row rewritten.
Downgrade drops them.
``api_instances`` holds one row per API process: since when it has written without a
gap, and when it last did. The scheduler declares a silent run lost only while one of
them has been alive long enough for workers to have renewed their leases. It is not
tenant data.
``job_attempts.result_payload`` holds the result of a run reported after it was
declared lost, whose job does not take it.
``ix_job_attempts_lost`` is for the check, after each busy heartbeat, whether a run
the worker still holds was declared lost.

Revision ID: c5e9b1a7d3f4
Revises: a4c8e1f6b2d7
Create Date: 2026-12-16
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c5e9b1a7d3f4"
down_revision: str | None = "a4c8e1f6b2d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "api_instances",
        sa.Column("instance_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("alive_since", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("instance_id", name="pk_api_instances"),
    )
    op.add_column(
        "job_attempts",
        sa.Column("result_payload", postgresql.JSONB(), nullable=True),
    )
    op.create_index(
        "ix_job_attempts_lost",
        "job_attempts",
        ["tenant_id", "worker_id"],
        postgresql_where=sa.text("status = 'LOST'"),
    )


def downgrade() -> None:
    op.drop_index("ix_job_attempts_lost", table_name="job_attempts")
    op.drop_column("job_attempts", "result_payload")
    op.drop_table("api_instances")
