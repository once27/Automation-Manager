"""The ASGI application of the exporter: who may read, and how often it reads.

The database is read off the event loop, by one reading at a time, whose result is
reused for ``max_age_seconds``: however often it is scraped, the database sees the
same load. A reading that fails, or has not come back within ``wait_seconds``, is
answered with ``browserfleet_metrics_collect_success 0`` and no other series, never
with old values.
"""

import asyncio
import hmac
import logging
import time
from collections.abc import Callable
from typing import Any

from prometheus_client import (
    CollectorRegistry,
    make_asgi_app,  # pyright: ignore[reportUnknownVariableType]
)
from prometheus_client.core import GaugeMetricFamily, Metric

logger = logging.getLogger(__name__)

MAX_AGE_SECONDS = 5.0
# Under Prometheus' default scrape timeout of 10 s.
WAIT_SECONDS = 8.0


def _success(value: int) -> Metric:
    return GaugeMetricFamily(
        "browserfleet_metrics_collect_success",
        "1 if the database was read for this answer, 0 if not.",
        value=value,
    )


class _Reading:
    def __init__(self, metrics: list[Metric]) -> None:
        self._metrics = metrics

    def collect(self) -> list[Metric]:
        return self._metrics


class MetricsApp:
    def __init__(
        self,
        collect: Callable[[], list[Metric]],
        *,
        token: bytes,
        max_age_seconds: float = MAX_AGE_SECONDS,
        wait_seconds: float = WAIT_SECONDS,
    ) -> None:
        self._collect = collect
        self._expected = b"Bearer " + token
        self._max_age = max_age_seconds
        self._wait = wait_seconds
        self._last: list[Metric] = []
        self._read_at: float | None = None
        self._pending: asyncio.Task[list[Metric]] | None = None
        self._failing = False

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        sent = dict(scope["headers"]).get(b"authorization", b"")
        if not hmac.compare_digest(sent, self._expected):
            await _refuse(send, 401, [(b"www-authenticate", b"Bearer")])
            return
        if scope["path"] != "/metrics":
            await _refuse(send, 404)
            return
        if scope["method"] != "GET":
            await _refuse(send, 405, [(b"allow", b"GET")])
            return
        registry = CollectorRegistry()
        registry.register(_Reading(await self._current()))
        await make_asgi_app(registry)(scope, receive, send)

    async def _current(self) -> list[Metric]:
        if (
            self._read_at is not None
            and time.monotonic() - self._read_at < self._max_age
        ):
            return self._last
        if self._pending is None:
            self._pending = asyncio.create_task(self._refresh())
        pending = self._pending  # the reading clears the attribute when it ends
        try:
            # Shielded: a scrape that gives up does not stop the reading, and no
            # second one is started while it is stuck.
            return await asyncio.wait_for(asyncio.shield(pending), self._wait)
        except TimeoutError:
            if pending.done():  # it answered just as the wait ran out
                return pending.result()
            if not self._failing:  # said once per outage
                logger.warning(
                    "the database has not answered within %g s; scrapes report "
                    "no values until it does",
                    self._wait,
                )
            self._failing = True
            return [_success(0)]

    async def _refresh(self) -> list[Metric]:
        try:
            self._last, error = await asyncio.to_thread(self._read)
            self._read_at = time.monotonic()
            # ``_failing`` is read and written on the event loop only. From the
            # reading's thread, its end could come between a waiter's steps.
            if error is not None and not self._failing:  # said once per outage
                logger.error(
                    "could not read the metrics; retrying at each scrape",
                    exc_info=error,
                )
            self._failing = error is not None
            return self._last
        finally:
            self._pending = None

    def _read(self) -> tuple[list[Metric], Exception | None]:
        """In a thread: the series to answer with, and what went wrong."""
        try:
            return [*self._collect(), _success(1)], None
        except Exception as error:  # noqa: BLE001  (reported by the caller)
            return [_success(0)], error


async def _refuse(
    send: Any, status: int, headers: list[tuple[bytes, bytes]] | None = None
) -> None:
    await send(
        {"type": "http.response.start", "status": status, "headers": headers or []}
    )
    await send({"type": "http.response.body", "body": b""})
