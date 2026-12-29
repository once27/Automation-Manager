"""Execution manager orchestrating browser launch, workflow execution, and artifact collection."""

from __future__ import annotations

import asyncio
import logging
import os
import traceback
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, cast

from playwright.async_api import Browser, BrowserContext, Locator, Page, StorageState
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from browserfleet_worker import session_snapshot
from browserfleet_worker.agent.artifact_uploader import StoredFile, in_background
from browserfleet_worker.agent.run_steps import begin_step, fail_open_steps
from browserfleet_worker.agent.trace_recorder import TraceRecorder, trace_wanted
from browserfleet_worker.capture_folder import CaptureFolders
from browserfleet_worker.environments.base import (
    BrowserEnvironment,
    DisplayUnavailable,
)
from browserfleet_worker.job_log import log_step
from browserfleet_worker.job_secrets import (
    JobSecrets,
    SecretError,
    is_exact_origin,
    load_secret_folder,
    open_job_secrets,
)
from browserfleet_worker.protocol import (
    ERROR_SESSION_RESTORE_FAILED,
    ERROR_SESSION_UNAVAILABLE,
    JobDispatchPayload,
    SessionGrant,
    SessionNotSavedReason,
)
from browserfleet_worker.workflows.base import (
    SecretWorkflow,
    Workflow,
    WorkflowError,
    WorkflowNotFoundError,
    declared_secrets,
    failure_reason,
)
from browserfleet_worker.workflows.checksum import registry_checksums
from browserfleet_worker.workflows.registry import WorkflowRegistry, default_registry

logger = logging.getLogger(__name__)


_MAX_ERROR_MESSAGE = 2000
_SCREENSHOT_TIMEOUT_SECONDS = 10
# How much longer each step may take once a shutdown is requested.
_SCREENSHOT_GRACE_SECONDS = 1.5
_CLOSE_GRACE_SECONDS = 1  # for the context, and again for the browser
# Without a shutdown: closing one job's context and browser together. Normally well
# under a second. A browser that takes longer is killed, so that a job always ends.
_CLOSE_SECONDS = 30
_KILL_SECONDS = 5
# Clearing what a headed job left on a shared desktop. After a shutdown it goes on
# by itself if it has not finished.
_CLEAR_SECONDS = 2
_CLEAR_GRACE_SECONDS = 0.1
# How long an interrupted job waits for the browser it was launching, in order to
# close it before it frees its slot. After that it is closed whenever it comes.
_LATE_LAUNCH_SECONDS = 5
# Reading a session's state out of the browser, and sealing it: each this long at most.
_CAPTURE_SECONDS = 30
_SEAL_SECONDS = 30

_NO_DISPLAY_HERE = (
    "this worker cannot run a headed job: it has no display. "
    'Headed jobs need a worker that offers "headed", provisioned as "linux_headed" '
    'or "windows_native"'
)
_CANCELLED = ("JOB_CANCELLED", "the job was stopped on request")

ProgressReporter = Callable[[int, str], Awaitable[None]]
# The sealed bytes of the state to restore. The client fetches them.
SessionLoader = Callable[[], Awaitable[bytes]]


class _RestoreFailed(Exception):
    """The run did not get the saved state of its session into the browser.

    ``unreadable`` says that the state itself cannot be opened or read, which blocks
    the session until it is reset. Otherwise the run only did not get it this time.

    ``reason`` is a fixed code or an error's type name. Nothing else of the error is
    kept, also not as this one's context: it can quote the state.
    """

    def __init__(self, reason: str, *, unreadable: bool = True) -> None:
        super().__init__(reason)
        self.reason = reason
        self.unreadable = unreadable


def frames_only(error: BaseException) -> str:
    """Where an error was raised, without its text or its causes: for an error from
    a running job, whose text can quote the job's input."""
    return "".join(traceback.format_tb(error.__traceback__)).rstrip()


async def finishes_in_time[T](
    work: asyncio.Future[T],
    shutdown: asyncio.Event | None,
    grace_seconds: float,
    limit_seconds: float | None = None,
) -> bool:
    """Wait for ``work``; once a shutdown is requested, only a grace period more.

    ``limit_seconds`` is the longest wait without a shutdown. Returns False, having
    cancelled ``work``, if it did not finish.
    """
    try:
        if shutdown is None:
            await asyncio.wait({work}, timeout=limit_seconds)
        else:
            requested = asyncio.create_task(shutdown.wait())
            try:
                await asyncio.wait(
                    {work, requested},
                    timeout=limit_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                requested.cancel()
            if shutdown.is_set():
                await asyncio.wait({work}, timeout=grace_seconds)
    finally:
        finished = work.done()
        if not finished:
            work.cancel()
    return finished


@asynccontextmanager
async def _interrupted_by(
    *requests: asyncio.Event | None,
    deadline: asyncio.Timeout,
    came_first: list[asyncio.Event],
) -> AsyncGenerator[None]:
    """Cancel the enclosed block, raising TimeoutError, once any event is set.

    The events go into ``came_first`` in the order they were set, except those set
    after the ``deadline`` had passed: the block may take a while to stop.
    """
    async with asyncio.timeout(None) as scope:

        async def expire(event: asyncio.Event) -> None:
            await event.wait()
            if not deadline.expired():
                came_first.append(event)
            if not scope.expired():  # a cancel and a shutdown can come together
                scope.reschedule(asyncio.get_running_loop().time())

        watchers = [asyncio.create_task(expire(e)) for e in requests if e is not None]
        try:
            yield
        finally:
            for watcher in watchers:
                watcher.cancel()


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """Outcome of one job execution attempt."""

    success: bool
    result: dict[str, Any]
    error_code: str | None
    error_message: str | None
    screenshot: bytes | None
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    cancelled: bool = False  # stopped on request: neither a result nor a failure
    workflow_started: bool = False
    browser_launch_ms: int | None = None  # None if the browser did not start
    trace: StoredFile | None = None  # whoever gets the result has to discard it
    # Of a persistent run that succeeded, one of the two: the new state, encrypted,
    # for the client to upload, or why there is none.
    session_sealed: bytes | None = field(default=None, repr=False)
    session_not_saved: SessionNotSavedReason | None = None


def _session_problem(
    dispatch: JobDispatchPayload, session: SessionGrant | None
) -> str | None:
    """Why the grant's session cannot be used for this run, or None."""
    if session is None:
        return "the server sent no session for this run"
    if (
        dispatch.execution.browser.lower() != "chromium"
        or session.browser != "chromium"
    ):
        return "a session runs in chromium only"
    if not all(is_exact_origin(origin) for origin in session.origins):
        return "a website of the session is not an exact origin"
    try:
        # Now, not after a run whose state could then not be saved.
        session_snapshot.decode_key(session.save.key.get_secret_value())
    except session_snapshot.SessionSnapshotError:
        return "the key to save the session with is not usable"
    return None


def _bound_to(session: SessionGrant, version: int) -> bytes:
    return session_snapshot.associated_data(
        tenant_id=session.associated.tenant_id,
        session_id=session.session_id,
        generation=session.associated.generation,
        version=version,
    )


async def _saved_state(
    session: SessionGrant, load_state: SessionLoader | None
) -> StorageState | None:
    """The state to begin with; None for a session that has none yet."""
    restore = session.restore
    if restore is None:
        return None
    if load_state is None:
        raise _RestoreFailed("not_loaded", unreadable=False)
    sealed: bytes | None = None
    reason = ""
    unreadable = False
    try:
        sealed = await load_state()
    except session_snapshot.SessionSnapshotError as error:
        # An object over the size limit, which nothing will ever read.
        reason, unreadable = error.reason, True
    except Exception as error:  # noqa: BLE001
        reason = type(error).__name__
    # Raised outside the except blocks, so that no error is attached as the context.
    if sealed is None:
        raise _RestoreFailed(reason, unreadable=unreadable)
    try:
        return await asyncio.to_thread(
            session_snapshot.open_state,
            sealed,
            browser=session.browser,
            origins=session.origins,
            key=session_snapshot.decode_key(restore.key.get_secret_value()),
            associated=_bound_to(session, restore.version),
        )
    except session_snapshot.SessionSnapshotError as error:
        # A key of the wrong length is the grant's fault, not the saved state's.
        reason, unreadable = error.reason, error.reason != "bad_key"
    except Exception as error:  # noqa: BLE001
        # Such as no memory: nothing says that the state is bad.
        reason = type(error).__name__
    raise _RestoreFailed(reason, unreadable=unreadable)


def _failed(launching: asyncio.Task[Browser]) -> bool:
    """The launch has ended and opened no browser."""
    return launching.done() and bool(launching.cancelled() or launching.exception())


class ExecutionManager:
    """Executes validated jobs using an isolated browser context and approved workflows."""

    def __init__(
        self,
        environment: BrowserEnvironment,
        registry: WorkflowRegistry | None = None,
    ) -> None:
        """Raises SecretFolderError if the folder of secrets cannot be used."""
        self._environment = environment
        self._registry = registry or default_registry()
        self._secrets = load_secret_folder(os.environ)
        self._uses_secrets = any(
            declared_secrets(self._registry.get(*key))
            for key in self._registry.approved()
        )
        if self._secrets is not None:
            for warning in self._secrets.warnings():
                logger.warning("%s", warning)
            # Not for an empty folder, which every installed worker has.
            if self._secrets.names and not self._uses_secrets:
                logger.warning(
                    "no approved workflow of this worker uses secrets, so it takes "
                    "no job with secrets"
                )
        self._late: set[asyncio.Task[None]] = set()  # keeps them from being collected

    def approved_workflows(self) -> list[tuple[str, str]]:
        """The ``(name, version)`` pairs this worker will run, for registration."""
        return self._registry.approved()

    def workflow_checksums(self) -> dict[str, dict[str, str]]:
        """The checksum of each approved workflow's code, for registration."""
        return registry_checksums(self._registry)

    def secret_names(self) -> list[str]:
        """The names of the secrets to register: none unless a job could use one."""
        if self._secrets is None or not self._uses_secrets:
            return []
        return self._secrets.names

    def headed_problem(self) -> str | None:
        """Why a headed job cannot run here right now, or None."""
        return self._environment.headed_problem()

    async def close(self) -> None:
        """Stop the browser runtime once no more jobs will run."""
        await self._environment.stop()

    async def execute_job(
        self,
        dispatch: JobDispatchPayload,
        report: ProgressReporter | None = None,
        shutdown: asyncio.Event | None = None,
        cancel: asyncio.Event | None = None,
        captures: CaptureFolders | None = None,
        session: SessionGrant | None = None,
        load_state: SessionLoader | None = None,
    ) -> ExecutionResult:
        """Execute a dispatched job to completion or structured failure.

        Never raises for a job that goes wrong: one bad job must not stop the worker.

        Setting ``shutdown`` interrupts browser startup and the workflow. Once the
        job has a result or a failure it keeps it: the screenshot and the cleanup
        still run, each with a limited grace period.

        Setting ``cancel`` interrupts the same two for this job alone, and likewise
        changes nothing once there is a result or a failure. It does not shorten the
        cleanup: the worker goes on, and must not leave a browser behind.

        Whichever of ``shutdown``, ``cancel`` and the job's deadline comes first is
        the one reported. However the job ends, a browser that does not close within
        ``_CLOSE_SECONDS`` is killed, so that the job is reported.

        A trace is recorded in a folder of ``captures``, if the dispatch wants one.

        The secrets that the dispatch names are read before a browser starts. Their
        values are removed from the result, the error and every log line, masked in a
        screenshot, and no trace is recorded.

        A persistent run needs ``session``, the grant's, and ``load_state`` if that
        has a state to restore. It never runs without the state that was asked for,
        saves a new one only after the workflow returned, and records no trace,
        which would hold the whole state.
        """
        started_at = datetime.now(UTC)
        workflow_started = False
        launch_ms: int | None = None
        secrets: JobSecrets | None = None

        def outcome(
            *,
            result: dict[str, Any] | None = None,
            error: tuple[str, str] | None = None,
            screenshot: bytes | None = None,
            cancelled: bool = False,
            state: tuple[bytes | None, SessionNotSavedReason | None] = (None, None),
        ) -> ExecutionResult:
            if secrets is not None:
                # Before anything is cut to length: a cut value is not found.
                if error is not None:
                    error = (error[0], secrets.clean_text(error[1]))
                try:
                    result = None if result is None else secrets.clean(result)
                except (TypeError, ValueError, RecursionError):
                    # Not passed on: its text form could hold a value. Nor is the
                    # error logged: its frames do.
                    result = None
                    error = (
                        "RESULT_NOT_SERIALIZABLE",
                        "the workflow result cannot be encoded as JSON",
                    )
                    state = (None, None)
            finished_at = datetime.now(UTC)
            return ExecutionResult(
                success=error is None,
                result=result or {},
                error_code=error[0] if error else None,
                error_message=(error[1] or error[0])[:_MAX_ERROR_MESSAGE] if error else None,
                screenshot=screenshot,
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=int((finished_at - started_at).total_seconds() * 1000),
                cancelled=cancelled,
                workflow_started=workflow_started,
                browser_launch_ms=launch_ms,
                session_sealed=state[0],
                session_not_saved=state[1],
            )

        # Refuse before launching a browser.
        try:
            workflow = self._registry.get(
                dispatch.workflow.name, dispatch.workflow.version
            )
        except WorkflowNotFoundError as error:
            return outcome(error=("WORKFLOW_NOT_APPROVED", str(error)))
        persistent = dispatch.execution.session_mode == "persistent"
        if persistent:
            # Its own say, beside the server's: only reviewed code is given a login.
            if getattr(workflow, "keeps_session", False) is not True:
                return outcome(
                    error=(
                        "SESSION_MODE_UNSUPPORTED",
                        "this workflow does not keep a session",
                    )
                )
            if problem := _session_problem(dispatch, session):
                return outcome(error=(ERROR_SESSION_UNAVAILABLE, problem))
        else:
            session = None  # never a state for a run that did not ask for one

        headed = dispatch.execution.mode == "headed"
        if headed and not self._environment.supports_headed:
            # Never run headless, and never on a display this process only inherits.
            return outcome(error=("DISPLAY_UNAVAILABLE", _NO_DISPLAY_HERE))

        if cancel is not None and cancel.is_set():
            return outcome(error=_CANCELLED, cancelled=True)

        browser: Browser | None = None
        context: BrowserContext | None = None
        page: Page | None = None
        launching: asyncio.Task[Browser] | None = None
        trace: TraceRecorder | None = None
        traces_dir: Path | None = None
        came_first: list[asyncio.Event] = []
        timeout_seconds = dispatch.execution.timeout_seconds
        policy = dispatch.artifact_policy.screenshots
        deadline = asyncio.timeout(timeout_seconds)

        async def with_trace(ended: ExecutionResult) -> ExecutionResult:
            """The outcome, already settled, with the trace if it is to be kept."""
            if trace is None:
                return ended
            if dispatch.artifact_policy.trace != "always" and (
                ended.cancelled or ended.success
            ):
                trace.not_wanted(
                    # Not "the run": its result can still be refused as too large.
                    "the run was cancelled"
                    if ended.cancelled
                    else "the workflow succeeded"
                )
                return ended
            return replace(ended, trace=await trace.save(shutdown))

        try:
            # The cancel is named first: set together, it wins.
            async with (
                _interrupted_by(
                    cancel, shutdown, deadline=deadline, came_first=came_first
                ),
                deadline,
            ):
                declared = declared_secrets(workflow)
                if declared or dispatch.secrets:
                    # In a thread: a slow disk must not hold up heartbeats.
                    opened = await in_background(
                        partial(
                            open_job_secrets,
                            self._secrets,
                            dispatch.workflow.name.strip(),
                            declared,
                            dispatch.secrets,
                        )
                    )
                    opened.hide_in_logs()
                    secrets = opened
                if (persistent or secrets is not None) and trace_wanted(dispatch):
                    # It would hold the whole state, or the values.
                    kept_from = "a session" if persistent else "secrets"
                    log_step(
                        "trace.dropped",
                        f"trace not kept: no trace is recorded with {kept_from}",
                    )
                elif captures is not None and trace_wanted(dispatch):
                    trace = TraceRecorder(
                        captures, self._environment.browser_proxies()
                    )
                    traces_dir = await trace.prepare()
                if headed:  # not part of the launch, whose time is reported
                    await self._environment.clear_shared_desktop()
                launch = begin_step("browser_launch")
                await self._environment.start()
                # Its own task: interrupted, the driver may still finish the launch,
                # and only the answer to this call gives us the browser to close.
                launching = asyncio.create_task(
                    self._environment.launch_browser(
                        browser_name=dispatch.execution.browser,
                        headless=not headed,
                        traces_dir=traces_dir,
                    )
                )
                browser = await asyncio.shield(launching)
                launch_ms = launch.done()
                log_step(
                    "browser.started", "the browser started", duration_ms=launch_ms
                )
                try:
                    self._environment.label_browser(browser, dispatch.job_id)
                except Exception as error:  # noqa: BLE001
                    # The live viewer cannot show it; the job does not need that.
                    logger.warning(
                        "job %s cannot be shown in the viewer: %s",
                        dispatch.job_id,
                        error,
                    )
                assert browser is not None
                context = await self._new_context(browser, session, load_state)
                assert context is not None
                if trace is not None:
                    await trace.start(context)
                page = await context.new_page()
                if report is not None:
                    await report(25, "browser ready")
                    await report(50, "running workflow")
                workflow_started = True
                log_step("workflow.started", "the workflow started")
                running = begin_step("workflow")
                if secrets is None:
                    result = await cast(Workflow, workflow).run(page, dispatch.input)
                else:
                    result = await cast(SecretWorkflow, workflow).run_with_secrets(
                        page, dispatch.input, secrets
                    )
                running.done()
                log_step("workflow.finished", "the workflow finished")
            screenshot = (
                await self._screenshot(page, shutdown, secrets)
                if policy == "always"
                else None
            )
            state = (
                (None, None)
                if session is None
                else await self._capture_state(context, session, shutdown)
            )
            return await with_trace(
                outcome(result=result, screenshot=screenshot, state=state)
            )
        except Exception as error:
            fail_open_steps()
            # Decided here, before any await: a shutdown or a cancel that arrives
            # later, say during the screenshot, does not change why the job failed.
            if came_first:
                cancelled = came_first[0] is cancel
                stopping = not cancelled
            else:  # the deadline came first, or the job failed by itself
                stopping = shutdown is not None and shutdown.is_set()
                cancelled = cancel is not None and cancel.is_set()
            if deadline.expired() and not came_first:
                failure = (
                    "JOB_TIMEOUT",
                    f"execution exceeded deadline of {timeout_seconds} seconds",
                )
            elif cancelled:
                return await with_trace(outcome(error=_CANCELLED, cancelled=True))
            elif stopping:
                # Includes a browser that Ctrl+C killed before the cancel landed.
                failure = (
                    "WORKER_SHUTDOWN",
                    "the worker was shut down while the job was running",
                )
            elif isinstance(error, _RestoreFailed):
                code, problem = (
                    (ERROR_SESSION_RESTORE_FAILED, "could not be restored")
                    if error.unreadable
                    else (ERROR_SESSION_UNAVAILABLE, "was not available")
                )
                logger.warning(
                    "job %s: the session state %s: %s",
                    dispatch.job_id,
                    problem,
                    error.reason,
                )
                log_step("session.restore_failed", f"the session {problem}")
                failure = (code, f"the saved state of the session {problem}")
            elif isinstance(error, DisplayUnavailable):
                # Before the workflow began; the operator has to fix the display.
                logger.error("job %s: %s", dispatch.job_id, error)
                failure = ("DISPLAY_UNAVAILABLE", str(error))
            elif isinstance(error, SecretError):
                # Its text names the workflow's own fields, never a value or a page.
                logger.warning("job %s: %s", dispatch.job_id, str(error))
                if workflow_started:
                    log_step("workflow.failed", str(error))
                failure = (error.code, str(error))
            elif isinstance(error, WorkflowError):
                # Not its message: a workflow may quote the job's input in it.
                cause = error.__cause__ or error
                logger.warning(
                    "job %s: workflow failed: %s\n%s",
                    dispatch.job_id,
                    failure_reason(cause),
                    frames_only(cause),
                )
                log_step("workflow.failed", failure_reason(cause))
                failure = ("WORKFLOW_ERROR", str(error))
            elif workflow_started:
                name = type(error).__name__
                logger.error(
                    "job %s failed unexpectedly: %s\n%s",
                    dispatch.job_id,
                    name,
                    frames_only(error),
                )
                log_step("workflow.failed", name)
                failure = (
                    "EXECUTION_ERROR",
                    f"unexpected browser execution error: {name}",
                )
            else:
                # Its text, unlike any other browser error's: nothing here has seen the
                # job's input yet, and only the text says "sandboxing failed".
                logger.error(
                    "job %s failed unexpectedly: %s",
                    dispatch.job_id,
                    str(error),
                    exc_info=error,
                )
                # Not even that text: it can name the host's proxy or display.
                log_step("browser.failed", "the browser could not be made ready")
                text = self._environment.public_error(error)
                failure = (
                    "EXECUTION_ERROR",
                    f"unexpected browser execution error: {text}",
                )
            screenshot = None
            if policy != "never" and failure[0] != "WORKER_SHUTDOWN":
                screenshot = await self._screenshot(page, shutdown, secrets)
            return await with_trace(outcome(error=failure, screenshot=screenshot))
        finally:
            if browser is not None:
                closing = begin_step("browser_close")
                closing.done(ok=await self._close_browser(context, browser, shutdown))
            elif launching is not None:
                await self._close_late_browser(launching, shutdown)
            if headed and launching is not None and not _failed(launching):
                await self._clear_shared_desktop(shutdown)
            if trace is not None:
                await trace.clean(shutdown)
            if secrets is not None:
                secrets.stop_hiding()  # once the browser has gone

    async def _new_context(
        self,
        browser: Browser,
        session: SessionGrant | None,
        load_state: SessionLoader | None,
    ) -> BrowserContext:
        """The job's own context, with the saved state of its session if it has one."""
        state = None if session is None else await _saved_state(session, load_state)
        if state is None:
            if session is not None:
                log_step("session.new", "the session has no saved state yet")
            return await self._environment.create_context(browser)
        reason: str
        try:
            context = await self._environment.create_context(
                browser, {"storage_state": state}
            )
        except Exception as error:  # noqa: BLE001
            # Its text quotes what could not be set.
            reason = type(error).__name__
            # A slow or full machine says nothing about the state.
            of_the_machine = isinstance(error, MemoryError | PlaywrightTimeoutError)
        else:
            log_step("session.restored", "the saved state of the session was restored")
            return context
        # The state is to blame only if the browser can do the same without it.
        unreadable = not of_the_machine and await self._makes_a_context(browser)
        raise _RestoreFailed(reason, unreadable=unreadable)

    async def _makes_a_context(self, browser: Browser) -> bool:
        """Whether the browser still works. The context made to see it is closed at
        once: no workflow runs in it."""
        try:
            if not browser.is_connected():
                return False
            context = await self._environment.create_context(browser)
            await self._environment.close_context(context)
        except Exception as error:  # noqa: BLE001
            logger.warning("the browser made no context: %s", type(error).__name__)
            return False
        return True

    async def _capture_state(
        self,
        context: BrowserContext,
        session: SessionGrant,
        shutdown: asyncio.Event | None,
    ) -> tuple[bytes | None, SessionNotSavedReason | None]:
        """The sealed state after a successful run, or why there is none.

        Never raises for a state that cannot be saved: the run keeps its result. No
        time for it in a shutdown.
        """

        def not_saved(
            reason: SessionNotSavedReason, detail: str
        ) -> tuple[None, SessionNotSavedReason]:
            # ``detail`` is a fixed code or a type name, never an error's text.
            logger.warning("the session state was not saved: %s (%s)", reason, detail)
            log_step("session.not_saved", f"the session was not saved: {reason}")
            return None, reason

        def stopping() -> bool:
            return shutdown is not None and shutdown.is_set()

        if stopping():
            return not_saved("shutdown", "not begun")

        async def read() -> StorageState:
            return await context.storage_state(indexed_db=True)

        reading = asyncio.create_task(read())
        if not await finishes_in_time(reading, shutdown, 0, _CAPTURE_SECONDS):
            return not_saved("shutdown" if stopping() else "timeout", "capture")
        if error := reading.exception():
            return not_saved("capture_failed", type(error).__name__)

        sealing = asyncio.create_task(
            asyncio.to_thread(
                session_snapshot.seal_state,
                reading.result(),
                browser=session.browser,
                origins=session.origins,
                key=session_snapshot.decode_key(session.save.key.get_secret_value()),
                associated=_bound_to(session, session.save.version),
            )
        )
        if not await finishes_in_time(sealing, shutdown, 0, _SEAL_SECONDS):
            return not_saved("shutdown" if stopping() else "timeout", "seal")
        if error := sealing.exception():
            if not isinstance(error, session_snapshot.SessionSnapshotError):
                return not_saved("capture_failed", type(error).__name__)
            too_large = error.reason == "too_large"
            return not_saved(
                "too_large" if too_large else "capture_failed", error.reason
            )
        return sealing.result(), None

    async def _clear_shared_desktop(self, shutdown: asyncio.Event | None) -> None:
        """Once the job's browser has gone; its failure does not cost the outcome."""
        clearing = asyncio.create_task(
            self._environment.clear_shared_desktop(after_job=True)
        )
        if await finishes_in_time(
            clearing, shutdown, _CLEAR_GRACE_SECONDS, _CLEAR_SECONDS
        ) and (error := clearing.exception()):
            logger.warning("could not clear the desktop after a job: %s", error)

    async def _close_late_browser(
        self, launching: asyncio.Task[Browser], shutdown: asyncio.Event | None
    ) -> None:
        """Close the browser of an interrupted launch, whenever it comes.

        Waits for that only for a limited time, so that the job can be reported.
        """
        if _failed(launching):
            return  # the launch itself failed, and that is being reported

        async def close() -> None:
            try:
                browser = await launching
            except Exception as error:  # noqa: BLE001
                # Its text, as for any launch that fails.
                logger.info("an interrupted browser launch failed: %s", str(error))
                return
            await self._close_browser(None, browser, shutdown)

        closing = asyncio.create_task(close())
        self._late.add(closing)
        closing.add_done_callback(self._late.discard)
        # Giving up this wait cancels neither the launch nor the closing.
        launched = asyncio.create_task(asyncio.wait({launching}))
        if await finishes_in_time(
            launched, shutdown, _CLOSE_GRACE_SECONDS, _LATE_LAUNCH_SECONDS
        ):
            await asyncio.wait({closing})
        else:
            logger.warning("a browser is still launching; it is closed once it has")

    async def _close_browser(
        self,
        context: BrowserContext | None,
        browser: Browser,
        shutdown: asyncio.Event | None,
    ) -> bool:
        """Close a job's context and browser, or kill the browser if it hangs.

        Returns whether it closed by itself.

        After a shutdown nothing is killed here: each close gets its grace, and the
        browsers end with the driver.
        """

        def stopping() -> bool:
            return shutdown is not None and shutdown.is_set()

        loop = asyncio.get_running_loop()
        close_by = loop.time() + _CLOSE_SECONDS
        closed = context is None or await self._close(
            "browser context",
            self._environment.close_context(context),
            shutdown,
            _CLOSE_SECONDS,
        )
        if closed or stopping():
            closed = await self._close(
                "browser",
                self._environment.close_browser(browser),
                shutdown,
                max(0, close_by - loop.time()),
            )
        if closed or stopping():
            return closed

        logger.warning("killing a browser that did not close in %s s", _CLOSE_SECONDS)
        killing = asyncio.create_task(self._environment.kill_browser(browser))
        if not await finishes_in_time(
            killing, shutdown, _CLOSE_GRACE_SECONDS, _KILL_SECONDS
        ):
            logger.error("gave up killing a browser; it may still be running")
        elif error := killing.exception():
            logger.error("could not kill a browser: %s", error)
        return False

    async def _close(
        self,
        what: str,
        closing: Coroutine[Any, Any, None],
        shutdown: asyncio.Event | None,
        limit_seconds: float,
    ) -> bool:
        """Close one thing; a failure here must not cost the job its outcome.

        Returns False if it did not finish.
        """
        task = asyncio.create_task(closing)
        if not await finishes_in_time(
            task, shutdown, _CLOSE_GRACE_SECONDS, limit_seconds
        ):
            logger.warning("gave up closing the %s", what)
            return False
        if error := task.exception():
            logger.warning("could not close the %s: %s", what, error)
        return True

    async def _screenshot(
        self,
        page: Page | None,
        shutdown: asyncio.Event | None,
        secrets: JobSecrets | None,
    ) -> bytes | None:
        """Best effort: a hung or broken page must not hold up the report. Fields
        that were given a secret are covered."""
        if page is None:
            return None
        taking = begin_step("screenshot")
        filled: list[Locator] = [] if secrets is None else secrets.fields

        async def capture() -> bytes | None:
            async with asyncio.timeout(_SCREENSHOT_TIMEOUT_SECONDS):
                if filled:
                    return await self._environment.capture_masked_screenshot(
                        page, filled
                    )
                return await self._environment.capture_screenshot(page)

        task = asyncio.create_task(capture())
        if not await finishes_in_time(task, shutdown, _SCREENSHOT_GRACE_SECONDS):
            taking.done(ok=False)
            logger.warning("gave up on the screenshot to shut down")
            return None
        try:
            picture = task.result()
            taking.done(ok=picture is not None)
            return picture
        except Exception as error:  # noqa: BLE001
            taking.done(ok=False)
            # Without its text, which can quote the page, and without its context:
            # that is why the job failed, which can quote the job's input.
            logger.warning(
                "could not capture a screenshot: %s\n%s",
                failure_reason(error),
                frames_only(error),
            )
            log_step("screenshot.dropped", "no screenshot could be taken")
            return None
