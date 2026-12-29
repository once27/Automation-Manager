"""Abstract common interface for browser execution environments."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import UUID


class DisplayUnavailable(RuntimeError):
    """A headed browser was asked for, and there is no display to show it on.

    Raised before the job's workflow began, so running the job again is safe.
    """


class BrowserEnvironment(ABC):
    """Abstract interface isolating OS/container-specific browser execution."""

    # Whether ``launch_browser(headless=False)`` draws on a display of its own. An
    # environment without one raises DisplayUnavailable: it never goes headless, and
    # never uses a display it merely inherits.
    supports_headed = False

    def headed_problem(self) -> str | None:
        """Why a headed browser cannot be opened right now, or None if nothing is known
        to be in the way. Asked before a headed job is accepted and before it starts.

        Optional: by default None.
        """
        return None

    async def clear_shared_desktop(self, *, after_job: bool = False) -> None:
        """Remove what one headed job could leave for the next on a desktop they
        share. Called before each headed job, and after one whose browser was open;
        must not raise. What a job left and cannot be removed yet may be removed
        later, but not while a headed browser is open.

        Optional: by default nothing, for an environment whose displays are private.
        """
        return

    @abstractmethod
    async def start(self) -> None:
        """Initialize the browser runtime driver, which all jobs share.

        Interrupting one job cancels its call, and must neither stop the start for
        the jobs after it nor leave a half-started driver behind.
        """
        raise NotImplementedError

    @abstractmethod
    async def stop(self) -> None:
        """Clean up and shut down the browser runtime driver."""
        raise NotImplementedError

    @abstractmethod
    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Any:
        """Launch a browser process.

        ``traces_dir`` is where traces are recorded. The caller has to empty it:
        Playwright removes only a folder of its own choosing.
        """
        raise NotImplementedError

    @abstractmethod
    async def create_context(
        self,
        browser: Any,
        options: dict[str, Any] | None = None,
    ) -> Any:
        """Create an isolated, ephemeral browser context."""
        raise NotImplementedError

    @abstractmethod
    async def close_context(self, context: Any) -> None:
        """Safely close and clean up an ephemeral context and its pages."""
        raise NotImplementedError

    @abstractmethod
    async def close_browser(self, browser: Any) -> None:
        """Close browser process and release system resources."""
        raise NotImplementedError

    async def kill_browser(self, browser: Any) -> None:
        """Kill one browser's processes, and no others, when it does not close.

        Optional: without it, a browser that hangs is left running.
        """
        raise NotImplementedError("this environment cannot kill a browser")

    def label_browser(self, browser: Any, job_id: UUID) -> None:
        """Note which job a launched browser runs, for whoever may watch it.

        Optional: by default nothing is noted.
        """
        return

    def public_error(self, error: BaseException) -> str:
        """The text of an error from before the workflow began, as the tenant may
        read it: without what only the host's operator may know.

        Optional: by default the whole text.
        """
        return str(error)

    def browser_proxies(self) -> list[tuple[str, int | None]]:
        """The host and port of each proxy that job pages may go through, in every
        spelling: a trace is cleared of them before the tenant gets it.

        Optional: by default there is none.
        """
        return []

    @abstractmethod
    async def capture_screenshot(self, page: Any) -> bytes | None:
        """Capture screenshot bytes from the active page if available."""
        raise NotImplementedError

    async def capture_masked_screenshot(
        self, page: Any, mask: Sequence[Any]
    ) -> bytes | None:
        """``capture_screenshot`` with these locators covered: fields that hold a
        secret.

        Optional: by default none, as a picture that cannot be covered is not taken.
        """
        return None
