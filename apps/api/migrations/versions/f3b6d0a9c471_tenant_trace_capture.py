"""Let an operator allow Playwright traces for a tenant.

A trace holds everything the browser saw and typed, passwords and cookies included, so
no tenant has them until an operator says so.

Additive only: one column that is false for every existing tenant. Adding it locks
``tenants`` for a moment and rewrites nothing. Downgrade drops the column, and with it
which tenants were allowed; traces that were recorded stay until they expire.

Revision ID: f3b6d0a9c471
Revises: e7c2b9f4d160
Create Date: 2026-12-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f3b6d0a9c471"
down_revision: str | None = "e7c2b9f4d160"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column(
            "capture_traces",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("tenants", "capture_traces")
