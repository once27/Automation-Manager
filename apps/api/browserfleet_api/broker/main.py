"""Command-line entry point of the outbox publisher process.

``uv run --project apps/api python -m browserfleet_api.broker``. It reads PostgreSQL
and writes to RabbitMQ; it never connects to a worker or an API process. Several
copies may run. The broker may be down at the start or later: rows stay pending and
are published once it is back. It also deletes finished outbox rows once they are old
(``cleanup.py``).
"""

import asyncio
import logging
import sys

from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.broker.cleanup import outbox_retention_days, run_clean_up
from browserfleet_api.broker.config import (
    load_broker_settings,
    publisher_poll_seconds,
)
from browserfleet_api.broker.publisher import run_publisher
from browserfleet_api.broker.transport import AioPikaPublisher, Publisher
from browserfleet_api.db.config import get_database_url
from browserfleet_api.db.schema_version import verify_schema_is_current
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.process_signals import install_stop_handlers
from browserfleet_api.structured_logs import configure_logging
from browserfleet_api.tracing import start_tracing, stop_tracing

logger = logging.getLogger(__name__)


async def publish_and_clean_up(
    session_factory: sessionmaker[Session],
    publisher: Publisher,
    stop: asyncio.Event,
    *,
    interval: float,
    days: int | None,
) -> None:
    """Publish until ``stop`` is set, and delete finished rows beside it."""
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(
            run_publisher(session_factory, publisher, stop, interval=interval)
        )
        if days is not None:
            tasks.create_task(run_clean_up(session_factory, stop, days=days))


async def _serve() -> int:
    try:
        configure_logging("publisher")
        settings = load_broker_settings()
        interval = publisher_poll_seconds()
        days = outbox_retention_days()
        engine = create_engine(get_database_url())
        start_tracing("publisher")
    except (ValueError, RuntimeError) as error:  # BrokerConfigError is a ValueError
        logger.error("publisher not started: %s", str(error))  # our own fixed texts
        return 2
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    def request_stop() -> None:
        loop.call_soon_threadsafe(stop.set)

    restore = install_stop_handlers(request_stop)
    publisher = AioPikaPublisher(settings)
    try:
        await asyncio.to_thread(verify_schema_is_current, engine)
        logger.info("publisher started: polling every %.2f s", interval)
        if days is None:
            logger.info("finished outbox rows are kept forever")
        else:
            logger.info("finished outbox rows are kept for %d day(s)", days)
        await publish_and_clean_up(
            create_session_factory(engine),
            publisher,
            stop,
            interval=interval,
            days=days,
        )
    except Exception as error:  # the top of the process: report, exit 1
        logger.error("publisher stopped: %s", error, exc_info=error)
        return 1
    finally:
        restore()
        await publisher.close()
        engine.dispose()
        await asyncio.to_thread(stop_tracing)
    logger.info("publisher stopped")
    return 0


def main() -> int:
    return asyncio.run(_serve())


if __name__ == "__main__":
    sys.exit(main())
