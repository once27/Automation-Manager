"""The names of the secrets a job uses (ADR-0019).

``jobs.secret_refs`` maps the workflow's name of a secret to the name in a worker's
secrets folder. It never holds a value.

Additive only, and no row is rewritten: the column has a constant default.

Downgrade drops the column. It refuses while a job that has not ended uses secrets: an
older release would run it without them.

Revision ID: c7a1e4f9b283
Revises: b6f0d3e8a2c5
Create Date: 2026-12-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c7a1e4f9b283"
down_revision: str | None = "b6f0d3e8a2c5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "jobs",
        sa.Column(
            "secret_refs",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade() -> None:
    waiting = op.get_bind().scalar(
        sa.text(
            "SELECT count(*) FROM jobs WHERE secret_refs <> '{}'::jsonb AND status "
            "NOT IN ('SUCCEEDED', 'FAILED', 'CANCELED', 'CANCELLED', 'TIMED_OUT')"
        )
    )
    if waiting:
        raise RuntimeError(
            f"{waiting} job(s) that have not ended use secrets, which an older release "
            "would run without; cancel them first"
        )
    op.drop_column("jobs", "secret_refs")
