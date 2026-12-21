"""Let an operator limit how many jobs of one tenant run at once.

Additive only: one nullable column with a check. Every existing tenant stays
unlimited (null). Adding it locks ``tenants`` while the few rows are checked.
Downgrade drops the column, and with it the limits that were set.

Revision ID: f7a3d9c25b18
Revises: e2b7d4a91f36
Create Date: 2026-12-17
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f7a3d9c25b18"
down_revision: str | None = "e2b7d4a91f36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tenants", sa.Column("max_concurrent_jobs", sa.Integer(), nullable=True)
    )
    op.create_check_constraint(
        "ck_tenants_max_concurrent_jobs", "tenants", "max_concurrent_jobs > 0"
    )


def downgrade() -> None:
    op.drop_constraint("ck_tenants_max_concurrent_jobs", "tenants", type_="check")
    op.drop_column("tenants", "max_concurrent_jobs")
