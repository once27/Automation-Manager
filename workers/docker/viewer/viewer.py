"""Shows one headed job of a worker to an operator, view-only, through noVNC.

The main process of the viewer image. It runs a web server (websockify) with
noVNC's pages, and one VNC server (TigerVNC's X0tigervnc) on the display of the
oldest running job; when that job ends, on the next one. It reads the displays
from the folder the worker shares (BROWSERFLEET_VIEWER=1), and has no address of
the control plane, no worker credential and no way to report on a job.

It ends by itself after --minutes. It logs when a job is shown and what the VNC
server says about connections; it cannot say who connected, because there is one
shared password. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

# Where the worker puts the displays it offers (environments/viewer_folder.py) and
# the file in each that names its job (environments/display.py).
FOLDER = Path("/tmp/.X11-unix/browserfleet")
ENTRY = "job.json"
PASSWORD_FILE = Path("/run/browserfleet/viewer-password")
# A tmpfs that only this user can read: the VNC server's socket and password.
RUN = Path("/run/viewer")
WEB = "/usr/share/novnc"
PORT = 6080  # inside the container; run.py publishes it on the host's loopback

_PASSWORD_LENGTH = 8  # VNC ignores everything after the eighth character
_START_SECONDS = 5  # for a VNC server to open a display; normally well under one
_RETRY_SECONDS = 10  # before a display that could not be opened is tried again
_STOP_SECONDS = 1  # before a kill

log = logging.getLogger("viewer")


class ViewerError(RuntimeError):
    """The viewer cannot run; the message says why and never holds the password."""


@dataclass(frozen=True)
class Entry:
    """One display a worker offers."""

    folder: Path
    job_id: str
    display: int
    started: float


class Server(Protocol):
    """A VNC server on one display."""

    def poll(self) -> int | None: ...

    def stop(self) -> None: ...


def read_entries(folder: Path) -> list[Entry]:
    """The displays on offer, the oldest first. Whatever cannot be read is left out:
    a worker writes and removes them while this reads."""
    entries: list[Entry] = []
    for path in folder.glob(f"browserfleet-display-*/{ENTRY}"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            display = data["display"]
            if not isinstance(display, int) or display < 0:
                continue
            entries.append(
                Entry(
                    path.parent,
                    str(UUID(data["job_id"])),
                    display,
                    float(data["started"]),
                )
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return sorted(entries, key=lambda entry: (entry.started, entry.folder.name))


class Supervisor:
    """Keeps a VNC server on the oldest display that can be opened."""

    def __init__(
        self,
        folder: Path,
        start: Callable[[Entry], Server | None],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.shown: Entry | None = None
        self._folder = folder
        self._start = start
        self._clock = clock
        self._server: Server | None = None
        self._failed: dict[Path, float] = {}  # when each could not be opened

    def step(self) -> None:
        """Drop a server that ended or whose job did; start one if there is none."""
        if self._server is not None:
            assert self.shown is not None
            entry = self.shown.folder / ENTRY
            if self._server.poll() is None and entry.exists():
                return
            log.info("job %s is no longer shown", self.shown.job_id)
            self.close()
        now = self._clock()
        for entry in read_entries(self._folder):
            failed = self._failed.get(entry.folder)
            if failed is not None and now - failed < _RETRY_SECONDS:
                continue
            server = self._start(entry)
            if server is not None:
                self.shown, self._server = entry, server
                self._failed.pop(entry.folder, None)
                log.info("showing job %s", entry.job_id)
                return
            if failed is None:
                log.warning("cannot open the display of job %s", entry.job_id)
            self._failed[entry.folder] = now

    def close(self) -> None:
        """Stop the server, which cuts off whoever is watching."""
        server, self._server, self.shown = self._server, None, None
        if server is not None:
            server.stop()


def serve(
    supervisor: Supervisor,
    *,
    seconds: float,
    stop_requested: Callable[[], bool],
    web_server_alive: Callable[[], bool],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Run until told to stop, the time is up or the web server ends: says which."""
    end = clock() + seconds
    try:
        while True:
            if stop_requested():
                return "stop"
            if not web_server_alive():
                return "web server ended"
            if clock() >= end:
                return "time limit"
            supervisor.step()
            sleep(max(0.0, min(0.5, end - clock())))
    finally:
        supervisor.close()


def read_password(path: Path) -> str:
    """The password: one line of exactly 8 printable ASCII characters.

    A longer one would be cut without a word, and an outer space is easily lost.
    """
    try:
        content = path.read_bytes()
    except OSError as error:
        raise ViewerError(
            f"cannot read the password file {path}: {error.strerror}"
        ) from error
    for ending in (b"\r\n", b"\n"):
        if content.endswith(ending):
            content = content.removesuffix(ending)
            break
    if (
        len(content) != _PASSWORD_LENGTH
        or content != content.strip()
        or not all(0x20 <= byte < 0x7F for byte in content)
    ):
        raise ViewerError(
            f"the password file {path} must hold exactly {_PASSWORD_LENGTH} "
            "printable ASCII characters, with no space around them"
        )
    return content.decode("ascii")


def server_command(
    display: int, name: str, socket_path: Path, password_file: Path
) -> list[str]:
    """A VNC server that shows a display and takes nothing from whoever watches.

    It has no clipboard at all; check_viewer.py checks that of the pinned build.
    """
    return [
        "X0tigervnc",
        *("-display", f":{display}"),
        *("-rfbport", "-1"),  # no network port: only the socket below
        *("-rfbunixpath", str(socket_path)),
        *("-rfbunixmode", "0600"),
        *("-SecurityTypes", "VncAuth"),
        *("-PasswordFile", str(password_file)),
        *("-desktop", name),
        "-AcceptKeyEvents=0",
        "-AcceptPointerEvents=0",
        "-AcceptSetDesktopSize=0",
    ]


def redact(line: str) -> str:
    """Cut what follows a ``?``: a hand-made link can carry the password there, and
    websockify logs the address it was asked for."""
    path, found, _ = line.partition("?")
    return f"{path}?<removed>" if found else path


def login_outcome(line: str) -> str | None:
    """What a line of the VNC server says about a login, if anything."""
    if "AuthFailureException" in line:
        return "login refused"
    # Its own words for a login are none: this is the first thing only one is sent.
    if "Server default pixel format" in line:
        return "login accepted"
    return None


def _log_output(process: subprocess.Popen[str], source: str) -> None:
    """Pass a child's output on, without queries and blank lines."""

    def forward() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            # TigerVNC puts its own date on a line without an indent.
            if line.strip() and (source != "vnc" or line.startswith(" ")):
                log.info("%s: %s", source, redact(line.strip()))
            if source == "vnc" and (outcome := login_outcome(line)) is not None:
                log.info(outcome)

    threading.Thread(target=forward, daemon=True).start()


def _end(process: subprocess.Popen[str]) -> None:
    process.terminate()
    try:
        process.wait(_STOP_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _start_server(
    entry: Entry, socket_path: Path, password_file: Path
) -> Server | None:
    """A VNC server that listens, or None if it could not open the display."""
    socket_path.unlink(missing_ok=True)  # one that was killed leaves it behind
    name = f"BrowserFleet job {entry.job_id}"
    process = subprocess.Popen(
        server_command(entry.display, name, socket_path, password_file),
        env={
            **os.environ,
            "DISPLAY": f":{entry.display}",
            "XAUTHORITY": str(entry.folder / "cookie"),
        },
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    _log_output(process, "vnc")
    deadline = time.monotonic() + _START_SECONDS
    # It makes its socket only once it has the display.
    while process.poll() is None and time.monotonic() < deadline:
        if socket_path.exists():
            return _VncServer(process)
        time.sleep(0.05)
    _end(process)
    return None


class _VncServer:
    def __init__(self, process: subprocess.Popen[str]) -> None:
        self._process = process

    def poll(self) -> int | None:
        return self._process.poll()

    def stop(self) -> None:
        _end(self._process)


def write_vnc_password(password: str, path: Path) -> None:
    """In the form the VNC server reads: only scrambled, so it stays in memory."""
    done = subprocess.run(
        ["vncpasswd", "-f"],
        input=f"{password}\n".encode(),
        capture_output=True,
        check=True,
    )
    descriptor = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with open(descriptor, "wb") as file:
        file.write(done.stdout)


def _minutes(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 480:
        raise argparse.ArgumentTypeError("must be between 1 and 480")
    return value


def parser() -> argparse.ArgumentParser:
    # No option turns input on: a test switch here could switch view-only off.
    result = argparse.ArgumentParser(prog="viewer", allow_abbrev=False)
    result.add_argument(
        "--minutes",
        type=_minutes,
        default=60,
        help="end after this long (default 60, at most 480)",
    )
    result.add_argument("--password-file", type=Path, default=PASSWORD_FILE)
    return result


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    return parser().parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    arguments = parse(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        stream=sys.stdout,
        force=True,
    )
    stopped: list[int] = []

    def request_stop(number: int, frame: object) -> None:
        stopped.append(number)

    # As the container's main process, an unhandled SIGTERM would be ignored.
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, request_stop)
    socket_path, vnc_password = RUN / "vnc.sock", RUN / "passwd"
    try:
        write_vnc_password(read_password(arguments.password_file), vnc_password)
        web = subprocess.Popen(
            [
                "websockify",
                *("--web", WEB),
                *("--unix-target", str(socket_path)),
                f"0.0.0.0:{PORT}",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
    except (ViewerError, OSError, subprocess.CalledProcessError) as error:
        log.error("viewer stopped: %s", error)
        return 1
    _log_output(web, "web")
    log.info("viewer started; it ends after %s minutes", arguments.minutes)
    supervisor = Supervisor(
        FOLDER, lambda entry: _start_server(entry, socket_path, vnc_password)
    )
    try:
        reason = serve(
            supervisor,
            seconds=arguments.minutes * 60,
            stop_requested=lambda: bool(stopped),
            web_server_alive=lambda: web.poll() is None,
        )
    finally:
        with suppress(OSError):
            _end(web)
    log.info("viewer ended: %s", reason)
    return 1 if reason == "web server ended" else 0


if __name__ == "__main__":
    raise SystemExit(main())
