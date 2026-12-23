"""The scheduler's sign of life: when it last finished a round that worked.

The loop itself writes it, not a thread beside it, and only after a round in which no
step raised. So a scheduler that is stopped, stuck in a step or failing in one stops
writing, and the metrics exporter soon counts it as gone. Times are on the database
clock. Nothing in the scheduler reads these rows.
"""

import logging
import threading
import time
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import delete, func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.db.models import SchedulerInstance
from browserfleet_api.scheduler.dispatch import LOCK_TIMEOUT

logger = logging.getLogger(__name__)

BEAT_SECONDS = 5.0
# How long a sign counts. A full round places 100 jobs and may wait for locks, so this
# is longer than for an API process.
ALIVE_SECONDS = 60
# Rows of processes that are long gone.
_FORGET_AFTER = timedelta(days=1)


class SignOfLife:
    """Written by one scheduler process, about its own loop."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory
        self._instance_id = uuid4()
        self._worked = False
        self._next_write = 0.0  # on the monotonic clock
        self._failing = False

    def round_ended(self, *, worked: bool) -> None:
        """Record the round if every step worked, at most once per beat."""
        self._worked = worked
        if worked and time.monotonic() >= self._next_write:
            self._write()

    def wait(self, stop: threading.Event, seconds: float) -> None:
        """Wait for the next round, renewing the sign if the last one worked."""
        until = time.monotonic() + seconds
        left = seconds
        while not stop.wait(min(left, BEAT_SECONDS)):
            left = until - time.monotonic()
            if left <= 0:
                return
            if self._worked:
                self._write()

    def _write(self) -> None:
        """Never raises: placing jobs matters more than saying so."""
        try:
            with self._session_factory.begin() as session:
                # The loop waits here: a lock on this table must not hold up placement.
                session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
                session.execute(
                    insert(SchedulerInstance)
                    .values(instance_id=self._instance_id, last_pass_at=func.now())
                    .on_conflict_do_update(
                        index_elements=[SchedulerInstance.instance_id],
                        set_={"last_pass_at": func.now()},
                    )
                )
                session.execute(
                    delete(SchedulerInstance).where(
                        SchedulerInstance.last_pass_at < func.now() - _FORGET_AFTER
                    )
                )
        except Exception:
            if not self._failing:  # said once per outage
                logger.exception(
                    "could not record that the scheduler is alive; retrying"
                )
            self._failing = True
            return
        self._failing = False
        self._next_write = time.monotonic() + BEAT_SECONDS
