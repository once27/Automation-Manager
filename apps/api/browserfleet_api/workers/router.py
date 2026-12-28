"""Worker WebSocket connection and tenant-scoped control endpoints."""

import asyncio
import json
import logging
import time
from collections.abc import Callable, Generator, Sequence
from datetime import UTC, datetime
from functools import partial
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    model_validator,
)
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.websockets import WebSocket, WebSocketDisconnect

from browserfleet_api.api_keys.service import (
    CallerInactiveError,
    require_active_caller,
)
from browserfleet_api.artifacts.storage import ArtifactStore
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import record
from browserfleet_api.auth import (
    APIKeyPrincipal,
    Principal,
    invalid_api_key,
    require_access,
    require_api_key,
)
from browserfleet_api.db.models import Worker
from browserfleet_api.errors import APIError
from browserfleet_api.jobs.service import GrantDecision
from browserfleet_api.request_body import RequestBody
from browserfleet_api.scheduler.capacity import active_counts, count_active
from browserfleet_api.sessions.keys import KeyProvider
from browserfleet_api.sessions.snapshots import (
    NO_SESSION,
    GrantMaterial,
    check_upload,
    session_grant,
)
from browserfleet_api.structured_logs import (
    bind_log_context,
    current_log_context,
    start_log_context,
)
from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.disabling import disconnect_disabled_worker
from browserfleet_api.workers.job_artifacts import (
    JobArtifacts,
    steps_for,
)
from browserfleet_api.workers.placement import PlacementReason, read_placement
from browserfleet_api.workers.protocol import (
    FEATURE_ARTIFACT_CHECKSUM,
    FEATURE_JOB_CANCEL,
    FEATURE_JOB_LEASE,
    FEATURE_REPORT_ACK,
    FEATURE_SESSION_STATE,
    DrainingPayload,
    HeartbeatPayload,
    JobAcceptedPayload,
    JobArtifactsPayload,
    JobCancelledPayload,
    JobCompletedPayload,
    JobFailedPayload,
    JobLeaseRenewPayload,
    JobProgressPayload,
    JobRejectedPayload,
    JobReportAckPayload,
    JobStartedPayload,
    JobStepsPayload,
    MessageEnvelope,
    ProtocolValidationError,
    RegistrationPayload,
    WorkerRegisteredPayload,
    job_cancel_envelope,
    parse_worker_message,
    server_envelope,
)
from browserfleet_api.workers.provisioning import check_compatible, create_worker
from browserfleet_api.workers.screenshots import ScreenshotChecks
from browserfleet_api.workers.service import (
    HEARTBEAT_INTERVAL_SECONDS,
    WORKER_LEASE_DURATION_SECONDS,
    WorkerAuthenticationError,
    WorkerConnectionError,
    WorkerPrincipal,
    authenticate_worker,
    disconnect_worker,
    find_cancel_requests,
    find_lost_runs_held,
    mark_worker_draining,
    record_heartbeat,
    record_uploaded_screenshot,
    record_worker_job_accepted,
    record_worker_job_cancelled,
    record_worker_job_completed,
    record_worker_job_failed,
    record_worker_job_progress,
    record_worker_job_rejected,
    record_worker_job_started,
    record_worker_job_steps,
    register_worker,
    request_worker_drain,
    set_worker_enabled,
)
from browserfleet_api.workers.usage_history import (
    BUCKET_SECONDS,
    WINDOW_SECONDS,
    read_usage_history,
)

# At DEBUG the WebSocket library writes every frame it sends, and a grant holds the
# keys of a session's state. ``--log-level debug`` must not print them.
logging.getLogger("uvicorn.error").addFilter(
    lambda entry: entry.levelno > logging.DEBUG
)

# A healthy worker heartbeats well inside its lease, so a socket that stays
# silent for a whole lease is dead.
WORKER_IDLE_TIMEOUT_SECONDS: float = WORKER_LEASE_DURATION_SECONDS
# Job messages do not check the worker, its credential or its tenant, so a socket
# that sends only those must still end: each one has this long after its last
# accepted registration or heartbeat. Time spent applying a report that changes
# a job is not counted: heartbeats queue behind it.
WORKER_HEARTBEAT_LIMIT_SECONDS: float = WORKER_LEASE_DURATION_SECONDS
# For an answer that is not sent by the socket's own handler.
_ANSWER_TIMEOUT_SECONDS = 10.0
# Stored on the attempt of a granted run that could not be given its session.
SESSION_NOT_GIVEN = "The server could not give the run its browser session."

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/workers", tags=["workers"])
WorkerReader = Annotated[Principal, Depends(require_access("worker:read"))]
WorkerWriter = Annotated[Principal, Depends(require_access("worker:write"))]
# Separate from worker:write: a new worker can be sent the tenant's job inputs. Keys
# only: these routes hand out or end a secret, and there are no rules yet for people.
WorkerProvisioner = Annotated[
    APIKeyPrincipal, Depends(require_api_key("worker:provision"))
]


class WorkerResponse(BaseModel):
    """Safe, tenant-scoped worker metadata returned to operators."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    platform: str
    environment: str
    pool_id: UUID | None
    region: str | None
    status: str
    capabilities: dict[str, Any]
    resource_capacity: dict[str, Any]
    resource_usage: dict[str, Any]
    max_concurrency: int
    active_jobs: int
    worker_version: str | None
    protocol_version: str | None
    last_heartbeat_at: datetime | None
    lease_expires_at: datetime | None

    @field_serializer("last_heartbeat_at", "lease_expires_at", when_used="json")
    def serialize_timestamp(self, value: datetime | None) -> str | None:
        return (
            None
            if value is None
            else value.astimezone(UTC).isoformat().replace("+00:00", "Z")
        )


class PlacementResponse(BaseModel):
    """Whether the worker can be given a job now; ``reason`` is null if it can."""

    can_take_jobs: bool
    reason: PlacementReason | None
    job_limit: int


class WorkerDetailResponse(WorkerResponse):
    """One worker, with what only its own page asks for."""

    placement: PlacementResponse


class UsageBucketResponse(BaseModel):
    """Ten minutes of a worker. The shares are 0 to 1, null if not reported."""

    from_: datetime = Field(serialization_alias="from")
    cpu_avg: float | None
    cpu_max: float | None
    memory_avg: float | None
    memory_max: float | None
    active_jobs_max: int

    @field_serializer("from_", when_used="json")
    def serialize_from(self, value: datetime) -> str:
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class UsageHistoryResponse(BaseModel):
    """The last 24 hours, oldest first. Stretches without a report are left out."""

    as_of: datetime
    window_seconds: int
    bucket_seconds: int
    items: list[UsageBucketResponse]

    @field_serializer("as_of", when_used="json")
    def serialize_as_of(self, value: datetime) -> str:
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class WorkerRegistrationRequest(RequestBody):
    """A new worker identity. The tenant always comes from the API key."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    worker_name: str = Field(min_length=1, max_length=120)
    platform: Literal["linux", "windows"]
    environment: Literal["docker", "linux_headed", "windows_native"]
    hostname: str | None = Field(default=None, min_length=1, max_length=255)
    max_concurrency: int = Field(ge=1, le=2_147_483_647)

    @model_validator(mode="after")
    def environment_matches_platform(self) -> Self:
        check_compatible(self.platform, self.environment)
        return self


class WorkerRegistrationResponse(BaseModel):
    """The new worker and its credential, which cannot be read again."""

    worker: WorkerResponse
    credential: str


class WorkerListResponse(BaseModel):
    """One page of the tenant's workers."""

    items: list[WorkerResponse]
    limit: int
    offset: int


def _session(request: Request) -> Generator[Session, None, None]:
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        yield session


def connection_registry(application: Any) -> WorkerConnectionRegistry:
    registry = getattr(application.state, "worker_connections", None)
    if registry is None:
        registry = WorkerConnectionRegistry()
        application.state.worker_connections = registry
    return registry


def _bindings_changed(application: Any) -> None:
    """Tell the broker consumer to bind or unbind. Absent when there is no broker."""
    bindings = getattr(application.state, "worker_bindings", None)
    if bindings is not None:
        bindings.changed()


def _screenshot_checks(application: Any) -> ScreenshotChecks:
    checks = getattr(application.state, "screenshot_checks", None)
    if checks is None:
        checks = ScreenshotChecks()
        application.state.screenshot_checks = checks
    return checks


def _check_screenshot(
    checks: ScreenshotChecks,
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    store: ArtifactStore | None,
    payload: JobCompletedPayload | JobFailedPayload,
    *,
    declares_checksums: bool,
) -> None:
    """Have an applied report's screenshot recorded, without waiting for it."""
    if store is None or not payload.artifact_ids:
        return
    # Only the identifiers: a result can be large, and a check can wait long.
    job_id, dispatch_id, lease_id = (
        payload.job_id,
        payload.dispatch_id,
        payload.lease_id,
    )
    artifact_ids = tuple(payload.artifact_ids)
    checksums = payload.artifact_checksums
    checks.start(
        lambda stopping: record_uploaded_screenshot(
            session_factory,
            principal,
            store,
            job_id=job_id,
            dispatch_id=dispatch_id,
            lease_id=lease_id,
            artifact_ids=artifact_ids,
            checksums=checksums,
            declares_checksums=declares_checksums,
            stopping=stopping,
        ),
        job_id=job_id,
    )


def _after_completed(
    checks: ScreenshotChecks,
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    store: ArtifactStore | None,
    session_keys: KeyProvider | None,
    payload: JobCompletedPayload,
    *,
    declares_checksums: bool,
) -> None:
    """What follows an applied success, beside the socket."""
    _check_screenshot(
        checks,
        session_factory,
        principal,
        store,
        payload,
        declares_checksums=declares_checksums,
    )
    state = payload.session_state
    if store is None or session_keys is None or state is None or not state.saved:
        return
    # What fails or is not reached here, the session clean-up does.
    tenant_id, job_id = principal.tenant_id, payload.job_id
    checks.start(
        lambda stopping: check_upload(
            session_factory,
            store,
            session_keys,
            tenant_id=tenant_id,
            job_id=job_id,
            stopping=stopping,
        ),
        job_id=job_id,
    )


def _job_artifacts(application: Any) -> JobArtifacts:
    artifacts = getattr(application.state, "job_artifacts", None)
    if artifacts is None:
        artifacts = JobArtifacts()
        application.state.job_artifacts = artifacts
    return artifacts


def _worker_credential(websocket: WebSocket) -> str | None:
    authorization = websocket.headers.get("authorization")
    if authorization is None:
        return None
    scheme, _, credential = authorization.partition(" ")
    if scheme.casefold() != "worker" or not credential:
        return None
    return credential


def _to_json(envelope: MessageEnvelope) -> str:
    return json.dumps(envelope.model_dump(mode="json"), separators=(",", ":"))


async def _send_registered(
    websocket: WebSocket, *, worker_id: UUID, connection_id: UUID
) -> None:
    payload = WorkerRegisteredPayload(
        worker_id=worker_id,
        connection_id=connection_id,
        heartbeat_interval_seconds=HEARTBEAT_INTERVAL_SECONDS,
        lease_duration_seconds=WORKER_LEASE_DURATION_SECONDS,
        protocol_version="v1",
    )
    await websocket.send_text(
        _to_json(
            server_envelope(
                message_type="worker.registered", worker_id=worker_id, payload=payload
            )
        )
    )


async def _send_text(websocket: WebSocket, text: str) -> None:
    """Send, treating a socket that is already closing as a disconnect."""
    try:
        await websocket.send_text(text)
    except RuntimeError as error:
        raise WebSocketDisconnect(code=status.WS_1006_ABNORMAL_CLOSURE) from error


async def _send_lease_answer(
    websocket: WebSocket,
    worker_id: UUID,
    payload: JobAcceptedPayload,
    decision: GrantDecision,
    material: GrantMaterial = NO_SESSION,
) -> None:
    """``material`` is what a granted persistent run is given. It holds keys: the
    message is never logged or stored."""
    granted = decision.granted and material.run
    await _send_text(
        websocket,
        _to_json(
            server_envelope(
                message_type="job.lease.renew",
                worker_id=worker_id,
                payload=JobLeaseRenewPayload(
                    job_id=payload.job_id,
                    dispatch_id=payload.dispatch_id,
                    lease_id=payload.lease_id,
                    granted=granted,
                    lease_expires_at=decision.lease_expires_at if granted else None,
                    session=material.grant if granted else None,
                ),
                correlation_id=payload.job_id,
            )
        ),
    )


async def _send_report_ack(
    websocket: WebSocket, worker_id: UUID, message_id: UUID, job_id: UUID
) -> None:
    await _send_text(
        websocket,
        _to_json(
            server_envelope(
                message_type="job.report.ack",
                worker_id=worker_id,
                payload=JobReportAckPayload(message_id=message_id, job_id=job_id),
                correlation_id=job_id,
            )
        ),
    )


async def _send_drain(websocket: WebSocket, worker_id: UUID) -> None:
    await websocket.send_text(
        _to_json(
            server_envelope(message_type="worker.drain", worker_id=worker_id, payload={})
        )
    )


async def _send_cancels(
    websocket: WebSocket,
    session_factory: sessionmaker[Session],
    principal: WorkerPrincipal,
    *,
    lease_ids: Sequence[UUID] = (),
    execution_ids: Sequence[UUID] = (),
) -> None:
    """Ask again for each listed run that should stop.

    A cancel may not have reached the worker, and a run may have been declared
    lost while it was away.
    """
    if not lease_ids and not execution_ids:
        return
    for find in (find_cancel_requests, find_lost_runs_held):
        for payload in await run_in_threadpool(
            find,
            session_factory,
            principal,
            lease_ids=lease_ids,
            execution_ids=execution_ids,
        ):
            await _send_text(
                websocket, _to_json(job_cancel_envelope(principal.worker_id, payload))
            )


async def _next_message(
    websocket: WebSocket, closing: asyncio.Event, limit: float | None = None
) -> str | None:
    """Return the next message, or None when the server should close the socket."""
    receive = asyncio.ensure_future(websocket.receive_text())
    signal = asyncio.ensure_future(closing.wait())
    try:
        done, _ = await asyncio.wait(
            {receive, signal},
            timeout=(
                WORKER_IDLE_TIMEOUT_SECONDS
                if limit is None
                else max(0.0, min(WORKER_IDLE_TIMEOUT_SECONDS, limit))
            ),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if signal in done or receive not in done:
            return None
        return receive.result()
    finally:
        receive.cancel()
        signal.cancel()


async def _apply_report(
    record: Callable[..., bool],
    *args: object,
    then: Callable[[], None] = lambda: None,
) -> float:
    """Run one job report; return how much to extend the heartbeat limit by.

    The time taken if it changed a job, which each dispatch allows only a few
    times, so a worker cannot use reports to put the limit off for ever.
    ``then`` follows a report that changed a job, and is not waited for.
    """
    started = time.monotonic()
    if not await run_in_threadpool(record, *args):
        return 0.0
    then()
    return time.monotonic() - started


def _run_ids(payload: object) -> dict[str, UUID]:
    """The run a message is about, as the worker names it, for the log."""
    found: dict[str, UUID] = {}
    for name in ("job_id", "dispatch_id", "execution_id"):
        value = getattr(payload, name, None)
        if isinstance(value, UUID):
            found[name] = value
    return found


async def _close(websocket: WebSocket, worker_id: UUID, reason: str) -> None:
    """Close an accepted socket, and log why. ``reason`` never holds worker text."""
    logger.warning("closing the socket of worker %s: %s", worker_id, reason)
    await websocket.close(code=status.WS_1008_POLICY_VIOLATION)


@router.websocket("/connect")
async def connect_worker(websocket: WebSocket) -> None:
    """Authenticate a provisioned worker and process registration and heartbeats."""
    credential = _worker_credential(websocket)
    if credential is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    session_factory = websocket.app.state.session_factory
    artifact_store = getattr(websocket.app.state, "artifact_store", None)
    screenshots = _screenshot_checks(websocket.app)
    try:
        principal = await run_in_threadpool(
            authenticate_worker, session_factory, credential
        )
    except WorkerAuthenticationError:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    log_ids: dict[str, UUID] = {
        "tenant_id": principal.tenant_id,
        "worker_id": principal.worker_id,
    }
    start_log_context(**log_ids)
    failed_ids: dict[str, object] | None = None
    connection_id: UUID | None = None
    registry = connection_registry(websocket.app)
    closing = asyncio.Event()
    try:
        first_message = await _next_message(websocket, closing)
        if first_message is None:
            await _close(websocket, principal.worker_id, "no registration in time")
            return
        first_envelope, first_payload = parse_worker_message(first_message)
        if (
            first_envelope.message_type != "worker.register"
            or not isinstance(first_payload, RegistrationPayload)
            or (
                first_envelope.worker_id is not None
                and first_envelope.worker_id != principal.worker_id
            )
        ):
            raise ProtocolValidationError("registration is required before heartbeats")
        # Read from this connection's own registration: an older worker that
        # reconnects must not be sent a message type it stops on.
        features = frozenset(first_payload.features)
        if FEATURE_JOB_LEASE not in features:
            logger.warning(
                "worker %s does not support job leases and will be given no jobs",
                principal.worker_id,
            )
        if artifact_store is not None and FEATURE_ARTIFACT_CHECKSUM not in features:
            logger.warning(
                "worker %s does not declare the checksum of a screenshot; "
                "its screenshots are recorded unchecked",
                principal.worker_id,
            )
        registered = await run_in_threadpool(
            register_worker, session_factory, principal, first_payload
        )
        connection_id = registered.connection_id
        log_ids["connection_id"] = connection_id
        start_log_context(**log_ids)
        logger.info(
            "worker %s connected", principal.worker_id, extra={"event": "worker.connected"}
        )
        heartbeat_due = time.monotonic() + WORKER_HEARTBEAT_LIMIT_SECONDS
        await _send_registered(
            websocket, worker_id=registered.worker_id, connection_id=connection_id
        )
        await registry.register(
            worker_id=principal.worker_id,
            connection_id=connection_id,
            credential_id=principal.credential_id,
            send=lambda message: websocket.send_text(message),
            disconnect=closing.set,
        )
        _bindings_changed(websocket.app)
        if registered.status == "DRAINING":
            await _send_drain(websocket, principal.worker_id)
        if FEATURE_JOB_CANCEL in features:
            await _send_cancels(
                websocket,
                session_factory,
                principal,
                execution_ids=first_payload.active_execution_ids,
            )

        bad_usage_logged = False
        while True:
            # A new one each time: a screenshot check keeps that of its own message.
            start_log_context(**log_ids)
            message = await _next_message(
                websocket, closing, heartbeat_due - time.monotonic()
            )
            if message is None:
                await _close(
                    websocket,
                    principal.worker_id,
                    # The worker was disabled, its credential ended, or a message
                    # could not be sent to it.
                    "this server ended the connection"
                    if closing.is_set()
                    else "no heartbeat in time",
                )
                return
            envelope, payload = parse_worker_message(message)
            if envelope.worker_id != principal.worker_id:
                raise ProtocolValidationError("worker identity does not match connection")
            bind_log_context(**_run_ids(payload))
            if envelope.message_type == "worker.heartbeat" and isinstance(
                payload, HeartbeatPayload
            ):
                usage_readable = await run_in_threadpool(
                    record_heartbeat,
                    session_factory,
                    principal,
                    connection_id,
                    payload,
                )
                if not usage_readable and not bad_usage_logged:
                    bad_usage_logged = True  # once for a connection
                    logger.warning(
                        "ignoring a CPU or memory reading from worker %s that is not "
                        "a number from 0 to 1",
                        principal.worker_id,
                    )
                heartbeat_due = time.monotonic() + WORKER_HEARTBEAT_LIMIT_SECONDS
                if FEATURE_JOB_CANCEL in features:
                    await _send_cancels(
                        websocket,
                        session_factory,
                        principal,
                        lease_ids=payload.active_lease_ids,
                    )
            elif envelope.message_type == "worker.draining" and isinstance(
                payload, DrainingPayload
            ):
                await run_in_threadpool(
                    mark_worker_draining,
                    session_factory,
                    principal,
                    connection_id,
                )
            elif envelope.message_type == "job.accepted" and isinstance(
                payload, JobAcceptedPayload
            ):
                applying = time.monotonic()
                decision = await run_in_threadpool(
                    record_worker_job_accepted, session_factory, principal, payload
                )
                if decision.changed:
                    heartbeat_due += time.monotonic() - applying
                if FEATURE_JOB_LEASE in features:
                    material = NO_SESSION
                    if decision.granted and FEATURE_SESSION_STATE in features:
                        material = await run_in_threadpool(
                            session_grant,
                            session_factory,
                            artifact_store,
                            getattr(websocket.app.state, "session_keys", None),
                            tenant_id=principal.tenant_id,
                            worker_id=principal.worker_id,
                            job_id=payload.job_id,
                            dispatch_id=payload.dispatch_id,
                            lease_id=payload.lease_id,
                        )
                    if not material.run:
                        # The grant made the run RUNNING: put it back, or it would
                        # end as a run that was lost.
                        heartbeat_due += await _apply_report(
                            record_worker_job_rejected,
                            session_factory,
                            principal,
                            JobRejectedPayload(
                                job_id=payload.job_id,
                                dispatch_id=payload.dispatch_id,
                                lease_id=payload.lease_id,
                                reason=SESSION_NOT_GIVEN,
                            ),
                        )
                    await _send_lease_answer(
                        websocket, principal.worker_id, payload, decision, material
                    )
            elif envelope.message_type == "job.rejected" and isinstance(
                payload, JobRejectedPayload
            ):
                heartbeat_due += await _apply_report(
                    record_worker_job_rejected,
                    session_factory,
                    principal,
                    payload,
                )
                if FEATURE_REPORT_ACK in features:
                    await _send_report_ack(
                        websocket, principal.worker_id, envelope.message_id, payload.job_id
                    )
            elif envelope.message_type == "job.progress" and isinstance(
                payload, JobProgressPayload
            ):
                await run_in_threadpool(
                    record_worker_job_progress,
                    session_factory,
                    principal,
                    payload,
                )
            elif isinstance(payload, JobStepsPayload):
                await run_in_threadpool(
                    record_worker_job_steps, session_factory, principal, payload
                )
            elif envelope.message_type == "job.started" and isinstance(
                payload, JobStartedPayload
            ):
                heartbeat_due += await _apply_report(
                    record_worker_job_started,
                    session_factory,
                    principal,
                    payload,
                )
            elif envelope.message_type == "job.completed" and isinstance(
                payload, JobCompletedPayload
            ):
                heartbeat_due += await _apply_report(
                    record_worker_job_completed,
                    session_factory,
                    principal,
                    payload,
                    then=partial(
                        _after_completed,
                        screenshots,
                        session_factory,
                        principal,
                        artifact_store,
                        getattr(websocket.app.state, "session_keys", None),
                        payload,
                        declares_checksums=FEATURE_ARTIFACT_CHECKSUM in features,
                    ),
                )
                if FEATURE_REPORT_ACK in features:
                    await _send_report_ack(
                        websocket, principal.worker_id, envelope.message_id, payload.job_id
                    )
            elif envelope.message_type == "job.failed" and isinstance(
                payload, JobFailedPayload
            ):
                heartbeat_due += await _apply_report(
                    record_worker_job_failed,
                    session_factory,
                    principal,
                    payload,
                    then=partial(
                        _check_screenshot,
                        screenshots,
                        session_factory,
                        principal,
                        artifact_store,
                        payload,
                        declares_checksums=FEATURE_ARTIFACT_CHECKSUM in features,
                    ),
                )
                if FEATURE_REPORT_ACK in features:
                    await _send_report_ack(
                        websocket, principal.worker_id, envelope.message_id, payload.job_id
                    )
            elif envelope.message_type == "job.cancelled" and isinstance(
                payload, JobCancelledPayload
            ):
                heartbeat_due += await _apply_report(
                    record_worker_job_cancelled,
                    session_factory,
                    principal,
                    payload,
                )
                if FEATURE_REPORT_ACK in features:
                    await _send_report_ack(
                        websocket, principal.worker_id, envelope.message_id, payload.job_id
                    )
            elif isinstance(payload, JobArtifactsPayload):
                # Answered on this connection, whenever that is.
                current = connection_id
                _job_artifacts(websocket.app).start(
                    steps_for(
                        envelope.message_type,
                        session_factory,
                        principal,
                        artifact_store,
                        envelope.message_id,
                        payload,
                    ),
                    lambda answer, connection=current: registry.send_if_current(
                        principal.worker_id,
                        connection,
                        _to_json(answer),
                        timeout=_ANSWER_TIMEOUT_SECONDS,
                    ),
                    worker_id=principal.worker_id,
                    job_id=payload.job_id,
                )
            else:
                raise ProtocolValidationError("unhandled or invalid message type")
            # Checked after every message: a flood never lets the receive time out.
            if time.monotonic() >= heartbeat_due:
                await _close(websocket, principal.worker_id, "no heartbeat in time")
                return
    except (
        ProtocolValidationError,
        WorkerAuthenticationError,
        WorkerConnectionError,
    ) as error:
        # Fixed texts, or none. Not the cause, which quotes the message.
        reason = str(error) or type(error).__name__
        await _close(websocket, principal.worker_id, reason)
    except WebSocketDisconnect:
        pass
    except BaseException:
        failed_ids = current_log_context()
        raise
    finally:
        start_log_context(**log_ids)
        try:
            if connection_id is not None:
                await registry.remove(
                    worker_id=principal.worker_id, connection_id=connection_id
                )
                _bindings_changed(websocket.app)
                await run_in_threadpool(
                    disconnect_worker, session_factory, principal, connection_id
                )
                logger.info(
                    "worker %s disconnected",
                    principal.worker_id,
                    extra={"event": "worker.disconnected"},
                )
        finally:
            # The server logs the error once this has returned: with the IDs of the
            # message it is about.
            if failed_ids is not None:
                start_log_context(**failed_ids)


@router.post(
    "/register",
    response_model=WorkerRegistrationResponse,
    status_code=status.HTTP_201_CREATED,
)
def register_worker_identity(
    body: WorkerRegistrationRequest,
    principal: WorkerProvisioner,
    session: Annotated[Session, Depends(_session)],
    response: Response,
) -> WorkerRegistrationResponse:
    """Provision a worker and return its credential once."""
    with session.begin():
        # The answer holds a secret, so the key must not have been revoked meanwhile.
        try:
            require_active_caller(session, principal.actor, tenant_id=principal.tenant_id)
        except CallerInactiveError:
            raise invalid_api_key() from None
        worker, credential = create_worker(
            session,
            tenant_id=principal.tenant_id,
            worker_name=body.worker_name,
            platform=body.platform,
            environment=body.environment,
            hostname=body.hostname,
            max_concurrency=body.max_concurrency,
        )
        record(
            session,
            principal.actor,
            tenant_id=principal.tenant_id,
            action=Action.WORKER_REGISTERED,
            target_id=worker.id,
            platform=body.platform,
            environment=body.environment,
            max_concurrency=body.max_concurrency,
            pool_id=None,
        )
    response.headers["Cache-Control"] = "no-store"
    return WorkerRegistrationResponse(
        worker=WorkerResponse.model_validate(worker), credential=credential
    )


@router.get("", response_model=WorkerListResponse)
def list_workers(
    principal: WorkerReader,
    session: Annotated[Session, Depends(_session)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> WorkerListResponse:
    """List the tenant's workers, oldest first."""
    workers = session.scalars(
        select(Worker)
        .where(Worker.tenant_id == principal.tenant_id)
        .order_by(Worker.created_at, Worker.id)
        .limit(limit)
        .offset(offset)
    )
    page = list(workers)
    counts = active_counts(
        session,
        tenant_id=principal.tenant_id,
        worker_ids=[worker.id for worker in page],
    )
    return WorkerListResponse(
        items=[worker_response(worker, counts.get(worker.id, 0)) for worker in page],
        limit=limit,
        offset=offset,
    )


def _worker_not_found() -> APIError:
    return APIError(
        status_code=404,
        code="WORKER_NOT_FOUND",
        message="The worker was not found.",
    )


@router.get("/{worker_id}", response_model=WorkerDetailResponse)
def get_worker(
    worker_id: UUID,
    principal: WorkerReader,
    session: Annotated[Session, Depends(_session)],
) -> WorkerDetailResponse:
    """Return one worker only when it belongs to the authenticated tenant."""
    found = session.execute(
        select(Worker, Worker.lease_expires_at > func.now()).where(
            Worker.tenant_id == principal.tenant_id, Worker.id == worker_id
        )
    ).one_or_none()
    if found is None:
        raise _worker_not_found()
    worker, lease_valid = found
    active = count_active(session, tenant_id=principal.tenant_id, worker_id=worker.id)
    placement = read_placement(
        session, worker, active=active, lease_valid=bool(lease_valid)
    )
    return WorkerDetailResponse(
        **worker_response(worker, active).model_dump(),
        placement=PlacementResponse(
            can_take_jobs=placement.can_take_jobs,
            reason=placement.reason,
            job_limit=placement.job_limit,
        ),
    )


@router.get("/{worker_id}/usage-history", response_model=UsageHistoryResponse)
def get_worker_usage_history(
    worker_id: UUID,
    principal: WorkerReader,
    session: Annotated[Session, Depends(_session)],
) -> UsageHistoryResponse:
    """CPU, memory and jobs held over the last 24 hours, in steps of ten minutes."""
    history = read_usage_history(
        session, tenant_id=principal.tenant_id, worker_id=worker_id
    )
    if history is None:
        raise _worker_not_found()
    return UsageHistoryResponse(
        as_of=history.as_of,
        window_seconds=WINDOW_SECONDS,
        bucket_seconds=BUCKET_SECONDS,
        items=[
            UsageBucketResponse(
                from_=bucket.start,
                cpu_avg=bucket.cpu_avg,
                cpu_max=bucket.cpu_max,
                memory_avg=bucket.memory_avg,
                memory_max=bucket.memory_max,
                active_jobs_max=bucket.active_jobs_max,
            )
            for bucket in history.buckets
        ],
    )


def worker_response(worker: Worker, active_jobs: int) -> WorkerResponse:
    """The stored ``active_jobs`` is never updated; the real count comes from attempts."""
    response = WorkerResponse.model_validate(worker)
    response.active_jobs = active_jobs
    return response


def _active_count(
    session_factory: sessionmaker[Session], tenant_id: UUID, worker_id: UUID
) -> int:
    with session_factory() as session:
        return count_active(session, tenant_id=tenant_id, worker_id=worker_id)


async def _set_enabled(
    *, request: Request, principal: Principal, worker_id: UUID, enabled: bool
) -> None:
    try:
        await run_in_threadpool(
            set_worker_enabled,
            request.app.state.session_factory,
            tenant_id=principal.tenant_id,
            worker_id=worker_id,
            enabled=enabled,
            actor=principal.actor,
        )
    except WorkerConnectionError:
        raise APIError(
            status_code=404,
            code="WORKER_NOT_FOUND",
            message="The worker was not found.",
        ) from None


@router.post("/{worker_id}/disable", status_code=status.HTTP_204_NO_CONTENT)
async def disable_worker(
    worker_id: UUID, principal: WorkerWriter, request: Request
) -> None:
    """Disable a tenant worker, revoke its lease, stop its runs and close its socket.

    A socket held by this process closes at once, after a ``job.cancel`` for each
    run if the worker knows that message. The outbox row written with the
    change closes one held by another process, through the publisher and the broker.
    """
    await _set_enabled(
        request=request, principal=principal, worker_id=worker_id, enabled=False
    )
    await disconnect_disabled_worker(
        connection_registry(request.app),
        request.app.state.session_factory,
        tenant_id=principal.tenant_id,
        worker_id=worker_id,
    )


@router.post("/{worker_id}/enable", status_code=status.HTTP_204_NO_CONTENT)
async def enable_worker(worker_id: UUID, principal: WorkerWriter, request: Request) -> None:
    """Make a disabled worker eligible to reconnect as offline."""
    await _set_enabled(
        request=request, principal=principal, worker_id=worker_id, enabled=True
    )


@router.post("/{worker_id}/drain", response_model=WorkerResponse)
async def drain_worker(
    worker_id: UUID, principal: WorkerWriter, request: Request
) -> WorkerResponse:
    """Persist a no-new-work drain request.

    The outbox row written with it reaches the API process that holds the socket
    (through the publisher and the broker), which sends the drain (D19).
    """
    try:
        worker = await run_in_threadpool(
            request_worker_drain,
            request.app.state.session_factory,
            tenant_id=principal.tenant_id,
            worker_id=worker_id,
            actor=principal.actor,
        )
    except WorkerConnectionError:
        raise APIError(
            status_code=404,
            code="WORKER_NOT_FOUND",
            message="The worker was not found.",
        ) from None
    active = await run_in_threadpool(
        _active_count,
        request.app.state.session_factory,
        principal.tenant_id,
        worker_id,
    )
    return worker_response(worker, active)
