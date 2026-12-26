"""Browser execution environment for a worker installed directly on Windows.

Playwright and its browser run as the worker's own user, with no container around
them, so the Chromium sandbox is always on. Chromium only; headed only on the desktop of a
signed-in user, while it is shown and unlocked.

Job pages go through an HTTP proxy only when PROXY_URL_VARIABLE names one, and else
connect directly: Chromium reads none of the HTTPS_PROXY variables that the worker's
own connection and uploads use, and is told to leave Windows' proxy settings alone.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
from pathlib import Path
from typing import Any

from playwright.async_api import Browser

from browserfleet_worker.environments import windows_desktop
from browserfleet_worker.environments.base import (
    BrowserEnvironment,
    DisplayUnavailable,
)
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.environments.headed_check import close_checked_browser

logger = logging.getLogger(__name__)

# How long one browser may take to open a page at startup, its launch included.
_CHECK_SECONDS = 60
# Between two looks at a clipboard that could not be emptied, and how often it is tried
# on a usable desktop: a program that keeps it for a minute is not asked for ever.
_CLEAR_RETRY_SECONDS = 1
_CLEAR_RETRIES = 60

# Neither name may end in "_PROXY": urllib, and so the worker's connection, would
# take it for a proxy in the environment and no longer read the system's.
PROXY_URL_VARIABLE = "BROWSERFLEET_BROWSER_PROXY_URL"
PROXY_BYPASS_VARIABLE = "BROWSERFLEET_BROWSER_PROXY_BYPASS"

_PROXY_URL = re.compile(
    r"http://(\[[0-9a-f:.]+\]|[a-z0-9._-]+):([0-9]{1,5})/?", re.IGNORECASE
)
# No "<", which would let "<-loopback>" in, and no ";", which separates rules.
_BYPASS_ENTRY = re.compile(r"[A-Za-z0-9._*:/\[\]-]+")
# One that names a host, with a port or not: no address, network or pattern.
_BYPASS_NAME = re.compile(r"(?=.*[A-Za-z])[A-Za-z0-9._-]+(:[0-9]+)?")
# As Playwright writes them into a command line, which its errors quote.
_PROXY_SWITCH = re.compile(r"(--proxy-(?:server|bypass-list)=)\S*")
_REDACTED = "[redacted]"
# The last part of a host that Chromium reads as an IPv4 address, in any form.
_NUMBER = re.compile(r"[0-9]+|0x[0-9a-f]*", re.IGNORECASE)
# Without it Chromium follows Windows' own settings, automatic detection included, and
# a proxy fetches pages past the firewall rules. "--no-proxy-server" does not do it in
# the headless shell.
_DIRECT = "--proxy-server=direct://"


def _is_odd_address(host: str) -> bool:
    """True for an IPv4 address that is not written as a.b.c.d.

    Chromium takes 10.5 or 0x0a000005 and writes it in another way in its errors,
    where ``public_error`` would not find it.
    """
    if _NUMBER.fullmatch(host.removesuffix(".").rsplit(".", 1)[-1]) is None:
        return False
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return True
    return False


def _browser_proxy() -> dict[str, str] | None:
    """Playwright's ``proxy`` option from the environment, or None without one.

    No error quotes a setting: it can hold a password.
    """
    value = os.environ.get(PROXY_URL_VARIABLE)
    if not value:
        return None
    match = _PROXY_URL.fullmatch(value)
    if match is None or not 0 < int(match[2]) < 65536 or _is_odd_address(match[1]):
        raise ValueError(
            f"{PROXY_URL_VARIABLE} must be http://host:port, "
            "with no user name or password, and an IPv4 address as a.b.c.d"
        )
    # Unless a loopback name is bypassed, Playwright adds "<-loopback>", which
    # sends loopback and link-local requests to the proxy, past the host firewall.
    bypass = ["localhost"]
    for entry in os.environ.get(PROXY_BYPASS_VARIABLE, "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        if _BYPASS_ENTRY.fullmatch(entry) is None:
            raise ValueError(
                f"{PROXY_BYPASS_VARIABLE} must be a comma-separated list of host "
                "names, addresses or networks"
            )
        # A name covers its subdomains, as in NO_PROXY. To Chromium it is one host.
        name = entry.lstrip(".")
        if _BYPASS_NAME.fullmatch(name):
            bypass += [name, f".{name}"]
        else:
            bypass.append(entry)
    return {
        "server": f"http://{match[1]}:{match[2]}",
        "bypass": ",".join(dict.fromkeys(bypass)),
    }


def _spellings(name: str) -> set[str]:
    """``name``, and for an IPv6 address or network also as Chromium prints it."""
    address, slash, prefix = name.replace("[", "").replace("]", "").partition("/")
    try:
        parsed = ipaddress.IPv6Address(address)
    except ValueError:
        return {name}
    found = {name, f"{parsed}{slash}{prefix}"}
    if parsed.ipv4_mapped is not None:
        # Python may write the last 32 bits as an IPv4 address. Chromium does not.
        low = int(parsed) & 0xFFFFFFFF
        found.add(f"::ffff:{low >> 16:x}:{low & 0xFFFF:x}{slash}{prefix}")
    return found


def _private_names(proxy: dict[str, str]) -> list[str]:
    """The proxy's host and the bypassed ones, bare, the longest first."""
    server = proxy["server"].removeprefix("http://").rsplit(":", 1)[0]
    names = _spellings(server.strip("[]"))
    for entry in proxy["bypass"].split(","):
        if entry.lstrip(".") == "localhost":  # ours, and no secret
            continue
        name = entry.split("://")[-1]
        name = re.sub(r"^([^:]+|\[.*\]):[0-9]+$", r"\1", name)  # without a port
        names |= _spellings(name.strip("[]").lstrip("*."))
    return sorted(filter(None, names), key=len, reverse=True)


class BrowserCheckError(RuntimeError):
    """An advertised browser cannot be used on this host."""


def _clipboard_problem() -> str:
    problem = windows_desktop.read_desktop().problem
    return problem or "another program may be holding it"


class WindowsNativeEnvironment(DockerLinuxEnvironment):
    """The container adapter's driver and launch, for a Windows host."""

    # The command turns it off for a worker that does not offer headed jobs.
    supports_headed = True

    def __init__(self) -> None:
        super().__init__()
        self._proxy = _browser_proxy()  # a bad setting stops the worker at startup
        self._clipboard_owed = False  # it still has to be emptied
        self._clipboard_number: int | None = None  # of what has to go
        self._clearing_later: asyncio.Task[None] | None = None

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Browser:
        """Launch a sandboxed Chromium; a headed one on the user's desktop."""
        if not headless and (problem := self.headed_problem()) is not None:
            raise DisplayUnavailable(problem)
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
        if headless:
            return await super().launch_browser(
                browser_name, True, extra_args, traces_dir
            )
        # This browser's own copies must stay. Its job clears the desktop at its end.
        self._stop_clearing_later()
        await self.start()
        return await self._launch(
            browser_name, False, extra_args, traces_dir=traces_dir
        )

    def headed_problem(self) -> str | None:
        if not self.supports_headed:
            return "this windows_native worker does not offer headed jobs"
        problem = windows_desktop.read_desktop().problem
        return problem and f"no usable desktop for a headed browser: {problem}"

    async def clear_shared_desktop(self, *, after_job: bool = False) -> None:
        """The clipboard outlives the browser that filled it.

        Windows refuses while the session is locked. What a job left is then tried
        again until the next headed browser opens, and when the worker stops. What was
        there before a job is a person's, or owed since an earlier job.
        """
        self._stop_clearing_later()
        if after_job:
            self._clipboard_owed = True
            self._clipboard_number = windows_desktop.clipboard_number()
        emptied = False
        try:
            emptied = await windows_desktop.clear_clipboard()
        finally:  # also when a job that is interrupted cuts it short
            if emptied:
                self._clipboard_owed = False
            else:
                logger.warning(
                    "could not empty the clipboard: %s%s",
                    _clipboard_problem(),
                    "; it is tried again" if self._clipboard_owed else "",
                )
            if self._clipboard_owed:
                self._clearing_later = asyncio.create_task(self._clear_later())

    def _stop_clearing_later(self) -> None:
        if self._clearing_later is not None:
            self._clearing_later.cancel()
            self._clearing_later = None

    async def _clear_later(self) -> None:
        """Empty the clipboard once the desktop can be used, and only of what was
        there before: whoever unlocks it may have copied something since."""
        number = self._clipboard_number
        tries = 0
        while tries < _CLEAR_RETRIES:
            await asyncio.sleep(_CLEAR_RETRY_SECONDS)
            if not windows_desktop.read_desktop().usable:
                continue
            now = windows_desktop.clipboard_number()
            if None not in (number, now) and now != number:
                self._clipboard_owed = False
                logger.info(
                    "the clipboard is left alone: something was copied since a headed "
                    "job could not empty it"
                )
                return
            tries += 1
            if await windows_desktop.clear_clipboard(number):
                self._clipboard_owed = False
                logger.info("what a headed job left on the clipboard is gone")
                return
        logger.warning(
            "the clipboard still holds what a headed job left: %s; it is tried again "
            "at the next headed job, or when the worker stops",
            _clipboard_problem(),
        )

    async def stop(self) -> None:
        self._stop_clearing_later()
        if not self._clipboard_owed:
            await super().stop()
            return
        # Beside the driver's stop, so that the worker does not take longer.
        clearing = asyncio.create_task(
            windows_desktop.clear_clipboard(self._clipboard_number)
        )
        try:
            await super().stop()
        finally:
            if await clearing:
                self._clipboard_owed = False
            else:
                logger.warning(
                    "the worker stops, and the clipboard still holds what a headed "
                    "job left: %s",
                    _clipboard_problem(),
                )

    async def _launch(
        self,
        browser_name: str,
        headless: bool,
        extra_args: list[str] | None = None,
        **options: Any,
    ) -> Browser:
        if self._proxy is not None:
            options["proxy"] = self._proxy
        else:
            extra_args = [*(extra_args or ()), _DIRECT]
        return await super()._launch(browser_name, headless, extra_args, **options)

    def public_error(self, error: BaseException) -> str:
        """Without the proxy and the bypassed names: a launch error quotes the
        command line, and Chromium's own lines. The worker's log keeps them."""
        text = str(error)
        if self._proxy is None:
            return text
        text = _PROXY_SWITCH.sub(rf"\1{_REDACTED}", text)
        for name in _private_names(self._proxy):
            # A whole name: a proxy called "proxy" is not cut out of "proxy-server".
            text = re.sub(
                rf"(?<![\w-]){re.escape(name)}(?![\w-])",
                _REDACTED,
                text,
                flags=re.IGNORECASE,
            )
        return text

    def browser_proxies(self) -> list[tuple[str, int | None]]:
        """Not the bypassed names: those are sites, which a job may well visit."""
        if self._proxy is None:
            return []
        host, port = self._proxy["server"].removeprefix("http://").rsplit(":", 1)
        return [(name, int(port)) for name in sorted(_spellings(host.strip("[]")))]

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
