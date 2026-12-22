"""The age of the oldest published outbox row, which shows whether they are cleaned up.

Read apart from the other gauges and with a short limit of its own: after a large
clean-up the query walks over the deleted rows until PostgreSQL has vacuumed them, and
that must not cost the answer its other series (ADR-0011).
"""

import logging

from prometheus_client.core import GaugeMetricFamily, Metric
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.db.models import OutboxEvent

logger = logging.getLogger(__name__)

LIMIT_SECONDS = 1.0
# Less than this is not worth starting a query for.
_LEAST_SECONDS = 0.1


class OutboxAge:
    """Used by one reading at a time (``MetricsApp`` sees to that)."""

    def __init__(self) -> None:
        self._failing = False

    def read(
        self, session_factory: sessionmaker[Session], seconds: float
    ) -> list[Metric]:
        """The gauge, or nothing if it cannot be read in time. Never raises."""
        limit = min(LIMIT_SECONDS, seconds)
        if limit < _LEAST_SECONDS:
            return []
        try:
            with session_factory() as session:
                session.execute(
                    select(
                        func.set_config(
                            "statement_timeout", f"{int(limit * 1000)}ms", True
                        )
                    )
                )
                age = session.scalar(
                    select(
                        func.extract(
                            "epoch", func.now() - func.min(OutboxEvent.created_at)
                        )
                    ).where(OutboxEvent.status == "published")
                )
        except Exception as error:
            if not self._failing:  # said once per outage
                logger.warning(
                    "could not read the age of the oldest published outbox row; the "
                    "other series are still reported",
                    exc_info=error,
                )
            self._failing = True
            return []
        self._failing = False
        return [
            GaugeMetricFamily(
                "browserfleet_outbox_oldest_published_seconds",
                "Time since the oldest published message still stored was created; 0 "
                "with none. Over the retention period if the clean-up is off or does "
                "not work, and for a while after messages were published late.",
                value=max(0.0, float(age or 0)),
            )
        ]
