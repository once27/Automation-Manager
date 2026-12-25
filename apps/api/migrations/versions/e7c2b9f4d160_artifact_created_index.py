"""Index artifacts by when they were recorded, for the counter of stored bytes.

The metrics exporter adds up the sizes of the day's artifacts at every reading. No
other index begins with ``created_at``, so without this one each reading would read
the whole table.

Built ``CONCURRENTLY``, as in ``b3f8d2a6c471``: artifacts are recorded all the time, and
an ordinary build would hold that up. That cannot run in a transaction, so this
revision first commits the ones before it in the same upgrade. A build that failed
leaves an index marked invalid; running the upgrade again drops it and starts over.
The build waits for queries that were already running in this database, so a very long
one (a dump) delays it.

Additive only. Downgrade drops the index and loses no data.

Revision ID: e7c2b9f4d160
Revises: b3f8d2a6c471
Create Date: 2026-12-24
"""

from collections.abc import Sequence

from alembic import op

revision: str = "e7c2b9f4d160"
down_revision: str | None = "b3f8d2a6c471"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEX = "ix_artifacts_created_at"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        # Left invalid by an upgrade that was interrupted.
        op.drop_index(
            _INDEX,
            table_name="artifacts",
            if_exists=True,
            postgresql_concurrently=True,
        )
        op.create_index(
            _INDEX, "artifacts", ["created_at"], postgresql_concurrently=True
        )


def downgrade() -> None:
    # In the downgrade's own transaction, so that a refusal further down undoes it.
    op.drop_index(_INDEX, table_name="artifacts")
