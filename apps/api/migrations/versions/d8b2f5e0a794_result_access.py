"""Restrict who may see a workflow version's results, and let a rule open traces.

Additive only, and no row is rewritten: ``workflows.result_access`` is null for every
existing version, which changes nothing for it, and ``read_traces`` is false for every
access rule and user. It locks ``workflows``, ``access_rules`` and ``users`` for a
moment.

Downgrade drops the three columns, and with them which versions were restricted. The
older version shows those results again to everybody who may read jobs, and after a new
upgrade each version has to be marked again. List them first: ``settings.sql``.

Revision ID: d8b2f5e0a794
Revises: c4e7a1f9d258
Create Date: 2026-12-26
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8b2f5e0a794"
down_revision: str | None = "c4e7a1f9d258"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("workflows", sa.Column("result_access", sa.String(30), nullable=True))
    op.create_check_constraint(
        "ck_workflows_result_access",
        "workflows",
        "result_access IN ('job_readers', 'restricted')",
    )
    for table in ("access_rules", "users"):
        op.add_column(
            table,
            sa.Column(
                "read_traces",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
        )


def downgrade() -> None:
    op.drop_column("users", "read_traces")
    op.drop_column("access_rules", "read_traces")
    # Its constraint goes with it.
    op.drop_column("workflows", "result_access")
