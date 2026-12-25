"""Command-line entry point of the metrics exporter.

``uv run --directory apps/api python -m browserfleet_api.metrics``. It reads
PostgreSQL only, in read-only transactions, and serves ``GET /metrics``. One copy
per deployment: more would report the same totals again. It is not the API and
takes no API key.
"""

import asyncio
import logging
import socket
import sys
import threading
import time
from typing import Any

import uvicorn
from prometheus_client.core import Metric
from psycopg import Connection
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.db.config import get_database_url
from browserfleet_api.db.schema_version import verify_schema_is_current
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.metrics.app import MetricsApp
from browserfleet_api.metrics.artifacts import ArtifactBytes
from browserfleet_api.metrics.collect import collect
from browserfleet_api.metrics.config import MetricsSettings, load_metrics_settings
from browserfleet_api.metrics.deadline import DeadlineConnection
from browserfleet_api.metrics.history import BUDGET_SECONDS, JobHistory
from browserfleet_api.metrics.launches import BrowserLaunches
from browserfleet_api.metrics.outbox import OutboxAge
from browserfleet_api.process_signals import install_stop_handlers
from browserfleet_api.structured_logs import configure_logging

logger = logging.getLogger(__name__)

# How long one database operation may go unanswered. Over the statement timeout, so
# that a slow query is ended by the server, and under the time a scrape waits, so
# that a connection lost before a reading is replaced within that scrape.
ANSWER_SECONDS = 7.0
# How long the gauges and what is read after them may take together, under the time a
# scrape waits: slow gauges leave the others less, and never cost the scrape all.
READING_SECONDS = 7.0
# For TLS 1.2; TLS 1.3 has only such suites. Uvicorn's default offers only CBC.
TLS_CIPHERS = "ECDHE+AESGCM:ECDHE+CHACHA20"


def _restrict(connection: Connection, _record: object) -> None:
    """Read-only transactions, and no statement that runs on.

    SET rather than connection options, which would replace any in the URL.
    """
    autocommit = connection.autocommit
    connection.autocommit = True
    connection.execute("SET default_transaction_read_only = on")
    connection.execute("SET statement_timeout = '5s'")
    connection.autocommit = autocommit


def create_exporter_engine(
    database_url: str, *, answer_seconds: float = ANSWER_SECONDS
) -> Engine:
    engine = create_engine(
        database_url,
        engine_options={
            "pool_size": 1,  # one reading at a time
            "max_overflow": 0,
            "pool_pre_ping": True,  # a restarted database costs no failed scrape
            "connect_args": {"connect_timeout": 5},
        },
    )

    def connect(
        _dialect: object, _record: object, args: list[Any], params: dict[str, Any]
    ) -> DeadlineConnection:
        connection = DeadlineConnection.connect(*args, **params)
        connection.answer_seconds = answer_seconds
        return connection

    event.listen(engine, "do_connect", connect)
    event.listen(engine, "connect", _restrict)
    return engine


def read_metrics(
    session_factory: sessionmaker[Session],
    history: JobHistory,
    outbox_age: OutboxAge | None = None,
    artifact_bytes: ArtifactBytes | None = None,
    launches: BrowserLaunches | None = None,
) -> list[Metric]:
    """One reading of everything. Raises if the gauges cannot be read."""
    began = time.monotonic()
    gauges = collect(session_factory)
    left = READING_SECONDS - (time.monotonic() - began)
    counted = history.read(session_factory, min(BUDGET_SECONDS, left))
    left = READING_SECONDS - (time.monotonic() - began)
    age = (outbox_age or OutboxAge()).read(session_factory, left)
    left = READING_SECONDS - (time.monotonic() - began)
    stored = (artifact_bytes or ArtifactBytes()).read(session_factory, left)
    left = READING_SECONDS - (time.monotonic() - began)
    started = (launches or BrowserLaunches()).read(session_factory, left)
    return [*gauges, *counted, *age, *stored, *started]


def open_socket(host: str, port: int) -> socket.socket:
    """Bind here, because a port already taken must fail the start.

    Uvicorn's own bind sets SO_REUSEADDR, which on Windows succeeds on a port that
    another process holds.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    listener = socket.socket(family, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:  # rebind over connections still in TIME_WAIT
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
    except OSError:
        listener.close()
        raise
    return listener


def serve(
    app: MetricsApp,
    settings: MetricsSettings,
    listener: socket.socket,
    stop: threading.Event,
) -> None:
    """Serve on ``listener`` until ``stop`` is set or a stop signal arrives."""
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            interface="asgi3",
            lifespan="off",
            ws="none",
            access_log=False,
            server_header=False,
            log_config=None,
            ssl_certfile=settings.cert_file,
            ssl_keyfile=settings.key_file,
            ssl_ciphers=TLS_CIPHERS,
        )
    )

    async def run() -> None:
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        while not serving.done():
            if stop.is_set():
                server.should_exit = True
            await asyncio.sleep(0.1)
        await serving

    asyncio.run(run())


def main() -> int:
    try:
        configure_logging("metrics")
        settings = load_metrics_settings()
        engine = create_exporter_engine(get_database_url())
    except ValueError as error:
        logger.error("metrics exporter not started: %s", str(error))  # our own texts
        return 2
    stop = threading.Event()
    restore = install_stop_handlers(stop.set)
    try:
        verify_schema_is_current(engine)
        try:
            listener = open_socket(settings.host, settings.port)
        except OSError as error:
            logger.error(
                "metrics exporter not started: cannot listen on %s port %d: %s",
                settings.host,
                settings.port,
                error,
            )
            return 2
        factory = create_session_factory(engine)
        history, outbox_age, stored = JobHistory(), OutboxAge(), ArtifactBytes()
        launches = BrowserLaunches()
        app = MetricsApp(
            lambda: read_metrics(factory, history, outbox_age, stored, launches),
            token=settings.token,
        )
        logger.info(
            "metrics exporter listening on %s port %d (%s, token required)",
            settings.host,
            settings.port,
            "TLS" if settings.cert_file else "plain HTTP",
        )
        with listener:
            serve(app, settings, listener, stop)
    except Exception as error:  # the top of the process: report, exit 1
        logger.error("metrics exporter stopped: %s", error, exc_info=error)
        return 1
    finally:
        restore()
        engine.dispose()
    logger.info("metrics exporter stopped")
    return 0
