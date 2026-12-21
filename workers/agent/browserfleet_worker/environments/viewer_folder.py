"""The folder a headed worker shares with the live viewer (BROWSERFLEET_VIEWER=1).

It holds the displays of the running jobs, and each names its job once its browser
is up (``display.VirtualDisplay.label``). The viewer reads it from another
container, through a volume mounted where the displays put their sockets.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path

VIEWER_FOLDER = Path("/tmp/.X11-unix/browserfleet")
_LOCK = "lock"


def take_viewer_folder(folder: Path) -> int:
    """Make the folder, lock it and remove what an earlier worker left in it.

    Returns the lock: a descriptor to keep open for as long as the worker runs.
    One volume holds one worker, because two would give their displays the same
    numbers and take each other's sockets. Raises RuntimeError.
    """
    if sys.platform == "win32":
        raise RuntimeError("the viewer needs a Linux worker")
    import fcntl

    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        found = folder.lstat()
        if not stat.S_ISDIR(found.st_mode) or found.st_uid != os.getuid():
            raise RuntimeError(
                f"the viewer folder {folder} is not this worker's own folder"
            )
        folder.chmod(0o700)
        # Not inheritable, as every descriptor Python opens: a display or a browser
        # that outlives the worker must not go on holding the folder.
        # Write-only, in mode and in how it is opened: a viewer has this worker's user
        # number, and ``flock`` takes any descriptor, one opened for reading too. The
        # viewer's volume is read-only, so it cannot open the file for writing.
        lock = os.open(folder / _LOCK, os.O_CREAT | os.O_WRONLY, 0o200)
        try:
            os.fchmod(lock, 0o200)  # an earlier worker's file could be read
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError(
                    f"the viewer folder {folder} is in use by another worker: "
                    "give each worker a volume of its own"
                ) from error
            _clear(folder)
        except BaseException:
            os.close(lock)
            raise
    except OSError as error:
        raise RuntimeError(f"cannot use the viewer folder {folder}: {error}") from error
    return lock


def _clear(folder: Path) -> None:
    for path in folder.iterdir():
        if path.name == _LOCK:
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
