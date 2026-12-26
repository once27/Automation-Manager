"""Keep the installed headed worker running in a signed-in user's session.

    <python>\\pythonw.exe -I -S -B -X utf8 <release>\\workers\\windows\\session.py
        --data <folder> [--env NAME=VALUE]... [--check [--any-account]]

The scheduled task of install_headed.ps1 starts it at sign-in. It has no window, starts
launch.py without one, writes the worker's output to <folder>\\logs, and starts it again
after a failure, as the Windows service does. A worker that exits 0 was asked to stop,
and stays stopped until the next sign-in.

With --check it runs check.py once instead, the same way, into <folder>\\check-temp.

A newer installer goes back to an older release with that release's copy of this file,
so an option here must keep its meaning. Only the standard library: the packages of a
release that is damaged must not stop this from saying so.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime
from io import FileIO
from pathlib import Path
from typing import IO

RELEASE = Path(__file__).resolve().parents[2]
LOG_NAME = "browserfleet-headed-worker.log"

_LOG_BYTES = 10 * 1024 * 1024
_LOG_FILES = 8  # beside the one being written
_LINE_BYTES = 64 * 1024  # a longer line is written in pieces
_RESTART_SECONDS = 10
_RESTARTS = 5
_FORGIVEN_SECONDS = 300  # with no failure for this long, the count starts again
_STOP_SECONDS = 15  # a worker leaves within 8
_POLL_SECONDS = 0.5
_LAST_LINES_SECONDS = 5
# Of the user's or the machine's: they would come before the installer's own setting,
# or have job pages follow a proxy that it does not know of.
_REMOVED_VARIABLES = (
    "WSS_PROXY",
    "SOCKS_PROXY",
    "BROWSERFLEET_BROWSER_PROXY_URL",
    "BROWSERFLEET_BROWSER_PROXY_BYPASS",
)


class RollingLog:
    """A file that is put aside when it is full. For use from several threads.

    A line that cannot be written, on a full disk for instance, is lost. It never ends
    this process, or the copying that keeps the worker's output from blocking it: the
    next line tries again.
    """

    def __init__(
        self, path: Path, limit: int = _LOG_BYTES, files: int = _LOG_FILES
    ) -> None:
        self._path = path
        self._limit = self._full_at = limit
        self._files = files
        self._lock = threading.Lock()
        self._file: FileIO | None = None
        self._cut = False  # the file ends in a part of a line

    def write(self, line: bytes) -> None:
        with self._lock:
            try:
                self._write(line)
            except OSError:
                file, self._file = self._file, None
                if file is not None:
                    with suppress(OSError):
                        file.close()

    def _write(self, line: bytes) -> None:
        file = self._file or self._open()
        if file.tell() and file.tell() + len(line) > self._full_at:
            file = self._roll(file)
        if self._cut:
            line = b"\n" + line
        # Not buffered, or a line that failed would be written with a later one.
        self._cut = file.write(line) != len(line)

    def _open(self) -> FileIO:
        self._file = self._path.open("ab", buffering=0)
        return self._file

    def say(self, message: str, level: str = "INFO") -> None:
        now = datetime.now(UTC).isoformat(timespec="milliseconds")
        line = {
            "timestamp": now.replace("+00:00", "Z"),
            "level": level,
            "service": "worker",
            "logger": "session",
            "message": message,
        }
        self.write(json.dumps(line, separators=(",", ":")).encode() + b"\n")

    def _roll(self, file: FileIO) -> FileIO:
        aside = self._name(0)
        self._file = None
        file.close()
        try:
            os.replace(self._path, aside)
        except OSError:
            # Someone reads it in a way that keeps it in place. Go on in it, and try
            # again a while later.
            self._full_at += max(self._limit // 10, 1)
        else:
            self._full_at = self._limit
            for number in range(self._files - 1, -1, -1):
                with suppress(OSError):
                    os.replace(self._name(number), self._name(number + 1))
            self._cut = False
        return self._open()

    def _name(self, number: int) -> Path:
        return self._path.with_name(f"{self._path.name}.{number}")


class StopRequest:
    """The installer writes this file anew to ask for a stop. One from before this
    process started, which a cut-off run can leave, asks nothing."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._before = self._written()

    def _written(self) -> int | None:
        try:
            return self._path.stat().st_mtime_ns
        except OSError:
            return None

    def made(self) -> bool:
        written = self._written()
        return written is not None and written != self._before

    def wait(self, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while not self.made():
            left = end - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(left, _POLL_SECONDS))
        return True


class RestartPolicy:
    """Five restarts, counted again after five minutes with no failure."""

    def __init__(self) -> None:
        self._failures = 0
        self._last = 0.0

    def another(self, now: float) -> bool:
        if now - self._last > _FORGIVEN_SECONDS:
            self._failures = 0
        self._failures += 1
        self._last = now
        return self._failures <= _RESTARTS


def _python() -> str:
    """The console interpreter beside this windowless one, which the firewall rules
    name."""
    return str(Path(sys.executable).with_name("python.exe"))


def _command(script: str, *arguments: str) -> list[str]:
    path = RELEASE / "workers" / "windows" / script
    return [_python(), "-I", "-S", "-B", "-X", "utf8", str(path), *arguments]


def _environment(temp: Path, given: Sequence[str]) -> dict[str, str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if name.upper() not in _REMOVED_VARIABLES
    }
    environment["PLAYWRIGHT_BROWSERS_PATH"] = str(RELEASE / "browsers")
    environment["TEMP"] = environment["TMP"] = str(temp)
    for pair in given:
        name, _, value = pair.partition("=")
        environment[name.upper()] = value  # as os.environ has them on Windows
    return environment


def _start(
    command: list[str], environment: dict[str, str], output: int | IO[bytes]
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        command,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=output,
        stderr=subprocess.STDOUT,
        # A console of its own that is never shown: Node and Chromium share it, and
        # none of them opens a window for one. It also carries the Ctrl+C below.
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def _press_ctrl_c(pid: int) -> None:
    """In the console of that process, as a service wrapper stops a worker."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.FreeConsole()
    if not kernel32.AttachConsole(pid):
        return  # it has just ended; else the time limit ends it
    kernel32.SetConsoleCtrlHandler(None, True)  # this process ignores its own
    kernel32.GenerateConsoleCtrlEvent(0, 0)


def _stop(worker: subprocess.Popen[bytes], log: RollingLog) -> None:
    _press_ctrl_c(worker.pid)
    try:
        worker.wait(_STOP_SECONDS)
    except subprocess.TimeoutExpired:
        log.say("the worker did not stop in time; killing it", "ERROR")
        subprocess.run(
            ["taskkill.exe", "/T", "/F", "/PID", str(worker.pid)],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        worker.wait()


def _copy_lines(source: IO[bytes], log: RollingLog) -> None:
    with source:
        while line := source.readline(_LINE_BYTES):
            log.write(line if line.endswith(b"\n") else line + b"\n")


def _run_once(
    command: list[str], environment: dict[str, str], stop: StopRequest, log: RollingLog
) -> tuple[int, bool]:
    """The worker's exit code, and whether it was stopped from here."""
    worker = _start(command, environment, subprocess.PIPE)
    assert worker.stdout is not None
    copying = threading.Thread(
        target=_copy_lines, args=(worker.stdout, log), daemon=True
    )
    copying.start()
    stopped = False
    while worker.poll() is None:
        if stop.made():
            stopped = True
            _stop(worker, log)
        else:
            with suppress(subprocess.TimeoutExpired):
                worker.wait(_POLL_SECONDS)
    # A browser that outlives the worker keeps the pipe open.
    copying.join(_LAST_LINES_SECONDS)
    return worker.returncode, stopped


def run_worker(data: Path, given: Sequence[str]) -> int:
    log = RollingLog(data / "logs" / LOG_NAME)
    stop = StopRequest(data / "stop-request.txt")
    temp = data / "temp"
    environment = _environment(temp, given)
    environment["BROWSERFLEET_READY_FILE"] = str(temp / "worker.ready")
    # If this process is killed, the worker reports its job and leaves.
    environment["BROWSERFLEET_STOP_WITH_PARENT"] = "1"
    command = _command("launch.py", "--config", str(data / "config" / "worker.json"))
    policy = RestartPolicy()
    while True:
        try:
            code, stopped = _run_once(command, environment, stop, log)
        except OSError as error:
            log.say(f"the worker could not be started: {error.strerror}", "ERROR")
            return 1
        if stopped or code == 0:
            log.say(f"the worker has stopped (exit code {code})")
            return 0
        # For the installer, which need not wait for the attempts that follow.
        with suppress(OSError):
            (temp / "worker.failed").write_text(str(code), encoding="ascii")
        if not policy.another(time.monotonic()):
            log.say(
                f"the worker failed again (exit code {code}); giving up until the "
                "next sign-in",
                "ERROR",
            )
            return 1
        log.say(
            f"the worker failed (exit code {code}); starting it again in "
            f"{_RESTART_SECONDS} seconds",
            "WARNING",
        )
        if stop.wait(_RESTART_SECONDS):
            return 0


def run_check(data: Path, given: Sequence[str], any_account: bool) -> int:
    temp = data / "check-temp"
    arguments = ["--all", "--headed", *(["--any-account"] if any_account else [])]
    with (temp / "check.log").open("wb") as output:
        return _start(
            _command("check.py", *arguments), _environment(temp, given), output
        ).wait()


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="session.py")
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--env", action="append", default=[])
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--any-account", action="store_true")
    options = parser.parse_args(arguments)
    # At a sign-out Windows ends processes from the highest of these levels to the
    # lowest: this one last, so that the worker's last lines still reach the log.
    ctypes.WinDLL("kernel32").SetProcessShutdownParameters(0x100, 0)
    if options.check:
        return run_check(options.data, options.env, options.any_account)
    return run_worker(options.data, options.env)


if __name__ == "__main__":
    raise SystemExit(main())
