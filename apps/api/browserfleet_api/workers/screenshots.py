"""Screenshot checks, run beside the worker sockets.

Reading an upload back from storage can take far longer than a worker lease, so
no socket waits for it: a report is applied first and its screenshot checked
here. A check outlives the socket that asked for it, but not the API process.
"""

import asyncio
import logging
import threading
from collections.abc import Callable
from contextlib import suppress
from contextvars import copy_context
from functools import partial
from uuid import UUID

logger = logging.getLogger(__name__)

# Below the thread pool (40) and the database pool (15): a check ends by writing.
CONCURRENT_SCREENSHOT_CHECKS = 4

# Told whether the API is stopping, so that it does not write after that.
Check = Callable[[Callable[[], bool]], None]


class ScreenshotChecks:
    """The checks of one API process, a few of which run at once."""

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(CONCURRENT_SCREENSHOT_CHECKS)
        self._tasks: set[asyncio.Task[None]] = set()
        self._stopping = threading.Event()

    @property
    def pending(self) -> int:
        """Checks waiting or running."""
        return len(self._tasks)

    def start(self, check: Check, *, job_id: UUID) -> None:
        """Run ``check`` on its own thread as soon as there is room."""
        task = asyncio.create_task(self._run(check, job_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run(self, check: Check, job_id: UUID) -> None:
        async with self._slots:
            try:
                await _on_daemon_thread(partial(check, self._stopping.is_set))
            except Exception:
                # The job has its outcome already; only the screenshot is missing.
                logger.exception("could not record the screenshot of job %s", job_id)

    async def close(self) -> None:
        """Give up on unfinished checks, without waiting for storage."""
        self._stopping.set()
        tasks = list(self._tasks)
        if not tasks:
            return
        logger.warning("%d screenshot(s) not recorded: the API is stopping", len(tasks))
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks)


def _on_daemon_thread(work: Callable[[], None]) -> asyncio.Future[None]:
    """Like ``run_in_threadpool``, but an exiting process does not wait for it."""
    loop = asyncio.get_running_loop()
    done: asyncio.Future[None] = loop.create_future()

    def finish(error: BaseException | None) -> None:
        if done.cancelled():
            return
        if error is None:
            done.set_result(None)
        else:
            done.set_exception(error)

    def run() -> None:
        failure: BaseException | None = None
        try:
            work()
        except BaseException as error:  # noqa: BLE001
            failure = error
        # The loop is closed if the API stopped without waiting for this.
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(finish, failure)

    # A plain thread starts without the IDs its log lines need.
    threading.Thread(
        target=copy_context().run, args=(run,), name="screenshot-check", daemon=True
    ).start()
    return done
