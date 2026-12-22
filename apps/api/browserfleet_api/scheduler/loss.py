"""End the granted runs whose worker has stopped renewing their lease.

The attempt becomes ``LOST`` with an unknown outcome: the worker may have done
some or all of the run. The job becomes ``FAILED``, or ``CANCELLED`` if that had
been asked for (ADR-0009), or ``RETRY_PENDING`` if its workflow version is safe to
repeat and it has runs left (ADR-0010). Nothing is declared lost unless an API
process has been there to renew the leases (``liveness``).
"""

import logging
from datetime import datetime
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.jobs.service import find_lost_runs, record_run_lost
from browserfleet_api.liveness import SETTLE_SECONDS, an_api_has_been_alive
from browserfleet_api.scheduler.expiry import MAX_PAGES, PASS_LIMIT
from browserfleet_api.structured_logs import log_context

logger = logging.getLogger(__name__)


class LossPass:
    """One scheduler process's loss pass; it remembers whether it has said why not."""

    def __init__(self, *, limit: int = PASS_LIMIT, max_pages: int = MAX_PAGES) -> None:
        self._limit = limit
        self._max_pages = max_pages
        self._held_back = False

    def __call__(self, session_factory: sessionmaker[Session]) -> int:
        """Declare what is due; return how many runs were ended.

        Each one is its own transaction, so a job held by a report only delays
        itself, a failure on one row does not stop the others, and a crash leaves
        the rest for the next pass.
        """
        with session_factory() as session:
            due = find_lost_runs(session, limit=self._limit)
            held_back = bool(due) and not an_api_has_been_alive(session)
        if held_back:
            if not self._held_back:
                logger.warning(
                    "not declaring %d silent run(s) lost: no API process has been "
                    "alive for %d s",
                    len(due),
                    SETTLE_SECONDS,
                )
            self._held_back = True
            return 0
        self._held_back = False
        ended = 0
        for page in range(self._max_pages):
            if page:
                cursor: tuple[datetime, UUID] = (due[-1][3], due[-1][2])
                with session_factory() as session:
                    due = find_lost_runs(session, limit=self._limit, after=cursor)
            for tenant_id, job_id, attempt_id, _ in due:
                with log_context(
                    tenant_id=tenant_id, job_id=job_id, attempt_id=attempt_id
                ):
                    try:
                        with session_factory.begin() as session:
                            if record_run_lost(
                                session,
                                tenant_id=tenant_id,
                                job_id=job_id,
                                attempt_id=attempt_id,
                            ):
                                ended += 1
                    except Exception:
                        logger.exception("could not end the lost run of job %s", job_id)
            if len(due) < self._limit:
                break
        return ended
