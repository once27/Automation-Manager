"""Check the session key of ``jobs`` and index the jobs of a session.

The check reads all of ``jobs`` and the index is built ``CONCURRENTLY``; neither holds
up writes. Both run outside a transaction, so this revision first commits the ones
before it. An interrupted build leaves an invalid index; running the upgrade again
drops it and starts over.

Additive only. Downgrade drops the index and loses no data.

Revision ID: b6f0d3e8a2c5
Revises: a5e9c2d7f1b4
Create Date: 2026-12-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b6f0d3e8a2c5"
down_revision: str | None = "a5e9c2d7f1b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TABLE jobs VALIDATE CONSTRAINT fk_jobs_tenant_session")
        # Left invalid by an upgrade that was interrupted.
        op.drop_index(
            "ix_jobs_tenant_session",
            table_name="jobs",
            if_exists=True,
            postgresql_concurrently=True,
        )
        op.create_index(
            "ix_jobs_tenant_session",
            "jobs",
            ["tenant_id", "session_id"],
            postgresql_where=sa.text("session_id IS NOT NULL"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    # In the downgrade's own transaction, so that a refusal further down undoes it.
    op.drop_index("ix_jobs_tenant_session", table_name="jobs")
