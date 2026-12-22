"""Counters and histograms of what happened to jobs, read from PostgreSQL (ADR-0011).

Every change of a job's state writes one ``outbox_events`` row, in its transaction.
The counters are the number of those rows since 00:00 UTC, so they start again at 0
each day, which Prometheus expects of a counter. The same rows always give the same
numbers: a restarted exporter goes on where it was, and two exporters agree.

What is older than ``SETTLE`` is counted once and remembered; the rest is counted at
every reading, because a transaction that began earlier may commit later. After a
start the day so far is read in pieces, over several readings if need be, and nothing
is reported until that is done: too low a number would look like a restart.

**Published outbox rows must be kept for at least 48 hours**, and a job's events too.

The queries read across all tenants, as ``collect.py`` does. They return counts and
sums only, by event, by an error code of our own and by bucket.
"""

import logging
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from prometheus_client.core import (
    CounterMetricFamily,
    GaugeMetricFamily,
    HistogramMetricFamily,
    Metric,
)
from psycopg.errors import QueryCanceled
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.jobs.categories import (
    KNOWN_ERROR_CODES,
    ErrorCategory,
    categorize,
)

logger = logging.getLogger(__name__)

PREFIX = "browserfleet_"

# How long a transaction may stay open and still be counted at once. One open for
# longer is missed until the exporter restarts.
SETTLE = timedelta(minutes=5)
# How much of the day one query reads while catching up; halved when that is too slow.
PIECE = timedelta(minutes=15)
_SMALLEST_PIECE = timedelta(minutes=1)
# The most time one reading spends here, over all its queries.
BUDGET_SECONDS = 3.0
# Less than this is not worth starting a query for.
_LEAST_SECONDS = 0.1
# A query cancelled after at least this long is too slow. After less, the reading was
# out of time: earlier queries or slow gauges had used it.
_FAIR_SECONDS = 0.9 * BUDGET_SECONDS
# How long the history may stay unready, for whatever reason, before that is logged.
_REPORT_AFTER_SECONDS = 600.0

RUN_BUCKETS = (1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800, 3600)
WAIT_BUCKETS = (0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1800, 3600)
OUTCOMES = ("succeeded", "failed", "cancelled", "lost")
CATEGORIES = tuple(category.value for category in ErrorCategory)
TRIGGERS = ("automatic", "manual")

# Where each event comes from: ``jobs/state_machine.py`` and ``create_queued_job``.
QUEUEING_EVENTS = (
    "job.queued",
    "job.rejected",
    "job.dispatch_expired",
    "job.retry_ready",
    "job.retry_requested",
)
RUN_END_EVENTS = (
    "job.completed",
    "job.failed",
    "job.timed_out",
    "job.cancelled",
    "job.retry_scheduled",
)
_COUNTED_EVENTS = (
    "job.queued",
    "job.retry_requested",
    "job.dispatched",
    *RUN_END_EVENTS,
)
_WORKER_LOST = "WORKER_LOST"

# The rows are found by ``ix_outbox_events_status_created``, which is why every status
# is listed. ``e`` is the job's own event of the same change: the outbox row has its
# transaction's time, the event the time it was written. A change that has no such
# event is still counted, without a time.
#
# The code in the outbox row comes first. A run that was declared lost has it there,
# and a late report may change the attempt's afterwards. A code we do not know was
# written by a worker: it is not returned.
#
# ``bucket`` is how many upper bounds the time is over, so that a bound includes its
# own value. It is null for what has no time: a job that never ran, or a run that was
# cancelled before its workflow began.
_CHANGES = text(
    """
    WITH changed AS (
        SELECT o.event_type, o.aggregate_id AS job_id, o.created_at,
               (o.payload ->> 'tenant_id')::uuid AS tenant_id,
               o.payload ->> 'error_code' AS code
        FROM outbox_events o
        WHERE o.status IN ('pending', 'published', 'failed')
          AND o.created_at >= :start AND o.created_at < :stop
          AND o.aggregate_type = 'job'
          AND o.event_type = ANY(:counted)
    ), timed AS (
        SELECT c.event_type,
               coalesce(c.code, a.error_code) AS code,
               -- greatest() passes over a null: without the test, no time would be 0
               CASE WHEN b.created_at IS NOT NULL
                     AND coalesce(c.code, a.error_code)
                         IS DISTINCT FROM 'CANCELLED_BEFORE_START'
                    THEN greatest(0, extract(epoch FROM e.created_at - b.created_at))
               END AS seconds
        FROM changed c
        LEFT JOIN LATERAL (
            SELECT x.created_at, x.attempt_id
            FROM job_events x
            WHERE x.tenant_id = c.tenant_id AND x.job_id = c.job_id
              AND x.event_type = c.event_type AND x.created_at >= c.created_at
              AND c.event_type = ANY(:timed)
            ORDER BY x.created_at
            LIMIT 1
        ) e ON true
        LEFT JOIN job_attempts a
          ON a.tenant_id = c.tenant_id AND a.id = e.attempt_id
         AND c.event_type <> 'job.dispatched'
        LEFT JOIN LATERAL (
            SELECT x.created_at
            FROM job_events x
            WHERE x.tenant_id = c.tenant_id AND x.job_id = c.job_id
              AND x.created_at < e.created_at
              AND CASE WHEN c.event_type = 'job.dispatched'
                       THEN x.event_type = ANY(:queueing)
                       ELSE x.event_type = 'job.started'
                            AND x.attempt_id = e.attempt_id
                  END
            ORDER BY x.created_at DESC
            LIMIT 1
        ) b ON true
    ), named AS (
        SELECT event_type, seconds,
               CASE WHEN code = ANY(:codes) THEN code END AS code,
               CASE WHEN seconds IS NOT NULL THEN (
                   SELECT count(*)
                   FROM unnest(CASE WHEN event_type = 'job.dispatched'
                                    THEN CAST(:waits AS double precision[])
                                    ELSE CAST(:runs AS double precision[])
                               END) AS bound
                   WHERE seconds::double precision > bound
               ) END AS bucket
        FROM timed
    )
    SELECT event_type, code, bucket, count(*),
           coalesce(sum(seconds * 1000000), 0)::bigint AS microseconds
    FROM named
    GROUP BY event_type, code, bucket
    """
)
_FIXED_PARAMETERS = {
    "counted": list(_COUNTED_EVENTS),
    "timed": ["job.dispatched", *RUN_END_EVENTS],
    "queueing": list(QUEUEING_EVENTS),
    "codes": list(KNOWN_ERROR_CODES),
    "waits": [float(bound) for bound in WAIT_BUCKETS],
    "runs": [float(bound) for bound in RUN_BUCKETS],
}

# Times are added up in whole microseconds, PostgreSQL's own resolution. Fractions added
# in another order differ in the last digit, and Prometheus takes a sum that is lower
# by even that for a restart and adds all of it again.
#
# event, known error code, bucket
_Key = tuple[str, str | None, int | None]


class _Totals:
    def __init__(self) -> None:
        self.counts: Counter[_Key] = Counter()
        self.microseconds: Counter[_Key] = Counter()

    def add(self, key: _Key, count: int, microseconds: int) -> None:
        self.counts[key] += count
        self.microseconds[key] += microseconds

    def __add__(self, other: "_Totals") -> "_Totals":
        both = _Totals()
        for part in (self, other):
            for key, count in part.counts.items():
                both.add(key, count, part.microseconds[key])
        return both


class _OutOfTimeError(Exception):
    """This reading's time is used up; the next one goes on from here."""


def _database_now(session: Session) -> datetime:
    now = session.scalar(select(func.now()))
    assert isinstance(now, datetime)
    return now


class JobHistory:
    """The day so far. Used by one reading at a time (``MetricsApp`` sees to that)."""

    def __init__(self, now: Callable[[Session], datetime] = _database_now) -> None:
        self._now = now
        self._day: datetime | None = None
        self._settled = _Totals()
        self._settled_until = datetime.min.replace(tzinfo=UTC)
        self._piece = PIECE
        # Where the piece began that was cancelled as the first query of a reading.
        self._cut_at: datetime | None = None
        self._unready_since: float | None = None
        self._failing = False

    def read(
        self, session_factory: sessionmaker[Session], seconds: float = BUDGET_SECONDS
    ) -> list[Metric]:
        """The series, or only ``metrics_history_ready 0``. Never raises.

        So a history that is slow, or that the database login may not read, does not
        take the gauges with it.
        """
        try:
            with session_factory() as session:
                totals = self._count(session, time.monotonic() + seconds)
        except _OutOfTimeError:
            self._report_if_long_unready()
            return [_ready(0)]
        except Exception as error:
            if not self._failing:  # said once per outage
                logger.error(
                    "could not read the job history; the gauges are still reported",
                    exc_info=error,
                )
            self._failing = True
            return [_ready(0)]
        self._failing = False
        self._unready_since = None
        return [*_metrics(totals), _ready(1)]

    def _report_if_long_unready(self) -> None:
        now = time.monotonic()
        if self._unready_since is None:
            self._unready_since = now
        elif (
            now - self._unready_since >= _REPORT_AFTER_SECONDS and not self._failing
        ):  # said once per outage
            logger.error(
                "the job history has not been ready for %d minutes: its queries, or "
                "those of the gauges, are too slow; the gauges are still reported",
                (now - self._unready_since) // 60,
            )
            self._failing = True

    def _count(self, session: Session, give_up_at: float) -> _Totals:
        now = self._now(session).astimezone(UTC)
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if day != self._day:
            self._day = day
            self._settled = _Totals()
            self._settled_until = day
        first = self._settled_until
        while self._settled_until < now - SETTLE:
            stop = min(self._settled_until + self._piece, now - SETTLE)
            fair = give_up_at - time.monotonic() >= _FAIR_SECONDS
            try:
                piece = _changes(session, self._settled_until, stop, give_up_at)
            except DBAPIError as error:
                if not isinstance(error.orig, QueryCanceled):
                    raise
                if not fair:
                    # The next reading begins with this piece. If that does not help
                    # either, there is never more time (slow gauges): too slow, then.
                    again = self._cut_at == self._settled_until
                    if self._settled_until == first:
                        self._cut_at = first
                    if not again:
                        raise _OutOfTimeError from error
                if self._piece <= _SMALLEST_PIECE:
                    raise
                self._piece /= 2
                self._cut_at = None
                raise _OutOfTimeError from error
            self._settled += piece
            self._settled_until = stop
        # To the end of the day, not to ``now``: what was committed since counts too.
        fair = give_up_at - time.monotonic() >= _FAIR_SECONDS
        try:
            rest = _changes(
                session, self._settled_until, day + timedelta(days=1), give_up_at
            )
        except DBAPIError as error:
            if fair or not isinstance(error.orig, QueryCanceled):
                raise
            raise _OutOfTimeError from error
        return self._settled + rest


def _changes(
    session: Session, start: datetime, stop: datetime, give_up_at: float
) -> _Totals:
    left = give_up_at - time.monotonic()
    if left < _LEAST_SECONDS:
        raise _OutOfTimeError
    session.execute(
        select(func.set_config("statement_timeout", f"{int(left * 1000)}ms", True))
    )
    totals = _Totals()
    for event, code, bucket, count, microseconds in session.execute(
        _CHANGES, {"start": start, "stop": stop, **_FIXED_PARAMETERS}
    ):
        totals.add((event, code, bucket), count, microseconds)
    return totals


def _ready(value: int) -> Metric:
    return GaugeMetricFamily(
        PREFIX + "metrics_history_ready",
        "1 if this answer has the counters and histograms of the day, 0 if not.",
        value=value,
    )


def _metrics(totals: _Totals) -> list[Metric]:
    events: Counter[str] = Counter()
    failed = Counter(dict.fromkeys(CATEGORIES, 0))
    for (event, code, _), count in totals.counts.items():
        events[event] += count
        if event == "job.timed_out":
            failed[ErrorCategory.TIMEOUT.value] += count
        elif event == "job.failed":
            failed[categorize(code).value] += count

    waits = _Histogram(WAIT_BUCKETS)
    runs = {outcome: _Histogram(RUN_BUCKETS) for outcome in OUTCOMES}
    for key, count in totals.counts.items():
        event, code, bucket = key
        if bucket is None:
            continue
        histogram = waits if event == "job.dispatched" else runs[_outcome(event, code)]
        histogram.add(bucket, count, totals.microseconds[key])

    failures = CounterMetricFamily(
        PREFIX + "jobs_failed",
        "Jobs that ended failed or timed out, by kind of failure.",
        labels=["category"],
    )
    for category in CATEGORIES:
        failures.add_metric([category], failed[category])
    retries = CounterMetricFamily(
        PREFIX + "job_retries",
        "Retries of a job that had failed, by who asked for them.",
        labels=["trigger"],
    )
    retries.add_metric(["automatic"], events["job.retry_scheduled"])
    retries.add_metric(["manual"], events["job.retry_requested"])
    duration = HistogramMetricFamily(
        PREFIX + "job_duration_seconds",
        "How long each run took, from the server's grant to the end recorded for it.",
        labels=["outcome"],
    )
    for outcome, histogram in runs.items():
        duration.add_metric([outcome], histogram.buckets(), histogram.seconds)
    return [
        _counter("jobs_submitted", "Jobs created.", events["job.queued"]),
        _counter("jobs_completed", "Jobs that succeeded.", events["job.completed"]),
        failures,
        _counter(
            "jobs_cancelled", "Jobs that were cancelled.", events["job.cancelled"]
        ),
        retries,
        duration,
        HistogramMetricFamily(
            PREFIX + "queue_wait_seconds",
            "How long a job had been queued each time it was given to a worker.",
            buckets=waits.buckets(),
            sum_value=waits.seconds,
        ),
    ]


def _outcome(event: str, code: str | None) -> str:
    if code == _WORKER_LOST:
        return "lost"
    return {"job.completed": "succeeded", "job.cancelled": "cancelled"}.get(
        event, "failed"
    )


def _counter(name: str, documentation: str, value: int) -> Metric:
    return CounterMetricFamily(PREFIX + name, documentation, value=value)


class _Histogram:
    def __init__(self, bounds: tuple[float, ...]) -> None:
        self._bounds = bounds
        self._counts = [0] * (len(bounds) + 1)
        self._microseconds = 0

    @property
    def seconds(self) -> float:
        return self._microseconds / 1_000_000

    def add(self, bucket: int, count: int, microseconds: int) -> None:
        self._counts[bucket] += count
        self._microseconds += microseconds

    def buckets(self) -> list[tuple[str, float]]:
        """Each bucket holds the ones before it, as Prometheus wants them."""
        names = [*(str(float(bound)) for bound in self._bounds), "+Inf"]
        total = 0
        found: list[tuple[str, float]] = []
        for name, count in zip(names, self._counts, strict=True):
            total += count
            found.append((name, total))
        return found
