"""How many bytes of artifacts were stored, by type, read from PostgreSQL (ADR-0011).

The sum of ``artifacts.size_bytes`` recorded since 00:00 UTC, so it starts again at 0
each day like the counters of ``history.py``. No retention period is under a day, so
the clean-up never deletes a row on the day it was made and the sum does not fall.

The query reads across all tenants and returns sums by type only.
"""

import logging
from collections import Counter
from datetime import datetime, timedelta

from prometheus_client.core import CounterMetricFamily, Metric
from sqlalchemy import text
from sqlalchemy.orm import Session

from browserfleet_api.metrics.day import DayTotals
from browserfleet_api.metrics.history import PREFIX

# The column is free text. What is not in this list is ``other``, and its text does not
# leave the database.
_KNOWN = ("screenshot", "log", "trace")
_OTHER = "other"
TYPES = (*_KNOWN, _OTHER)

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


class ArtifactBytes(DayTotals[str]):
    subject = "the bytes of stored artifacts"
    logger = logging.getLogger(__name__)
    piece = timedelta(hours=1)

    def query(self, session: Session, start: datetime, stop: datetime) -> Counter[str]:
        rows = session.execute(
            _STORED, {"start": start, "stop": stop, "known": list(_KNOWN)}
        )
        return Counter({kind: size for kind, size in rows})

    def metric(self, totals: Counter[str]) -> Metric:
        counter = CounterMetricFamily(
            PREFIX + "artifact_upload_bytes",
            "Bytes of the job files that were uploaded and recorded, by type.",
            labels=["type"],
        )
        for name in TYPES:
            counter.add_metric([name], totals[name])
        return counter
