"""Linux Docker / Container browser execution environment using Playwright."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from playwright.async_api import (
    Browser,
    BrowserContext,
    Playwright,
    async_playwright,
)
from playwright.async_api import (
    Error as PlaywrightError,
)

from browserfleet_worker.environments.base import BrowserEnvironment

logger = logging.getLogger(__name__)


class DockerLinuxEnvironment(BrowserEnvironment):
    """Linux container execution adapter with headless Chromium default."""

    def __init__(self) -> None:
        self._playwright: Playwright | None = None
        self._starting = asyncio.Lock()

    async def start(self) -> None:
        """Start Playwright driver instance if not already running."""
        async with self._starting:  # jobs running together share one driver
            if self._playwright is None:
                self._playwright = await async_playwright().start()

    async def stop(self) -> None:
        """Stop Playwright driver instance."""
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except (PlaywrightError, OSError, RuntimeError) as error:
                logger.warning("error while stopping playwright driver: %s", error)
            finally:
                self._playwright = None

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
    ) -> Browser:
        """Launch a Chromium browser process inside container."""
        if self._playwright is None:
            await self.start()
        assert self._playwright is not None

        # The worker image turns the sandbox on. Elsewhere it stays off, because
        # many hosts and CI runners cannot create it.
        sandbox = os.environ.get("BROWSERFLEET_CHROMIUM_SANDBOX") == "1"
        args = ["--disable-dev-shm-usage"]
        if not sandbox:
            args += ["--no-sandbox", "--disable-setuid-sandbox"]
        if extra_args:
            args.extend(extra_args)

        match browser_name.lower():
            case "chromium":
                return await self._playwright.chromium.launch(
                    headless=headless,
                    args=args,
                    chromium_sandbox=sandbox,
                )
            case "firefox":
                return await self._playwright.firefox.launch(
                    headless=headless,
                )
            case "webkit":
                return await self._playwright.webkit.launch(
                    headless=headless,
                )
            case _:
                raise ValueError(f"unsupported browser: {browser_name}")

    async def create_context(
        self,
        browser: Any,
        options: dict[str, Any] | None = None,
    ) -> BrowserContext:
        """Create an ephemeral, isolated browser context."""
        opts = dict(options or {})
        return await browser.new_context(**opts)

    async def close_context(self, context: Any) -> None:
        """Close context and all associated pages."""
        if context is not None:
            try:
                await context.close()
            except (PlaywrightError, OSError, RuntimeError) as error:
                logger.warning("error closing browser context: %s", error)

    async def close_browser(self, browser: Any) -> None:
        """Close browser process."""
        if browser is not None:
            try:
                await browser.close()
            except (PlaywrightError, OSError, RuntimeError) as error:
                logger.warning("error closing browser: %s", error)

    async def capture_screenshot(self, page: Any) -> bytes | None:
        """Capture PNG screenshot from the page."""
        if page is None:
            return None
        try:
            return await page.screenshot(type="png", full_page=False)
        except (PlaywrightError, OSError, RuntimeError) as error:
            logger.warning("failed to capture failure screenshot: %s", error)
            return None
