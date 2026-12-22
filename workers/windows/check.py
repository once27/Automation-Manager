"""Check what an installed Windows worker needs, without connecting to anything.

check.py                   open Chromium headless, and read that it is sandboxed
check.py --config <path>   the worker must accept this worker.json

install.ps1 runs the first under a temporary service account, as the worker will
run, and the second as administrator. Each prints "ok:" or "FAILED:" lines and
exits 0 or 1. It runs with the interpreter's -I -S, as launch.py does, and takes its
imports from the release it is in.
"""

import asyncio
import importlib
import sys
from pathlib import Path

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
from smoke import UNTRUSTED, integrity_level

# Everything the worker imports to run: a release that cannot start fails here,
# though opening a browser needs little of it.
importlib.import_module("browserfleet_worker.main")

_REASON_CHARACTERS = 600  # Playwright's launch errors run to a page
_CHECK_SECONDS = 60  # as the worker's own startup check allows a browser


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


def main(arguments: list[str]) -> int:
    if not arguments:
        return 0 if asyncio.run(check_browser(WindowsNativeEnvironment())) else 1
    if len(arguments) == 2 and arguments[0] == "--config":
        return 0 if check_config(Path(arguments[1])) else 1
    # Anything else must not pass for a check that was asked for and not made.
    print("FAILED: usage: check.py [--config <path>]", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
