"""Linux Docker / Container browser execution environment using Playwright."""
# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
from collections.abc import Sequence
from contextlib import suppress
from contextvars import Context
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

# Private, because ``async_playwright()`` hands out nothing that can stop a driver
# until its start has succeeded. The Playwright version is pinned, and
# test_browser_processes.py runs this against the real one.
from playwright._impl.out_of_process import PlaywrightClient
from playwright.async_api import (
    Browser,
    BrowserContext,
    Playwright,
)
from playwright.async_api import (
    Error as PlaywrightError,
)

from browserfleet_worker.environments.base import (
    BrowserEnvironment,
    DisplayUnavailable,
)

logger = logging.getLogger(__name__)

# How long the driver may take to start; normally about a second. All jobs share
# one start, so this has nothing to do with any job's own timeout.
_DRIVER_START_SECONDS = 30
_DRIVER_KILL_SECONDS = 0.5  # for a killed driver to be gone; within a worker's stop
# How long one browser may take to launch; normally under a second. Without it the
# driver allows three minutes, also to a launch whose job has been reported.
_LAUNCH_SECONDS = 30
# Playwright records the driver's own errors in a trace with their stacks, which name
# folders of this host. Without frames nothing else changes, messages included.
_NO_DRIVER_STACKS = "--stack-trace-limit=0"
# Where Chromium on Linux looks for a proxy, in small or capital letters.
_PROXY_VARIABLES = ("http_proxy", "https_proxy", "all_proxy", "socks_server")


class DockerLinuxEnvironment(BrowserEnvironment):
    """Linux container execution adapter with headless Chromium default."""

    def __init__(self) -> None:
        self._playwright: Playwright | None = None
        self._client: PlaywrightClient | None = None
        self._starting: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start Playwright driver instance if not already running.

        A driver that has died is replaced. One that is only hung is not noticed.

        Jobs that need it together share one start. It goes on if a caller is
        cancelled, and fails for all of them if it takes too long; the next call
        then starts another.
        """
        if self._client is not None and self._client._close_promise.done():
            logger.error("the browser driver has stopped; starting another")
            _read_exit_error(self._client)
            self._playwright = self._client = None
        if self._playwright is not None:
            return
        if self._starting is None:
            # Not in the context of the job that needs it first: the driver keeps the
            # one it starts in, and calls the handlers of every later job in it.
            self._starting = asyncio.create_task(
                self._start_driver(), context=Context()
            )
            # Read even if every caller has gone, so that asyncio does not log it.
            self._starting.add_done_callback(lambda t: t.cancelled() or t.exception())
        await asyncio.shield(self._starting)

    async def _start_driver(self) -> None:
        _leave_out_driver_stacks()
        client = PlaywrightClient()
        seconds = _DRIVER_START_SECONDS  # as when this start began
        limit = asyncio.timeout(seconds)
        try:
            async with limit:
                started = await asyncio.shield(client._playwright)
            self._playwright, self._client = Playwright(started), client
            self._starting = None
        except BaseException as error:
            self._starting = None  # first, so that a new job does not join this one
            await _kill_driver(client)
            if limit.expired():
                message = f"the browser driver did not start in {seconds} seconds"
                logger.error("%s; stopped it", message)
                raise RuntimeError(message) from error
            raise

    async def stop(self) -> None:
        """Stop Playwright driver instance."""
        if self._starting is not None:
            starting = self._starting
            starting.cancel()
            await asyncio.wait({starting})
            self._starting = None
        if self._client is not None:
            try:
                await self._client.stop()
                _read_exit_error(self._client)  # it may have died before this
            except (PlaywrightError, OSError, RuntimeError) as error:
                logger.warning("error while stopping playwright driver: %s", error)
            finally:
                self._playwright = self._client = None

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Browser:
        """Launch a Chromium browser process inside container.

        Headless only: a container has no display of its own.
        """
        if not headless:
            raise DisplayUnavailable(
                "this worker has no display for a headed browser: "
                'provision it with environment "linux_headed"'
            )
        if self._playwright is None:
            await self.start()
        return await self._launch(
            browser_name, headless, extra_args, traces_dir=traces_dir
        )

    async def _launch(
        self,
        browser_name: str,
        headless: bool,
        extra_args: list[str] | None = None,
        *,
        traces_dir: Path | None = None,
        **options: Any,
    ) -> Browser:
        """Launch with the started driver; ``options`` go to every browser type."""
        assert self._playwright is not None
        if traces_dir is not None:
            options["traces_dir"] = traces_dir

        sandbox = self._sandbox_enabled()
        args = ["--disable-dev-shm-usage"]
        if not sandbox:
            args += ["--no-sandbox", "--disable-setuid-sandbox"]
        if extra_args:
            args.extend(extra_args)
        timeout = _LAUNCH_SECONDS * 1000  # Playwright counts milliseconds

        match browser_name.lower():
            case "chromium":
                return await self._playwright.chromium.launch(
                    headless=headless,
                    args=args,
                    chromium_sandbox=sandbox,
                    timeout=timeout,
                    **options,
                )
            case "firefox":
                return await self._playwright.firefox.launch(
                    headless=headless,
                    timeout=timeout,
                    **options,
                )
            case "webkit":
                return await self._playwright.webkit.launch(
                    headless=headless,
                    timeout=timeout,
                    **options,
                )
            case _:
                raise ValueError(f"unsupported browser: {browser_name}")

    def browser_proxies(self) -> list[tuple[str, int | None]]:
        """Those in the environment, which Chromium on Linux uses by itself."""
        found: list[tuple[str, int | None]] = []
        for name in (*_PROXY_VARIABLES, *map(str.upper, _PROXY_VARIABLES)):
            value = os.environ.get(name, "").strip()
            try:
                url = urlsplit(value if "://" in value else f"//{value}")
                host, port = url.hostname, url.port
            except ValueError:
                continue  # Chromium cannot use it either
            if not host:
                continue
            found.append((host, port))
            with suppress(ValueError):  # not an address
                found.append((str(ipaddress.ip_address(host)), port))
        return list(dict.fromkeys(found))

    def _sandbox_enabled(self) -> bool:
        """Whether Chromium is launched with its sandbox."""
        # The worker image turns it on. Elsewhere it stays off, because many hosts
        # and CI runners cannot create it.
        return os.environ.get("BROWSERFLEET_CHROMIUM_SANDBOX") == "1"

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

    async def kill_browser(self, browser: Any) -> None:
        """Kill this browser's process and its children, and no other.

        The driver does it. It started the process, so it has its id, knows whether
        it has already ended, and goes on serving the other browsers. The call is
        internal to Playwright, as the client above is.
        """
        try:
            await browser._impl_obj._channel.killForTests()
        except PlaywrightError:
            if browser.is_connected():
                raise  # otherwise it is already gone

    async def capture_screenshot(self, page: Any) -> bytes | None:
        """Capture PNG screenshot from the page."""
        return await self._picture(page)

    async def capture_masked_screenshot(
        self, page: Any, mask: Sequence[Any]
    ) -> bytes | None:
        return await self._picture(page, mask=list(mask))

    async def _picture(self, page: Any, **options: Any) -> bytes | None:
        if page is None:
            return None
        try:
            return await page.screenshot(type="png", full_page=False, **options)
        except (PlaywrightError, OSError, RuntimeError) as error:
            logger.warning("failed to capture failure screenshot: %s", error)
            return None


def _leave_out_driver_stacks() -> None:
    """For the driver that is started next: it gets a copy of this environment."""
    options = os.environ.get("NODE_OPTIONS", "")
    if not options.endswith(_NO_DRIVER_STACKS):  # the last one counts
        os.environ["NODE_OPTIONS"] = f"{options} {_NO_DRIVER_STACKS}".lstrip()


def _read_exit_error(client: PlaywrightClient) -> None:
    """Read why a driver ended by itself, so that asyncio does not log it."""
    ended = cast("asyncio.Future[None]", client._transport.on_error_future)  # pyright: ignore[reportUnknownMemberType]
    if ended.done():
        ended.exception()


async def _kill_driver(client: PlaywrightClient) -> None:
    """End a driver whose start failed, hung or was given up."""
    starting = client._playwright
    process = getattr(client._transport, "_proc", None)
    if process is None:
        starting.cancel()  # this also ends a process that is just being created
    else:
        client._transport.request_stop()  # so that its end is not taken for a crash
        with suppress(ProcessLookupError):
            process.kill()
    # It ends with an error that is expected. Read it whenever it comes, also after
    # the wait below, so that asyncio does not log it as never retrieved.
    starting.add_done_callback(lambda t: t.cancelled() or t.exception())
    await asyncio.wait({starting}, timeout=_DRIVER_KILL_SECONDS)
