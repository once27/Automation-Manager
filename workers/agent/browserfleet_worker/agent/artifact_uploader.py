"""Uploads the files of a run once the server has acknowledged its result.

A log is held in memory. A trace lies in its run's folder, which is removed as soon as
the file is uploaded or given up, for whatever reason.

It asks for links (``job.artifacts.ready``), sends the files and says so
(``job.artifacts.uploaded``). The files belong to the worker, not to a connection: each
request is repeated on the next connection, or after a while, until it is answered.
Losing a file never changes the outcome of its job.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import os
import threading
import urllib.request
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from functools import partial
from io import BufferedReader
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from browserfleet_worker.protocol import (
    JobArtifactFile,
    JobArtifactsPayload,
    JobArtifactUploadUrlPayload,
    JobDispatchPayload,
    MessageType,
)
from browserfleet_worker.structured_logs import log_context, new_log_context

logger = logging.getLogger(__name__)

KIND_LOG = "log"

# How often a request is sent, and how often a failed upload is begun again.
TRIES = 3
# Longer than the server may take to read an upload back.
ANSWER_SECONDS = 60.0
# The same for a file from disk, which the server gives two minutes.
LARGE_ANSWER_SECONDS = 150.0
UPLOAD_SECONDS = 600.0
RETRY_SECONDS = 5.0
# Runs with files that wait, in memory. A further one is reported without its files.
MAX_WAITING_RUNS = 100
# Files on disk that wait. A further one is not kept.
MAX_WAITING_BYTES = 500 * 1024**2
# How long a file may lie on disk. The server takes none of a run older than this.
MAX_AGE_SECONDS = 24 * 3600.0
# How long a worker that the server told to stop waits for its uploads.
LEAVING_SECONDS = 60.0

_CONNECTION_TIMEOUT_SECONDS = 30


@dataclass(frozen=True, slots=True)
class ArtifactFile:
    """One file of a run. A new kind is offered only if the dispatch named it."""

    kind: str
    data: bytes = field(repr=False)

    def describe(self) -> JobArtifactFile:
        return JobArtifactFile(
            kind=self.kind,
            size_bytes=len(self.data),
            checksum=f"sha256:{hashlib.sha256(self.data).hexdigest()}",
        )

    @property
    def bytes_on_disk(self) -> int:
        return 0

    def release(self) -> None:
        """Nothing is open."""

    def discard(self) -> None:
        """Nothing is on disk."""


class StoredFile:
    """One file of a run that waits on disk, and is never read whole into memory.

    Whoever has it must see that it is discarded.
    """

    def __init__(
        self,
        kind: str,
        path: Path,
        size_bytes: int,
        remove: Callable[[], None],
        rewrite: Callable[[BinaryIO, BinaryIO], None] | None = None,
    ) -> None:
        """``rewrite`` copies the file into the one that is sent. It runs once, on
        a thread; if it fails, the file is not sent."""
        self.kind = kind
        self.size_bytes = size_bytes
        self._path = path
        self._remove = remove  # the file, and the folder it is in
        self._lock = threading.Lock()
        self._rewrite = rewrite
        self._opened: list[BinaryIO] = []
        self._discarded = False
        self._expiry: asyncio.TimerHandle | None = None

    def expire_in(self, seconds: float) -> None:
        """Discard the file after that time, wherever it then waits."""
        self._expiry = asyncio.get_running_loop().call_later(seconds, self._expire)

    def _expire(self) -> None:
        logger.warning("a file is dropped (%s): it waited too long", self.kind)
        self.discard()

    def describe(self) -> JobArtifactFile:
        """Reads the file, and writes it anew first: call it on a thread."""
        if self._rewrite is not None:
            self._write_anew(self._rewrite)
            self._rewrite = None
        with self.open() as content:
            digest = hashlib.file_digest(content, "sha256")
        return JobArtifactFile(
            kind=self.kind,
            size_bytes=self.size_bytes,
            checksum=f"sha256:{digest.hexdigest()}",
        )

    def _write_anew(self, rewrite: Callable[[BinaryIO, BinaryIO], None]) -> None:
        # In the same folder, so that whatever removes the one removes the other.
        new = self._path.with_name(f"new-{self._path.name}")
        with self.open() as content, self._opening(lambda: new.open("xb")) as target:
            rewrite(content, target)
        with self._lock:  # or it could come back after it was discarded
            if self._discarded:
                raise FileNotFoundError("the file was discarded")
            os.replace(new, self._path)
            self.size_bytes = self._path.stat().st_size

    @property
    def bytes_on_disk(self) -> int:
        return 0 if self._discarded else self.size_bytes

    def open(self) -> BufferedReader:
        """Open the file. Whoever does closes it, or ``release`` does."""
        return self._opening(lambda: self._path.open("rb"))

    def _opening[F: BinaryIO](self, open_file: Callable[[], F]) -> F:
        with self._lock:
            if self._discarded:
                raise FileNotFoundError("the file was discarded")
            opened = open_file()
            self._opened.append(opened)
            return opened

    def release(self) -> None:
        """Close the file under a thread that still uses it, which then fails."""
        with self._lock:
            for opened in self._opened:
                with suppress(OSError):  # what is left to write, on a full disk
                    opened.close()
            self._opened.clear()

    def discard(self) -> None:
        """Remove the file and its folder. May be called again."""
        with self._lock:
            if self._discarded:
                return
            self._discarded = True
        if self._expiry is not None:
            self._expiry.cancel()
        self.release()  # Windows does not remove an open file
        self._remove()


RunFile = ArtifactFile | StoredFile


@dataclass(frozen=True, slots=True)
class _Run:
    """The files of one run, and the IDs by which the server finds it.

    Not its dispatch, which holds the job's input.
    """

    job_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    execution_id: UUID
    attempt_number: int
    files: tuple[RunFile, ...]

    def discard(self) -> None:
        for file in self.files:
            file.discard()


class _NoAnswerError(Exception):
    """The server did not answer a request however often it was sent."""

    def __init__(self, *, connection_lost: bool) -> None:
        super().__init__()
        self.connection_lost = connection_lost  # every single time


# Encodes a message for the job, and returns its ID with it.
Encode = Callable[[MessageType, JobArtifactsPayload, UUID], tuple[UUID, str]]
# False if there is no connection, or it failed.
Send = Callable[[str], Awaitable[bool]]


def in_background[T](work: Callable[[], T]) -> asyncio.Future[T]:
    """Run ``work`` on a daemon thread, which an exiting process does not wait for.

    ``asyncio.to_thread`` would hold up the exit for as long as an upload hangs.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[T] = loop.create_future()

    def finish(settle: Callable[[], None]) -> None:
        if not done.cancelled():
            settle()

    def run() -> None:
        try:
            settle = partial(done.set_result, work())
        except Exception as error:  # noqa: BLE001
            settle = partial(done.set_exception, error)
        # The loop is already closed if the worker gave up on this upload.
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(finish, settle)

    # A thread starts without a context: give it a copy of the job's.
    context = contextvars.copy_context()
    threading.Thread(
        target=context.run, args=(run,), name="artifact-upload", daemon=True
    ).start()
    return done


def _put(url: str, file: RunFile) -> None:
    # The server decides what the file is served as.
    headers = {"Content-Type": "application/octet-stream"}
    if isinstance(file, ArtifactFile):
        data = file.data
    else:
        data = file.open()  # sent in pieces
        # Without it the pieces go out "chunked", which signed links do not take.
        headers["Content-Length"] = str(file.size_bytes)
    try:
        request = urllib.request.Request(url, data=data, method="PUT", headers=headers)
        with urllib.request.urlopen(request, timeout=_CONNECTION_TIMEOUT_SECONDS):
            pass
    finally:
        if not isinstance(data, bytes):
            # Its own, not ``file.release``: a later try may have opened it again.
            data.close()


class ArtifactUploader:
    """The files of a worker's ended runs, sent one at a time."""

    def __init__(
        self, *, encode: Encode, send: Send, changed: Callable[[], None]
    ) -> None:
        self._encode = encode
        self._send = send
        self._changed = changed  # called once nothing is left to send
        # Runs whose result the server has not acknowledged, by the ID of that report.
        self._held: dict[UUID, _Run] = {}
        self._queue: deque[_Run] = deque()
        # By the ID of the request: the links by kind, or empty for a plain answer.
        self._answers: dict[UUID, asyncio.Future[dict[str, str]]] = {}
        self._reconnected = asyncio.Event()
        self._planned = False  # the last reconnect; see ``connected``
        self._sending: asyncio.Task[None] | None = None
        self._leaving: asyncio.TimerHandle | None = None

    def hold(
        self,
        report_id: UUID,
        dispatch: JobDispatchPayload,
        execution_id: UUID,
        files: Sequence[RunFile],
    ) -> None:
        """Send the files the server wants, once it has acknowledged this report.

        Call it before the report is sent. The files belong to the uploader from now
        on, and it discards those it does not send.
        """
        offered = dispatch.artifact_kinds or ()
        wanted = tuple(file for file in files if file.kind in offered)
        for file in files:
            if file not in wanted:
                file.discard()
        if not wanted:
            return
        if len(self._held) + len(self._queue) >= MAX_WAITING_RUNS:
            logger.warning(
                "the files of job %s are dropped: %d runs wait to upload theirs",
                dispatch.job_id,
                MAX_WAITING_RUNS,
            )
            for file in wanted:
                file.discard()
            return
        self._held[report_id] = _Run(
            job_id=dispatch.job_id,
            dispatch_id=dispatch.dispatch_id,
            lease_id=dispatch.lease_id,
            execution_id=execution_id,
            attempt_number=dispatch.attempt_number,
            files=wanted,
        )

    def has_room(self, file: StoredFile) -> bool:
        """Whether a file may wait here too. Ask before ``hold``."""
        waiting = sum(
            other.bytes_on_disk
            for run in (*self._held.values(), *self._queue)
            for other in run.files
        )
        return waiting + file.bytes_on_disk <= MAX_WAITING_BYTES

    def acknowledged(self, message_id: UUID) -> None:
        """The server dealt with a report: an outcome, or that files were uploaded."""
        run = self._held.pop(message_id, None)
        if run is not None:
            self._queue.append(run)
            if self._sending is None or self._sending.done():
                # Of the worker, not of the connection whose message this is.
                self._sending = asyncio.create_task(
                    self._send_all(), context=new_log_context()
                )
        self._answer(message_id, {})

    def links(self, payload: JobArtifactUploadUrlPayload) -> None:
        self._answer(
            payload.message_id, {link.kind: link.url for link in payload.uploads}
        )

    def _answer(self, message_id: UUID, links: dict[str, str]) -> None:
        waiting = self._answers.get(message_id)
        # An answer that comes twice, or too late, is of no use.
        if waiting is not None and not waiting.done():
            waiting.set_result(links)

    def connected(self, *, planned: bool = False) -> None:
        """There is a new connection: an answer to the last one is not coming.

        ``planned``: the worker left the last one by itself, to register again. So
        that says nothing against a request, which is then repeated once more.
        """
        self._planned = planned
        self._reconnected.set()

    def finished(self) -> bool:
        """Whether nothing is left to send.

        For a worker on its way out: from the first time it asks, what is left has
        ``LEAVING_SECONDS``, and is then given up.
        """
        if not self._held and not self._queue:
            return True
        if self._leaving is None:
            self._leaving = asyncio.get_running_loop().call_later(
                LEAVING_SECONDS, self.close
            )
        return False

    def close(self) -> None:
        """Give up on everything that is left."""
        left = len(self._held) + len(self._queue)
        if left:
            logger.warning("the files of %d run(s) were not uploaded", left)
        for run in (*self._held.values(), *self._queue):
            run.discard()
        self._held.clear()
        self._queue.clear()
        if self._sending is not None:
            self._sending.cancel()
        if self._leaving is not None:
            self._leaving.cancel()
        self._changed()

    async def _send_all(self) -> None:
        while self._queue:
            run = self._queue[0]
            with log_context(
                job_id=run.job_id,
                dispatch_id=run.dispatch_id,
                attempt_number=run.attempt_number,
                execution_id=run.execution_id,
            ):
                try:
                    await self._send_files(run)
                except _NoAnswerError as error:
                    logger.warning(
                        "the files of job %s are dropped: no answer from the server",
                        run.job_id,
                    )
                    if error.connection_lost and len(self._queue) > 1:
                        # An older server closes the connection on a message it does
                        # not know. Do not have it closed for every run that waits.
                        logger.warning(
                            "so are those of %d more run(s): each request ended the "
                            "connection",
                            len(self._queue) - 1,
                        )
                        for dropped in self._queue:
                            dropped.discard()
                        self._queue.clear()
                        break
                except Exception as error:  # noqa: BLE001  (the next run has files too)
                    logger.error(
                        "the files of job %s are dropped: %s",
                        run.job_id,
                        type(error).__name__,
                    )
                finally:
                    run.discard()
            self._queue.popleft()
        self._changed()

    async def _send_files(self, run: _Run) -> None:
        # Those in memory are through before one on disk is even prepared, which can
        # take minutes: a log is not lost if the worker has to leave meanwhile.
        in_memory = [file for file in run.files if isinstance(file, ArtifactFile)]
        on_disk = [file for file in run.files if isinstance(file, StoredFile)]
        for files in (in_memory, on_disk):
            await self._send_together(run, files)

    async def _send_together(self, run: _Run, offered: Sequence[RunFile]) -> None:
        """Send files whose links are asked for in one request."""
        described: dict[str, JobArtifactFile] = {}
        for file in offered:
            try:
                described[file.kind] = await in_background(file.describe)
            except Exception as error:  # noqa: BLE001  (the others are still good)
                logger.warning(
                    "a file is dropped (%s): %s", file.kind, type(error).__name__
                )
                file.discard()
            finally:
                file.release()
        files = tuple(file for file in offered if file.kind in described)
        if not files:
            return
        for attempt in range(TRIES):
            if attempt:
                await asyncio.sleep(RETRY_SECONDS)
            links = await self._ask(
                MessageType.JOB_ARTIFACTS_READY,
                run,
                [described[file.kind] for file in files],
                ANSWER_SECONDS,
            )
            # Those without a link are not wanted.
            unwanted = [file for file in files if file.kind not in links]
            if unwanted:
                logger.warning(
                    "the files of job %s are dropped: no upload link for %s",
                    run.job_id,
                    ", ".join(file.kind for file in unwanted),
                )
                # Now: an answer about the others can take long to come.
                for file in unwanted:
                    file.discard()
                files = tuple(file for file in files if file.kind in links)
            failed: list[RunFile] = []
            for file in files:
                if await self._upload(links[file.kind], file):
                    # Each at once: it is not lost with one that follows it.
                    large = isinstance(file, StoredFile)
                    await self._ask(
                        MessageType.JOB_ARTIFACTS_UPLOADED,
                        run,
                        [described[file.kind]],
                        LARGE_ANSWER_SECONDS if large else ANSWER_SECONDS,
                    )
                    file.discard()
                else:
                    failed.append(file)
            files = tuple(failed)
            if not files:
                return
        logger.warning(
            "%d file(s) of job %s are dropped: the upload failed %d times",
            len(files),
            run.job_id,
            TRIES,
        )

    async def _ask(
        self,
        message_type: MessageType,
        run: _Run,
        files: Sequence[JobArtifactFile],
        seconds: float,
    ) -> dict[str, str]:
        """Send a request until it is answered; the same message each time."""
        message_id, message = self._encode(
            message_type,
            JobArtifactsPayload(
                job_id=run.job_id,
                dispatch_id=run.dispatch_id,
                lease_id=run.lease_id,
                execution_id=run.execution_id,
                files=list(files),
            ),
            run.job_id,
        )
        answer: asyncio.Future[dict[str, str]] = (
            asyncio.get_running_loop().create_future()
        )
        self._answers[message_id] = answer
        tries = lost = 0
        try:
            while tries < TRIES:
                self._reconnected.clear()
                while not await self._send(message):
                    await self._reconnected.wait()
                    self._reconnected.clear()
                reconnected = asyncio.create_task(self._reconnected.wait())
                try:
                    await asyncio.wait(
                        {answer, reconnected},
                        timeout=seconds,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    reconnected.cancel()
                if answer.done():
                    return answer.result()
                if self._reconnected.is_set():
                    if self._planned:
                        continue
                    lost += 1
                tries += 1
        finally:
            del self._answers[message_id]
        raise _NoAnswerError(connection_lost=lost == TRIES)

    async def _upload(self, url: str, file: RunFile) -> bool:
        if not url.startswith(("http://", "https://")):
            logger.warning("ignoring an upload URL that is not http(s)")
            return False
        try:
            async with asyncio.timeout(UPLOAD_SECONDS):
                await in_background(partial(_put, url, file))
        except Exception as error:  # noqa: BLE001
            # Only its type: the URL carries a signature.
            logger.warning("an upload failed (%s): %s", file.kind, type(error).__name__)
            return False
        finally:
            file.release()  # which ends an upload that took too long
        return True
