"""Record which scheduler processes are working.

Additive only: one new table, no row rewritten. Downgrade drops it.
``scheduler_instances`` holds one row per scheduler process: when it last finished a
round in which every step worked. The metrics exporter counts the recent ones. It is
not tenant data. A table of its own and not ``api_instances``, whose rows tell the
scheduler that workers can renew their leases.

Revision ID: f1a6c3e98d27
Revises: e4b1d7a90c36
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f1a6c3e98d27"
down_revision: str | None = "e4b1d7a90c36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "scheduler_instances",
        sa.Column("instance_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("last_pass_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("instance_id", name="pk_scheduler_instances"),
    )


def downgrade() -> None:
    op.drop_table("scheduler_instances")
