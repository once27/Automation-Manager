"""Queue the retries whose delay has passed (ADR-0010)."""

import logging
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.jobs.service import find_due_retries, promote_retry
from browserfleet_api.scheduler.dispatch import LOCK_TIMEOUT
from browserfleet_api.scheduler.expiry import MAX_PAGES, PASS_LIMIT
from browserfleet_api.structured_logs import log_context

logger = logging.getLogger(__name__)


def promote_due_retries(
    session_factory: sessionmaker[Session],
    *,
    limit: int = PASS_LIMIT,
    max_pages: int = MAX_PAGES,
) -> int:
    """Queue the retries that are due; return how many were.

    Each one is its own transaction, so a job held by someone else only delays
    itself, and a failure on one row does not stop the others.
    """
    promoted = 0
    cursor: tuple[datetime, UUID] | None = None
    for _ in range(max_pages):
        with session_factory() as session:
            due = find_due_retries(session, limit=limit, after=cursor)
        for tenant_id, job_id, _ in due:
            with log_context(tenant_id=tenant_id, job_id=job_id):
                try:
                    with session_factory.begin() as session:
                        session.execute(
                            text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
                        )
                        if promote_retry(session, tenant_id=tenant_id, job_id=job_id):
                            promoted += 1
                except Exception:
                    logger.exception("could not queue the retry of job %s", job_id)
        if len(due) < limit:
            break
        cursor = (due[-1][2], due[-1][1])
    return promoted
