"""How long browsers took to start, as the workers measured it (ADR-0011).

A worker sends the time with the outcome of a run, and it is stored in the run's
``job_attempts.metrics``. It is a length of time, so the worker's clock being wrong
does not matter. Counted once for each run, at the event that ended it, since 00:00
UTC like the counters of ``history.py``.

Not in it: a browser that did not start, a run by a worker that does not send the time,
and a lost run, even if its worker reports later. That report comes after the lost run
was counted, so counting it would make two exporters disagree.
"""

import logging
from collections import Counter
from datetime import datetime, timedelta
from typing import Literal

from prometheus_client.core import HistogramMetricFamily, Metric
from sqlalchemy import text
from sqlalchemy.orm import Session

from browserfleet_api.metrics.day import DayTotals
from browserfleet_api.metrics.history import PREFIX, RUN_END_EVENTS, Histogram
from browserfleet_api.workers.protocol import MAX_BROWSER_LAUNCH_MS

LAUNCH_BUCKETS = (0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)

# The rows are found as in ``history.py``. The number came from a worker: the API lets
# only a possible one through, and what else is in the column is passed over here.
_LAUNCHES = text(
    """
    WITH measured AS (
        SELECT CASE WHEN jsonb_typeof(a.metrics -> 'browser_launch_ms') = 'number'
                    THEN trunc((a.metrics ->> 'browser_launch_ms')::numeric)
               END AS ms
        FROM outbox_events o
        CROSS JOIN LATERAL (
            SELECT x.attempt_id
            FROM job_events x
            WHERE x.tenant_id = (o.payload ->> 'tenant_id')::uuid
              AND x.job_id = o.aggregate_id
              AND x.event_type = o.event_type AND x.created_at >= o.created_at
            ORDER BY x.created_at
            LIMIT 1
        ) e
        JOIN job_attempts a
          ON a.tenant_id = (o.payload ->> 'tenant_id')::uuid AND a.id = e.attempt_id
        WHERE o.status IN ('pending', 'published', 'failed')
          AND o.created_at >= :start AND o.created_at < :stop
          AND o.aggregate_type = 'job'
          AND o.event_type = ANY(:ended)
          AND o.payload ->> 'error_code' IS DISTINCT FROM 'WORKER_LOST'
    )
    SELECT (SELECT count(*) FROM unnest(CAST(:bounds AS numeric[])) AS bound
            WHERE ms > bound) AS bucket,
           count(*), sum(ms)::bigint
    FROM measured
    WHERE ms BETWEEN 0 AND :longest
    GROUP BY bucket
    """
)

_Key = tuple[int, Literal["count", "ms"]]  # the first is the bucket


class BrowserLaunches(DayTotals[_Key]):
    subject = "the start times of browsers"
    logger = logging.getLogger(__name__)
    piece = timedelta(minutes=15)

    def query(self, session: Session, start: datetime, stop: datetime) -> Counter[_Key]:
        found: Counter[_Key] = Counter()
        for bucket, count, milliseconds in session.execute(
            _LAUNCHES,
            {
                "start": start,
                "stop": stop,
                "ended": list(RUN_END_EVENTS),
                "bounds": [round(bound * 1000) for bound in LAUNCH_BUCKETS],
                "longest": MAX_BROWSER_LAUNCH_MS,
            },
        ):
            found[bucket, "count"] = count
            found[bucket, "ms"] = milliseconds
        return found

    def metric(self, totals: Counter[_Key]) -> Metric:
        histogram = Histogram(LAUNCH_BUCKETS)
        for bucket in range(len(LAUNCH_BUCKETS) + 1):
            histogram.add(bucket, totals[bucket, "count"], totals[bucket, "ms"] * 1000)
        return HistogramMetricFamily(
            PREFIX + "browser_launch_duration_seconds",
            "How long the browser of each run took to start, measured by its worker.",
            buckets=histogram.buckets(),
            sum_value=histogram.seconds,
        )
