"""Which API processes are alive, so that an outage is not taken for lost workers.

Workers renew their job leases through the API. While the API or the database is
down no lease can be renewed, so the scheduler declares a silent run lost only
while some one API process has been writing here without a gap for long enough
that every connected worker has had its chance to renew.

Each API process writes every ``BEAT_SECONDS``, on the database clock. A write that
comes more than ``GAP_SECONDS`` after the one before starts ``alive_since`` again:
a database outage or a stalled process counts as a restart. The write uses the
thread pool and the connection pool that heartbeats use, so a process that cannot
apply heartbeats stops writing too.
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import timedelta
from uuid import UUID

from sqlalchemy import case, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from browserfleet_api.db.models import ApiInstance

logger = logging.getLogger(__name__)

BEAT_SECONDS = 5.0
GAP_SECONDS = 15
# Longer than a heartbeat (15 s) plus the worker's longest reconnect wait (30 s).
SETTLE_SECONDS = 60
# Rows of processes that are long gone.
_FORGET_AFTER = timedelta(days=1)


def record_alive(session_factory: sessionmaker[Session], instance_id: UUID) -> None:
    """Write that this API process is alive, restarting its clock after a gap."""
    statement = insert(ApiInstance).values(
        instance_id=instance_id, alive_since=func.now(), last_seen_at=func.now()
    )
    with session_factory.begin() as session:
        session.execute(
            statement.on_conflict_do_update(
                index_elements=[ApiInstance.instance_id],
                set_={
                    "alive_since": case(
                        (
                            ApiInstance.last_seen_at
                            < func.now() - timedelta(seconds=GAP_SECONDS),
                            func.now(),
                        ),
                        else_=ApiInstance.alive_since,
                    ),
                    "last_seen_at": func.now(),
                },
            )
        )
        session.execute(
            delete(ApiInstance).where(
                ApiInstance.last_seen_at < func.now() - _FORGET_AFTER
            )
        )


def an_api_has_been_alive(session: Session) -> bool:
    """Whether some one API process is alive now and has been for a while.

    On the clock at the moment of the read, not of the transaction: the caller may
    have waited for a row lock.
    """
    now = func.clock_timestamp()
    return (
        session.scalar(
            select(ApiInstance.instance_id)
            .where(
                ApiInstance.last_seen_at >= now - timedelta(seconds=GAP_SECONDS),
                ApiInstance.alive_since <= now - timedelta(seconds=SETTLE_SECONDS),
            )
            .limit(1)
        )
        is not None
    )


async def run_liveness(
    beat: Callable[[], object], *, interval_seconds: float = BEAT_SECONDS
) -> None:
    """Beat at once and then every interval, until cancelled."""
    failing = False
    while True:
        try:
            await run_in_threadpool(beat)
            failing = False
        except Exception:
            if not failing:  # said once per outage
                logger.exception("could not record that the API is alive; retrying")
            failing = True
        await asyncio.sleep(interval_seconds)
