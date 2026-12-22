"""Demo workflow for the Phase 6 crash demonstration.

Its only effect is one GET to the job's own URL, which the demo's server counts. It is
registered in two versions; whether a job may be retried automatically is the API's
`retry_safe` flag on the version, not something this class knows.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from browserfleet_worker.workflows.base import WorkflowExecutionError

# Longer than the 40 s the demo's page holds its first reply, so that reply is still
# in flight when the demo kills the container.
GOTO_TIMEOUT_MS = 120_000


class SideEffectDemoWorkflow:
    """Visits the given http(s) URL once and returns its status and title."""

    async def run(self, page: Page, input_payload: dict[str, Any]) -> dict[str, Any]:
        url = input_payload.get("url")
        if not url or not isinstance(url, str):
            raise WorkflowExecutionError("input_payload must contain a non-empty 'url' string")
        # file:, chrome: and similar would read the worker's own machine.
        if urlsplit(url.strip()).scheme.lower() not in ("http", "https"):
            raise WorkflowExecutionError("'url' must be an http or https address")
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=GOTO_TIMEOUT_MS)
            return {
                "url": url,
                "status_code": response.status if response else 0,
                "title": await page.title(),
            }
        except (PlaywrightError, OSError, ValueError) as error:
            raise WorkflowExecutionError(f"side effect demo failed: {error}") from error
