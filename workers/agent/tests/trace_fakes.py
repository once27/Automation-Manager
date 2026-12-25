"""A browser whose traces are files with a password in them, without Playwright."""

from __future__ import annotations

import asyncio
import io
import zipfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from test_execution import FakeBrowserContext, FakeEnvironment, FakePage

PASSWORD = b"typed-password"


def zipped(**files: bytes) -> bytes:
    """A trace as the driver leaves it; ``x_y`` becomes the file ``x.y``."""
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        for name, data in files.items():
            info = zipfile.ZipInfo(name.replace("_", "."))
            info.external_attr = 0o600 << 16
            archive.writestr(info, data)
    return content.getvalue()


class FakeTracing:
    """What the worker uses of Playwright's tracing."""

    def __init__(self, environment: RecordingEnvironment) -> None:
        self.environment = environment

        async def discarded(_: object) -> None:
            return None

        utils = SimpleNamespace(trace_discarded=discarded)
        self._impl_obj = SimpleNamespace(
            _stacks_id="stacks",
            _reset_stack_counter=lambda: None,
            _connection=SimpleNamespace(local_utils=lambda: utils),
        )

    async def start(self, **options: Any) -> None:
        self.environment.options.append(options)
        await self.environment.on_start()
        self.environment.write_recording(PASSWORD)

    async def stop(self, *, path: Path | None = None) -> None:
        self.environment.stops.append(path)
        await self.environment.on_stop()
        if path is not None:
            path.write_bytes(self.environment.trace)


async def _nothing() -> None:
    return None


class RecordingContext(FakeBrowserContext):
    def __init__(self, page: FakePage, environment: RecordingEnvironment) -> None:
        super().__init__(page)
        self.tracing = FakeTracing(environment)

    async def new_page(self) -> FakePage:
        # Whether the recording had begun: a trace without its first page is no use.
        self.tracing.environment.pages.append(len(self.tracing.environment.options))
        return await super().new_page()


class RecordingEnvironment(FakeEnvironment):
    """``on_start`` and ``on_stop`` are awaited, and may hang or raise."""

    def __init__(self, trace: bytes = zipped(trace_trace=PASSWORD)) -> None:
        super().__init__()
        self.trace = trace
        self.context = RecordingContext(self.page, self)
        self.folders: list[Path | None] = []  # as each browser was launched
        self.options: list[dict[str, Any]] = []
        self.stops: list[Path | None] = []
        self.pages: list[int] = []
        self.on_start: Callable[[], Awaitable[None]] = _nothing
        self.on_stop: Callable[[], Awaitable[None]] = _nothing
        self.left_at_close: list[Path] = []

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Any:
        self.folders.append(traces_dir)
        return await super().launch_browser()

    def write_recording(self, content: bytes) -> None:
        """As the driver does: it makes the folder that it writes to."""
        folder = self.folders[-1]
        assert folder is not None
        (folder / "resources").mkdir(parents=True, exist_ok=True)
        (folder / "resources" / "x.trace").write_bytes(content)

    async def close_browser(self, browser: Any) -> None:
        self.left_at_close = [path for path in self.folders if path and path.exists()]
        await super().close_browser(browser)


async def forever() -> None:
    await asyncio.Event().wait()
