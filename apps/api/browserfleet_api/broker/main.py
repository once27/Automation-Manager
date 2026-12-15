"""Command-line entry point of the outbox publisher process.

``uv run --project apps/api python -m browserfleet_api.broker``. It reads PostgreSQL
and writes to RabbitMQ; it never connects to a worker or an API process. Several
copies may run. The broker may be down at the start or later: rows stay pending and
are published once it is back.
"""

import asyncio
import logging
import sys

from browserfleet_api.broker.config import (
    load_broker_settings,
    publisher_poll_seconds,
)
from browserfleet_api.broker.publisher import run_publisher
from browserfleet_api.broker.transport import AioPikaPublisher
from browserfleet_api.db.config import get_database_url
from browserfleet_api.db.schema_version import verify_schema_is_current
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.process_signals import install_stop_handlers

logger = logging.getLogger(__name__)


async def _serve() -> int:
    try:
        settings = load_broker_settings()
        interval = publisher_poll_seconds()
        engine = create_engine(get_database_url())
    except (ValueError, RuntimeError) as error:  # BrokerConfigError is a ValueError
        logger.error("publisher not started: %s", error)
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
        await run_publisher(
            create_session_factory(engine), publisher, stop, interval=interval
        )
    except Exception as error:  # noqa: BLE001  (the top of the process: report, exit 1)
        logger.error("publisher stopped: %s", error)
        return 1
    finally:
        restore()
        await publisher.close()
        engine.dispose()
    logger.info("publisher stopped")
    return 0


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    return asyncio.run(_serve())


if __name__ == "__main__":
    sys.exit(main())
