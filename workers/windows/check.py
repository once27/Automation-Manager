"""Check what an installed Windows worker needs, without connecting to anything.

check.py                   open Chromium headless, and read that it is sandboxed
check.py --config <path>   the worker must accept this worker.json
check.py --blocked         Chromium must be refused the link-local addresses, by
                           the firewall rules of check_firewall.ps1. With no IPv4
                           route to them, the IPv6 refusal alone proves the rules

install.ps1 runs the first under a temporary service account, as the worker will
run, and the second as administrator. Each prints "ok:" or "FAILED:" lines and
exits 0 or 1. It runs with the interpreter's -I -S, as launch.py does, and takes its
imports from the release it is in.
"""

import asyncio
import importlib
import re
import sys
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

# -I leaves the script's own folder off the import path.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import launch

launch.prepare(launch.RELEASE)

import psutil
from browserfleet_worker.config import ConfigError, load_config
from browserfleet_worker.environments.base import BrowserEnvironment
from browserfleet_worker.environments.headed_check import (
    close_checked_browser,
)
from browserfleet_worker.environments.windows_native import (
    WindowsNativeEnvironment,
)
from playwright.async_api import BrowserContext
from playwright.async_api import Error as PlaywrightError
from smoke import UNTRUSTED, integrity_level

# Everything the worker imports to run: a release that cannot start fails here,
# though opening a browser needs little of it.
importlib.import_module("browserfleet_worker.main")

_REASON_CHARACTERS = 600  # Playwright's launch errors run to a page
_CHECK_SECONDS = 60  # as the worker's own startup check allows a browser
# The cloud metadata address, and an IPv6 link-local one that no machine holds: a
# listener on an address of this machine may be treated as loopback by the firewall.
_LINK_LOCAL = (
    ("IPv4", "169.254.169.254", "http://169.254.169.254/"),
    ("IPv6", "fe80::a9fe:a9fe", "http://[fe80::a9fe:a9fe]/"),
)
# Chromium's name for a connect that Windows Firewall refused (WSAEACCES). Nothing
# else shows a block: with no rule, an address with nothing there times out or is
# unreachable.
_REFUSED = "net::ERR_NETWORK_ACCESS_DENIED"
# A machine with no IPv4 link-local route, as one outside a cloud may be, gives this
# for IPv4 with or without a rule.
_UNROUTED = "net::ERR_ADDRESS_UNREACHABLE"
_NAVIGATION_SECONDS = 30  # Windows gives up a connection attempt after 21


def renderer_levels() -> list[int]:
    """The integrity level of each renderer that this process started."""
    levels: list[int] = []
    for child in psutil.Process().children(recursive=True):
        try:
            if "--type=renderer" in child.cmdline():
                levels.append(integrity_level(child.pid))
        except psutil.NoSuchProcess:
            continue
        except OSError:
            if psutil.pid_exists(child.pid):
                raise  # one that cannot be read has not been shown to be sandboxed
    return levels


async def _read_sandbox(environment: BrowserEnvironment) -> list[int]:
    browser = None
    try:
        async with asyncio.timeout(_CHECK_SECONDS):
            await environment.start()
            browser = await environment.launch_browser("chromium")
            context = await environment.create_context(browser)
            await (await context.new_page()).set_content("<p>check</p>")
            return renderer_levels()  # while the page is open
    finally:
        if browser is not None:
            await close_checked_browser(environment, browser)


async def check_browser(environment: BrowserEnvironment) -> bool:
    """True if Chromium draws a page, with every renderer at the untrusted level."""
    try:
        try:
            levels = await _read_sandbox(environment)
        finally:
            await environment.stop()
        if not levels:
            raise RuntimeError("no renderer process was found")
        if set(levels) != {UNTRUSTED}:
            found = ", ".join(hex(level) for level in levels)
            raise RuntimeError(
                f"Chromium's renderer is not sandboxed: integrity {found}"
            )
    except Exception as error:  # noqa: BLE001
        reason = " ".join(str(error).split())[:_REASON_CHARACTERS]
        print(
            f"FAILED: headless Chromium: {reason or type(error).__name__}", flush=True
        )
        return False
    print("ok: headless Chromium opens, sandboxed (renderer 0x0)", flush=True)
    return True


async def _visit(context: BrowserContext, url: str) -> int | str:
    """The HTTP status that answered, or why the page could not be loaded."""
    page = await context.new_page()  # a fresh one: the last one shows an error page
    statuses: list[int] = []
    failures: list[str] = []
    page.on("response", lambda response: statuses.append(response.status))
    page.on("requestfailed", lambda request: failures.append(request.failure or ""))
    reason = ""
    try:
        await page.goto(url, timeout=_NAVIGATION_SECONDS * 1000)
    except PlaywrightError as error:
        # The first line: the rest is Playwright's call log.
        first = str(error).split("\n")[0]
        code = re.search(r"net::ERR_[A-Z_]+", first)
        reason = code[0] if code else first[:_REASON_CHARACTERS]
    if statuses:
        return statuses[0]
    return failures[0] if failures else reason or "no answer"


async def _visit_link_local(environment: BrowserEnvironment) -> list[int | str]:
    browser = None
    try:
        async with asyncio.timeout(_CHECK_SECONDS):
            await environment.start()
            browser = await environment.launch_browser("chromium")
            context = await environment.create_context(browser)
            return list(
                await asyncio.gather(
                    *(_visit(context, url) for _, _, url in _LINK_LOCAL)
                )
            )
    finally:
        if browser is not None:
            await close_checked_browser(environment, browser)


async def check_blocked(environment: BrowserEnvironment) -> bool:
    """True if Chromium, as the worker starts it, is refused both link-local
    addresses, or is refused the IPv6 one and has no route to the IPv4 one."""
    try:
        try:
            outcomes = await _visit_link_local(environment)
        finally:
            await environment.stop()
    except Exception as error:  # noqa: BLE001
        reason = " ".join(str(error).split())[:_REASON_CHARACTERS]
        print(f"FAILED: link-local block: {reason or type(error).__name__}", flush=True)
        return False
    ipv4, ipv6 = outcomes
    # One way only: an IPv4 refusal does not excuse an unrouted IPv6 address.
    unrouted = ipv4 == _UNROUTED and ipv6 == _REFUSED
    for (family, address, _), outcome in zip(_LINK_LOCAL, outcomes, strict=True):
        name = f"link-local {family} ({address})"
        if unrouted and family == "IPv4":
            print(
                f"ok: {name} has no route from this machine ({_UNROUTED}): "
                "only IPv6 proved the rule",
                flush=True,
            )
        elif outcome == _REFUSED:
            print(f"ok: {name} is blocked: {_REFUSED}", flush=True)
        elif isinstance(outcome, int):
            print(
                f"FAILED: {name} is not blocked: a page answered with HTTP {outcome}",
                flush=True,
            )
        else:
            print(f"FAILED: {name} is not shown to be blocked: {outcome}", flush=True)
    return unrouted or ipv4 == ipv6 == _REFUSED


def check_config(path: Path) -> bool:
    """Names the fields that are wrong and never their values: one is a credential."""
    try:
        config = load_config(path)
    except ConfigError as error:
        for field, kind in error.problems:
            print(f"FAILED: worker.json: {field} ({kind})", flush=True)
        return False
    except ValueError:
        print(
            "FAILED: worker.json: not a readable JSON file in UTF-8 without a "
            "byte order mark",
            flush=True,
        )
        return False
    # Any other loads here, and would run without the Windows adapter's startup
    # check and its sandbox that is always on.
    if config.environment != "windows_native":
        print(
            "FAILED: worker.json: environment (this machine needs windows_native)",
            flush=True,
        )
        return False
    print("ok: worker.json loads", flush=True)
    return True


def run_with_adapter(
    check: Callable[[BrowserEnvironment], Coroutine[Any, Any, bool]], what: str
) -> int:
    try:
        environment = WindowsNativeEnvironment()
    except ValueError as error:  # a proxy setting; the message quotes no value
        print(f"FAILED: {what}: {error}", flush=True)
        return 1
    return 0 if asyncio.run(check(environment)) else 1


def main(arguments: list[str]) -> int:
    if not arguments:
        return run_with_adapter(check_browser, "headless Chromium")
    if arguments == ["--blocked"]:
        return run_with_adapter(check_blocked, "link-local block")
    if len(arguments) == 2 and arguments[0] == "--config":
        return 0 if check_config(Path(arguments[1])) else 1
    # Anything else must not pass for a check that was asked for and not made.
    print("FAILED: usage: check.py [--blocked | --config <path>]", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
