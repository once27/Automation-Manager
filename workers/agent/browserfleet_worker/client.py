"""Secure outbound worker registration, heartbeat, and Phase 4 execution client."""

from __future__ import annotations

import asyncio
import logging
import threading
import urllib.request
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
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
# SIGKILL after 10). With jobs running, the worst case is about 7.5 seconds:
# screenshot 1.5, context 1 and browser 1 (execution_manager), then the four
# below: upload 1.5, pending dispatches 0.5, socket 1, browser driver 1. Jobs
# wind down side by side, so more of them do not add up. Sending a report has no
# bound of its own; the hard exit covers it.
_UPLOAD_GRACE_SECONDS = 1.5
_PENDING_TOTAL_SECONDS = 0.5
_CLOSE_TIMEOUT_SECONDS = 1
_BROWSER_STOP_TIMEOUT_SECONDS = 1
# Without a job: abandoning a connect, a receive or a backoff.
_CANCEL_TIMEOUT_SECONDS = 1
_PENDING_MESSAGE_SECONDS = 0.2

# A heartbeat cannot list more leases than this.
_MAX_ACTIVE_LEASES = 100
# How many dispatch IDs are remembered in order to ignore a repeat.
_REMEMBERED_DISPATCHES = 10_000
_INVALID_MESSAGE = "server protocol message was invalid"


class WorkerTransport(Protocol):
    """Small WebSocket abstraction that permits deterministic client tests."""

    async def send(self, data: str) -> None: ...

    async def recv(self) -> str: ...

    async def close(self) -> None: ...


Connector = Callable[[WorkerConfig], Awaitable[WorkerTransport]]
Sleep = Callable[[float], Awaitable[None]]
_Payload = (
    RegistrationPayload
    | HeartbeatPayload
    | WorkerDrainingPayload
    | JobAcceptedPayload
    | JobRejectedPayload
    | JobStartedPayload
    | JobProgressPayload
    | JobCompletedPayload
    | JobFailedPayload
)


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


@dataclass(frozen=True, slots=True)
class _Report:
    """One job's outcome, encoded, until a send of it succeeds."""

    started: str
    outcome: str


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
        # An invalid message on a connection that jobs still have to report on.
        self._invalid_message: ProtocolError | None = None
        self._shutdown = asyncio.Event()  # a local shutdown, which interrupts waits
        self._draining = False
        self._failures = 0
        self._heartbeat_interval_seconds = 15
        self._active_leases: dict[UUID, UUID] = {}  # lease_id -> job_id
        self._slots = min(config.capabilities.max_concurrency, _MAX_ACTIVE_LEASES)
        if self._slots < config.capabilities.max_concurrency:
            logger.warning("running at most %d jobs at once", _MAX_ACTIVE_LEASES)
        # Jobs belong to the client, not to a connection: losing one leaves them
        # running, and they report on whichever is current when they finish.
        self._jobs: set[asyncio.Task[None]] = set()
        self._seen_dispatches: OrderedDict[UUID, None] = OrderedDict()
        self._transport: WorkerTransport | None = None  # registered, or None
        self._unsent: dict[UUID, _Report] = {}  # lease_id -> report
        self._send_failed = False
        self._wake = asyncio.Event()  # something other than a message to act on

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
        """Stop taking work, fail the running jobs and make ``run`` return.

        Call it from the event loop's thread. It does not drain the worker: the
        API keeps a drain until an operator enables the worker, and a restarted
        worker must be able to take jobs again.
        """
        logger.info("shutdown requested; stopping")
        self._stop_requested = True
        self._shutdown.set()
        self._wake.set()

    async def run(self) -> None:
        """Reconnect until shutdown and process jobs/heartbeats."""
        try:
            try:
                with suppress(_ShutdownRequested):
                    await self._reconnect_until_stopped()
            except ConnectionRejectedError as error:
                if self._jobs:
                    logger.error(
                        "%s; %d running job(s) will finish but cannot be reported",
                        error,
                        len(self._jobs),
                    )
                await self._wait_for_jobs()
                raise
            await self._wait_for_jobs()
            if self._invalid_message is not None:
                raise ConnectionRejectedError(_INVALID_MESSAGE) from (
                    self._invalid_message
                )
        finally:
            await self._cancel_jobs()
            if self._unsent:
                logger.warning(
                    "%d job report(s) could not be delivered", len(self._unsent)
                )
            await self._stop_browser_runtime()

    def _done(self) -> bool:
        """Whether there is nothing left that needs a connection.

        A local shutdown ends at once. A worker that is stopping for any other
        reason first finishes its jobs and delivers their reports.
        """
        if self._shutdown.is_set():
            return True
        return self._stopping() and not self._jobs and not self._unsent

    def _stopping(self) -> bool:
        """Whether the worker takes no more work and is on its way out."""
        return self._stop_requested or self._invalid_message is not None

    async def _wait_for_jobs(self) -> None:
        if self._jobs:
            await asyncio.wait(self._jobs)

    async def _cancel_jobs(self) -> None:
        """Only jobs left over when ``run`` is cancelled or fails unexpectedly."""
        for job in self._jobs:
            job.cancel()
        if self._jobs:
            await asyncio.wait(self._jobs, timeout=_CANCEL_TIMEOUT_SECONDS)

    async def _reconnect_until_stopped(self) -> None:
        while not self._done():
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
                raise ConnectionRejectedError(_INVALID_MESSAGE) from error

    async def _back_off(self) -> None:
        if self._done():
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
            self._transport = None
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
            raise ConnectionRejectedError(
                "server registered a different worker identity"
            )
        self._apply_server_config(payload)
        # The server re-sends worker.drain if a drain is still in force. A
        # server shutdown is not re-sent, and still holds.
        self._draining = self._stop_requested

    async def _serve_connection(self, transport: WorkerTransport) -> None:
        self._transport = transport
        self._send_failed = False
        heartbeat = asyncio.create_task(self._heartbeat_loop(transport))
        try:
            with suppress(_ShutdownRequested):
                await self._unless_shutting_down(self._send_held_reports())
                while True:
                    self._wake.clear()
                    if self._done():
                        break
                    if self._send_failed:
                        raise ConnectionError("a job message could not be sent")
                    try:
                        raw = await self._receive(transport)
                        if raw is not None:
                            await self._handle_server_message(
                                transport, decode_message(raw)
                            )
                    except ProtocolError as error:
                        if not (self._stopping() or self._jobs or self._unsent):
                            raise  # nothing to report: stop at once
                        self._note_invalid_message(error)
        finally:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat
        if self._shutdown.is_set() or self._invalid_message is not None:
            await self._wait_for_jobs()
            await self._reject_pending_dispatches(transport)

    def _note_invalid_message(self, error: ProtocolError) -> None:
        """Take no more work, and stop once the running jobs have reported.

        The worker does not drain itself: the API would keep that drain.
        """
        logger.error(
            "%s (%s); stopping after %d running job(s) have reported",
            _INVALID_MESSAGE,
            error,
            len(self._jobs),
        )
        self._invalid_message = error

    async def _receive(self, transport: WorkerTransport) -> str | None:
        """The next server message, or None if something else needs attention.

        A shutdown, a finished job or a failed send sets ``_wake``. A message
        that has already arrived is returned even so, so that none is lost.
        """
        receiving = asyncio.create_task(transport.recv())
        woken = asyncio.create_task(self._wake.wait())
        try:
            await asyncio.wait({receiving, woken}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            woken.cancel()
            if not receiving.done():
                receiving.cancel()  # safe: websockets loses no data
                await asyncio.wait({receiving}, timeout=_CANCEL_TIMEOUT_SECONDS)
        if receiving.done() and not receiving.cancelled():
            return receiving.result()
        return None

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
        while not self._done():
            await self._sleep(self._heartbeat_interval_seconds)
            if not self._done():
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
        """Reject the dispatch, or start a task that runs it."""
        if dispatch.dispatch_id in self._seen_dispatches:
            # Not rejected: that would requeue a job the first copy may be running.
            logger.warning("ignoring a repeated dispatch of job %s", dispatch.job_id)
            return
        self._seen_dispatches[dispatch.dispatch_id] = None
        if len(self._seen_dispatches) > _REMEMBERED_DISPATCHES:
            self._seen_dispatches.popitem(last=False)

        if self._draining or self._stopping():
            reason = (
                "worker is shutting down"
                if self._stopping()
                else "worker is currently draining"
            )
        elif len(self._active_leases) >= self._slots:
            reason = "worker max concurrency reached"
        else:
            self._active_leases[dispatch.lease_id] = dispatch.job_id
            job = asyncio.create_task(self._run_job(dispatch))
            self._jobs.add(job)
            job.add_done_callback(lambda done: self._job_ended(done, dispatch))
            return

        await self._send(
            transport,
            MessageType.JOB_REJECTED,
            JobRejectedPayload(
                job_id=dispatch.job_id,
                dispatch_id=dispatch.dispatch_id,
                lease_id=dispatch.lease_id,
                reason=reason,
            ),
            correlation_id=dispatch.job_id,
        )

    def _job_ended(self, job: asyncio.Task[None], dispatch: JobDispatchPayload) -> None:
        self._jobs.discard(job)
        self._active_leases.pop(dispatch.lease_id, None)
        if not job.cancelled() and (error := job.exception()):
            logger.error("job %s was not reported", dispatch.job_id, exc_info=error)
        self._wake.set()

    async def _run_job(self, dispatch: JobDispatchPayload) -> None:
        """Accept, start, execute and report one job."""
        execution_id = uuid4()
        accepted = self._encode(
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
        started = self._encode(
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
        # A job the API has not been told about is not run.
        if not await self._send_for_job(accepted):
            return
        started_on = self._transport
        if not await self._send_for_job(started):
            return

        async def report(percent: int, message: str) -> None:
            # Advisory: a lost progress message must not fail the job.
            await self._send_for_job(
                self._encode(
                    MessageType.JOB_PROGRESS,
                    JobProgressPayload(
                        job_id=dispatch.job_id,
                        execution_id=execution_id,
                        percent=percent,
                        message=message,
                    ),
                    correlation_id=dispatch.job_id,
                )
            )

        result = await self._execution_manager.execute_job(
            dispatch, report, self._shutdown
        )
        outcome = await self._encode_outcome(dispatch, execution_id, result)
        await self._deliver(dispatch.lease_id, _Report(started, outcome), started_on)

    async def _send_for_job(self, message: str) -> bool:
        """Send on the current connection; False if there is none or it fails."""
        transport = self._transport
        if transport is None:
            return False
        try:
            await transport.send(message)
        except (OSError, ConnectionError, ConnectionClosed):
            if transport is self._transport:
                self._send_failed = True
                self._wake.set()
            return False
        return True

    async def _deliver(
        self,
        lease_id: UUID,
        report: _Report,
        started_on: WorkerTransport | None,
    ) -> None:
        """Send a job's outcome, or hold it for the next connection.

        The protocol has no acknowledgement, so a send that succeeds is the
        last that is known of it.
        """
        while True:
            transport = self._transport
            if transport is None:
                break
            # On a later connection the API may never have handled job.started,
            # and only a running job can succeed. A repeat of it is ignored.
            if (
                transport is started_on or await self._send_for_job(report.started)
            ) and await self._send_for_job(report.outcome):
                self._unsent.pop(lease_id, None)
                return
            if self._transport is transport:
                break
        self._unsent[lease_id] = report

    async def _send_held_reports(self) -> None:
        for lease_id, report in list(self._unsent.items()):
            if not (
                await self._send_for_job(report.started)
                and await self._send_for_job(report.outcome)
            ):
                return
            self._unsent.pop(lease_id, None)

    async def _encode_outcome(
        self,
        dispatch: JobDispatchPayload,
        execution_id: UUID,
        result: ExecutionResult,
    ) -> str:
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
                return self._encode(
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
        return self._encode(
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
        free = max(0, self._slots - len(self._active_leases))
        if self._draining or self._stopping():
            free = 0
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
        payload: _Payload,
        correlation_id: UUID | None = None,
    ) -> None:
        await transport.send(self._encode(message_type, payload, correlation_id))

    def _encode(
        self,
        message_type: MessageType,
        payload: _Payload,
        correlation_id: UUID | None = None,
    ) -> str:
        envelope = make_envelope(
            message_type=message_type,
            worker_id=self._config.worker_id,
            payload=payload,
            correlation_id=correlation_id,
        )
        return encode_message(envelope)
