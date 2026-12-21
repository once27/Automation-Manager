"""How busy this worker's host is, for the heartbeat.

psutil knows nothing of a container's limits: in a container it reports the whole
host (with Docker Desktop, its virtual machine).
"""

from __future__ import annotations

import logging
import time

import psutil

logger = logging.getLogger(__name__)

# psutil's CPU figure covers the time since the previous call, and means nothing over
# a very short one, such as when a ping follows a heartbeat.
MIN_INTERVAL_SECONDS = 1.0


class UsageReader:
    """Reads CPU and memory use without waiting for a measurement.

    Always call it from the same thread: psutil keeps the previous CPU reading per
    thread, and gives 0.0 to one that has none.
    """

    def __init__(self) -> None:
        self._usage: dict[str, float] = {}
        self._read_at: float | None = None  # None: no CPU interval to measure yet
        self._failing = False

    def read(self) -> dict[str, float]:
        """``cpu`` and ``memory`` in use, each 0 to 1, or nothing if not known.

        The first call only starts the CPU interval. Never raises.
        """
        now = time.monotonic()
        if self._read_at is not None and now - self._read_at < MIN_INTERVAL_SECONDS:
            return self._usage
        try:
            usage = {
                "cpu": round(psutil.cpu_percent(interval=None) / 100, 3),
                "memory": round(psutil.virtual_memory().percent / 100, 3),
            }
            if not all(0 <= value <= 1 for value in usage.values()):
                raise ValueError("a reading is outside 0 to 100 percent")
        except Exception:
            if not self._failing:
                logger.warning(
                    "could not read CPU and memory use; heartbeats go without it",
                    exc_info=True,
                )
            self._failing = True
            self._usage, self._read_at = {}, None
            return {}
        self._usage = {} if self._read_at is None else usage
        self._read_at = now
        self._failing = False
        return self._usage
