"""Secure outbound worker registration, heartbeat, and Phase 4 execution client."""

from __future__ import annotations

import asyncio
import logging
import threading
import urllib.request
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID, uuid4

from websockets.exceptions import ConnectionClosed, InvalidMessage, InvalidStatus

from browserfleet_worker.agent.execution_manager import (
    ExecutionManager,
    ExecutionResult,
    finishes_in_time,
)
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.protocol import (
    HeartbeatPayload,
    JobAcceptedPayload,
    JobCompletedPayload,
    JobDispatchPayload,
    JobFailedPayload,
    JobProgressPayload,
    JobRejectedPayload,
    JobStartedPayload,
    MessageEnvelope,
    MessageType,
    ProtocolError,
    RegisteredPayload,
    RegistrationPayload,
    WorkerConfigPayload,
    WorkerDrainingPayload,
    WorkerStatus,
    decode_message,
    encode_message,
    make_envelope,
    parse_payload,
)
from browserfleet_worker.reconnect import ExponentialBackoff

logger = logging.getLogger(__name__)

# Shutdown bounds. The command line exits hard after 8 seconds (Docker sends
# SIGKILL after 10). With a job running, the worst case is about 7.5 seconds:
# screenshot 1.5, context 1 and browser 1 (execution_manager), then the four
# below: upload 1.5, pending dispatches 0.5, socket 1, browser driver 1. Sending
# the report itself has no bound of its own; the hard exit covers it.
_UPLOAD_GRACE_SECONDS = 1.5
_PENDING_TOTAL_SECONDS = 0.5
_CLOSE_TIMEOUT_SECONDS = 1
_BROWSER_STOP_TIMEOUT_SECONDS = 1
# Without a job: abandoning a connect, a receive or a backoff.
_CANCEL_TIMEOUT_SECONDS = 1
_PENDING_MESSAGE_SECONDS = 0.2


class WorkerTransport(Protocol):
    """Small WebSocket abstraction that permits deterministic client tests."""

    async def send(self, data: str) -> None: ...

    async def recv(self) -> str: ...

    async def close(self) -> None: ...


Connector = Callable[[WorkerConfig], Awaitable[WorkerTransport]]
Sleep = Callable[[float], Awaitable[None]]


class ConnectionRejectedError(RuntimeError):
    """Server rejected this worker or sent an incompatible protocol command."""


class _ShutdownRequested(Exception):
    """A local shutdown interrupted a wait."""


class _WebSocketAdapter:
    """Thin adapter that makes a ``websockets.ClientConnection`` satisfy ``WorkerTransport``."""

    def __init__(self, connection: object) -> None:
        self._connection = connection

    async def send(self, data: str) -> None:
        await self._connection.send(data)  # type: ignore[attr-defined]

    async def recv(self) -> str:
        message = await self._connection.recv()  # type: ignore[attr-defined]
        if not isinstance(message, str):
            raise ProtocolError("received non-text WebSocket frame")
        return message

    async def close(self) -> None:
        await self._connection.close()  # type: ignore[attr-defined]


async def connect_websocket(config: WorkerConfig) -> WorkerTransport:
    """Open an authenticated TLS connection without exposing the credential in logs."""

    from websockets.asyncio.client import connect

    connection = await connect(
        config.endpoint,
        additional_headers={
            "Authorization": f"Worker {config.credential.get_secret_value()}"
        },
        max_size=65_536,
        close_timeout=_CLOSE_TIMEOUT_SECONDS,
    )
    return _WebSocketAdapter(connection)


def _encodable(text: str) -> str:
    """Page and exception text can hold lone surrogates, which JSON cannot carry."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _put(url: str, data: bytes) -> None:
    request = urllib.request.Request(
        url, data=data, method="PUT", headers={"Content-Type": "image/png"}
    )
    with urllib.request.urlopen(request, timeout=30):
        pass


def _put_in_background(url: str, data: bytes) -> asyncio.Future[None]:
    """Upload on a daemon thread, which an exiting process does not wait for.

    ``asyncio.to_thread`` would hold up the exit for as long as the upload hangs.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[None] = loop.create_future()

    def finish(error: Exception | None) -> None:
        if done.cancelled():
            return
        if error is None:
            done.set_result(None)
        else:
            done.set_exception(error)

    def upload() -> None:
        failure: Exception | None = None
        try:
            _put(url, data)
        except Exception as error:  # noqa: BLE001
            failure = error
        # The loop is already closed if the worker gave up on this upload.
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(finish, failure)

    threading.Thread(target=upload, name="artifact-upload", daemon=True).start()
    return done


class WorkerClient:
    """Reconnectable Phase 3/4 worker control-plane and execution client."""

    def __init__(
        self,
        config: WorkerConfig,
        *,
        connector: Connector = connect_websocket,
        execution_manager: ExecutionManager | None = None,
        backoff: ExponentialBackoff | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._config = config
        self._connector = connector
        self._execution_manager = execution_manager or ExecutionManager(
            DockerLinuxEnvironment()
        )
        self._backoff = backoff or ExponentialBackoff()
        self._sleep = sleep
        self._stop_requested = False
        self._shutdown = asyncio.Event()  # a local shutdown, which interrupts waits
        self._draining = False
        self._failures = 0
        self._heartbeat_interval_seconds = 15
        self._active_leases: dict[UUID, UUID] = {}  # lease_id -> job_id

    @property
    def draining(self) -> bool:
        """Whether the server has placed this worker in drain mode."""
        return self._draining

    @property
    def active_jobs_count(self) -> int:
        """Number of jobs currently actively executing on this worker."""
        return len(self._active_leases)

    @property
    def heartbeat_interval_seconds(self) -> int:
        """Most recently server-authorized heartbeat interval."""
        return self._heartbeat_interval_seconds

    def request_shutdown(self) -> None:
        """Stop taking work, fail a running job and make ``run`` return.

        Call it from the event loop's thread. It does not drain the worker: the
        API keeps a drain until an operator enables the worker, and a restarted
        worker must be able to take jobs again.
        """
        logger.info("shutdown requested; stopping")
        self._stop_requested = True
        self._shutdown.set()

    async def run(self) -> None:
        """Reconnect until shutdown and process jobs/heartbeats."""
        try:
            with suppress(_ShutdownRequested):
                await self._reconnect_until_stopped()
        finally:
            await self._stop_browser_runtime()

    async def _reconnect_until_stopped(self) -> None:
        while not self._stop_requested:
            try:
                await self._run_connection()
                self._failures = 0
            except ConnectionRejectedError:
                raise
            except (
                TimeoutError,
                OSError,
                ConnectionError,
                ConnectionClosed,
                InvalidMessage,  # connection dropped during the handshake
            ):
                await self._back_off()
            except InvalidStatus as error:
                # 5xx and 429 come from a restarting server or proxy; the rest
                # (such as a rejected credential) will not fix themselves.
                status_code = error.response.status_code
                if status_code < 500 and status_code != 429:
                    raise ConnectionRejectedError(
                        f"server rejected the connection with HTTP {status_code}"
                    ) from error
                await self._back_off()
            except ProtocolError as error:
                raise ConnectionRejectedError(
                    "server protocol message was invalid"
                ) from error

    async def _back_off(self) -> None:
        if self._stop_requested:
            return
        self._failures += 1
        delay = self._backoff.delay(self._failures)
        logger.warning("worker connection lost; reconnecting in %.2f seconds", delay)
        await self._unless_shutting_down(self._wait(delay))

    async def _wait(self, delay: float) -> None:
        await self._sleep(delay)

    async def _unless_shutting_down[T](self, work: Coroutine[Any, Any, T]) -> T:
        """Await ``work``, cancelling it if a local shutdown is requested first."""
        task = asyncio.create_task(work)
        shutdown = asyncio.create_task(self._shutdown.wait())
        try:
            await asyncio.wait({task, shutdown}, return_when=asyncio.FIRST_COMPLETED)
            interrupted = not task.done()
        finally:
            shutdown.cancel()
            if not task.done():
                task.cancel()
                # Lets its cleanup run, such as closing the job's browser.
                await asyncio.wait({task}, timeout=_CANCEL_TIMEOUT_SECONDS)
        if not interrupted:
            return task.result()
        if task.done() and not task.cancelled():
            error = task.exception()
            if error is None:
                return task.result()
            logger.warning("error while stopping for shutdown: %s", error)
        raise _ShutdownRequested

    async def _stop_browser_runtime(self) -> None:
        try:
            async with asyncio.timeout(_BROWSER_STOP_TIMEOUT_SECONDS):
                await self._execution_manager.close()
        except Exception:
            # The worker is leaving: log it rather than hide why it is leaving.
            logger.warning("could not stop the browser runtime", exc_info=True)

    async def _run_connection(self) -> None:
        transport = await self._unless_shutting_down(self._connect())
        try:
            await self._send_registration(transport)
            await self._unless_shutting_down(self._receive_registration(transport))
            self._failures = 0
            await self._serve_connection(transport)
        finally:
            with suppress(OSError, ConnectionError):
                await transport.close()

    async def _connect(self) -> WorkerTransport:
        return await self._connector(self._config)

    async def _send_registration(self, transport: WorkerTransport) -> None:
        payload = RegistrationPayload(
            worker_name=self._config.worker_name,
            hostname=self._config.hostname,
            platform=self._config.platform,
            environment=self._config.environment,
            worker_version=self._config.worker_version,
            capabilities=self._config.capabilities,
            resources=self._config.resources,
        )
        await self._send(transport, MessageType.WORKER_REGISTER, payload)

    async def _receive_registration(self, transport: WorkerTransport) -> None:
        envelope = decode_message(await transport.recv())
        if envelope.message_type is not MessageType.WORKER_REGISTERED:
            raise ConnectionRejectedError("worker was not registered by server")
        payload = parse_payload(envelope)
        assert isinstance(payload, RegisteredPayload)
        if payload.worker_id != self._config.worker_id:
            raise ConnectionRejectedError("server registered a different worker identity")
        self._apply_server_config(payload)
        # The server re-sends worker.drain if a drain is still in force.
        self._draining = False

    async def _serve_connection(self, transport: WorkerTransport) -> None:
        heartbeat = asyncio.create_task(self._heartbeat_loop(transport))
        try:
            with suppress(_ShutdownRequested):
                while not self._stop_requested:
                    raw = await self._unless_shutting_down(transport.recv())
                    await self._handle_server_message(transport, decode_message(raw))
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat
        if self._shutdown.is_set():
            await self._reject_pending_dispatches(transport)

    async def _reject_pending_dispatches(self, transport: WorkerTransport) -> None:
        """Hand back jobs already on the socket, so they are not left dispatched."""
        with suppress(
            TimeoutError, OSError, ConnectionError, ConnectionClosed, ProtocolError
        ):
            async with asyncio.timeout(_PENDING_TOTAL_SECONDS):
                while True:
                    async with asyncio.timeout(_PENDING_MESSAGE_SECONDS):
                        raw = await transport.recv()
                    envelope = decode_message(raw)
                    if envelope.message_type is MessageType.JOB_DISPATCH:
                        await self._handle_server_message(transport, envelope)

    async def _heartbeat_loop(self, transport: WorkerTransport) -> None:
        while not self._stop_requested:
            await self._sleep(self._heartbeat_interval_seconds)
            if not self._stop_requested:
                await self._send_heartbeat(transport)

    async def _handle_server_message(
        self, transport: WorkerTransport, envelope: MessageEnvelope
    ) -> None:
        payload = parse_payload(envelope)
        match envelope.message_type:
            case MessageType.WORKER_CONFIG:
                assert isinstance(payload, WorkerConfigPayload)
                self._apply_server_config(payload)
            case MessageType.SERVER_PING:
                await self._send_heartbeat(transport)
            case MessageType.WORKER_DRAIN:
                self._draining = True
                await self._send(
                    transport,
                    MessageType.WORKER_DRAINING,
                    WorkerDrainingPayload(),
                )
            case MessageType.WORKER_SHUTDOWN:
                self._draining = True
                await self._send(
                    transport,
                    MessageType.WORKER_DRAINING,
                    WorkerDrainingPayload(),
                )
                self._stop_requested = True
            case MessageType.JOB_DISPATCH:
                assert isinstance(payload, JobDispatchPayload)
                await self._handle_job_dispatch(transport, payload)
            case _:
                raise ProtocolError(
                    f"unexpected server message: {envelope.message_type}"
                )

    async def _handle_job_dispatch(
        self, transport: WorkerTransport, dispatch: JobDispatchPayload
    ) -> None:
        """Handle a dispatched job: accept, start, execute workflow, and report completion."""
        # Check if worker can accept
        if self._draining or self._stop_requested:
            await self._send(
                transport,
                MessageType.JOB_REJECTED,
                JobRejectedPayload(
                    job_id=dispatch.job_id,
                    dispatch_id=dispatch.dispatch_id,
                    lease_id=dispatch.lease_id,
                    reason=(
                        "worker is shutting down"
                        if self._stop_requested
                        else "worker is currently draining"
                    ),
                ),
                correlation_id=dispatch.job_id,
            )
            return

        if len(self._active_leases) >= self._config.capabilities.max_concurrency:
            await self._send(
                transport,
                MessageType.JOB_REJECTED,
                JobRejectedPayload(
                    job_id=dispatch.job_id,
                    dispatch_id=dispatch.dispatch_id,
                    lease_id=dispatch.lease_id,
                    reason="worker max concurrency reached",
                ),
                correlation_id=dispatch.job_id,
            )
            return

        execution_id = uuid4()
        self._active_leases[dispatch.lease_id] = dispatch.job_id

        # The slot is freed however this ends, including a lost connection.
        try:
            # 1. Send job.accepted
            await self._send(
                transport,
                MessageType.JOB_ACCEPTED,
                JobAcceptedPayload(
                    job_id=dispatch.job_id,
                    dispatch_id=dispatch.dispatch_id,
                    lease_id=dispatch.lease_id,
                    execution_id=execution_id,
                    accepted=True,
                ),
                correlation_id=dispatch.job_id,
            )

            # 2. Send job.started
            await self._send(
                transport,
                MessageType.JOB_STARTED,
                JobStartedPayload(
                    job_id=dispatch.job_id,
                    dispatch_id=dispatch.dispatch_id,
                    lease_id=dispatch.lease_id,
                    execution_id=execution_id,
                    started_at=datetime.now(UTC),
                ),
                correlation_id=dispatch.job_id,
            )

            # 3. Execute
            async def report(percent: int, message: str) -> None:
                # Advisory: a lost progress message must not fail the job.
                with suppress(OSError, ConnectionError, ConnectionClosed):
                    await self._send(
                        transport,
                        MessageType.JOB_PROGRESS,
                        JobProgressPayload(
                            job_id=dispatch.job_id,
                            execution_id=execution_id,
                            percent=percent,
                            message=message,
                        ),
                        correlation_id=dispatch.job_id,
                    )

            result = await self._execution_manager.execute_job(
                dispatch, report, self._shutdown
            )
            await self._report_result(transport, dispatch, execution_id, result)
        finally:
            self._active_leases.pop(dispatch.lease_id, None)

    async def _report_result(
        self,
        transport: WorkerTransport,
        dispatch: JobDispatchPayload,
        execution_id: UUID,
        result: ExecutionResult,
    ) -> None:
        artifact_ids = await self._upload_screenshot(dispatch, result.screenshot)
        failure = (
            None
            if result.success
            else (
                result.error_code or "EXECUTION_ERROR",
                result.error_message or "execution failed",
            )
        )
        if failure is None:
            try:
                await self._send(
                    transport,
                    MessageType.JOB_COMPLETED,
                    JobCompletedPayload(
                        job_id=dispatch.job_id,
                        dispatch_id=dispatch.dispatch_id,
                        lease_id=dispatch.lease_id,
                        execution_id=execution_id,
                        started_at=result.started_at,
                        finished_at=result.finished_at,
                        duration_ms=result.duration_ms,
                        result=result.result,
                        artifact_ids=artifact_ids,
                    ),
                    correlation_id=dispatch.job_id,
                )
                return
            except ProtocolError:
                failure = (
                    "RESULT_TOO_LARGE",
                    "the workflow result is larger than one protocol message",
                )
            except ValueError:
                failure = (
                    "RESULT_NOT_SERIALIZABLE",
                    "the workflow result cannot be encoded as JSON",
                )
        await self._send(
            transport,
            MessageType.JOB_FAILED,
            JobFailedPayload(
                job_id=dispatch.job_id,
                dispatch_id=dispatch.dispatch_id,
                lease_id=dispatch.lease_id,
                execution_id=execution_id,
                started_at=result.started_at,
                finished_at=result.finished_at,
                error_code=_encodable(failure[0]),
                error_message=_encodable(failure[1]),
                artifact_ids=artifact_ids,
            ),
            correlation_id=dispatch.job_id,
        )

    async def _upload_screenshot(
        self, dispatch: JobDispatchPayload, screenshot: bytes | None
    ) -> list[UUID]:
        """Upload if the server offered a URL; the job is reported either way."""
        upload = dispatch.screenshot_upload
        if screenshot is None or upload is None:
            return []
        if not upload.url.startswith(("http://", "https://")):
            logger.warning("ignoring a screenshot upload URL that is not http(s)")
            return []
        try:
            sending = _put_in_background(upload.url, screenshot)
            if not await finishes_in_time(
                sending, self._shutdown, _UPLOAD_GRACE_SECONDS
            ):
                logger.warning(
                    "gave up on the screenshot upload for job %s", dispatch.job_id
                )
                return []
            sending.result()
        except Exception:  # noqa: BLE001
            # Best effort, whatever the storage or a proxy sends back.
            # The URL carries a signature, so it is not logged.
            logger.warning("screenshot upload failed for job %s", dispatch.job_id)
            return []
        return [upload.artifact_id]

    def _apply_server_config(self, payload: RegisteredPayload) -> None:
        self._heartbeat_interval_seconds = payload.heartbeat_interval_seconds

    async def _send_heartbeat(self, transport: WorkerTransport) -> None:
        free = (
            0
            if self._draining
            else max(0, self._config.capabilities.max_concurrency - len(self._active_leases))
        )
        status = (
            WorkerStatus.DRAINING
            if self._draining
            else (WorkerStatus.BUSY if self._active_leases else WorkerStatus.ONLINE)
        )
        await self._send(
            transport,
            MessageType.WORKER_HEARTBEAT,
            HeartbeatPayload(
                status=status,
                active_lease_ids=list(self._active_leases.keys()),
                resource_usage={},
                free_concurrency=free,
            ),
        )

    async def _send(
        self,
        transport: WorkerTransport,
        message_type: MessageType,
        payload: (
            RegistrationPayload
            | HeartbeatPayload
            | WorkerDrainingPayload
            | JobAcceptedPayload
            | JobRejectedPayload
            | JobStartedPayload
            | JobProgressPayload
            | JobCompletedPayload
            | JobFailedPayload
        ),
        correlation_id: UUID | None = None,
    ) -> None:
        envelope = make_envelope(
            message_type=message_type,
            worker_id=self._config.worker_id,
            payload=payload,
            correlation_id=correlation_id,
        )
        await transport.send(encode_message(envelope))
