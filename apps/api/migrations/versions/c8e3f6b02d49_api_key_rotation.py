"""Record which API key replaced a rotated one.

Additive only: one nullable column and its foreign key; no row is rewritten. Adding
the foreign key briefly holds up writes to ``api_keys`` (``last_used_at``). Downgrade
drops the column. ``expires_at`` and ``revoked_at`` stay, so a key that was rotated or
revoked does not work again.

Revision ID: c8e3f6b02d49
Revises: b7d2e5a91c38
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c8e3f6b02d49"
down_revision: str | None = "b7d2e5a91c38"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "api_keys", sa.Column("replaced_by_id", sa.Uuid(as_uuid=True), nullable=True)
    )
    op.create_foreign_key(
        "fk_api_keys_replaced_by",
        "api_keys",
        "api_keys",
        ["tenant_id", "replaced_by_id"],
        ["tenant_id", "id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    # The foreign key goes with the column.
    op.drop_column("api_keys", "replaced_by_id")
