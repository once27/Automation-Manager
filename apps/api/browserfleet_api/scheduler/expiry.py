"""Put back dispatches whose lease ran out before the worker accepted them."""

import logging

from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.jobs.service import expire_dispatch, find_expired_dispatches

logger = logging.getLogger(__name__)

# One pass looks at this many; a full pass is followed at once by another.
PASS_LIMIT = 100


def expire_dispatches(
    session_factory: sessionmaker[Session], *, limit: int = PASS_LIMIT
) -> int:
    """Expire the dispatches that are due; return how many were put back.

    Each one is its own transaction, so a job held by a report only delays itself,
    and a failure on one row does not stop the others.
    """
    with session_factory() as session:
        due = find_expired_dispatches(session, limit=limit)
    expired = 0
    for tenant_id, job_id, attempt_id in due:
        try:
            with session_factory.begin() as session:
                if expire_dispatch(
                    session, tenant_id=tenant_id, job_id=job_id, attempt_id=attempt_id
                ):
                    expired += 1
        except Exception:
            logger.exception("could not expire the dispatch of job %s", job_id)
    return expired
