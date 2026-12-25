"""Command-line entry point of the scheduler process.

``uv run --project apps/api python -m browserfleet_api.scheduler``. It puts back
dispatches that ran out of lease, ends the runs of workers that have gone silent
and the waiting jobs that are past their deadline, queues the retries whose delay has passed and places queued jobs on workers. It
talks to
PostgreSQL only: it never connects to a worker, an API process or the broker.
After each round in which every step worked it records a sign of life there.
Several copies may run; every step is a row lock and a recheck. If a period is set, a
thread beside these steps deletes jobs that ended long ago (``jobs/retention.py``).
"""

import logging
import os
import sys
import threading
from collections.abc import Callable

from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.db.config import get_database_url
from browserfleet_api.db.schema_version import verify_schema_is_current
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.jobs.leases import job_lease_seconds
from browserfleet_api.jobs.retention import job_retention, job_retention_days
from browserfleet_api.process_signals import install_stop_handlers
from browserfleet_api.scheduler.deadline import time_out_overdue_jobs
from browserfleet_api.scheduler.dispatch import PLACE_LIMIT, Dispatcher
from browserfleet_api.scheduler.expiry import PASS_LIMIT, expire_dispatches
from browserfleet_api.scheduler.loss import LossPass
from browserfleet_api.scheduler.promotion import promote_due_retries
from browserfleet_api.scheduler.sign_of_life import SignOfLife
from browserfleet_api.structured_logs import configure_logging
from browserfleet_api.tracing import start_tracing, stop_tracing
from browserfleet_api.workflow_checksums import checksum_mode

logger = logging.getLogger(__name__)

POLL_SECONDS_ENV = "BROWSERFLEET_SCHEDULER_POLL_SECONDS"
DEFAULT_POLL_SECONDS = 1.0


def poll_seconds() -> float:
    raw = os.environ.get(POLL_SECONDS_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_POLL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0.05 <= value <= 300:
        raise ValueError(f"{POLL_SECONDS_ENV} must be from 0.05 to 300 seconds")
    return value


def run(
    session_factory: sessionmaker[Session],
    stop: threading.Event,
    *,
    interval: float,
    step: Callable[[sessionmaker[Session]], int] = expire_dispatches,
    dispatch: Callable[[sessionmaker[Session]], int] | None = None,
    lose: Callable[[sessionmaker[Session]], int] | None = None,
    promote: Callable[[sessionmaker[Session]], int] = promote_due_retries,
    deadline: Callable[[sessionmaker[Session]], int] = time_out_overdue_jobs,
) -> None:
    """Run the passes until ``stop`` is set, then return.

    Each iteration runs all five, expiry, loss, deadline, promotion and placement,
    however busy any of them was, so none can starve another. The wait is skipped
    only after a full pass: more is probably due.
    """
    place = dispatch if dispatch is not None else Dispatcher()
    passes: tuple[tuple[str, Callable[[sessionmaker[Session]], int], int], ...] = (
        ("expiry", step, PASS_LIMIT),
        ("loss", lose if lose is not None else LossPass(), PASS_LIMIT),
        ("deadline", deadline, PASS_LIMIT),
        ("promotion", promote, PASS_LIMIT),
        ("dispatch", place, PLACE_LIMIT),
    )
    sign = SignOfLife(session_factory)
    while not stop.is_set():
        busy = False
        worked = True
        for name, work, full in passes:
            try:
                done = work(session_factory)
            except Exception:
                # A database outage must not end the process: the next pass retries.
                logger.exception("scheduler pass failed; retrying (%s)", name)
                done = 0
                worked = False
            if done >= full:
                busy = True
        sign.round_ended(worked=worked)
        if not busy:
            sign.wait(stop, interval)


def main() -> int:
    try:
        configure_logging("scheduler")
        interval = poll_seconds()
        lease = job_lease_seconds()
        retention = job_retention_days()
        checksums = checksum_mode()
        engine = create_engine(get_database_url())
        start_tracing("scheduler")
    except (ValueError, RuntimeError) as error:
        logger.error("scheduler not started: %s", str(error))  # our own fixed texts
        return 2
    stop = threading.Event()
    restore = install_stop_handlers(stop.set)
    try:
        verify_schema_is_current(engine)
        logger.info(
            "scheduler started: polling every %.2f s, job lease %d s, "
            "workflow checksums: %s",
            interval,
            lease,
            checksums,
        )
        session_factory = create_session_factory(engine)
        with job_retention(session_factory, stop, days=retention):
            run(session_factory, stop, interval=interval)
    except Exception as error:  # the top of the process: report, exit 1
        logger.error("scheduler stopped: %s", error, exc_info=error)
        return 1
    finally:
        restore()
        engine.dispose()
        stop_tracing()
    logger.info("scheduler stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
