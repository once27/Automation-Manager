"""The advisory locks: workflow family, tenant and worker pool (ADR-0008).

**Family.** Anything that puts a job on its way to a worker, or lets a new one in, holds the
family lock shared. Disabling a family, or adding a version to it, holds it
exclusive. PostgreSQL queues a waiting exclusive request ahead of later shared
ones, so a disable finishes promptly however steadily jobs are submitted and
scheduled. Row locks alone cannot promise that: a stream of ``FOR SHARE`` row locks
can keep a ``FOR UPDATE`` waiting.

The lock is transaction-scoped: it is released by the commit or the rollback. A
transaction must take it in one mode only; asking for exclusive while holding
shared would wait for itself.

**Tenant.** Placing a job of a tenant that has a limit on its running jobs holds the
tenant lock exclusive while it counts them and adds one, so two schedulers cannot
both take the last slot. Nothing else takes it. It is not the tenant's row: every
insert that names the tenant takes a lock on that row through its foreign key.

**Pool.** Placing a job on a worker that is in a pool, whatever the job asked for,
holds the pool's lock exclusive while it counts the jobs on the pool's workers and
adds one. Nothing else takes it: editing a pool or moving a worker does not.

Lock order, for every path: family advisory lock, then job row, then workflow row,
then session row (only for a job with a persistent browser session, ADR-0020), then
tenant advisory lock, then pool advisory lock, then worker row. The family is found
with an unlocked read first. The worker comes last so that nobody waits while holding a
row that the worker's heartbeats need. One exception: granting an accepted dispatch
takes the job and then the workflow rows without the family lock, and never asks for it
later. Revoking or resetting a session holds only the session row, and commits before
it touches any job.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

# The first of the two integer keys. ``hashtext`` returns an int4, so this has to
# fit in one too. The namespaces keep the two kinds of lock apart.
FAMILY_LOCK_NAMESPACE = 0x42465731
TENANT_LOCK_NAMESPACE = 0x42465732
POOL_LOCK_NAMESPACE = 0x42465733

_SHARED = text("SELECT pg_advisory_xact_lock_shared(:namespace, hashtext(:key))")
_EXCLUSIVE = text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:key))")


def lock_family_shared(session: Session, family_id: UUID) -> None:
    """Wait for any pending disable of the family, then hold it off until commit."""
    session.execute(
        _SHARED, {"namespace": FAMILY_LOCK_NAMESPACE, "key": str(family_id)}
    )


def lock_family_exclusive(session: Session, family_id: UUID) -> None:
    """Wait for every shared holder to finish. Two families whose ids hash alike
    only wait for each other, which is harmless."""
    session.execute(
        _EXCLUSIVE, {"namespace": FAMILY_LOCK_NAMESPACE, "key": str(family_id)}
    )


def lock_pool(session: Session, pool_id: UUID) -> None:
    """Wait for every other placement in this pool, then hold them off until commit."""
    session.execute(_EXCLUSIVE, {"namespace": POOL_LOCK_NAMESPACE, "key": str(pool_id)})


def lock_tenant(session: Session, tenant_id: UUID) -> None:
    """Wait for every other placement of this tenant, then hold them off until commit."""
    session.execute(
        _EXCLUSIVE, {"namespace": TENANT_LOCK_NAMESPACE, "key": str(tenant_id)}
    )
