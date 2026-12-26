# pyright: reportPrivateUsage=false
"""``workers/windows/session.py``, which keeps an installed headed worker running.

It runs as it is installed: from a release's folder, by an interpreter without a
window. Only launch.py is a stand-in, and the waits are shorter.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import psutil
import pytest

if sys.platform == "win32":
    import _winapi

ROOT = Path(__file__).resolve().parents[3]
SESSION = ROOT / "workers" / "windows" / "session.py"

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")

_SHORTER = {
    "_RESTART_SECONDS = 10": "_RESTART_SECONDS = 0.2",
    "_POLL_SECONDS = 0.5": "_POLL_SECONDS = 0.1",
    "_STOP_SECONDS = 15": "_STOP_SECONDS = 2",
}
# The worker's own command, with a client that only waits to be told to stop.
_WORKER = f"""
import asyncio, os, pathlib, sys
sys.path[:0] = {[str(ROOT / "workers" / "agent"), *sys.path]!r}
from types import SimpleNamespace
from uuid import uuid4
from pydantic import SecretStr
from browserfleet_worker import main as main_module

data = pathlib.Path(sys.argv[2]).parents[1]

class Client:
    def __init__(self, config):
        self.stop = asyncio.Event()

    def request_shutdown(self):
        self.stop.set()

    async def run(self):
        (data / "running").write_text(str(os.getpid()))
        await self.stop.wait()
        (data / "stopped").write_text("cleanly")

main_module.load_config = lambda path: SimpleNamespace(
    environment="docker", worker_id=uuid4(), credential=SecretStr("c" * 32)
)
main_module.WorkerClient = Client
sys.exit(main_module.main(sys.argv[1:]))
"""


def _load() -> ModuleType:
    specification = importlib.util.spec_from_file_location("windows_session", SESSION)
    assert specification and specification.loader
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def _until(condition: Callable[[], bool], seconds: float = 30) -> None:
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.05)


class _Install:
    """A release in a folder with a space, whose launch.py and check.py are ``script``."""

    def __init__(self, folder: Path, script: str) -> None:
        self.data = folder / "the data"
        scripts = folder / "the release" / "workers" / "windows"
        for path in (scripts, *(self.data / n for n in ("logs", "temp", "check-temp"))):
            path.mkdir(parents=True)
        text = SESSION.read_text(encoding="utf-8")
        for usual, shorter in _SHORTER.items():
            assert text.count(usual) == 1
            text = text.replace(usual, shorter)
        (scripts / "session.py").write_text(text, encoding="utf-8")
        for name in ("launch.py", "check.py"):
            (scripts / name).write_text(script, encoding="utf-8")
        self.scripts = scripts

    def start(
        self, *arguments: str, env: dict[str, str] | None = None
    ) -> subprocess.Popen[bytes]:
        base = Path(str(getattr(sys, "_base_executable", sys.executable)))
        return subprocess.Popen(
            [
                *(str(base.with_name("pythonw.exe")), "-I", "-S", "-B", "-X", "utf8"),
                *(str(self.scripts / "session.py"), "--data", str(self.data)),
                *arguments,
            ],
            env={**os.environ, **(env or {})},
        )

    def lines(self) -> list[str]:
        log = self.data / "logs" / "browserfleet-headed-worker.log"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def said(self) -> str:
        """The messages of session.py itself."""
        found = [json.loads(line) for line in self.lines() if '"session"' in line]
        assert all(line["timestamp"].endswith("Z") for line in found)
        return "\n".join(line["message"] for line in found)

    def ask_to_stop(self) -> None:
        request = self.data / "stop-request.txt"
        request.write_text(str(time.monotonic_ns()), encoding="ascii")


def _finish(process: subprocess.Popen[bytes], seconds: float = 40) -> int:
    try:
        return process.wait(seconds)
    finally:
        if process.poll() is None:
            for child in psutil.Process(process.pid).children(recursive=True):
                child.kill()
            process.kill()


def test_the_worker_gets_its_settings_and_no_window(tmp_path: Path) -> None:
    script = """
import ctypes, json, os, sys
kernel32 = ctypes.windll.kernel32
print(json.dumps({"arguments": sys.argv[1:], "environment": dict(os.environ),
    "console": ctypes.windll.user32.IsWindowVisible(kernel32.GetConsoleWindow()),
    "program": sys.executable, "isolated": sys.flags.isolated, "bare": sys.flags.no_site}), flush=True)
print("and on stderr", file=sys.stderr)
"""
    install = _Install(tmp_path, script)
    process = install.start(
        *("--env", "https_proxy=http://given:1", "--env", "WITH=a=b c"),
        env={
            "HTTPS_PROXY": "http://the-users:1",
            "WSS_PROXY": "http://the-users:1",
            "Socks_Proxy": "socks5://the-users:1",
            "BROWSERFLEET_BROWSER_PROXY_URL": "http://the-users:1",
            "BROWSERFLEET_BROWSER_PROXY_BYPASS": "the-users",
            "KEPT": "yes",
        },
    )

    # Exit 0: the worker was asked to stop, so it is not started again.
    assert _finish(process) == 0
    lines = install.lines()
    assert lines[1] == "and on stderr" and len(lines) == 3
    assert "the worker has stopped (exit code 0)" in install.said()
    seen = json.loads(lines[0])
    data, environment = install.data, seen["environment"]
    assert seen["arguments"] == ["--config", str(data / "config" / "worker.json")]
    assert seen["program"].endswith("\\python.exe")  # which the firewall rules name
    assert seen["isolated"] and seen["bare"] and not seen["console"]
    assert environment["HTTPS_PROXY"] == "http://given:1"
    assert environment["WITH"] == "a=b c" and environment["KEPT"] == "yes"
    assert "the-users" not in json.dumps(environment)
    assert environment["TEMP"] == environment["TMP"] == str(data / "temp")
    ready = str(data / "temp" / "worker.ready")
    assert environment["BROWSERFLEET_READY_FILE"] == ready
    assert environment["BROWSERFLEET_STOP_WITH_PARENT"] == "1"
    browsers = str(tmp_path / "the release" / "browsers")
    assert environment["PLAYWRIGHT_BROWSERS_PATH"] == browsers


def test_a_worker_that_fails_is_started_five_times_more(tmp_path: Path) -> None:
    install = _Install(tmp_path, "print('started'); raise SystemExit(3)")

    assert _finish(install.start()) == 1

    assert install.lines().count("started") == 6
    assert install.said().count("starting it again") == 5
    assert "giving up until the next sign-in" in install.said()
    # What tells the installer at once.
    failed = install.data / "temp" / "worker.failed"
    assert failed.read_text(encoding="ascii") == "3"


def test_failures_are_forgotten_after_five_quiet_minutes() -> None:
    policy = _load().RestartPolicy()

    assert [policy.another(second) for second in range(1000, 1006)] == [True] * 5 + [
        False
    ]
    policy = _load().RestartPolicy()
    assert all(policy.another(1000 + 301 * number) for number in range(20))


def test_a_stop_request_ends_the_worker_cleanly(tmp_path: Path) -> None:
    install = _Install(tmp_path, _WORKER)
    install.ask_to_stop()  # from a run that was cut off: it must not stop this one
    process = install.start()
    _until((install.data / "running").exists)
    time.sleep(0.5)
    assert process.poll() is None

    install.ask_to_stop()

    assert _finish(process) == 0
    assert (install.data / "stopped").read_text() == "cleanly"
    assert "the worker has stopped (exit code 0)" in install.said()


def test_a_stop_request_between_two_attempts_ends_it(tmp_path: Path) -> None:
    install = _Install(tmp_path, "raise SystemExit(1)")
    session = install.scripts / "session.py"
    text = session.read_text(encoding="utf-8")
    session.write_text(text.replace("_RESTART_SECONDS = 0.2", "_RESTART_SECONDS = 60"))
    process = install.start()
    _until(lambda: "starting it again" in install.said())

    install.ask_to_stop()

    assert _finish(process, 10) == 0


def test_a_worker_that_does_not_stop_is_killed_with_what_it_started(
    tmp_path: Path,
) -> None:
    script = """
import pathlib, signal, subprocess, sys, time
signal.signal(signal.SIGINT, signal.SIG_IGN)
if len(sys.argv) > 2:
    child = subprocess.Popen([sys.executable, __file__], creationflags=8)
    (pathlib.Path(sys.argv[2]).parents[1] / "child").write_text(str(child.pid))
time.sleep(120)
"""
    install = _Install(tmp_path, script)
    process = install.start()
    note = install.data / "child"
    _until(lambda: note.exists() and bool(note.read_text()))
    child = int(note.read_text())
    assert psutil.pid_exists(child)

    install.ask_to_stop()

    assert _finish(process) == 0
    assert "did not stop in time; killing it" in install.said()
    _until(lambda: not psutil.pid_exists(child))


def test_a_worker_leaves_cleanly_when_this_process_is_killed(tmp_path: Path) -> None:
    install = _Install(tmp_path, _WORKER)
    process = install.start()
    running = install.data / "running"
    _until(lambda: running.exists() and bool(running.read_text()))
    worker = psutil.Process(int(running.read_text()))

    process.kill()

    worker.wait(20)
    assert (install.data / "stopped").read_text() == "cleanly"


def test_a_worker_that_cannot_be_started_is_said(tmp_path: Path) -> None:
    install = _Install(tmp_path, "")
    text = (install.scripts / "session.py").read_text(encoding="utf-8")
    text = text.replace('with_name("python.exe")', 'with_name("no-such-python.exe")')
    (install.scripts / "session.py").write_text(text, encoding="utf-8")

    assert _finish(install.start()) == 1

    assert "the worker could not be started" in install.said()


def test_the_check_runs_once_and_keeps_what_it_says(tmp_path: Path) -> None:
    script = """
import os, sys
print(sys.argv[1:], os.environ["TEMP"], "BROWSERFLEET_READY_FILE" in os.environ, flush=True)
print("ends", file=sys.stderr)
raise SystemExit(5)
"""
    install = _Install(tmp_path, script)

    assert _finish(install.start("--check")) == 5
    log = install.data / "check-temp" / "check.log"
    first, last = log.read_text(encoding="utf-8").splitlines()
    temp = install.data / "check-temp"
    assert first == f"['--all', '--headed'] {temp} False"
    assert last == "ends"
    assert install.lines() == []

    assert _finish(install.start("--check", "--any-account")) == 5
    assert "'--any-account'" in log.read_text(encoding="utf-8")


def test_a_request_that_the_user_cannot_read_is_seen(tmp_path: Path) -> None:
    # As installed: the user may list the data folder and read nothing in it.
    request = tmp_path / "stop-request.txt"
    stop = _load().StopRequest(request)
    request.write_text("x", encoding="ascii")
    icacls = str(Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe")
    closed = [icacls, str(request), "/inheritance:r", "/grant:r", "*S-1-5-18:F", "/q"]
    subprocess.run(closed, check=True, capture_output=True)
    try:
        try:
            request.read_text(encoding="ascii")
        except PermissionError:
            pass
        else:
            pytest.skip("this account reads it all the same, as on GitHub's machine")

        assert stop.made()
    finally:
        subprocess.run([icacls, str(request), "/reset", "/q"], check=True)


def test_a_request_that_is_held_open_is_seen(tmp_path: Path) -> None:
    """Not readable for any account, an administrator's included."""
    assert sys.platform == "win32"  # for the type checker
    request = tmp_path / "stop-request.txt"
    stop = _load().StopRequest(request)
    request.write_text("x", encoding="ascii")
    held = _winapi.CreateFile(
        str(request), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0
    )
    try:
        with pytest.raises(PermissionError):
            request.read_text(encoding="ascii")

        assert stop.made()
    finally:
        _winapi.CloseHandle(held)


# --- the log


def test_a_full_log_is_put_aside_and_old_ones_go(tmp_path: Path) -> None:
    path = tmp_path / "a.log"
    log = _load().RollingLog(path, limit=10, files=2)

    for number in range(5):
        log.write(f"line {number}\n".encode())

    names = sorted(entry.name for entry in tmp_path.iterdir())
    assert names == ["a.log", "a.log.1", "a.log.2"]
    assert path.read_bytes() == b"line 4\n"
    assert (tmp_path / "a.log.1").read_bytes() == b"line 3\n"
    assert (tmp_path / "a.log.2").read_bytes() == b"line 2\n"


def test_a_log_that_is_held_open_loses_no_line_and_no_older_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "a.log"
    log = _load().RollingLog(path, limit=10, files=2)
    log.write(b"line 0\n")
    log.write(b"line 1\n")

    with path.open("rb"):  # Python's own does not let it be renamed
        for number in range(2, 6):
            log.write(f"line {number}\n".encode())
        assert (tmp_path / "a.log.1").read_bytes() == b"line 0\n"
    log.write(b"line 6\n")

    kept = b"".join((tmp_path / f"a.log{end}").read_bytes() for end in (".2", ".1", ""))
    assert kept == b"".join(f"line {number}\n".encode() for number in range(7))


class _FullOnce:
    """The log's file on a disk that is full for one line, of which it takes a part."""

    def __init__(self, file: Any, takes: int | None) -> None:
        self.file, self.takes = file, takes

    def tell(self) -> int:
        return self.file.tell()

    def write(self, line: bytes) -> int:
        if self.takes is None:
            raise OSError(28, "No space left on device")
        written, self.takes = self.file.write(line[: self.takes]), None
        return written

    def close(self) -> None:
        self.file.close()
        raise OSError(28, "No space left on device")


@pytest.mark.parametrize(("takes", "left"), [(None, b""), (3, b"los\n")])
def test_a_line_that_cannot_be_written_is_lost_and_the_next_is_not(
    tmp_path: Path, takes: int | None, left: bytes
) -> None:
    path = tmp_path / "a.log"
    module = _load()
    log = module.RollingLog(path)
    log.write(b"first\n")
    log._file = _FullOnce(log._file, takes)
    lines = [b"lost\n", *([b"lost too\n"] if takes else []), b"next\n", b"last\n"]

    module._copy_lines(io.BytesIO(b"".join(lines)), log)
    log.say("and session.py goes on")

    said = path.read_bytes()
    assert said.startswith(b"first\n" + left + b"next\nlast\n{")


def test_a_log_that_cannot_be_opened_ends_neither_process(tmp_path: Path) -> None:
    # More than a pipe holds: a worker whose output nobody reads would hang.
    script = """
import pathlib, sys
print("x\\n" * 40_000, flush=True)
data = pathlib.Path(sys.argv[2]).parents[1]
(data / "logs" / "browserfleet-headed-worker.log").rmdir()
print("and again", flush=True)
"""
    install = _Install(tmp_path, script)
    (install.data / "logs" / "browserfleet-headed-worker.log").mkdir()

    assert _finish(install.start()) == 0

    assert "and again" in install.lines()
    assert "the worker has stopped (exit code 0)" in install.said()


def test_a_line_without_an_end_is_written_in_pieces(tmp_path: Path) -> None:
    install = _Install(tmp_path, "print('x' * 200_000, end='')")

    assert _finish(install.start()) == 0

    lines = install.lines()
    assert "".join(lines[:-1]) == "x" * 200_000
    assert max(map(len, lines)) <= 64 * 1024
