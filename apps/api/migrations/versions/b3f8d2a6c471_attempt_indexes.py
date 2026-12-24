"""Index the events and artifacts of an attempt, for deleting old jobs.

Deleting an attempt makes PostgreSQL look for the rows that name it. Without these
indexes that reads all of ``job_events`` and ``artifacts``, once per attempt.

Built ``CONCURRENTLY``: ``job_events`` is large and written all the time, and an
ordinary build would hold up every write to it. That cannot run in a transaction, so
this revision first commits the ones before it in the same upgrade, and is not undone
as a whole if it fails. A build that failed leaves an index marked invalid; running the
upgrade again drops it and starts over. The build waits for queries that were already
running in this database, so a very long one (a dump) delays it.

Additive only. Downgrade drops both indexes and loses no data.

Revision ID: b3f8d2a6c471
Revises: e4b1d7a90c36
Create Date: 2026-12-23
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b3f8d2a6c471"
down_revision: str | None = "e4b1d7a90c36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES = (
    ("ix_job_events_tenant_attempt", "job_events"),
    ("ix_artifacts_tenant_attempt", "artifacts"),
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table in _INDEXES:
            # Left invalid by an upgrade that was interrupted.
            op.drop_index(
                name, table_name=table, if_exists=True, postgresql_concurrently=True
            )
            op.create_index(
                name, table, ["tenant_id", "attempt_id"], postgresql_concurrently=True
            )


def downgrade() -> None:
    # In the downgrade's own transaction, so that a refusal further down undoes it.
    for name, table in _INDEXES:
        op.drop_index(name, table_name=table)
