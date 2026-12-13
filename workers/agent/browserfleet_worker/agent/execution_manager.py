"""Execution manager orchestrating browser launch, workflow execution, and artifact collection."""

from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from playwright.async_api import Browser, BrowserContext, Page
from playwright.async_api import Error as PlaywrightError

from browserfleet_worker.environments.base import BrowserEnvironment
from browserfleet_worker.protocol import JobDispatchPayload
from browserfleet_worker.workflows.base import WorkflowError, WorkflowNotFoundError
from browserfleet_worker.workflows.registry import WorkflowRegistry, default_registry

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """Outcome of one job execution attempt."""

    success: bool
    result: dict[str, Any]
    error_code: str | None
    error_message: str | None
    screenshot_base64: str | None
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

    async def execute_job(self, dispatch: JobDispatchPayload) -> ExecutionResult:
        """Execute a dispatched job to completion or structured failure."""
        started_at = datetime.now(UTC)
        browser: Browser | None = None
        context: BrowserContext | None = None
        page: Page | None = None
        screenshot_base64: str | None = None

        # Verify workflow is approved before launching browser
        try:
            workflow = self._registry.get(
                dispatch.workflow.name, dispatch.workflow.version
            )
        except WorkflowNotFoundError as error:
            finished_at = datetime.now(UTC)
            duration_ms = int((finished_at - started_at).total_seconds() * 1000)
            return ExecutionResult(
                success=False,
                result={},
                error_code="WORKFLOW_NOT_APPROVED",
                error_message=str(error),
                screenshot_base64=None,
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=duration_ms,
            )

        timeout_seconds = dispatch.execution.timeout_seconds
        headless = dispatch.execution.mode == "headless"
        browser_name = dispatch.execution.browser

        try:
            async with asyncio.timeout(timeout_seconds):
                browser = await self._environment.launch_browser(
                    browser_name=browser_name,
                    headless=headless,
                )
                context = await self._environment.create_context(browser)
                assert context is not None
                page = await context.new_page()

                # Execute approved workflow
                result = await workflow.run(page, dispatch.input)

                finished_at = datetime.now(UTC)
                duration_ms = int((finished_at - started_at).total_seconds() * 1000)
                return ExecutionResult(
                    success=True,
                    result=result,
                    error_code=None,
                    error_message=None,
                    screenshot_base64=None,
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=duration_ms,
                )
        except TimeoutError:
            finished_at = datetime.now(UTC)
            duration_ms = int((finished_at - started_at).total_seconds() * 1000)
            if page is not None and dispatch.artifact_policy.screenshots != "never":
                raw_bytes = await self._environment.capture_screenshot(page)
                if raw_bytes:
                    screenshot_base64 = base64.b64encode(raw_bytes).decode("ascii")
            return ExecutionResult(
                success=False,
                result={},
                error_code="JOB_TIMEOUT",
                error_message=f"execution exceeded deadline of {timeout_seconds} seconds",
                screenshot_base64=screenshot_base64,
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=duration_ms,
            )
        except WorkflowError as error:
            finished_at = datetime.now(UTC)
            duration_ms = int((finished_at - started_at).total_seconds() * 1000)
            if page is not None and dispatch.artifact_policy.screenshots != "never":
                raw_bytes = await self._environment.capture_screenshot(page)
                if raw_bytes:
                    screenshot_base64 = base64.b64encode(raw_bytes).decode("ascii")
            return ExecutionResult(
                success=False,
                result={},
                error_code="WORKFLOW_ERROR",
                error_message=str(error),
                screenshot_base64=screenshot_base64,
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=duration_ms,
            )
        except (PlaywrightError, OSError, RuntimeError, ValueError) as error:
            finished_at = datetime.now(UTC)
            duration_ms = int((finished_at - started_at).total_seconds() * 1000)
            if page is not None and dispatch.artifact_policy.screenshots != "never":
                raw_bytes = await self._environment.capture_screenshot(page)
                if raw_bytes:
                    screenshot_base64 = base64.b64encode(raw_bytes).decode("ascii")
            return ExecutionResult(
                success=False,
                result={},
                error_code="EXECUTION_ERROR",
                error_message=f"unexpected browser execution error: {error}",
                screenshot_base64=screenshot_base64,
                started_at=started_at,
                finished_at=finished_at,
                duration_ms=duration_ms,
            )
        finally:
            if context is not None:
                await self._environment.close_context(context)
            if browser is not None:
                await self._environment.close_browser(browser)
