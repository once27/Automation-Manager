"""Abstract common interface for browser execution environments."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class BrowserEnvironment(ABC):
    """Abstract interface isolating OS/container-specific browser execution."""

    @abstractmethod
    async def start(self) -> None:
        """Initialize the browser runtime driver."""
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
    ) -> Any:
        """Launch a browser process."""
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

    @abstractmethod
    async def capture_screenshot(self, page: Any) -> bytes | None:
        """Capture screenshot bytes from the active page if available."""
        raise NotImplementedError
