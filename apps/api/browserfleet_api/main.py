"""FastAPI application entry point."""

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from functools import partial
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.orm import Session, sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException

from browserfleet_api import __version__
from browserfleet_api.api_keys.router import router as api_keys_router
from browserfleet_api.artifacts.retention import (
    CleanUpThread,
    default_retention_days,
    log_retention_default,
    trace_retention_days,
)
from browserfleet_api.artifacts.router import router as artifacts_router
from browserfleet_api.artifacts.storage import load_artifact_store
from browserfleet_api.audit.router import router as audit_router
from browserfleet_api.body_size import (
    BodySizeLimitMiddleware,
    max_request_body_bytes,
)
from browserfleet_api.broker.config import load_broker_settings
from browserfleet_api.broker.consumer import DeliveryRuntime
from browserfleet_api.broker.transport import aio_pika_consumer
from browserfleet_api.db.config import get_database_url
from browserfleet_api.db.schema_version import verify_schema_is_current
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.errors import (
    APIError,
    api_error_handler,
    http_exception_handler,
    unhandled_error_handler,
    validation_error_handler,
)
from browserfleet_api.jobs.leases import job_lease_seconds
from browserfleet_api.jobs.router import router as jobs_router
from browserfleet_api.liveness import record_alive, run_liveness
from browserfleet_api.login.config import load_login_settings
from browserfleet_api.login.provider import ProviderClient
from browserfleet_api.login.router import router as login_router
from browserfleet_api.login.sessions import LoginRuntime, delete_ended_sessions
from browserfleet_api.readiness import Readiness
from browserfleet_api.request_id import RequestIdMiddleware, configure_request_logging
from browserfleet_api.sessions.cleanup import SessionCleanUpThread
from browserfleet_api.sessions.keys import (
    KeyProvider,
    SessionKeyError,
    load_key_provider,
    unknown_key_ids,
    unopenable_key_ids,
)
from browserfleet_api.sessions.leases import count_saved_logins
from browserfleet_api.sessions.router import router as sessions_router
from browserfleet_api.tenant_settings_router import router as tenant_settings_router
from browserfleet_api.tracing import start_tracing, stop_tracing
from browserfleet_api.websocket_limit import limit_websocket_messages
from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.credentials_router import (
    router as worker_credentials_router,
)
from browserfleet_api.workers.job_artifacts import JobArtifacts
from browserfleet_api.workers.pools_router import router as worker_pools_router
from browserfleet_api.workers.router import router as workers_router
from browserfleet_api.workers.screenshots import ScreenshotChecks
from browserfleet_api.workers.service import expire_worker_leases
from browserfleet_api.workers.usage_history import run_round, run_usage_history
from browserfleet_api.workflow_checksums import checksum_mode
from browserfleet_api.workflows import router as workflows_router

_WORKER_LEASE_SWEEP_INTERVAL_SECONDS = 15
ARTIFACT_CLEAN_UP_INTERVAL_SECONDS = 300
_SESSION_CLEAN_UP_INTERVAL_SECONDS = 300

logger = logging.getLogger(__name__)

# On import, so before uvicorn accepts its first connection, however it was started.
limit_websocket_messages()


async def run_lease_sweep(
    sweep: Callable[[], object],
    *,
    interval_seconds: float,
    name: str = "worker lease sweep",
) -> None:
    """Expire stale worker leases, or do another ``name``, until cancelled."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await asyncio.to_thread(sweep)
        except Exception:
            # A failed pass must not end expiry for the life of the process.
            logger.exception("%s failed; retrying next interval", name)


def check_session_keys(
    session_factory: sessionmaker[Session], provider: KeyProvider
) -> None:
    """Refuse to start without the keys that stored data keys were wrapped with."""
    with session_factory() as session:
        missing = unknown_key_ids(session, provider)
        wrong = unopenable_key_ids(session, provider)
    if missing:
        # Key IDs are names, not secrets.
        raise SessionKeyError(
            "the session key file lacks keys that stored sessions need: "
            + ", ".join(missing)
        )
    if wrong:
        raise SessionKeyError(
            "the session key file has other keys than stored sessions were saved "
            "with, under the IDs: " + ", ".join(wrong)
        )


def warn_of_unusable_saved_logins(session_factory: sessionmaker[Session]) -> None:
    """Say so when no key file is named and there are saved logins that need one.

    It never stops the start.
    """
    try:
        with session_factory() as session:
            count = count_saved_logins(session)
    except Exception:
        logger.exception("could not check for saved logins")
        return
    if count:
        logger.warning(
            "saved logins cannot be used: BROWSERFLEET_SESSION_KEY_FILE is not set, "
            "and %d session(s) have a saved state",
            count,
        )


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
    """Own the database engine for the API process lifetime.

    Startup fails unless the database schema is at the bundled migration head,
    so the API never serves requests against a stale schema.
    """
    configure_request_logging()
    job_lease_seconds()  # a bad setting stops the start, not the first dispatch
    checksum_mode()
    default_retention_days()
    trace_retention_days()
    max_request_body_bytes()
    # A missing or unsafe broker setting stops the start (D17): a forgotten variable
    # must not give workers that never receive jobs. A broker that is merely down
    # does not: REST is served and delivery resumes when it is back (D16).
    broker_settings = load_broker_settings()
    # Half a login configuration too. The provider is asked at the first login only.
    login_settings = load_login_settings()
    # A key file that is named and cannot be used; without one, sessions are off.
    session_keys = load_key_provider()
    database_url = get_database_url()
    engine = create_engine(database_url)
    try:
        start_tracing("api")
        await asyncio.to_thread(verify_schema_is_current, engine)
        if session_keys is None:
            await asyncio.to_thread(
                warn_of_unusable_saved_logins, create_session_factory(engine)
            )
        else:
            await asyncio.to_thread(
                check_session_keys, create_session_factory(engine), session_keys
            )
    except BaseException:
        stop_tracing()
        engine.dispose()
        raise
    application.state.session_factory = create_session_factory(engine)
    application.state.readiness = Readiness(database_url)
    application.state.login = (
        None
        if login_settings is None
        else LoginRuntime(
            ProviderClient(login_settings),
            session_length=login_settings.session_length,
            session_idle=login_settings.session_idle,
        )
    )
    application.state.worker_connections = WorkerConnectionRegistry()
    application.state.artifact_store = load_artifact_store()
    application.state.session_keys = session_keys
    if session_keys is not None and application.state.artifact_store is None:
        logger.warning("persistent sessions are off: artifact storage is not set up")
    application.state.screenshot_checks = ScreenshotChecks()
    application.state.job_artifacts = JobArtifacts()
    delivery = DeliveryRuntime(
        connect=aio_pika_consumer(broker_settings),
        session_factory=application.state.session_factory,
        registry=application.state.worker_connections,
        store=lambda: application.state.artifact_store,
    )
    application.state.worker_bindings = delivery.bindings
    delivery.start()

    # The scheduler declares runs lost only while a process here says it is alive.
    liveness_task = asyncio.create_task(
        run_liveness(
            partial(record_alive, application.state.session_factory, uuid4())
        )
    )
    expiry_task = asyncio.create_task(
        run_lease_sweep(
            partial(expire_worker_leases, application.state.session_factory),
            interval_seconds=_WORKER_LEASE_SWEEP_INTERVAL_SECONDS,
        )
    )
    # Also when login is off: rows from a time when it was on.
    session_task = asyncio.create_task(
        run_lease_sweep(
            partial(
                delete_ended_sessions,
                application.state.session_factory,
                None if login_settings is None else login_settings.session_idle,
            ),
            interval_seconds=_SESSION_CLEAN_UP_INTERVAL_SECONDS,
            name="clean-up of login sessions",
        )
    )
    usage_history_task = asyncio.create_task(
        run_usage_history(partial(run_round, application.state.session_factory))
    )
    artifact_clean_up: CleanUpThread | None = None
    if application.state.artifact_store is not None:
        log_retention_default()
        artifact_clean_up = CleanUpThread(
            application.state.session_factory,
            application.state.artifact_store,
            interval_seconds=ARTIFACT_CLEAN_UP_INTERVAL_SECONDS,
        )
        artifact_clean_up.start()
    # Without keys too: it still expires sessions and deletes what was discarded.
    session_clean_up: SessionCleanUpThread | None = None
    if application.state.artifact_store is not None:
        session_clean_up = SessionCleanUpThread(
            application.state.session_factory,
            application.state.artifact_store,
            session_keys,
        )
        session_clean_up.start()
    try:
        yield
    finally:
        if artifact_clean_up is not None:
            artifact_clean_up.stop()
        if session_clean_up is not None:
            session_clean_up.stop()
        await delivery.stop()
        liveness_task.cancel()
        with suppress(asyncio.CancelledError):
            await liveness_task
        expiry_task.cancel()
        with suppress(asyncio.CancelledError):
            await expiry_task
        session_task.cancel()
        with suppress(asyncio.CancelledError):
            await session_task
        usage_history_task.cancel()
        with suppress(asyncio.CancelledError):
            await usage_history_task
        await application.state.screenshot_checks.close()
        await application.state.job_artifacts.close()
        engine.dispose()
        application.state.readiness.close()
        await asyncio.to_thread(stop_tracing)


app = FastAPI(
    title="BrowserFleet API",
    version=__version__,
    lifespan=lifespan,
    exception_handlers={
        APIError: api_error_handler,
        RequestValidationError: validation_error_handler,
        StarletteHTTPException: http_exception_handler,
        Exception: unhandled_error_handler,
    },
)

app.add_middleware(BodySizeLimitMiddleware)
# Added last, so it is outermost: a refused body is logged and gets its ID too.
app.add_middleware(RequestIdMiddleware)

app.include_router(workflows_router)
app.include_router(jobs_router)
app.include_router(artifacts_router)
app.include_router(workers_router)
app.include_router(worker_credentials_router)
app.include_router(worker_pools_router)
app.include_router(tenant_settings_router)
app.include_router(audit_router)
app.include_router(api_keys_router)
app.include_router(sessions_router)
app.include_router(login_router)


@app.get("/health", tags=["health"])
async def health() -> dict[str, str]:
    """Report that the API process is responding."""
    return {"status": "ok"}


@app.get("/ready", tags=["health"])
async def ready(request: Request) -> dict[str, str]:
    """Report whether the API can also reach its database. No key is needed."""
    if not await request.app.state.readiness.check():
        # One answer for every cause: this route is open to anybody.
        raise APIError(
            status_code=503, code="NOT_READY", message="The API is not ready."
        )
    return {"status": "ok"}
