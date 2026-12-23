"""Check what an installed Windows worker needs, without connecting to anything.

check.py                   open Chromium headless, and read that it is sandboxed
check.py --config <path>   the worker must accept this worker.json
check.py --blocked         Chromium must be refused the link-local addresses, by
                           the firewall rules of install.ps1. With no route to one
                           of the two, the refusal of the other proves the rules
check.py --all             the first and the third; the last line then says that
                           every check passed, or it did not

install.ps1 runs --all under a temporary service account, as the worker will run,
and --config as administrator. Each prints "ok:" or "FAILED:" lines and exits 0 or 1. It runs with the interpreter's -I -S, as launch.py does, and takes its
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
# for IPv4 with or without a rule, and one with IPv6 switched off for IPv6. Any other
# error, however alike, shows nothing.
_UNROUTED = "net::ERR_ADDRESS_UNREACHABLE"
# What install.ps1 looks for: the last line of --all, only if all passed. The two may
# be of different releases, so it must not change.
_ALL_PASSED = "ok: every check passed"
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


def _reason(environment: BrowserEnvironment, error: Exception) -> str:
    """Without a proxy's address: Playwright's errors quote the command line."""
    return " ".join(environment.public_error(error).split())[:_REASON_CHARACTERS]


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
        reason = _reason(environment, error)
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
    addresses, or is refused one of them and has no route to the other."""
    try:
        try:
            outcomes = await _visit_link_local(environment)
        finally:
            await environment.stop()
    except Exception as error:  # noqa: BLE001
        reason = _reason(environment, error)
        print(f"FAILED: link-local block: {reason or type(error).__name__}", flush=True)
        return False
    # One rule holds both addresses, so the refusal of one shows that it is there.
    refused = [
        family
        for (family, _, _), outcome in zip(_LINK_LOCAL, outcomes, strict=True)
        if outcome == _REFUSED
    ]
    for (family, address, _), outcome in zip(_LINK_LOCAL, outcomes, strict=True):
        name = f"link-local {family} ({address})"
        if outcome == _UNROUTED and refused:
            print(
                f"ok: {name} has no route from this machine ({_UNROUTED}): "
                f"only {refused[0]} proved the rule",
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
    if all(outcome == _UNROUTED for outcome in outcomes):
        print(
            "FAILED: link-local block: this machine has a route to neither address, "
            "so the firewall rules cannot be shown to work. Switch IPv6 on and try "
            "again",
            flush=True,
        )
    return bool(refused) and all(o in (_REFUSED, _UNROUTED) for o in outcomes)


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
    if arguments == ["--all"]:
        # Both, whatever the first says: each names a fault of its own.
        failed = [
            run_with_adapter(check_browser, "headless Chromium"),
            run_with_adapter(check_blocked, "link-local block"),
        ]
        if any(failed):
            return 1
        print(_ALL_PASSED, flush=True)
        return 0
    if len(arguments) == 2 and arguments[0] == "--config":
        return 0 if check_config(Path(arguments[1])) else 1
    # Anything else must not pass for a check that was asked for and not made.
    print("FAILED: usage: check.py [--blocked | --all | --config <path>]", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
