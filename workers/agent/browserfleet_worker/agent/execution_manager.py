"""Execution manager orchestrating browser launch, workflow execution, and artifact collection."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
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

ProgressReporter = Callable[[int, str], Awaitable[None]]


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

    async def execute_job(
        self, dispatch: JobDispatchPayload, report: ProgressReporter | None = None
    ) -> ExecutionResult:
        """Execute a dispatched job to completion or structured failure.

        Never raises for a job that goes wrong: one bad job must not stop the worker.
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
            async with deadline:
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
            screenshot = await self._screenshot(page) if policy == "always" else None
            return outcome(result=result, screenshot=screenshot)
        except Exception as error:
            if deadline.expired():
                failure = (
                    "JOB_TIMEOUT",
                    f"execution exceeded deadline of {timeout_seconds} seconds",
                )
            elif isinstance(error, WorkflowError):
                failure = ("WORKFLOW_ERROR", str(error))
            else:
                logger.exception("job %s failed unexpectedly", dispatch.job_id)
                failure = (
                    "EXECUTION_ERROR",
                    f"unexpected browser execution error: {error}",
                )
            screenshot = await self._screenshot(page) if policy != "never" else None
            return outcome(error=failure, screenshot=screenshot)
        finally:
            if context is not None:
                await self._environment.close_context(context)
            if browser is not None:
                await self._environment.close_browser(browser)

    async def _screenshot(self, page: Page | None) -> bytes | None:
        """Best effort: a hung or broken page must not hold up the report."""
        if page is None:
            return None
        try:
            async with asyncio.timeout(_SCREENSHOT_TIMEOUT_SECONDS):
                return await self._environment.capture_screenshot(page)
        except Exception:
            logger.warning("could not capture a screenshot", exc_info=True)
            return None
