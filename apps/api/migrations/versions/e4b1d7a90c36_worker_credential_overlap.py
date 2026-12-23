"""Let a rotated worker credential work beside its successor for a while.

The unique index allowed one unrevoked credential for each worker. The new one allows
one without an end, so older ones may still work until ``expires_at``. No row changes.

Both ways lock ``worker_credentials`` against everything first. A worker that connects
reads its credential and then updates it: with only the lock that building an index
takes, the worker would wait for the migration, and dropping the other index for the
worker, a deadlock. Workers that connect meanwhile wait; the table is small, so that is
short.

Downgrade: the old index cannot hold a worker with two unrevoked credentials. Those
that have expired are marked revoked, which changes nothing for them. If a worker still
has two that work, the downgrade stops and says how many workers: it does not choose
which one to cut off.

Revision ID: e4b1d7a90c36
Revises: c8e3f6b02d49
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e4b1d7a90c36"
down_revision: str | None = "c8e3f6b02d49"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD = "uq_worker_credentials_active_worker"
_NEW = "uq_worker_credentials_current_worker"
_LOCK = "LOCK TABLE worker_credentials IN ACCESS EXCLUSIVE MODE"


def upgrade() -> None:
    op.execute(_LOCK)
    op.create_index(
        _NEW,
        "worker_credentials",
        ["worker_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL AND expires_at IS NULL"),
    )
    op.drop_index(_OLD, table_name="worker_credentials")


def downgrade() -> None:
    op.execute(_LOCK)
    connection = op.get_bind()
    connection.execute(
        sa.text(
            "UPDATE worker_credentials SET revoked_at = expires_at "
            "WHERE revoked_at IS NULL AND expires_at <= now()"
        )
    )
    overlapping = connection.execute(
        sa.text(
            "SELECT count(*) FROM (SELECT worker_id FROM worker_credentials "
            "WHERE revoked_at IS NULL GROUP BY worker_id HAVING count(*) > 1) AS w"
        )
    ).scalar_one()
    if overlapping:
        # Undoes the update too: the migration is one transaction.
        raise RuntimeError(
            f"{overlapping} worker(s) have more than one credential that still works. "
            "Wait until the overlap of their rotation ends, or revoke the older "
            "credentials with revoke-worker-credential, and run the downgrade again."
        )
    op.create_index(
        _OLD,
        "worker_credentials",
        ["worker_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.drop_index(_NEW, table_name="worker_credentials")
