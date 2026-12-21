"""Let an operator record the region a worker runs in.

Additive only: one nullable column with a length check. Every existing worker has
no region (null). Adding it locks ``workers`` while the few rows are checked.
Downgrade drops the column, and with it the regions that were set.

Revision ID: b91c4e7a2d60
Revises: f7a3d9c25b18
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b91c4e7a2d60"
down_revision: str | None = "f7a3d9c25b18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("workers", sa.Column("region", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_workers_region_length", "workers", "length(region) BETWEEN 1 AND 100"
    )


def downgrade() -> None:
    op.drop_constraint("ck_workers_region_length", "workers", type_="check")
    op.drop_column("workers", "region")
