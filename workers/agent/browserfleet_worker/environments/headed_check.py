"""What a headed worker checks before it connects, and what it warns about."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from browserfleet_worker.environments.base import BrowserEnvironment

logger = logging.getLogger(__name__)

_CLOSE_SECONDS = 10  # a browser that was only opened; normally well under a second
_REASON_CHARACTERS = 600  # Playwright's launch errors run to a page


class HeadedCheckError(RuntimeError):
    """A browser could not be opened on a display."""

    def __init__(self, browser: str, error: BaseException) -> None:
        reason = " ".join(str(error).split())[:_REASON_CHARACTERS] or type(error).__name__
        super().__init__(
            f"cannot open a headed {browser} browser on a display: {reason}"
        )


def require_sandbox() -> None:
    """RuntimeError unless Chromium's sandbox is turned on.

    A headed worker may run directly on a machine, with no container around its
    browsers. The adapter turns the sandbox on only for the value "1".
    """
    if os.environ.get("BROWSERFLEET_CHROMIUM_SANDBOX") != "1":
        raise RuntimeError(
            "a linux_headed worker needs Chromium's sandbox: set "
            "BROWSERFLEET_CHROMIUM_SANDBOX=1"
        )


async def check_headed(environment: BrowserEnvironment, browsers: list[str]) -> None:
    """Open each browser the worker offers on a display, then close it.

    Raises HeadedCheckError naming the first that fails. A cancelled check closes
    what it opened, as far as it can; the caller stops the environment.
    """
    for name in browsers:
        browser = None
        try:
            browser = await environment.launch_browser(name, headless=False)
            context = await environment.create_context(browser)
            await context.new_page()
        except Exception as error:
            raise HeadedCheckError(name, error) from error
        finally:
            if browser is not None:
                await close_checked_browser(environment, browser)


async def close_checked_browser(
    environment: BrowserEnvironment, browser: object
) -> None:
    """Close a browser that was only opened, or kill it; both within a limit."""
    try:
        async with asyncio.timeout(_CLOSE_SECONDS):
            await environment.close_browser(browser)
    except TimeoutError:
        logger.warning("a checked browser did not close; killing it")
        try:
            async with asyncio.timeout(_CLOSE_SECONDS):
                await environment.kill_browser(browser)
        except Exception as error:  # a hung driver does not answer this either
            logger.warning(
                "could not kill a checked browser; it may still be running: %s",
                str(error) or type(error).__name__,
                exc_info=True,
            )


# Documented limits (LOCAL_DEVELOPMENT.md): one headed job in 512 processes, two in
# 1024, and 200 more for each further one. Measured on a simple page: a job takes
# 165 to 175 processes; real pages take more.
def required_processes(max_concurrency: int) -> int:
    return 512 if max_concurrency <= 1 else 1024 + 200 * (max_concurrency - 2)


def process_limit(
    cgroup_root: Path = Path("/sys/fs/cgroup"),
    membership: Path = Path("/proc/self/cgroup"),
) -> int | None:
    """The process limit of this worker's cgroup, or None if none or unknown.

    Only its own cgroup's limit: one set on a parent is not seen. In a container
    that is the limit of ``docker run --pids-limit``.
    """
    candidates: list[Path] = []
    try:
        lines = membership.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        _, _, rest = line.partition(":")
        controllers, _, path = rest.partition(":")
        relative = path.strip("/")
        if controllers == "" and line.startswith("0::"):  # cgroup v2
            candidates.append(cgroup_root / relative / "pids.max")
        elif "pids" in controllers.split(","):  # cgroup v1
            candidates.append(cgroup_root / "pids" / relative / "pids.max")
            candidates.append(cgroup_root / "pids" / "pids.max")
    candidates += [cgroup_root / "pids.max", cgroup_root / "pids" / "pids.max"]
    for candidate in candidates:
        try:
            text = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        return int(text) if text.isdecimal() else None  # "max" is no limit
    return None


def process_limit_warning(max_concurrency: int, limit: int | None) -> str | None:
    """A sentence for the log if headed jobs may not fit in ``limit`` processes."""
    required = required_processes(max_concurrency)
    if limit is None or limit >= required:
        return None
    return (
        f"the process limit here is {limit}, below the {required} that "
        f"{max_concurrency} concurrent headed job(s) are documented to need: a job "
        "can fail when Chromium cannot start a thread. Raise `docker run "
        "--pids-limit` (in a container) or the service's `TasksMax`, or lower "
        "max_concurrency"
    )
