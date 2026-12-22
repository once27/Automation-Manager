"""Browser execution environment for a worker installed directly on Windows.

Playwright and its browser run as the worker's own user, with no container around
them, so the Chromium sandbox is always on. Headless Chromium only.
"""

from __future__ import annotations

import asyncio

from playwright.async_api import Browser

from browserfleet_worker.environments.base import (
    BrowserEnvironment,
    DisplayUnavailable,
)
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.environments.headed_check import close_checked_browser

# How long one browser may take to open a page at startup, its launch included.
_CHECK_SECONDS = 60


class BrowserCheckError(RuntimeError):
    """An advertised browser cannot be used on this host."""


class WindowsNativeEnvironment(DockerLinuxEnvironment):
    """The container adapter's driver and launch, for a Windows host."""

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
    ) -> Browser:
        """Launch a sandboxed headless Chromium."""
        if not headless:
            raise DisplayUnavailable(
                "a windows_native worker cannot run headed jobs yet"
            )
        # The only browser whose sandbox is passed on, and checked, here.
        if browser_name.lower() != "chromium":
            raise ValueError("a windows_native worker runs chromium only")
        for argument in extra_args or ():
            # Any spelling Chromium takes. A single process has no renderer of its
            # own for the sandbox to be around.
            switch = argument.strip().lower().split("=")[0].lstrip("-")
            if "sandbox" in switch or switch == "single-process":
                raise ValueError(
                    f"a windows_native worker keeps the sandbox on: {argument} refused"
                )
        return await super().launch_browser(browser_name, headless, extra_args)

    def _sandbox_enabled(self) -> bool:
        return True  # whatever BROWSERFLEET_CHROMIUM_SANDBOX says


async def check_browsers(environment: BrowserEnvironment, browsers: list[str]) -> None:
    """Open a page in each browser, and close it again.

    A page, and not only the launch: the sandbox is around the process that draws
    it. Raises BrowserCheckError.
    """
    for browser_name in browsers:
        try:
            browser = None
            try:
                async with asyncio.timeout(_CHECK_SECONDS):
                    await environment.start()
                    browser = await environment.launch_browser(browser_name)
                    context = await environment.create_context(browser)
                    await context.new_page()
            finally:
                # Outside the limit above, which cancels only once: a close that
                # hangs after it would never end.
                if browser is not None:
                    await close_checked_browser(environment, browser)
        # Any: a driver that exits while starting raises a plain Exception.
        except Exception as error:
            raise BrowserCheckError(
                f"{browser_name} cannot be used on this host: "
                f"{str(error) or type(error).__name__}"
            ) from error
