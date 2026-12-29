"""Secure outbound worker registration, heartbeat, and Phase 4 execution client."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import ssl
import time
import urllib.request
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

from websockets.exceptions import (
    ConnectionClosed,
    InvalidMessage,
    InvalidProxy,
    InvalidProxyStatus,
    InvalidStatus,
    InvalidURI,
    ProxyError,
)
from websockets.uri import get_proxy, parse_proxy, parse_uri

from browserfleet_worker import session_snapshot
from browserfleet_worker.agent.artifact_uploader import (
    KIND_LOG,
    ArtifactFile,
    ArtifactUploader,
    RunFile,
    StoredFile,
    in_background,
)
from browserfleet_worker.agent.execution_manager import (
    ExecutionManager,
    ExecutionResult,
    finishes_in_time,
    frames_only,
)
from browserfleet_worker.agent.run_steps import (
    begin_step,
    finished_steps,
    start_steps,
)
from browserfleet_worker.capture_folder import CaptureFolders
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.job_log import current_job_log, log_step, start_job_log
from browserfleet_worker.protocol import (
    FEATURE_ARTIFACT_CHECKSUM,
    FEATURE_JOB_ARTIFACTS,
    FEATURE_JOB_CANCEL,
    FEATURE_JOB_CONTEXT,
    FEATURE_JOB_LEASE,
    FEATURE_JOB_SECRETS,
    FEATURE_REPORT_ACK,
    FEATURE_SESSION_STATE,
    HeartbeatPayload,
    JobAcceptedPayload,
    JobArtifactsPayload,
    JobArtifactUploadUrlPayload,
    JobCancelledPayload,
    JobCancelPayload,
    JobCompletedPayload,
    JobDispatchPayload,
    JobFailedPayload,
    JobLeaseRenewPayload,
    JobProgressPayload,
    JobRejectedPayload,
    JobReportAckPayload,
    JobStartedPayload,
    JobStepsPayload,
    MessageEnvelope,
    MessageType,
    ProtocolError,
    RegisteredPayload,
    RegistrationCapabilities,
    RegistrationPayload,
    SessionGrant,
    SessionNotSavedReason,
    SessionStateReport,
    WorkerConfigPayload,
    WorkerDrainingPayload,
    WorkerStatus,
    WorkflowRef,
    decode_message,
    encode_message,
    make_envelope,
    parse_payload,
)
from browserfleet_worker.reconnect import ExponentialBackoff
from browserfleet_worker.structured_logs import (
    bind_log_context,
    log_context,
    new_log_context,
)
from browserfleet_worker.usage import UsageReader

logger = logging.getLogger(__name__)

# Shutdown bounds. The command line exits hard after 8 seconds (Docker sends
# SIGKILL after 10). With jobs running, the worst case is about 7.8 seconds, and 7.9
# with a headed job on Windows: screenshot 1.5, context 1, browser 1 and that job's
# clipboard 0.1 (execution_manager), then the four below: upload 1.5, pending
# dispatches 0.5, socket 1, browser driver 1. Jobs wind down side by side, so more of
# them do not add up. Sending a report has no bound of its own; the hard exit covers
# it. A trace adds nothing: it is given up. Removing recordings takes what is left of
# these seconds, and the next start of the worker removes the rest.
_UPLOAD_GRACE_SECONDS = 1.5
_PENDING_TOTAL_SECONDS = 0.5
_CLOSE_TIMEOUT_SECONDS = 1
_BROWSER_STOP_TIMEOUT_SECONDS = 1
_REMOVE_UNTIL_SECONDS = 7.8  # after the shutdown was requested
_REMOVE_MIN_SECONDS = 0.1
# Without a job: abandoning a connect, a receive or a backoff.
_CANCEL_TIMEOUT_SECONDS = 1
_PENDING_MESSAGE_SECONDS = 0.2

# A heartbeat cannot list more leases than this.
_MAX_ACTIVE_LEASES = 100
# How many dispatch IDs are remembered in order to ignore a repeat.
_REMEMBERED_DISPATCHES = 10_000
_INVALID_MESSAGE = "server protocol message was invalid"
# How long a job waits for the server to say it may run, before it gives up and
# hands the job back. Longer than a healthy answer takes, shorter than a lease.
_GRANT_WAIT_SECONDS = 10.0
# A session's saved state: one network step, the tries to fetch it, and the upload.
_STATE_TIMEOUT_SECONDS = 30
_STATE_DOWNLOAD_TRIES = 3
_STATE_RETRY_SECONDS = 1.0
_STATE_UPLOAD_SECONDS = 30.0
# How often a worker that keeps sessions pings the API, and how long it waits for the
# answer. Tighter than the default (20 and 20), so that a cut connection is noticed
# in time to stop its session jobs.
_SESSION_PING_SECONDS = 10
_DEFAULT_PING_SECONDS = 20
_MIN_CUT_OFF_SECONDS = 5.0
_CUT_OFF_MESSAGE = (
    "the worker lost its connection to the API and stopped the run, so that its "
    "session is not used twice"
)


def _keeps_sessions(config: WorkerConfig) -> bool:
    return "persistent" in config.capabilities.session_modes


def _cut_off_after(lease_seconds: int, heartbeat_seconds: int) -> float:
    """How long after its connection is found lost a session job may go on.

    The server frees the session of a run once the run's lease ran out, at the
    earliest a lease less one heartbeat interval after the connection was cut. Finding
    the cut can take two ping times of that. With the server's usual 60 and 15 seconds
    this is 25. A worker does not know of a job lease that is set shorter than that.
    """
    return max(
        _MIN_CUT_OFF_SECONDS,
        lease_seconds - heartbeat_seconds - 2 * _SESSION_PING_SECONDS,
    )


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
    | JobStepsPayload
    | JobCompletedPayload
    | JobFailedPayload
    | JobCancelledPayload
    | JobArtifactsPayload
)


class ConnectionRejectedError(RuntimeError):
    """Server rejected this worker or sent an incompatible protocol command."""


class _ShutdownRequested(Exception):
    """A local shutdown interrupted a wait."""


class _NoDebugLog(logging.LoggerAdapter[logging.Logger]):
    """``websockets`` logs the handshake headers at DEBUG, the credential with them.

    Here and not only in ``main``, for a caller that does not go through it.
    """

    def isEnabledFor(self, level: int) -> bool:
        return level > logging.DEBUG and super().isEnabledFor(level)

    def process(self, msg: Any, kwargs: Any) -> tuple[Any, Any]:
        return msg, kwargs  # keeps the ``extra`` that ``websockets`` adds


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


def _check_proxy_setting(endpoint: str) -> None:
    """Stop on a proxy setting that ``connect`` could not use.

    SOCKS is not supported: ``python-socks`` is not a dependency, and ``connect``
    would end the worker with an ``ImportError``.

    Checked apart from ``connect``, whose own error quotes the setting, password and
    all, and whose ``ValueError`` family also holds certificate failures, to be retried.
    """
    try:
        uri = parse_uri(endpoint)
    except (InvalidURI, ValueError):
        # Both errors quote the address, and with it any password in it.
        raise ConnectionRejectedError(
            "cannot connect: the endpoint is not a valid WebSocket URL"
        ) from None
    try:
        proxy = get_proxy(uri)
        if proxy is not None:
            # Before parsing: ``socks://``, from the Windows system setting, does
            # not parse, and would be reported as an invalid URL.
            scheme, separator, _ = proxy.partition("://")
            if separator and scheme.lower().startswith("socks"):
                raise ConnectionRejectedError(
                    "cannot connect: SOCKS proxies are not supported (unset "
                    "SOCKS_PROXY and use an HTTP proxy in HTTPS_PROXY, or list "
                    "the API host in NO_PROXY)"
                )
            parse_proxy(proxy)
    except (InvalidProxy, ValueError):
        raise ConnectionRejectedError(
            "cannot connect: the proxy setting is not a valid proxy URL "
            "(check HTTPS_PROXY or the system proxy)"
        ) from None


async def connect_websocket(config: WorkerConfig) -> WorkerTransport:
    """Open an authenticated TLS connection without exposing the credential in logs."""

    from websockets.asyncio.client import connect

    _check_proxy_setting(config.endpoint)
    ping = _SESSION_PING_SECONDS if _keeps_sessions(config) else _DEFAULT_PING_SECONDS
    connection = await connect(
        config.endpoint,
        ping_interval=ping,
        ping_timeout=ping,
        additional_headers={
            "Authorization": f"Worker {config.credential.get_secret_value()}"
        },
        max_size=65_536,
        close_timeout=_CLOSE_TIMEOUT_SECONDS,
        logger=_NoDebugLog(logging.getLogger("websockets.client")),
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
    return in_background(partial(_put, url, data))


def _get_state(url: str) -> bytes:
    """The sealed state behind a signed link. Over the limit it is refused, not cut."""
    limit = session_snapshot.MAX_SEALED_BYTES
    with urllib.request.urlopen(url, timeout=_STATE_TIMEOUT_SECONDS) as response:
        data: bytes = response.read(limit + 1)
        length = response.headers.get("Content-Length")
    if len(data) > limit:
        raise session_snapshot.SessionSnapshotError("too_large")
    # A connection that ends early is not an error to a read with a size.
    if length is not None and len(data) != int(length):
        raise ConnectionError("the download was cut short")
    return data


def _put_state(url: str, data: bytes) -> None:
    request = urllib.request.Request(
        url,
        data=data,
        method="PUT",
        headers={"Content-Type": "application/octet-stream"},
    )
    with urllib.request.urlopen(request, timeout=_STATE_TIMEOUT_SECONDS):
        pass


async def _load_state(url: str) -> bytes:
    """Fetch a saved state. No error of this is ever logged with its text: the link
    is in some of them."""
    if not url.startswith(("http://", "https://")):
        raise ValueError("the link to the saved state is not http(s)")
    tries = 0
    while True:
        tries += 1
        try:
            return await in_background(partial(_get_state, url))
        except session_snapshot.SessionSnapshotError:
            raise  # too large, however often it is fetched
        except Exception as error:
            if tries >= _STATE_DOWNLOAD_TRIES:
                raise
            logger.warning("could not fetch the session state: %s", type(error).__name__)
        await asyncio.sleep(_STATE_RETRY_SECONDS)


def _log_ids(dispatch: JobDispatchPayload) -> dict[str, object]:
    """An older server leaves out the last three; a line then does not have them."""
    return {
        "job_id": dispatch.job_id,
        "dispatch_id": dispatch.dispatch_id,
        "tenant_id": dispatch.tenant_id,
        "attempt_id": dispatch.attempt_id,
        "trace_id": dispatch.trace_id,
    }


def _run_context(dispatch: JobDispatchPayload) -> contextvars.Context:
    """The context of one run: its IDs, on every line and in every task it starts."""
    return new_log_context(**_log_ids(dispatch), attempt_number=dispatch.attempt_number)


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
        self._usage = UsageReader()
        self._stop_requested = False
        # An invalid message on a connection that jobs still have to report on.
        self._invalid_message: ProtocolError | None = None
        self._shutdown = asyncio.Event()  # a local shutdown, which interrupts waits
        self._draining = False
        self._failures = 0
        self._heartbeat_interval_seconds = 15
        self._active_leases: dict[UUID, UUID] = {}  # lease_id -> job_id
        # Set to stop one job alone. Keyed by what names its run: job, dispatch, lease.
        self._cancels: dict[tuple[UUID, UUID, UUID], asyncio.Event] = {}
        self._slots = min(config.capabilities.max_concurrency, _MAX_ACTIVE_LEASES)
        if self._slots < config.capabilities.max_concurrency:
            logger.warning("running at most %d jobs at once", _MAX_ACTIVE_LEASES)
        # Runs with a session, by lease: set to stop one, on a shutdown or a cut-off.
        self._session_runs: dict[UUID, asyncio.Event] = {}
        self._cut_off_timer: asyncio.TimerHandle | None = None
        self._cut_off = False  # not connected for so long that session jobs ended
        self._lease_duration_seconds = 60
        # Jobs belong to the client, not to a connection: losing one leaves them
        # running, and they report on whichever is current when they finish.
        self._jobs: set[asyncio.Task[None]] = set()
        self._seen_dispatches: OrderedDict[UUID, None] = OrderedDict()
        self._transport: WorkerTransport | None = None  # registered, or None
        # Reports the server has not yet acknowledged, as sent: message_id -> text.
        # The same text goes out again after a reconnect, so its id stays the same.
        self._unsent: dict[UUID, str] = {}
        self._grants: dict[UUID, asyncio.Future[JobLeaseRenewPayload]] = {}
        self._executions: dict[UUID, UUID] = {}  # lease_id -> execution_id, granted
        # The modes to register: what the configuration offers and works right now.
        self._modes = list(config.capabilities.execution_modes)
        self._renewing = False  # leave this connection, to register them
        self._left_to_renew = False  # the last connection, which had not failed
        # Leases of jobs whose start is not settled: taken, and neither reported as
        # started nor handed back. The server's answer comes on this connection.
        self._unsettled: set[UUID] = set()
        self._send_failed = False
        self._wake = asyncio.Event()  # something other than a message to act on
        self._captures = CaptureFolders(config.worker_id)
        self._shutdown_at: float | None = None
        # What the jobs leave to upload once their results are acknowledged.
        self._artifacts = ArtifactUploader(
            encode=self._encode_with_id, send=self._send_for_job, changed=self._wake.set
        )
        # Read once: the code that runs is the code that was loaded at start.
        self._workflow_checksums = self._execution_manager.workflow_checksums()
        self._secret_names = self._execution_manager.secret_names()
        self._check_registration_fits()

    @property
    def draining(self) -> bool:
        """Whether the server has placed this worker in drain mode."""
        return self._draining

    @property
    def active_jobs_count(self) -> int:
        """Number of jobs currently actively executing on this worker."""
        return len(self._active_leases)

    @property
    def unconfirmed_reports_count(self) -> int:
        """Reports the server has not yet acknowledged; they are sent again on reconnect."""
        return len(self._unsent)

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
        self._shutdown_at = self._shutdown_at or time.monotonic()
        self._shutdown.set()
        for stop in self._session_runs.values():
            stop.set()
        self._wake.set()

    def renew_registration(
        self, execution_modes: list[Literal["headless", "headed"]]
    ) -> None:
        """Offer these modes from now on, which may be none.

        The server learns of them only from a registration, and takes one for each
        connection: so a connected worker leaves this one and connects again. Jobs go
        on running. A dispatch that is already on its way here is handed back.
        Call it from the event loop's thread; before ``run`` it only sets the modes.
        """
        if execution_modes == self._modes:
            return
        self._modes = list(execution_modes)
        self._renewing = True
        self._wake.set()

    async def run(self) -> None:
        """Reconnect until shutdown and process jobs/heartbeats."""
        self._usage.read()  # starts the CPU interval that the first heartbeat reports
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
            self._stop_cut_off_timer()
            self._artifacts.close()
            if self._unsent:
                logger.warning(
                    "%d job report(s) were not confirmed by the server",
                    len(self._unsent),
                )
            await self._stop_browser_runtime()
            await self._remove_captures()

    async def _remove_captures(self) -> None:
        """Last, when the browser driver can write no more."""
        spent = time.monotonic() - (self._shutdown_at or time.monotonic())
        removing = in_background(self._captures.close)
        await asyncio.wait(
            {removing}, timeout=max(_REMOVE_MIN_SECONDS, _REMOVE_UNTIL_SECONDS - spent)
        )
        if not removing.done():
            logger.warning(
                "not all recordings were removed in time; the next start removes them"
            )

    def _done(self) -> bool:
        """Whether there is nothing left that needs a connection.

        A local shutdown ends at once. A worker that is stopping for any other
        reason first finishes its jobs and delivers their reports and, for a
        limited time, their files.
        """
        if self._shutdown.is_set():
            return True
        return (
            self._stopping()
            and not self._jobs
            and not self._unsent
            and self._artifacts.finished()
        )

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
                with log_context():  # gets the connection's ID once it has one
                    await self._run_connection()
                self._failures = 0
            except ConnectionRejectedError:
                raise
            except ssl.SSLCertVerificationError:
                # Tried again all the same: the certificate can be replaced meanwhile.
                logger.warning(
                    "the certificate of the API, or of an https proxy, is not "
                    "trusted or is for another name; for one of your own, "
                    "SSL_CERT_FILE names the file to trust"
                )
                await self._back_off()
            except (
                TimeoutError,
                OSError,
                ConnectionError,
                ConnectionClosed,
                InvalidMessage,  # connection dropped during the handshake
            ):
                await self._back_off()
            except (InvalidStatus, InvalidProxyStatus) as error:
                # 5xx and 429 come from a restarting server or proxy; the rest
                # (such as a rejected credential) will not fix themselves.
                status_code = error.response.status_code
                if status_code < 500 and status_code != 429:
                    source = (
                        "the proxy"
                        if isinstance(error, InvalidProxyStatus)
                        else "server"
                    )
                    raise ConnectionRejectedError(
                        f"{source} rejected the connection with HTTP {status_code}"
                    ) from error
                await self._back_off()
            except ProxyError:  # a malformed or missing answer from the proxy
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
            if self._transport is not None:  # it was registered
                self._connection_lost()
            self._transport = None
            with suppress(OSError, ConnectionError):
                await transport.close()

    def _connection_lost(self) -> None:
        """Start the time after which a worker that stays cut off ends its session
        jobs. A further failure to connect does not start it again."""
        if self._cut_off_timer is None and not self._cut_off:
            self._cut_off_timer = asyncio.get_running_loop().call_later(
                _cut_off_after(
                    self._lease_duration_seconds, self._heartbeat_interval_seconds
                ),
                self._end_session_runs,
            )

    def _stop_cut_off_timer(self) -> None:
        if self._cut_off_timer is not None:
            self._cut_off_timer.cancel()
            self._cut_off_timer = None

    def _end_session_runs(self) -> None:
        self._cut_off_timer = None
        self._cut_off = True
        if self._session_runs:
            logger.warning(
                "the API has not been reached for too long; ending %d session job(s)",
                len(self._session_runs),
            )
        for stop in self._session_runs.values():
            stop.set()

    async def _connect(self) -> WorkerTransport:
        return await self._connector(self._config)

    def _check_registration_fits(self) -> None:
        """Stop at start, and not at each connection, if it can never be sent."""
        try:
            # The largest one: every mode, and a run in every slot.
            payload = self._registration(
                self._config.capabilities.execution_modes,
                [uuid4() for _ in range(self._slots)],
            )
            self._encode(MessageType.WORKER_REGISTER, payload)
        except ValueError:
            # Not chained: a validation error quotes what it was given.
            secrets = (
                f", and of {len(self._secret_names)} secret names,"
                if self._secret_names
                else ""
            )
            raise RuntimeError(
                f"the registration of {len(self._execution_manager.approved_workflows())} "
                f"approved workflows and their checksums{secrets} does not fit in one "
                "protocol message; this worker needs a build with fewer approved "
                "workflows, or fewer secrets"
            ) from None

    def _registration(
        self,
        modes: list[Literal["headless", "headed"]],
        active_execution_ids: list[UUID],
    ) -> RegistrationPayload:
        # Only a worker whose operator chose it is given logins.
        sessions = [FEATURE_SESSION_STATE] if _keeps_sessions(self._config) else []
        secrets = [FEATURE_JOB_SECRETS] if self._secret_names else []
        capabilities: dict[str, Any] = {
            **dict(self._config.capabilities),
            "execution_modes": list(modes),
            "workflow_checksums": self._workflow_checksums,
            "secret_names": self._secret_names,
        }
        return RegistrationPayload(
            worker_name=self._config.worker_name,
            hostname=self._config.hostname,
            platform=self._config.platform,
            environment=self._config.environment,
            worker_version=self._config.worker_version,
            # A copy is not validated again: the server takes a worker with no mode,
            # and places nothing there.
            capabilities=RegistrationCapabilities.model_construct(**capabilities),
            resources=self._config.resources,
            # What it still runs, so that a reconnect keeps their leases.
            active_execution_ids=active_execution_ids,
            features=[
                FEATURE_JOB_LEASE,
                FEATURE_REPORT_ACK,
                FEATURE_JOB_CANCEL,
                FEATURE_ARTIFACT_CHECKSUM,
                FEATURE_JOB_ARTIFACTS,
                FEATURE_JOB_CONTEXT,
                *sessions,
                *secrets,
            ],
            workflows=[
                WorkflowRef(name=name, version=version)
                for name, version in self._execution_manager.approved_workflows()
            ],
        )

    async def _send_registration(self, transport: WorkerTransport) -> None:
        self._renewing = False  # with the modes read here
        payload = self._registration(
            self._modes, list(self._executions.values())[:_MAX_ACTIVE_LEASES]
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
        self._stop_cut_off_timer()  # reached again
        self._cut_off = False
        # The server re-sends worker.drain if a drain is still in force. A
        # server shutdown is not re-sent, and still holds.
        self._draining = self._stop_requested
        bind_log_context(connection_id=payload.connection_id)
        logger.info("connected to the API", extra={"event": "worker.connected"})

    async def _serve_connection(self, transport: WorkerTransport) -> None:
        self._transport = transport
        # At once: what is sent from here on is on this connection.
        self._artifacts.connected(planned=self._left_to_renew)
        self._left_to_renew = False
        self._send_failed = False
        leave_by: float | None = None  # when renewing the registration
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
                    # Leave once every job here has started or gone back, and what is
                    # already on the socket is dealt with. Not after an invalid message:
                    # the worker is on its way out, and its jobs need this connection.
                    leaving = (
                        self._renewing
                        and not self._unsettled
                        and self._invalid_message is None
                    )
                    now = asyncio.get_running_loop().time()
                    if leaving and leave_by is None:
                        leave_by = now + _PENDING_TOTAL_SECONDS
                    if leaving and leave_by is not None and now >= leave_by:
                        break
                    try:
                        raw = await self._receive(
                            transport, _PENDING_MESSAGE_SECONDS if leaving else None
                        )
                        if raw is None and leaving and not self._wake.is_set():
                            break  # quiet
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
        elif self._renewing:
            self._left_to_renew = True
            logger.info(
                "registering again; execution modes: %s",
                ", ".join(self._modes) or "none",
            )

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

    async def _receive(
        self, transport: WorkerTransport, seconds: float | None = None
    ) -> str | None:
        """The next server message, or None if something else needs attention.

        A shutdown, a finished job or a failed send sets ``_wake``. A message
        that has already arrived is returned even so, so that none is lost. None as
        well after ``seconds`` without either.
        """
        receiving = asyncio.create_task(transport.recv())
        woken = asyncio.create_task(self._wake.wait())
        try:
            await asyncio.wait(
                {receiving, woken},
                timeout=seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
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
                with log_context(**_log_ids(payload)):
                    await self._handle_job_dispatch(transport, payload)
            case MessageType.JOB_LEASE_RENEW:
                assert isinstance(payload, JobLeaseRenewPayload)
                waiting = self._grants.get(payload.lease_id)
                # An answer to a job that has since given up is of no use.
                if waiting is not None and not waiting.done():
                    waiting.set_result(payload)
            case MessageType.JOB_REPORT_ACK:
                assert isinstance(payload, JobReportAckPayload)
                self._unsent.pop(payload.message_id, None)
                self._artifacts.acknowledged(payload.message_id)
                self._wake.set()
            case MessageType.JOB_ARTIFACT_UPLOAD_URL:
                assert isinstance(payload, JobArtifactUploadUrlPayload)
                self._artifacts.links(payload)
            case MessageType.JOB_CANCEL:
                assert isinstance(payload, JobCancelPayload)
                with log_context(
                    job_id=payload.job_id, dispatch_id=payload.dispatch_id
                ):
                    self._cancel_job(payload)
            case _:
                raise ProtocolError(
                    f"unexpected server message: {envelope.message_type}"
                )

    def _cancel_job(self, request: JobCancelPayload) -> None:
        """Stop the job if it still runs here. The server repeats this; no harm."""
        cancel = self._cancels.get(
            (request.job_id, request.dispatch_id, request.lease_id)
        )
        if cancel is None:
            logger.info("ignoring a cancel of job %s: not running", request.job_id)
        elif not cancel.is_set():
            logger.info("stopping job %s: %s", request.job_id, request.reason)
            cancel.set()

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
        elif self._renewing:
            reason = "worker is changing what it offers"
        elif refusal := self._headed_refusal(dispatch):
            reason = refusal
        elif dispatch.execution.session_mode == "persistent" and not _keeps_sessions(
            self._config
        ):
            reason = "worker does not offer persistent sessions"
        else:
            self._unsettled.add(dispatch.lease_id)
            self._active_leases[dispatch.lease_id] = dispatch.job_id
            cancel = asyncio.Event()
            self._cancels[
                (dispatch.job_id, dispatch.dispatch_id, dispatch.lease_id)
            ] = cancel
            context = _run_context(dispatch)
            job = asyncio.create_task(self._run_job(dispatch, cancel), context=context)
            self._jobs.add(job)
            job.add_done_callback(
                lambda done: self._job_ended(done, dispatch), context=context
            )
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

    def _headed_refusal(self, dispatch: JobDispatchPayload) -> str | None:
        """Why a headed job goes back to the queue. For a worker that offers headed
        jobs only: any other fails one, which should not have come here."""
        if (
            dispatch.execution.mode != "headed"
            or "headed" not in self._config.capabilities.execution_modes
        ):
            return None
        if "headed" not in self._modes:
            return "worker does not offer headed jobs at the moment"
        return self._execution_manager.headed_problem()

    def _settled(self, dispatch: JobDispatchPayload) -> None:
        self._unsettled.discard(dispatch.lease_id)
        if self._renewing:
            self._wake.set()

    def _job_ended(self, job: asyncio.Task[None], dispatch: JobDispatchPayload) -> None:
        self._jobs.discard(job)
        self._settled(dispatch)
        self._active_leases.pop(dispatch.lease_id, None)
        self._cancels.pop(
            (dispatch.job_id, dispatch.dispatch_id, dispatch.lease_id), None
        )
        if not job.cancelled() and (error := job.exception()):
            logger.error(
                "job %s was not reported: %s\n%s",
                dispatch.job_id,
                type(error).__name__,
                frames_only(error),
            )
        self._wake.set()

    async def _run_job(
        self, dispatch: JobDispatchPayload, cancel: asyncio.Event
    ) -> None:
        """Run one dispatched job, whatever goes wrong inside the task."""
        execution_id = uuid4()
        bind_log_context(execution_id=execution_id)
        start_job_log(
            job_id=dispatch.job_id,
            attempt_number=dispatch.attempt_number,
            dispatch_id=dispatch.dispatch_id,
            execution_id=execution_id,
            worker_id=self._config.worker_id,
        )
        try:
            await self._run_granted_job(dispatch, execution_id, cancel)
        except Exception as error:  # noqa: BLE001
            # One job must not take the others down, and must not be left unreported.
            logger.error(
                "job %s failed unexpectedly: %s\n%s",
                dispatch.job_id,
                type(error).__name__,
                frames_only(error),
                extra={
                    "event": "run.finished",
                    "outcome": "failed",
                    "error_code": "EXECUTION_ERROR",
                },
            )
            await self._report_task_error(dispatch, execution_id)
        finally:
            self._executions.pop(dispatch.lease_id, None)
            self._session_runs.pop(dispatch.lease_id, None)

    async def _report_task_error(
        self, dispatch: JobDispatchPayload, execution_id: UUID
    ) -> None:
        """Tell the server the job failed, so that it is not stranded."""
        try:
            message_id, text = self._encode_with_id(
                MessageType.JOB_FAILED,
                JobFailedPayload(
                    job_id=dispatch.job_id,
                    dispatch_id=dispatch.dispatch_id,
                    lease_id=dispatch.lease_id,
                    execution_id=execution_id,
                    finished_at=datetime.now(UTC),
                    error_code="EXECUTION_ERROR",
                    error_message="the worker failed unexpectedly while running the job",
                ),
                correlation_id=dispatch.job_id,
            )
            log_step(
                "run.finished",
                "the worker failed while running the job",
                outcome="failed",
                error_code="EXECUTION_ERROR",
            )
            self._hold_files(message_id, dispatch, execution_id)
            await self._deliver(message_id, text)
        except Exception:  # noqa: BLE001
            logger.error("job %s could not be reported as failed", dispatch.job_id)

    async def _run_granted_job(
        self, dispatch: JobDispatchPayload, execution_id: UUID, cancel: asyncio.Event
    ) -> None:
        """Accept, wait for the server's grant, run, and report one job."""
        log_step(
            "run.accepted",
            "the worker accepted the job",
            workflow=dispatch.workflow.name,
            workflow_version=dispatch.workflow.version,
            mode=dispatch.execution.mode,
            timeout_seconds=dispatch.execution.timeout_seconds,
        )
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
        grant: asyncio.Future[JobLeaseRenewPayload] = (
            asyncio.get_running_loop().create_future()
        )
        self._grants[dispatch.lease_id] = grant
        try:
            # A job the API has not been told about is not run.
            if not await self._send_for_job(accepted):
                return
            answer = await self._wait_for_grant(grant, cancel)
        finally:
            self._grants.pop(dispatch.lease_id, None)
        if answer is None:
            # Not run, even if the grant is on its way. The server cancels a job that
            # was asked to stop, and queues any other again.
            await self._hand_back(
                dispatch,
                "the job was cancelled before it started"
                if cancel.is_set()
                else "no grant to run the job was received",
            )
            return
        if not answer.granted:
            # The server has already dealt with the dispatch: nothing to report.
            logger.warning(
                "the server did not grant the run of job %s", dispatch.job_id
            )
            return
        # The desktop may have gone since: nothing has begun, so another worker, or
        # this one later, can still run it.
        if refusal := self._headed_refusal(dispatch):
            logger.warning("handing job %s back: %s", dispatch.job_id, refusal)
            await self._hand_back(dispatch, refusal)
            return

        self._executions[dispatch.lease_id] = execution_id
        # What stops the run. One with a session has its own, set for a cut-off too.
        stop = self._shutdown
        if dispatch.execution.session_mode == "persistent":
            stop = asyncio.Event()
            if self._shutdown.is_set() or self._cut_off:
                stop.set()
            self._session_runs[dispatch.lease_id] = stop
        if dispatch.trace_id is not None:
            start_steps()
        log_step("run.granted", "the server let the run begin")
        logger.info("job %s started", dispatch.job_id, extra={"event": "run.started"})
        # Advisory: the job is running whether or not this arrives.
        await self._send_for_job(
            self._encode(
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
        )
        self._settled(dispatch)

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

        session = answer.session
        if session is None:
            result = await self._execution_manager.execute_job(
                dispatch, report, stop, cancel, self._captures
            )
        else:
            restore = session.restore
            result = await self._execution_manager.execute_job(
                dispatch,
                report,
                stop,
                cancel,
                self._captures,
                session=session,
                load_state=(
                    None if restore is None else partial(_load_state, restore.url)
                ),
            )
        if (
            result.error_code == "WORKER_SHUTDOWN"
            and stop.is_set()
            and not self._shutdown.is_set()
        ):
            result = replace(result, error_message=_CUT_OFF_MESSAGE)
        try:
            state = await self._save_state(session, result, stop)
            message_id, report_text, error_code = await self._encode_outcome(
                dispatch, execution_id, result, state
            )
        except BaseException:
            if result.trace is not None:
                result.trace.discard()
            raise
        outcome = (
            "cancelled" if result.cancelled else "failed" if error_code else "completed"
        )
        logger.info(
            "job %s %s",
            dispatch.job_id,
            outcome,
            extra={
                "event": "run.finished",
                "outcome": outcome,
                "error_code": error_code,
                "duration_ms": result.duration_ms,
            },
        )
        log_step(
            "run.finished",
            f"the run ended: {outcome}",
            outcome=outcome,
            error_code=error_code,
            duration_ms=result.duration_ms,
        )
        self._hold_files(message_id, dispatch, execution_id, result.trace)
        await self._deliver(
            message_id, report_text, first=self._encode_steps(dispatch, execution_id)
        )

    async def _save_state(
        self,
        session: SessionGrant | None,
        result: ExecutionResult,
        stop: asyncio.Event,
    ) -> SessionStateReport | None:
        """Upload the new state of a run that succeeded, before it is reported.

        Never raises for an upload that fails: the run keeps its result, and the
        server keeps the last good state. None for a run that has nothing to say.
        """
        if session is None or not result.success or result.cancelled:
            return None
        sealed = result.session_sealed
        if sealed is None:
            # Execution has said why in the log already.
            if result.session_not_saved is None:
                return None
            return SessionStateReport(saved=False, reason=result.session_not_saved)
        reason: SessionNotSavedReason
        if stop.is_set():
            reason = "shutdown"  # no time for it, or the session is no longer ours
        elif not session.save.url.startswith(("http://", "https://")):
            logger.warning("ignoring a session upload URL that is not http(s)")
            reason = "upload_failed"
        else:
            uploading = begin_step("upload")
            sending = in_background(partial(_put_state, session.save.url, sealed))
            if not await finishes_in_time(sending, stop, 0, _STATE_UPLOAD_SECONDS):
                reason = "shutdown" if stop.is_set() else "timeout"
            elif error := sending.exception():
                # Only its type: the URL carries a signature.
                logger.warning(
                    "the session state upload failed: %s", type(error).__name__
                )
                reason = "upload_failed"
            else:
                uploading.done()
                log_step("session.uploaded", "the session state was uploaded")
                return SessionStateReport(
                    saved=True,
                    version=session.save.version,
                    size_bytes=len(sealed),
                    checksum=session_snapshot.checksum(sealed),
                )
            uploading.done(ok=False)
        logger.warning("the session state was not saved: %s", reason)
        log_step("session.not_saved", f"the session was not saved: {reason}")
        return SessionStateReport(saved=False, reason=reason)

    def _encode_steps(
        self, dispatch: JobDispatchPayload, execution_id: UUID
    ) -> str | None:
        """The times of the run's steps, or None if the server did not ask for them."""
        steps = finished_steps()
        if not steps:
            return None
        return self._encode(
            MessageType.JOB_STEPS,
            JobStepsPayload(
                job_id=dispatch.job_id,
                dispatch_id=dispatch.dispatch_id,
                lease_id=dispatch.lease_id,
                execution_id=execution_id,
                steps=steps,
            ),
            correlation_id=dispatch.job_id,
        )

    def _hold_files(
        self,
        report_id: UUID,
        dispatch: JobDispatchPayload,
        execution_id: UUID,
        trace: StoredFile | None = None,
    ) -> None:
        """Keep what the run leaves until this report, its outcome, is acknowledged."""
        log = current_job_log()
        # Only of a run that began, and there is no time for it in a shutdown.
        if (
            log is None
            or dispatch.lease_id not in self._executions
            or self._shutdown.is_set()
        ):
            if trace is not None:
                trace.discard()
            return
        if trace is not None and not self._artifacts.has_room(trace):
            log_step("trace.dropped", "trace not kept: too many files wait for upload")
            trace.discard()
            trace = None
        # After the line above. The log goes first: it is small.
        files: list[RunFile] = [ArtifactFile(KIND_LOG, log.content())]
        if trace is not None:
            files.append(trace)
        self._artifacts.hold(report_id, dispatch, execution_id, files)

    async def _wait_for_grant(
        self, grant: asyncio.Future[JobLeaseRenewPayload], cancel: asyncio.Event
    ) -> JobLeaseRenewPayload | None:
        """The server's answer, or None if none came in time or before a stop."""
        stopping = asyncio.create_task(self._shutdown.wait())
        cancelled = asyncio.create_task(cancel.wait())
        try:
            await asyncio.wait(
                {grant, stopping, cancelled},
                timeout=_GRANT_WAIT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            stopping.cancel()
            cancelled.cancel()
        if grant.done() and not grant.cancelled():
            return grant.result()
        return None

    async def _hand_back(self, dispatch: JobDispatchPayload, reason: str) -> None:
        """Say that the job was not run. The server puts it back in the queue."""
        message_id, text = self._encode_with_id(
            MessageType.JOB_REJECTED,
            JobRejectedPayload(
                job_id=dispatch.job_id,
                dispatch_id=dispatch.dispatch_id,
                lease_id=dispatch.lease_id,
                reason=reason,
            ),
            correlation_id=dispatch.job_id,
        )
        await self._deliver(message_id, text)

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
        self, message_id: UUID, message: str, first: str | None = None
    ) -> None:
        """Send a report and keep it until the server acknowledges it.

        A send that succeeds says only that the bytes left. The report goes out
        again after a reconnect, as the same message, until its acknowledgement
        arrives. The server ignores a repeat it has already dealt with.

        ``first`` goes out before it, once, and may be lost. The report is kept before
        that: a server that ends the connection over it is still sent the report.
        """
        self._unsent[message_id] = message
        if first is not None:
            await self._send_for_job(first)
        await self._send_for_job(message)

    async def _send_held_reports(self) -> None:
        for message in list(self._unsent.values()):
            if not await self._send_for_job(message):
                return

    async def _encode_outcome(
        self,
        dispatch: JobDispatchPayload,
        execution_id: UUID,
        result: ExecutionResult,
        session_state: SessionStateReport | None = None,
    ) -> tuple[UUID, str, str | None]:
        """The report as ``_encode_with_id`` gives it, and the error code it carries."""
        # A server that names the attempt knows the field; another refuses it.
        launch_ms = None if dispatch.attempt_id is None else result.browser_launch_ms
        if result.cancelled:
            message_id, text = self._encode_with_id(
                MessageType.JOB_CANCELLED,
                JobCancelledPayload(
                    job_id=dispatch.job_id,
                    dispatch_id=dispatch.dispatch_id,
                    lease_id=dispatch.lease_id,
                    execution_id=execution_id,
                    finished_at=result.finished_at,
                    workflow_started=result.workflow_started,
                    browser_launch_ms=launch_ms,
                ),
                correlation_id=dispatch.job_id,
            )
            return message_id, text, result.error_code
        artifact_ids, checksums = await self._upload_screenshot(
            dispatch, result.screenshot
        )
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
                report = JobCompletedPayload(
                    job_id=dispatch.job_id,
                    dispatch_id=dispatch.dispatch_id,
                    lease_id=dispatch.lease_id,
                    execution_id=execution_id,
                    started_at=result.started_at,
                    finished_at=result.finished_at,
                    duration_ms=result.duration_ms,
                    result=result.result,
                    artifact_ids=artifact_ids,
                    artifact_checksums=checksums,
                    browser_launch_ms=launch_ms,
                    session_state=session_state,
                )
                while True:
                    try:
                        message_id, text = self._encode_with_id(
                            MessageType.JOB_COMPLETED, report, dispatch.job_id
                        )
                        return message_id, text, None
                    except ProtocolError:
                        # Too large. A result without a number for the metrics, or with
                        # an unchecked screenshot, is better than a lost one.
                        if report.browser_launch_ms is not None:
                            report.browser_launch_ms = None
                        elif report.artifact_checksums:
                            report.artifact_checksums = {}
                        else:
                            raise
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
        message_id, text = self._encode_with_id(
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
                artifact_checksums=checksums,
                workflow_started=result.workflow_started,
                browser_launch_ms=launch_ms,
            ),
            correlation_id=dispatch.job_id,
        )
        return message_id, text, failure[0]

    async def _upload_screenshot(
        self, dispatch: JobDispatchPayload, screenshot: bytes | None
    ) -> tuple[list[UUID], dict[UUID, str]]:
        """Upload if the server offered a URL; the job is reported either way.

        Returns what to report: the uploaded file's ID and, if asked for, its checksum.
        """
        upload = dispatch.screenshot_upload
        if screenshot is None or upload is None:
            return [], {}
        if not upload.url.startswith(("http://", "https://")):
            logger.warning("ignoring a screenshot upload URL that is not http(s)")
            return [], {}
        checksums: dict[UUID, str] = {}
        if upload.checksum is not None:
            digest = hashlib.sha256(screenshot).hexdigest()
            checksums[upload.artifact_id] = f"sha256:{digest}"
        uploading = begin_step("upload")
        try:
            sending = _put_in_background(upload.url, screenshot)
            if not await finishes_in_time(
                sending, self._shutdown, _UPLOAD_GRACE_SECONDS
            ):
                logger.warning(
                    "gave up on the screenshot upload for job %s", dispatch.job_id
                )
                uploading.done(ok=False)
                log_step("screenshot.dropped", "the screenshot was not uploaded")
                return [], {}
            sending.result()
        except Exception:  # noqa: BLE001
            # Best effort, whatever the storage or a proxy sends back.
            # The URL carries a signature, so it is not logged.
            logger.warning("screenshot upload failed for job %s", dispatch.job_id)
            uploading.done(ok=False)
            log_step("screenshot.dropped", "the screenshot could not be uploaded")
            return [], {}
        uploading.done()
        log_step("screenshot.uploaded", "the screenshot was uploaded")
        return [upload.artifact_id], checksums

    def _apply_server_config(self, payload: RegisteredPayload) -> None:
        self._heartbeat_interval_seconds = payload.heartbeat_interval_seconds
        self._lease_duration_seconds = payload.lease_duration_seconds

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
                resource_usage=self._usage.read(),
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
        return self._encode_with_id(message_type, payload, correlation_id)[1]

    def _encode_with_id(
        self,
        message_type: MessageType,
        payload: _Payload,
        correlation_id: UUID | None = None,
    ) -> tuple[UUID, str]:
        """The encoded message and its ``message_id``, which an acknowledgement quotes."""
        envelope = make_envelope(
            message_type=message_type,
            worker_id=self._config.worker_id,
            payload=payload,
            correlation_id=correlation_id,
        )
        return envelope.message_id, encode_message(envelope)
