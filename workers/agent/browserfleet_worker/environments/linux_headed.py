"""Linux browser execution environment that can also show a browser on a display."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import signal
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import UUID

from playwright._impl.out_of_process import PlaywrightClient
from playwright.async_api import Browser

from browserfleet_worker.environments.display import VirtualDisplay
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment


class LinuxHeadedEnvironment(DockerLinuxEnvironment):
    """Runs each headed browser on a virtual display of its own.

    A headless launch is the Linux container's, unchanged, and starts no display.
    """

    supports_headed = True

    def __init__(
        self,
        *,
        framebuffer_in_file: bool = False,
        display_parent: Path | None = None,
    ) -> None:
        """``framebuffer_in_file`` is for tests: it writes every screen to disk.

        ``display_parent`` is the viewer folder, when the live viewer is on.
        """
        super().__init__()
        self._framebuffer_in_file = framebuffer_in_file
        self._display_parent = display_parent
        self._displays: set[VirtualDisplay] = set()  # from before they start
        self._display_of: dict[Any, VirtualDisplay] = {}  # by browser

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Browser:
        """Launch a browser; a headed one together with its display."""
        if headless:
            return await super().launch_browser(
                browser_name, True, extra_args, traces_dir
            )
        await self.start()
        display = VirtualDisplay(
            framebuffer_in_file=self._framebuffer_in_file,
            parent=self._display_parent,
        )
        self._displays.add(display)
        try:
            await display.start()
            browser = await self._launch(
                browser_name,
                False,
                extra_args,
                traces_dir=traces_dir,
                env=display.browser_environment(),
            )
        except BaseException:
            await self._end(display)
            raise
        self._display_of[browser] = display
        return browser

    def label_browser(self, browser: Any, job_id: UUID) -> None:
        display = self._display_of.get(browser)
        if display is not None:  # a headless browser has none
            display.label(job_id)

    async def close_browser(self, browser: Any) -> None:
        """Close the browser, then its display; the display also if this is given up."""
        try:
            await super().close_browser(browser)
        finally:
            await self._end(self._display_of.pop(browser, None))

    async def kill_browser(self, browser: Any) -> None:
        """Kill the browser, and stop its display even if that fails."""
        try:
            await super().kill_browser(browser)
        finally:
            await self._end(self._display_of.pop(browser, None))

    async def stop(self) -> None:
        """Stop the driver, then every display that is left.

        A browser that loses its display while it starts can hang for 10 seconds, and
        the driver would wait for it. So a display ends last, and before that the
        driver kills the browsers that are left: closing one that is still starting
        can take longer than the second this is given.
        """
        client = self._client
        try:
            if self._displays and client is not None:
                _have_browsers_killed(client)
            await super().stop()
        finally:
            # Also when this is cancelled while it waits. Read only now: a launch that
            # was under way may have added one.
            displays = list(self._displays)
            self._displays.clear()
            self._display_of.clear()
            if displays and client is not None:
                # Again, if it still runs: the first may have come before a browser.
                _have_browsers_killed(client)
            await asyncio.gather(*(display.stop() for display in displays))

    async def _end(self, display: VirtualDisplay | None) -> None:
        if display is not None:
            await display.stop()
            self._displays.discard(display)


def _have_browsers_killed(client: PlaywrightClient) -> None:
    """Ask a driver to end, and to kill its browsers rather than close them.

    The end of its input has the driver close them. SIGINT asks for the same again,
    which it takes as an order to kill; without a browser it ignores the signal.
    Internal to Playwright, as the client is: test_linux_headed.py runs the real one.
    """
    client._transport.request_stop()
    with suppress(ProcessLookupError):  # it has ended
        client._transport._proc.send_signal(signal.SIGINT)
