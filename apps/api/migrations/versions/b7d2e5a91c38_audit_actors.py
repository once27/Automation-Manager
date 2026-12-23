"""Record which API key or operator made a change, and in which request.

Additive only: three nullable columns, a foreign key and a check; no row is
rewritten. Adding the foreign key waits for, and then briefly holds up, writes to
``api_keys`` (``last_used_at``). Downgrade drops the columns: the rows stay, without
who made the change.

Revision ID: b7d2e5a91c38
Revises: a6e2c9f47b13
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7d2e5a91c38"
down_revision: str | None = "a6e2c9f47b13"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "audit_logs",
        sa.Column("actor_api_key_id", sa.Uuid(as_uuid=True), nullable=True),
    )
    op.add_column("audit_logs", sa.Column("actor_label", sa.Text(), nullable=True))
    op.add_column(
        "audit_logs", sa.Column("request_id", sa.Uuid(as_uuid=True), nullable=True)
    )
    op.create_foreign_key(
        "fk_audit_logs_actor_api_key",
        "audit_logs",
        "api_keys",
        ["tenant_id", "actor_api_key_id"],
        ["tenant_id", "id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "ck_audit_logs_actor_label_length",
        "audit_logs",
        "length(actor_label) BETWEEN 1 AND 255",
    )


def downgrade() -> None:
    # The constraints go with their columns.
    op.drop_column("audit_logs", "request_id")
    op.drop_column("audit_logs", "actor_label")
    op.drop_column("audit_logs", "actor_api_key_id")
