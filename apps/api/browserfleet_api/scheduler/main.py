"""Command-line entry point of the scheduler process.

``uv run --project apps/api python -m browserfleet_api.scheduler``. It talks to
PostgreSQL only: it never connects to a worker, an API process or the broker.
Several copies may run; every step is a row lock and a recheck.
"""

import logging
import os
import signal
import sys
import threading
from collections.abc import Callable
from contextlib import suppress
from types import FrameType

from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.db.config import get_database_url
from browserfleet_api.db.schema_version import verify_schema_is_current
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.jobs.leases import job_lease_seconds
from browserfleet_api.scheduler.expiry import PASS_LIMIT, expire_dispatches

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
) -> None:
    """Expire dispatches until ``stop`` is set, then return."""
    while not stop.is_set():
        try:
            expired = step(session_factory)
        except Exception:
            # A database outage must not end the process: the next pass retries.
            logger.exception("scheduler pass failed; retrying")
            expired = 0
        if expired >= PASS_LIMIT:
            continue  # more are probably due
        stop.wait(interval)


def _install_stop_handlers(stop: threading.Event) -> Callable[[], None]:
    """Stop on SIGTERM and Ctrl+C. As PID 1 in a container an unhandled SIGTERM is ignored."""

    def handle(signum: int, frame: FrameType | None) -> None:
        del signum, frame
        stop.set()

    numbers = [signal.SIGTERM, signal.SIGINT]
    if hasattr(signal, "SIGBREAK"):  # Windows: Ctrl+Break
        numbers.append(signal.SIGBREAK)
    previous = {number: signal.signal(number, handle) for number in numbers}

    def restore() -> None:
        for number, handler in previous.items():
            with suppress(TypeError, ValueError):
                signal.signal(number, signal.SIG_DFL if handler is None else handler)

    return restore


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    try:
        interval = poll_seconds()
        lease = job_lease_seconds()
        engine = create_engine(get_database_url())
    except (ValueError, RuntimeError) as error:
        logger.error("scheduler not started: %s", error)
        return 2
    stop = threading.Event()
    restore = _install_stop_handlers(stop)
    try:
        verify_schema_is_current(engine)
        logger.info(
            "scheduler started: polling every %.2f s, job lease %d s", interval, lease
        )
        run(create_session_factory(engine), stop, interval=interval)
    except Exception as error:  # noqa: BLE001  (the top of the process: report, exit 1)
        logger.error("scheduler stopped: %s", error)
        return 1
    finally:
        restore()
        engine.dispose()
    logger.info("scheduler stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
