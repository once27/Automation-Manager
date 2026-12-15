"""Execution manager orchestrating browser launch, workflow execution, and artifact collection."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from playwright.async_api import Browser, BrowserContext, Page

from browserfleet_worker.environments.base import BrowserEnvironment
from browserfleet_worker.protocol import JobDispatchPayload
from browserfleet_worker.workflows.base import WorkflowError, WorkflowNotFoundError
from browserfleet_worker.workflows.registry import WorkflowRegistry, default_registry

logger = logging.getLogger(__name__)


_MAX_ERROR_MESSAGE = 2000
_SCREENSHOT_TIMEOUT_SECONDS = 10
# How much longer each step may take once a shutdown is requested.
_SCREENSHOT_GRACE_SECONDS = 1.5
_CLOSE_GRACE_SECONDS = 1  # for the context, and again for the browser

ProgressReporter = Callable[[int, str], Awaitable[None]]


async def finishes_in_time[T](
    work: asyncio.Future[T], shutdown: asyncio.Event | None, grace_seconds: float
) -> bool:
    """Wait for ``work``; once a shutdown is requested, only a grace period more.

    Returns False, having cancelled ``work``, if it did not finish.
    """
    try:
        if shutdown is not None:
            requested = asyncio.create_task(shutdown.wait())
            try:
                await asyncio.wait({work, requested}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                requested.cancel()
        await asyncio.wait({work}, timeout=None if shutdown is None else grace_seconds)
    finally:
        finished = work.done()
        if not finished:
            work.cancel()
    return finished


@asynccontextmanager
async def _interrupted_by(shutdown: asyncio.Event | None) -> AsyncGenerator[None]:
    """Cancel the enclosed block, raising TimeoutError, if a shutdown is requested."""
    async with asyncio.timeout(None) as scope:

        async def expire(event: asyncio.Event) -> None:
            await event.wait()
            scope.reschedule(asyncio.get_running_loop().time())

        watcher = None if shutdown is None else asyncio.create_task(expire(shutdown))
        try:
            yield
        finally:
            if watcher is not None:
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


class ExecutionManager:
    """Executes validated jobs using an isolated browser context and approved workflows."""

    def __init__(
        self,
        environment: BrowserEnvironment,
        registry: WorkflowRegistry | None = None,
    ) -> None:
        self._environment = environment
        self._registry = registry or default_registry()

    def approved_workflows(self) -> list[tuple[str, str]]:
        """The ``(name, version)`` pairs this worker will run, for registration."""
        return self._registry.approved()

    async def close(self) -> None:
        """Stop the browser runtime once no more jobs will run."""
        await self._environment.stop()

    async def execute_job(
        self,
        dispatch: JobDispatchPayload,
        report: ProgressReporter | None = None,
        shutdown: asyncio.Event | None = None,
    ) -> ExecutionResult:
        """Execute a dispatched job to completion or structured failure.

        Never raises for a job that goes wrong: one bad job must not stop the worker.

        Setting ``shutdown`` interrupts browser startup and the workflow. Once the
        job has a result or a failure it keeps it: the screenshot and the cleanup
        still run, each with a limited grace period.
        """
        started_at = datetime.now(UTC)

        def outcome(
            *,
            result: dict[str, Any] | None = None,
            error: tuple[str, str] | None = None,
            screenshot: bytes | None = None,
        ) -> ExecutionResult:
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
            )

        # Refuse before launching a browser.
        try:
            workflow = self._registry.get(
                dispatch.workflow.name, dispatch.workflow.version
            )
        except WorkflowNotFoundError as error:
            return outcome(error=("WORKFLOW_NOT_APPROVED", str(error)))
        if dispatch.execution.session_mode != "ephemeral":
            return outcome(
                error=("SESSION_MODE_UNSUPPORTED", "only ephemeral sessions are supported")
            )

        browser: Browser | None = None
        context: BrowserContext | None = None
        page: Page | None = None
        timeout_seconds = dispatch.execution.timeout_seconds
        policy = dispatch.artifact_policy.screenshots
        deadline = asyncio.timeout(timeout_seconds)
        try:
            async with _interrupted_by(shutdown), deadline:
                browser = await self._environment.launch_browser(
                    browser_name=dispatch.execution.browser,
                    headless=dispatch.execution.mode == "headless",
                )
                context = await self._environment.create_context(browser)
                assert context is not None
                page = await context.new_page()
                if report is not None:
                    await report(25, "browser ready")
                    await report(50, "running workflow")
                result = await workflow.run(page, dispatch.input)
            screenshot = (
                await self._screenshot(page, shutdown) if policy == "always" else None
            )
            return outcome(result=result, screenshot=screenshot)
        except Exception as error:
            # Decided here, before any await: a shutdown that arrives later, say
            # during the screenshot, does not change why the job failed.
            stopping = shutdown is not None and shutdown.is_set()
            if deadline.expired():
                failure = (
                    "JOB_TIMEOUT",
                    f"execution exceeded deadline of {timeout_seconds} seconds",
                )
            elif stopping:
                # Includes a browser that Ctrl+C killed before the cancel landed.
                failure = (
                    "WORKER_SHUTDOWN",
                    "the worker was shut down while the job was running",
                )
            elif isinstance(error, WorkflowError):
                failure = ("WORKFLOW_ERROR", str(error))
            else:
                logger.exception("job %s failed unexpectedly", dispatch.job_id)
                failure = (
                    "EXECUTION_ERROR",
                    f"unexpected browser execution error: {error}",
                )
            screenshot = None
            if policy != "never" and failure[0] != "WORKER_SHUTDOWN":
                screenshot = await self._screenshot(page, shutdown)
            return outcome(error=failure, screenshot=screenshot)
        finally:
            if context is not None:
                await self._close(
                    "browser context",
                    self._environment.close_context(context),
                    shutdown,
                )
            if browser is not None:
                await self._close(
                    "browser", self._environment.close_browser(browser), shutdown
                )

    async def _close(
        self,
        what: str,
        closing: Coroutine[Any, Any, None],
        shutdown: asyncio.Event | None,
    ) -> None:
        """Close one thing; a failure here must not cost the job its outcome."""
        task = asyncio.create_task(closing)
        if not await finishes_in_time(task, shutdown, _CLOSE_GRACE_SECONDS):
            logger.warning("gave up closing the %s", what)
        elif error := task.exception():
            logger.warning("could not close the %s: %s", what, error)

    async def _screenshot(
        self, page: Page | None, shutdown: asyncio.Event | None
    ) -> bytes | None:
        """Best effort: a hung or broken page must not hold up the report."""
        if page is None:
            return None

        async def capture() -> bytes | None:
            async with asyncio.timeout(_SCREENSHOT_TIMEOUT_SECONDS):
                return await self._environment.capture_screenshot(page)

        task = asyncio.create_task(capture())
        if not await finishes_in_time(task, shutdown, _SCREENSHOT_GRACE_SECONDS):
            logger.warning("gave up on the screenshot to shut down")
            return None
        try:
            return task.result()
        except Exception:
            logger.warning("could not capture a screenshot", exc_info=True)
            return None
