"""Put back dispatches whose lease ran out before the worker accepted them."""

import logging
from datetime import datetime
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.jobs.service import expire_dispatch, find_expired_dispatches
from browserfleet_api.structured_logs import log_context

logger = logging.getLogger(__name__)

# One page looks at this many; a pass that expired this many is followed at once
# by another.
PASS_LIMIT = 100
# A pass reads this many pages. Dispatches that fail every time stay at the front,
# so a pass walks past them by key instead of reading the same first page again.
MAX_PAGES = 10


def expire_dispatches(
    session_factory: sessionmaker[Session],
    *,
    limit: int = PASS_LIMIT,
    max_pages: int = MAX_PAGES,
) -> int:
    """Expire the dispatches that are due; return how many were put back.

    Each one is its own transaction, so a job held by a report only delays itself,
    and a failure on one row does not stop the others.
    """
    expired = 0
    cursor: tuple[datetime, UUID] | None = None
    for _ in range(max_pages):
        with session_factory() as session:
            due = find_expired_dispatches(session, limit=limit, after=cursor)
        for tenant_id, job_id, attempt_id, _ in due:
            with log_context(tenant_id=tenant_id, job_id=job_id, attempt_id=attempt_id):
                try:
                    with session_factory.begin() as session:
                        if expire_dispatch(
                            session,
                            tenant_id=tenant_id,
                            job_id=job_id,
                            attempt_id=attempt_id,
                        ):
                            expired += 1
                except Exception:
                    logger.exception("could not expire the dispatch of job %s", job_id)
        if len(due) < limit:
            break
        cursor = (due[-1][3], due[-1][2])
    return expired
