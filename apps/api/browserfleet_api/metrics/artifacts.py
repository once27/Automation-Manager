"""How many bytes of artifacts were stored, by type, read from PostgreSQL (ADR-0011).

The sum of ``artifacts.size_bytes`` recorded since 00:00 UTC, so it starts again at 0
each day like the counters of ``history.py``. No retention period is under a day, so
the clean-up never deletes a row on the day it was made and the sum does not fall.

Read apart from the job history, last and with a short limit of its own: a slow query,
or a database login that may not read the table yet, costs only this series.

What is older than ``SETTLE`` is counted once and remembered; the rest at every
reading. Nothing is reported until the day so far is read: too low a number would look
like a restart. The query reads across all tenants and returns sums by type only.
"""

import logging
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from prometheus_client.core import CounterMetricFamily, Metric
from psycopg.errors import QueryCanceled
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.metrics.history import PREFIX, SETTLE, database_now

logger = logging.getLogger(__name__)

# The column is free text. What is not in this list is ``other``, and its text does not
# leave the database.
_KNOWN = ("screenshot", "log", "trace")
_OTHER = "other"
TYPES = (*_KNOWN, _OTHER)

LIMIT_SECONDS = 1.0
# Less than this is not worth starting a query for.
_LEAST_SECONDS = 0.1
# How much of the day one query reads while catching up; halved when that is too slow.
PIECE = timedelta(hours=1)
_SMALLEST_PIECE = timedelta(minutes=1)
# How long the series may be missing for lack of time before that is logged.
_REPORT_AFTER_SECONDS = 600.0

_STORED = text(
    """
    SELECT CASE WHEN artifact_type = ANY(:known) THEN artifact_type ELSE 'other' END
               AS type,
           sum(size_bytes)::bigint AS bytes
    FROM artifacts
    WHERE created_at >= :start AND created_at < :stop
    GROUP BY 1
    """
)


class ArtifactBytes:
    """The day so far. Used by one reading at a time (``MetricsApp`` sees to that)."""

    def __init__(self, now: Callable[[Session], datetime] = database_now) -> None:
        self._now = now
        self._day: datetime | None = None
        self._settled: Counter[str] = Counter()
        self._settled_until = datetime.min.replace(tzinfo=UTC)
        self._piece = PIECE
        self._missing_since: float | None = None
        self._failing = False

    def read(
        self, session_factory: sessionmaker[Session], seconds: float
    ) -> list[Metric]:
        """The counter, or nothing if it cannot be read in time. Never raises."""
        limit = min(LIMIT_SECONDS, seconds)
        try:
            stored = None
            if limit >= _LEAST_SECONDS:
                give_up_at = time.monotonic() + limit
                with session_factory() as session:
                    stored = self._count(session, give_up_at)
        except Exception as error:
            if not self._failing:  # said once per outage
                logger.warning(
                    "could not read the bytes of stored artifacts; the other series "
                    "are still reported",
                    exc_info=error,
                )
            self._failing = True
            return []
        if stored is None:
            self._report_if_long_missing()
            return []
        self._failing = False
        self._missing_since = None
        counter = CounterMetricFamily(
            PREFIX + "artifact_upload_bytes",
            "Bytes of the job files that were uploaded and recorded, by type.",
            labels=["type"],
        )
        for name in TYPES:
            counter.add_metric([name], stored[name])
        return [counter]

    def _report_if_long_missing(self) -> None:
        now = time.monotonic()
        if self._missing_since is None:
            self._missing_since = now
        elif (
            now - self._missing_since >= _REPORT_AFTER_SECONDS and not self._failing
        ):  # said once per outage
            logger.warning(
                "the bytes of stored artifacts have been missing for %d minutes: "
                "their query, or those before it, are too slow; the other series "
                "are still reported",
                (now - self._missing_since) // 60,
            )
            self._failing = True

    def _count(self, session: Session, give_up_at: float) -> Counter[str] | None:
        """The day's bytes by type, or ``None`` if the time ran out.

        The next reading goes on from what this one has settled.
        """
        now = self._now(session).astimezone(UTC)
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if day != self._day:
            self._day = day
            self._settled = Counter()
            self._settled_until = day
            self._piece = PIECE
        try:
            while self._settled_until < now - SETTLE:
                stop = min(self._settled_until + self._piece, now - SETTLE)
                piece = _stored(session, self._settled_until, stop, give_up_at)
                if piece is None:
                    return None
                self._settled += piece
                self._settled_until = stop
            # To the end of the day, not to ``now``: what was committed since counts.
            rest = _stored(
                session, self._settled_until, day + timedelta(days=1), give_up_at
            )
        except DBAPIError as error:
            if not isinstance(error.orig, QueryCanceled):
                raise
            # Too slow, or too little time was left. Smaller pieces do no harm then.
            self._piece = max(self._piece / 2, _SMALLEST_PIECE)
            return None
        return None if rest is None else self._settled + rest


def _stored(
    session: Session, start: datetime, stop: datetime, give_up_at: float
) -> Counter[str] | None:
    left = give_up_at - time.monotonic()
    if left < _LEAST_SECONDS:
        return None
    session.execute(
        select(func.set_config("statement_timeout", f"{int(left * 1000)}ms", True))
    )
    rows = session.execute(
        _STORED, {"start": start, "stop": stop, "known": list(_KNOWN)}
    )
    return Counter({kind: size for kind, size in rows})
