"""Whether the database answers, for ``GET /ready``.

Anyone may ask and there is no rate limit (ADR-0021), so the check has a connection of
its own, one at most, and requests that come while it waits share its answer. It gives
up on a database that stays silent, also on a network that drops everything.
"""

import asyncio
import logging
from typing import Any

from sqlalchemy import Engine, event, text

from browserfleet_api.db.session import create_engine
from browserfleet_api.metrics.deadline import DeadlineConnection

# For connecting (libpq takes no less than 2 s) and for each operation.
_DATABASE_SECONDS = 2
# For the whole answer: under the 4 s that the container's health check waits.
_ANSWER_SECONDS = 3.0

logger = logging.getLogger(__name__)


def _connect(
    _dialect: object, _record: object, args: list[Any], params: dict[str, Any]
) -> DeadlineConnection:
    connection = DeadlineConnection.connect(*args, **params)
    connection.answer_seconds = _DATABASE_SECONDS
    return connection


class Readiness:
    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._engine: Engine | None = None  # made at the first check
        self._pending: asyncio.Task[bool] | None = None
        self._failing = False

    async def check(self) -> bool:
        pending = self._pending
        if pending is None or pending.done():
            pending = self._pending = asyncio.create_task(
                asyncio.to_thread(self._answers)
            )
        try:
            # Shielded: a request that gives up leaves the check to the others.
            return await asyncio.wait_for(asyncio.shield(pending), _ANSWER_SECONDS)
        except TimeoutError:
            return False

    def _answers(self) -> bool:
        try:
            if self._engine is None:
                self._engine = create_engine(
                    self._database_url,
                    engine_options={
                        "pool_size": 1,
                        "max_overflow": 0,
                        "pool_pre_ping": True,
                        "connect_args": {"connect_timeout": _DATABASE_SECONDS},
                    },
                )
                event.listen(self._engine, "do_connect", _connect)
            with self._engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except Exception:
            if not self._failing:  # said once per outage
                logger.warning(
                    "the database does not answer; /ready says so", exc_info=True
                )
            self._failing = True
            return False
        self._failing = False
        return True

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
