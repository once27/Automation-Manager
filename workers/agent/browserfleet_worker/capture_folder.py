"""Where the files that a run leaves lie until they are uploaded.

A recording holds what the browser saw and typed, passwords and cookies included. So
each run has a folder that only the worker's own user can read, and everything here is
removed: a run's folder once its files are uploaded or given up, and whatever an earlier
worker left, such as one that was killed, when this one starts.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
import sys
import tempfile
import threading
from contextlib import suppress
from pathlib import Path
from uuid import UUID, uuid4

logger = logging.getLogger(__name__)

# No capture begins with less than this free: the host needs it more.
MIN_FREE_BYTES = 1024**3


class NoCaptureError(Exception):
    """Nothing can be recorded for this run. Its text is for the tenant."""


class CaptureFolders:
    """``<temp>/browserfleet-<worker_id>/``, with one folder for each run."""

    def __init__(self, worker_id: UUID) -> None:
        self.root = Path(tempfile.gettempdir()) / f"browserfleet-{worker_id}"
        self._in_use: set[str] = set()

    def reserve(self) -> CaptureFolder:
        """A folder for a run. It is not made yet: that is ``create``."""
        name = uuid4().hex
        self._in_use.add(name)
        return CaptureFolder(self, name)

    def sweep(self) -> None:
        """Remove everything that no run of this worker uses. Never raises.

        Links and junctions are removed themselves; what they lead to is not touched.
        """
        try:
            if not os.path.lexists(self.root):
                return
            self._check_root()
            names = [entry.name for entry in os.scandir(self.root)]
        except OSError as error:
            # Of the worker's own folder: its text names nothing else.
            logger.error("cannot clean up the folder for recordings: %s", error)
            return
        # Read after the listing: a name is in use before its folder exists.
        left = [
            name
            for name in names
            if name not in self._in_use and not _remove(self.root / name)
        ]
        if left:
            logger.error(
                "%d leftover(s) in %s could not be removed; they can hold passwords "
                "and cookies",
                len(left),
                self.root,
            )

    def close(self) -> None:
        """Remove everything, in use or not: the worker is leaving."""
        self._in_use.clear()
        self.sweep()
        with suppress(OSError):
            self.root.rmdir()  # unless something could not be removed

    def make_root(self) -> None:
        """Make the folder or check that it is ours. Raises OSError."""
        with suppress(FileExistsError):
            self.root.mkdir(mode=0o700)
        self._check_root()

    def _check_root(self) -> None:
        """Everyone can predict its name, and make it first in a shared temp folder."""
        found = self.root.lstat()
        if not stat.S_ISDIR(found.st_mode) or self.root.is_junction():
            raise OSError(f"{self.root} is not a folder")
        # Windows needs no such check: each run's folder has permissions of its own.
        if sys.platform != "win32":
            if found.st_uid != os.getuid():
                raise OSError(f"{self.root} belongs to another user")
            self.root.chmod(0o700)

    def released(self, name: str) -> None:
        self._in_use.discard(name)


class CaptureFolder:
    """The folder of one run."""

    def __init__(self, folders: CaptureFolders, name: str) -> None:
        self._folders = folders
        self._name = name
        self._lock = threading.Lock()  # a removal can be asked for twice at once
        self.path = folders.root / name
        self.traces_dir = self.path / "recording"  # Playwright's, while it records
        self.trace_file = self.path / "trace.zip"

    def create(self) -> None:
        """Make the folder. Raises NoCaptureError."""
        self._folders.sweep()  # what could not be removed before, or came late
        try:
            self._folders.make_root()
            free = shutil.disk_usage(self._folders.root).free
            if free < MIN_FREE_BYTES:
                logger.warning("nothing is recorded: only %d MB free", free // 1024**2)
                raise NoCaptureError("the worker's disk is nearly full")
            # Windows also takes this mode: the owner, administrators and the system.
            self.path.mkdir(mode=0o700)
        except OSError as error:
            logger.error("cannot make a folder for recordings: %s", error)
            raise NoCaptureError("the worker has no place for it") from None

    def recording_bytes(self) -> int:
        """The size of what Playwright has written so far."""
        return _size(self.traces_dir)

    def remove_recording(self) -> None:
        """Remove all but the finished file. Never raises."""
        with self._lock:
            _remove(self.traces_dir)

    def remove(self) -> None:
        """Remove everything. Never raises, and may be called again.

        What cannot be removed now is tried again with the next run's folder, and when
        the worker ends or starts.
        """
        with self._lock:
            self._folders.released(self._name)
            if not _remove(self.path):
                logger.warning("a recording could not be removed yet: %s", self.path)


def _remove(path: Path) -> bool:
    """Whether nothing is left at ``path``."""

    def go_on(_function: object, _path: str, _error: BaseException) -> None:
        """Remove the rest all the same."""

    with suppress(OSError):
        if path.is_symlink() or path.is_junction() or not path.is_dir():
            path.unlink(missing_ok=True)
        else:
            # Does not follow links or junctions either.
            shutil.rmtree(path, onexc=go_on)
    return not os.path.lexists(path)


def _size(folder: Path) -> int:
    total = 0
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                with suppress(OSError):  # it has gone meanwhile
                    if entry.is_dir(follow_symlinks=False):
                        if not entry.is_junction():
                            total += _size(Path(entry.path))
                    else:
                        total += entry.stat(follow_symlinks=False).st_size
    except OSError:
        pass
    return total
