"""Synthetic demo workflow for Phase 4 execution slice validation."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from browserfleet_worker.workflows.base import WorkflowExecutionError


class DemoExtractionWorkflow:
    """Extracts structured text and metadata from a target web fixture."""

    async def run(self, page: Page, input_payload: dict[str, Any]) -> dict[str, Any]:
        """Navigate to target URL, extract title and test payload, and return result."""
        url = input_payload.get("url")
        if not url or not isinstance(url, str):
            raise WorkflowExecutionError("input_payload must contain a non-empty 'url' string")
        # file:, chrome: and similar would read the worker's own machine.
        if urlsplit(url.strip()).scheme.lower() not in ("http", "https"):
            raise WorkflowExecutionError("'url' must be an http or https address")

        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            status_code = response.status if response else 0

            title = await page.title()

            # Optional extract content selector
            selector = input_payload.get("extract_selector", "body")
            content_element = page.locator(selector).first
            content_text = ""
            if await content_element.count() > 0:
                content_text = (await content_element.inner_text()).strip()

            items: list[str] = []
            item_locator = page.locator("[data-item]")
            count = await item_locator.count()
            for i in range(min(count, 50)):
                items.append((await item_locator.nth(i).inner_text()).strip())

            return {
                "url": url,
                "status_code": status_code,
                "title": title,
                "content_preview": content_text[:200],
                "items": items,
                "items_count": len(items),
            }
        except (PlaywrightError, OSError, ValueError) as error:
            raise WorkflowExecutionError(f"demo workflow failed: {error}") from error
