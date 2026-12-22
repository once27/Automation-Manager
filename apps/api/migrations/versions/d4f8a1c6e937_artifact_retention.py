"""Let artifacts expire: a period per tenant, an index, and each artifact's bucket.

Additive only. Every existing tenant uses the platform default (null), and existing
artifacts keep having no expiry and get no bucket (null: not known). Building the index
holds up inserts into ``artifacts`` for as long as it takes. Downgrade drops all three,
and with them the periods that were set and where the artifacts are;
``artifacts.retention_until`` has existed since the first migration and stays.

Revision ID: d4f8a1c6e937
Revises: b91c4e7a2d60
Create Date: 2026-12-22
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4f8a1c6e937"
down_revision: str | None = "b91c4e7a2d60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tenants", sa.Column("artifact_retention_days", sa.Integer(), nullable=True)
    )
    op.create_check_constraint(
        "ck_tenants_artifact_retention_days",
        "tenants",
        "artifact_retention_days BETWEEN 0 AND 3650",
    )
    op.add_column("artifacts", sa.Column("bucket", sa.Text(), nullable=True))
    op.create_index(
        "ix_artifacts_retention_until",
        "artifacts",
        ["retention_until", "id"],
        postgresql_where=sa.text("retention_until IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_artifacts_retention_until", table_name="artifacts")
    op.drop_column("artifacts", "bucket")
    op.drop_constraint("ck_tenants_artifact_retention_days", "tenants", type_="check")
    op.drop_column("tenants", "artifact_retention_days")
