"""End the waiting jobs whose deadline has passed (ADR-0010)."""

import logging
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.jobs.service import expire_deadline, find_overdue_jobs
from browserfleet_api.scheduler.dispatch import LOCK_TIMEOUT
from browserfleet_api.scheduler.expiry import MAX_PAGES, PASS_LIMIT
from browserfleet_api.structured_logs import log_context

logger = logging.getLogger(__name__)


def time_out_overdue_jobs(
    session_factory: sessionmaker[Session],
    *,
    limit: int = PASS_LIMIT,
    max_pages: int = MAX_PAGES,
) -> int:
    """End the waiting jobs that are past their deadline; return how many were.

    Each one is its own transaction, so a job held by someone else only delays
    itself, and a failure on one row does not stop the others.
    """
    ended = 0
    cursor: tuple[datetime, UUID] | None = None
    for _ in range(max_pages):
        with session_factory() as session:
            due = find_overdue_jobs(session, limit=limit, after=cursor)
        for tenant_id, job_id, _ in due:
            with log_context(tenant_id=tenant_id, job_id=job_id):
                try:
                    with session_factory.begin() as session:
                        session.execute(
                            text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'")
                        )
                        if expire_deadline(session, tenant_id=tenant_id, job_id=job_id):
                            ended += 1
                except Exception:
                    logger.exception("could not end job %s at its deadline", job_id)
        if len(due) < limit:
            break
        cursor = (due[-1][2], due[-1][1])
    return ended
