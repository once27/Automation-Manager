"""The workflow family advisory lock (ADR-0008, plan D9).

Anything that puts a job on its way to a worker, or lets a new one in, holds the
family lock shared. Disabling a family, or adding a version to it, holds it
exclusive. PostgreSQL queues a waiting exclusive request ahead of later shared
ones, so a disable finishes promptly however steadily jobs are submitted and
scheduled. Row locks alone cannot promise that: a stream of ``FOR SHARE`` row locks
can keep a ``FOR UPDATE`` waiting.

The lock is transaction-scoped: it is released by the commit or the rollback. A
transaction must take it in one mode only; asking for exclusive while holding
shared would wait for itself.

Lock order, for every path that takes it: family advisory lock, then job row, then
workflow row, then worker row. The family is found with an unlocked read first.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

# The first of the two integer keys. ``hashtext`` returns an int4, so this has to
# fit in one too. No other advisory lock exists in this code base; a different
# namespace keeps this one apart from any added later.
FAMILY_LOCK_NAMESPACE = 0x42465731

_SHARED = text("SELECT pg_advisory_xact_lock_shared(:namespace, hashtext(:family))")
_EXCLUSIVE = text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:family))")


def lock_family_shared(session: Session, family_id: UUID) -> None:
    """Wait for any pending disable of the family, then hold it off until commit."""
    session.execute(
        _SHARED, {"namespace": FAMILY_LOCK_NAMESPACE, "family": str(family_id)}
    )


def lock_family_exclusive(session: Session, family_id: UUID) -> None:
    """Wait for every shared holder to finish. Two families whose ids hash alike
    only wait for each other, which is harmless."""
    session.execute(
        _EXCLUSIVE, {"namespace": FAMILY_LOCK_NAMESPACE, "family": str(family_id)}
    )
