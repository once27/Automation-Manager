"""A private virtual display for one headed browser on Linux."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import struct
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from uuid import UUID

from browserfleet_worker.environments.base import DisplayUnavailable

logger = logging.getLogger(__name__)

_START_SECONDS = 10  # normally well under a second
_STOP_SECONDS = 0.3  # before a kill; adds to the second a worker allows its driver
# How long Xvfb stays without a client before it ends by itself. That is for a worker
# that was killed and cannot stop it. Not at once: a browser's first connection may be
# a brief one, and the display must still be there for the next.
_ABANDONED_SECONDS = 10
# Larger than the window a browser opens by default.
_SCREEN = "1920x1080x24"
# What the live viewer reads; workers/docker/viewer/viewer.py knows it too.
_ENTRY = "job.json"


class DisplayError(DisplayUnavailable):
    """The display could not be started, so no browser was."""


class VirtualDisplay:
    """One Xvfb process, which only the holder of its cookie can connect to.

    Meant for one job: whoever shares a display also shares its clipboard, and can
    watch the other windows and type into them.
    """

    def __init__(
        self, *, framebuffer_in_file: bool = False, parent: Path | None = None
    ) -> None:
        """``framebuffer_in_file`` is for tests: it writes the screen to disk.

        A display whose folder is under ``parent``, the viewer folder, can be
        shown by the live viewer once it is labelled. Any other is private.
        """
        self.name = ""  # such as ":0", once started
        self._framebuffer_in_file = framebuffer_in_file
        self._parent = parent
        self._folder: Path | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._stopping = False

    @property
    def framebuffer(self) -> Path | None:
        """The screen's memory, as a file in X window dump format."""
        if self._folder is None or not self._framebuffer_in_file:
            return None
        return self._folder / "Xvfb_screen0"

    def browser_environment(self) -> dict[str, str]:
        """The environment for a browser that is to use this display and no other."""
        assert self.name and self._folder is not None
        environment = dict(os.environ)
        # On a host with a Wayland desktop, a browser could choose that instead.
        environment.pop("WAYLAND_DISPLAY", None)
        return environment | {
            "DISPLAY": self.name,
            "XAUTHORITY": str(self._folder / "cookie"),
            "XDG_SESSION_TYPE": "x11",
        }

    async def start(self) -> None:
        """Start Xvfb and wait until it accepts clients; DisplayError if it does not.

        However this ends, the caller calls ``stop``.
        """
        try:
            async with asyncio.timeout(_START_SECONDS):
                await self._start()
        except TimeoutError as error:
            raise DisplayError(
                f"the display did not start in {_START_SECONDS} seconds"
            ) from error
        except OSError as error:
            raise DisplayError(f"the display could not start: {error}") from error

    async def _start(self) -> None:
        self._folder = Path(  # 0700
            tempfile.mkdtemp(prefix="browserfleet-display-", dir=self._parent)
        )
        cookie = self._folder / "cookie"
        _write_cookie(cookie)
        options: list[str] = []
        if self._framebuffer_in_file:
            options = ["-fbdir", str(self._folder)]
        errors = self._folder / "errors"
        with errors.open("wb") as error_file:
            self._process = await asyncio.create_subprocess_exec(
                "Xvfb",
                *("-displayfd", "1"),  # picks a free number and writes it to stdout
                *("-screen", "0", _SCREEN),
                *("-auth", str(cookie)),
                *("-nolisten", "tcp"),
                *("-terminate", str(_ABANDONED_SECONDS)),
                *options,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=error_file,
                start_new_session=True,  # or Ctrl+C ends it before its browser
            )
        assert self._process.stdout is not None
        line = b""
        if not self._stopping:  # else stop() found no process to end
            line = await self._process.stdout.readline()
        if self._stopping:
            raise DisplayError("the display was stopped while it was starting")
        number = line.decode(errors="replace").strip()
        if not number.isdecimal():
            reason = errors.read_text(errors="replace").strip()[-500:]
            raise DisplayError(f"Xvfb ended without starting a display: {reason}")
        self.name = f":{number}"

    def label(self, job_id: UUID) -> None:
        """Offer this display to the live viewer, as the screen of ``job_id``.

        Does nothing for a private display. Raises OSError.
        """
        if self._parent is None or self._folder is None or not self.name:
            return
        entry = {
            "job_id": str(job_id),
            "display": int(self.name.removeprefix(":")),
            "started": time.time(),
        }
        # Whole or not at all: the viewer reads it at any moment.
        unfinished = self._folder / f"{_ENTRY}.new"
        unfinished.write_text(json.dumps(entry), encoding="utf-8")
        unfinished.replace(self._folder / _ENTRY)

    async def stop(self) -> None:
        """End Xvfb and remove its folder. Safe to call again, or at the same time."""
        process = self._process
        lost = process is not None and bool(process.returncode)
        if lost and self.name and not self._stopping:
            logger.error("display %s ended by itself", self.name)
        self._stopping = True
        try:
            if process is not None and process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                with suppress(TimeoutError):
                    async with asyncio.timeout(_STOP_SECONDS):
                        await process.wait()
        finally:
            # Also when this is cancelled while it waits.
            if process is not None and process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            if self._folder is not None:
                shutil.rmtree(self._folder, ignore_errors=True)
        if process is not None:
            await process.wait()


def _write_cookie(path: Path) -> None:
    """Write a new Xauthority file with one entry, for any display.

    Not with xauth, which takes the cookie on its command line. The display's number
    is not known yet.
    """

    def field(value: bytes) -> bytes:
        return struct.pack(">H", len(value)) + value

    family_wild = struct.pack(">H", 0xFFFF)
    address = number = field(b"")
    method, cookie = field(b"MIT-MAGIC-COOKIE-1"), field(secrets.token_bytes(16))
    with open(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600), "wb") as file:
        file.write(family_wild + address + number + method + cookie)
