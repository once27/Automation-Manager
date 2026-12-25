"""Records a Playwright trace of a run, which never costs the job its outcome.

A trace holds passwords, cookies and page contents. It is recorded only if the server
takes one for this job, and everything it wrote is removed unless it is kept.
"""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Any

from browserfleet_worker.agent.artifact_uploader import (
    MAX_AGE_SECONDS,
    StoredFile,
    in_background,
)
from browserfleet_worker.agent.trace_cleaner import clean_trace
from browserfleet_worker.capture_folder import CaptureFolders, NoCaptureError
from browserfleet_worker.job_log import log_step
from browserfleet_worker.protocol import JobDispatchPayload

logger = logging.getLogger(__name__)

KIND_TRACE = "trace"

MAX_UPLOAD_BYTES = 50 * 1024**2  # the server's limit
MAX_RECORDING_BYTES = 200 * 1024**2
LOOK_SECONDS = 2.0  # how often the recording is measured
START_SECONDS = 10.0
SAVE_SECONDS = 15.0  # in all; it delays the job's result
CLEAN_SECONDS = 10.0

# Stops that were given up: the driver may still be writing a file.
_late: set[asyncio.Task[None]] = set()


def trace_wanted(dispatch: JobDispatchPayload) -> bool:
    return (
        KIND_TRACE in (dispatch.artifact_kinds or ())
        and dispatch.artifact_policy.trace != "never"
    )


class TraceRecorder:
    """In order: ``prepare``, ``start``, ``save`` unless the trace is not wanted, and
    always ``clean``, once the browser has closed. None of them raises."""

    def __init__(
        self,
        folders: CaptureFolders,
        proxies: Sequence[tuple[str, int | None]] = (),
    ) -> None:
        self._folder = folders.reserve()
        self._proxies = proxies
        self._context: Any = None
        self._recording = False  # and not given up
        self._dropped = False
        self._kept = False
        self._watching: asyncio.Task[None] | None = None

    async def prepare(self) -> Path | None:
        """Make the folder. Returns the one to launch the browser with, if any."""
        try:
            await in_background(self._folder.create)
        except NoCaptureError as error:
            self.drop(str(error))
            return None
        self._recording = True
        return self._folder.traces_dir

    async def start(self, context: Any) -> None:
        """Before the context's first page, which would otherwise be missing."""
        if not self._recording:
            return
        self._context = context
        try:
            async with asyncio.timeout(START_SECONDS):
                # Never with sources, which are the worker's own code.
                await context.tracing.start(
                    screenshots=True, snapshots=True, sources=False
                )
                await _forget_call_stacks(context)
        except Exception as error:  # noqa: BLE001
            logger.warning("could not start a trace: %s", type(error).__name__)
            self.drop("the recording could not be started")
        self._watching = asyncio.create_task(self._watch())

    async def _watch(self) -> None:
        """End a recording that is given up or too large, and remove its files."""
        stopped = False
        while True:
            if self._recording:
                await asyncio.sleep(LOOK_SECONDS)
                size = await in_background(self._folder.recording_bytes)
                if self._recording and size > MAX_RECORDING_BYTES:
                    self.drop(f"larger than {MAX_RECORDING_BYTES // 1024**2} MB")
            else:
                if not stopped:
                    stopped = True
                    await self._stopped(None, SAVE_SECONDS, None)
                await in_background(self._folder.remove_recording)
                # Again, in case the driver was slow and has written more.
                await asyncio.sleep(LOOK_SECONDS)

    def drop(self, reason: str) -> None:
        """Do not keep the trace, and tell the tenant why: ``reason`` goes to them."""
        self._recording = False
        if self._dropped:
            return  # one line each; the first reason is the real one
        self._dropped = True
        log_step("trace.dropped", f"trace not kept: {reason}")

    def not_wanted(self, reason: str) -> None:
        """The run ended in a way whose trace is not kept."""
        self._stop_watching()
        self.drop(reason)

    async def save(self, shutdown: asyncio.Event | None) -> StoredFile | None:
        """The trace as a file, or None. While the browser is still open.

        The file belongs to the caller, who has to discard it.
        """
        if not self._recording:
            return None
        if self._context is None:
            self.drop("the browser did not start")
            return None
        if shutdown is not None and shutdown.is_set():
            self.drop("the worker is shutting down")
            return None
        self._stop_watching()
        loop = asyncio.get_running_loop()
        save_by = loop.time() + SAVE_SECONDS
        try:
            # A last look: the recording can have grown much since the one before.
            looking = in_background(self._folder.recording_bytes)
            if not await _done_within(looking, SAVE_SECONDS, shutdown):
                self.drop("the recording could not be saved")
                return None
            if looking.result() > MAX_RECORDING_BYTES:
                self.drop(f"larger than {MAX_RECORDING_BYTES // 1024**2} MB")
                return None
            if not await self._stopped(
                self._folder.trace_file, save_by - loop.time(), shutdown
            ):
                self.drop("the recording could not be saved")
                return None
            size = self._folder.trace_file.stat().st_size
        except Exception as error:  # noqa: BLE001
            logger.warning("could not save a trace: %s", type(error).__name__)
            self.drop("the recording could not be saved")
            return None
        if size > MAX_UPLOAD_BYTES:
            self.drop(f"larger than {MAX_UPLOAD_BYTES // 1024**2} MB")
            return None
        self._kept = True
        log_step("trace.saved", "the trace was saved", size_bytes=size)
        file = StoredFile(
            KIND_TRACE,
            self._folder.trace_file,
            size,
            self._folder.remove,
            # Before the upload, and not here, where it would hold up the result.
            rewrite=partial(
                clean_trace, proxies=self._proxies, max_bytes=MAX_UPLOAD_BYTES
            ),
        )
        file.expire_in(MAX_AGE_SECONDS)
        return file

    async def clean(self, shutdown: asyncio.Event | None) -> None:
        """Remove all but a trace that ``save`` returned.

        On a thread, and with a limit: it goes on by itself after that. In a shutdown
        nothing waits for it, because the client removes everything at its end.
        """
        self._recording = False
        self._stop_watching()
        removing = in_background(
            self._folder.remove_recording if self._kept else self._folder.remove
        )
        if not await _done_within(removing, CLEAN_SECONDS, shutdown):
            logger.info("a recording is still being removed")

    def _stop_watching(self) -> None:
        if self._watching is not None:
            self._watching.cancel()

    async def _stopped(
        self, path: Path | None, seconds: float, shutdown: asyncio.Event | None
    ) -> bool:
        """Have the driver stop recording, and write ``path`` if there is one."""

        async def stop() -> None:
            await self._context.tracing.stop(path=path)

        stopping = asyncio.create_task(stop())
        # Not cancelled if it takes too long: the driver would not know, and could
        # still write the file after this run's folder was removed.
        _late.add(stopping)
        try:
            if not await _done_within(stopping, seconds, shutdown):
                logger.warning("gave up waiting for a trace to stop")
                return False
        finally:
            if stopping.done():
                _late.discard(stopping)
            else:
                stopping.add_done_callback(self._stopped_late)
        if error := stopping.exception():
            # Not its text, which can quote the page.
            logger.warning("could not stop a trace: %s", type(error).__name__)
        return error is None

    def _stopped_late(self, stopping: asyncio.Task[None]) -> None:
        _late.discard(stopping)
        if not stopping.cancelled():
            stopping.exception()  # read, so that asyncio does not log it
        in_background(self._folder.remove)


async def _forget_call_stacks(context: Any) -> None:
    """Keep the worker's call stacks out of the trace.

    They name files on this host. And the driver, which all jobs share, adds each call
    of every job to every trace being recorded, so one tenant's trace would show what
    another tenant's job was doing. Private to Playwright, whose version is pinned;
    test_traces.py runs the real one. If it fails, the trace is given up.
    """
    tracing = context.tracing._impl_obj
    stacks_id, tracing._stacks_id = tracing._stacks_id, None
    tracing._reset_stack_counter()  # or every later call would send its stack
    await tracing._connection.local_utils().trace_discarded({"stacksId": stacks_id})


async def _done_within(
    work: asyncio.Future[Any], seconds: float, shutdown: asyncio.Event | None
) -> bool:
    """Whether ``work`` ends in time and before a shutdown. It is not cancelled."""
    waiting: set[asyncio.Future[Any]] = {work}
    requested = None
    if shutdown is not None:
        requested = asyncio.create_task(shutdown.wait())
        waiting.add(requested)
    try:
        await asyncio.wait(
            waiting, timeout=seconds, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        if requested is not None:
            requested.cancel()
    return work.done()
