"""One series that is added up over the day so far, read on its own (ADR-0011).

Read apart from the job history, last and with a short limit: a slow query, or a
database login that may not read a column yet, costs only that series.

What is older than ``SETTLE`` is counted once and remembered; the rest at every
reading. Nothing is reported until the day so far is read: too low a number would look
like a restart.
"""

import logging
import time
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

from prometheus_client.core import Metric
from psycopg.errors import QueryCanceled
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.metrics.history import SETTLE, database_now

LIMIT_SECONDS = 1.0
# Less than this is not worth starting a query for.
_LEAST_SECONDS = 0.1
_SMALLEST_PIECE = timedelta(minutes=1)
# How long the series may be missing for lack of time before that is logged.
_REPORT_AFTER_SECONDS = 600.0


class DayTotals[Key](ABC):
    """The day so far. Used by one reading at a time (``MetricsApp`` sees to that)."""

    # What the series is about, for the log.
    subject: ClassVar[str]
    logger: ClassVar[logging.Logger]
    # How much of the day one query reads while catching up; halved when that is too
    # slow.
    piece: ClassVar[timedelta]

    def __init__(self, now: Callable[[Session], datetime] = database_now) -> None:
        self._now = now
        self._day: datetime | None = None
        self._settled: Counter[Key] = Counter()
        self._settled_until = datetime.min.replace(tzinfo=UTC)
        self._piece = self.piece
        self._missing_since: float | None = None
        self._failing = False

    @abstractmethod
    def query(self, session: Session, start: datetime, stop: datetime) -> Counter[Key]:
        """What was recorded from ``start`` to before ``stop``. Whole numbers only."""

    @abstractmethod
    def metric(self, totals: Counter[Key]) -> Metric: ...

    def read(
        self, session_factory: sessionmaker[Session], seconds: float
    ) -> list[Metric]:
        """The series, or nothing if it cannot be read in time. Never raises."""
        limit = min(LIMIT_SECONDS, seconds)
        try:
            totals = None
            if limit >= _LEAST_SECONDS:
                give_up_at = time.monotonic() + limit
                with session_factory() as session:
                    totals = self._count(session, give_up_at)
        except Exception as error:
            if not self._failing:  # said once per outage
                self.logger.warning(
                    "could not read %s; the other series are still reported",
                    self.subject,
                    exc_info=error,
                )
            self._failing = True
            return []
        if totals is None:
            self._report_if_long_missing()
            return []
        self._failing = False
        self._missing_since = None
        return [self.metric(totals)]

    def _report_if_long_missing(self) -> None:
        now = time.monotonic()
        if self._missing_since is None:
            self._missing_since = now
        elif (
            now - self._missing_since >= _REPORT_AFTER_SECONDS and not self._failing
        ):  # said once per outage
            self.logger.warning(
                "%s have been missing for %d minutes: their query, or those before "
                "it, are too slow; the other series are still reported",
                self.subject,
                (now - self._missing_since) // 60,
            )
            self._failing = True

    def _count(self, session: Session, give_up_at: float) -> Counter[Key] | None:
        """The day's totals, or ``None`` if the time ran out.

        The next reading goes on from what this one has settled.
        """
        now = self._now(session).astimezone(UTC)
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if day != self._day:
            self._day = day
            self._settled = Counter()
            self._settled_until = day
            self._piece = self.piece
        try:
            while self._settled_until < now - SETTLE:
                stop = min(self._settled_until + self._piece, now - SETTLE)
                piece = self._between(session, self._settled_until, stop, give_up_at)
                if piece is None:
                    return None
                self._settled += piece
                self._settled_until = stop
            # To the end of the day, not to ``now``: what was committed since counts.
            rest = self._between(
                session, self._settled_until, day + timedelta(days=1), give_up_at
            )
        except DBAPIError as error:
            if not isinstance(error.orig, QueryCanceled):
                raise
            # Too slow, or too little time was left. Smaller pieces do no harm then.
            self._piece = max(self._piece / 2, _SMALLEST_PIECE)
            return None
        return None if rest is None else self._settled + rest

    def _between(
        self, session: Session, start: datetime, stop: datetime, give_up_at: float
    ) -> Counter[Key] | None:
        left = give_up_at - time.monotonic()
        if left < _LEAST_SECONDS:
            return None
        timeout: Any = func.set_config(
            "statement_timeout", f"{int(left * 1000)}ms", True
        )
        session.execute(select(timeout))
        return self.query(session, start, stop)
