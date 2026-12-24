# pyright: reportPrivateUsage=false
"""Stopping as a Windows service or in a console: window close, sign-out, shutdown,
a parent that dies, an inherited "ignore Ctrl+C"; the ready file and log times.

The console events' handling is called directly, so it is tested everywhere.
What needs a real Windows console or process handle is skipped elsewhere.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import psutil
import pytest
from browserfleet_worker import main as main_module
from playwright.async_api import Error as PlaywrightError
from test_windows_native import _command, _Probe

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")

_CTRL_C, _CTRL_BREAK, _CLOSE, _LOGOFF, _SHUTDOWN = 0, 1, 2, 5, 6
_WORKER_PATH = str(Path(__file__).parents[1])


@pytest.fixture
def shutdown(monkeypatch: pytest.MonkeyPatch) -> Iterator[main_module._Shutdown]:
    # A deadline that fires would end pytest itself.
    def forbidden(code: int) -> None:
        raise AssertionError(f"forced exit {code}")

    monkeypatch.setattr(main_module.os, "_exit", forbidden)
    handling = main_module._Shutdown()
    try:
        yield handling
    finally:
        handling.restore()


class _Client:
    """Runs until asked to stop, then takes a moment to clean up."""

    def __init__(self) -> None:
        self.stop = asyncio.Event()
        self.cleaned = False

    def request_shutdown(self) -> None:
        self.stop.set()

    async def run(self) -> None:
        await self.stop.wait()
        await asyncio.sleep(0.2)
        self.cleaned = True


class _Event(threading.Thread):
    """A console event, on a thread of its own as Windows delivers it."""

    def __init__(self, shutdown: main_module._Shutdown, event: int) -> None:
        super().__init__(daemon=True)
        self.shutdown = shutdown
        self.event = event
        self.handled: bool | None = None

    def run(self) -> None:
        self.handled = self.shutdown.console_event(self.event)


@pytest.mark.parametrize("event", [_CLOSE, _LOGOFF, _SHUTDOWN])
def test_close_logoff_and_shutdown_events_request_a_stop_and_wait_for_it(
    event: int,
    shutdown: main_module._Shutdown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main_module, "_in_session_0", lambda: False)
    client = _Client()
    delivered = _Event(shutdown, event)

    async def run() -> None:
        asyncio.get_running_loop().call_later(0.05, delivered.start)
        async with asyncio.timeout(3):
            await shutdown.run(client)  # type: ignore[arg-type]

    asyncio.run(run())

    assert client.cleaned
    # Still waiting: Windows ends the process as soon as the handler returns.
    assert delivered.is_alive()
    shutdown.restore()  # cleanup has ended
    delivered.join(3)
    assert not delivered.is_alive()
    assert delivered.handled is True


@pytest.mark.parametrize("event", [_CTRL_C, _CTRL_BREAK])
def test_ctrl_c_and_ctrl_break_are_left_to_the_signal_handlers(
    event: int, shutdown: main_module._Shutdown
) -> None:
    assert shutdown.console_event(event) is False
    assert shutdown._requested is False


def test_logoff_is_ignored_in_session_0(
    shutdown: main_module._Shutdown, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "_in_session_0", lambda: True)

    # Handled, so that no handler after this one ends the service.
    assert shutdown.console_event(_LOGOFF) is True
    assert shutdown._requested is False

    # Shutdown is not sign-out: it still stops a service.
    monkeypatch.setattr(main_module, "_CONSOLE_EXIT_SECONDS", 0)
    delivered = _Event(shutdown, _SHUTDOWN)
    delivered.start()
    while not shutdown._requested:
        time.sleep(0.01)
    shutdown.restore()
    delivered.join(3)
    assert delivered.handled is True


@pytest.mark.parametrize("client_finished", [False, True])
@pytest.mark.parametrize("already_stopping", [False, True])
def test_the_console_handler_gives_up_before_windows_does(
    already_stopping: bool,
    client_finished: bool,
    shutdown: main_module._Shutdown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Windows allows 5 s for a console event.
    assert main_module._CONSOLE_DEADLINE_SECONDS < 5
    exits: list[int] = []
    monkeypatch.setattr(main_module.os, "_exit", exits.append)
    monkeypatch.setattr(main_module, "_CONSOLE_DEADLINE_SECONDS", 0.3)
    shutdown._client_finished = client_finished
    if already_stopping:  # the 8 s deadline is running: the short one still applies
        signal.raise_signal(signal.SIGINT)

    started = time.monotonic()
    shutdown.console_event(_CLOSE)

    assert exits == [0 if client_finished else 1]
    assert 0.25 < time.monotonic() - started < 3


# ---------------------------------------------------------------- the ready file


def test_the_ready_file_holds_the_pid_once_the_check_has_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = tmp_path / "worker.ready"
    monkeypatch.setenv("BROWSERFLEET_READY_FILE", str(ready))

    code, recorder = _command(monkeypatch, _Probe())

    assert code == 0 and recorder.ran
    assert ready.read_text(encoding="ascii") == str(os.getpid())
    assert list(tmp_path.iterdir()) == [ready]


def test_a_failed_check_writes_no_ready_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = tmp_path / "worker.ready"
    monkeypatch.setenv("BROWSERFLEET_READY_FILE", str(ready))

    code, _ = _command(monkeypatch, _Probe(fail=PlaywrightError("no browser")))

    assert code == 1
    assert not ready.exists()


def test_a_ready_file_that_cannot_be_written_stops_the_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv(
        "BROWSERFLEET_READY_FILE", str(tmp_path / "missing" / "worker.ready")
    )

    environment = _Probe()

    code, recorder = _command(monkeypatch, environment)

    assert code == 1
    assert recorder.built == []
    assert ("stop", None) in environment.calls  # the driver is not left running
    assert "worker.ready" in caplog.text


# ------------------------------------------------------------------ log format


_LOGS = """
import logging, sys
from browserfleet_worker import main as main_module

async def run(config_path, shutdown):
    logging.getLogger("probe").warning("hello")

main_module._run = run
sys.exit(main_module.main(["--config", "worker.json", *sys.argv[1:]]))
"""


@pytest.mark.parametrize("flags", [[], ["--log-timestamps"]])
def test_log_timestamps_flag(flags: list[str]) -> None:
    """Every line has its time. The flag is still taken: an older release that a
    rollback starts needs it in the service definition."""
    done = subprocess.run(
        [sys.executable, "-c", _LOGS, *flags],
        env={**os.environ, "PYTHONPATH": _WORKER_PATH},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    line = json.loads(done.stderr)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", line["timestamp"])
    assert (line["level"], line["logger"], line["message"]) == (
        "WARNING",
        "probe",
        "hello",
    )


# ----------------------------------------------- processes and consoles, for real

# The command itself, with a client that only waits to be told to stop.
_WORKER = """
import asyncio, os, pathlib, sys
from types import SimpleNamespace
from uuid import uuid4
from pydantic import SecretStr
from browserfleet_worker import main as main_module

class Client:
    def __init__(self, config):
        self.stop = asyncio.Event()

    def request_shutdown(self):
        self.stop.set()

    async def run(self):
        ready = pathlib.Path(sys.argv[1])
        ready.with_suffix(".tmp").write_text(str(os.getpid()))
        os.replace(ready.with_suffix(".tmp"), ready)
        await self.stop.wait()
        pathlib.Path(sys.argv[2]).write_text("stopped")

main_module.load_config = lambda path: SimpleNamespace(
    environment="docker", worker_id=uuid4(), credential=SecretStr("c" * 32)
)
main_module.WorkerClient = Client
sys.exit(main_module.main(["--config", "worker.json"]))
"""

# Starts the worker, then only waits: something for a test to kill.
_PARENT = """
import subprocess, sys, time
with open(sys.argv[2] + ".log", "w") as log:
    subprocess.Popen(
        [sys.executable, "-c", *sys.argv[1:]],
        stdin=subprocess.DEVNULL, stdout=log, stderr=log,
    )
time.sleep(120)
"""

# Has a console of its own. The worker inherits "ignore Ctrl+C" from it, and then
# every process on that console is sent Ctrl+C, as a service wrapper does.
_CONSOLE = """
import ctypes, pathlib, subprocess, sys, time
kernel32 = ctypes.windll.kernel32
assert kernel32.SetConsoleCtrlHandler(None, True)
ready = pathlib.Path(sys.argv[2])
with open(sys.argv[3] + ".log", "w") as log:
    worker = subprocess.Popen(
        [sys.executable, "-c", *sys.argv[1:]],
        stdin=subprocess.DEVNULL, stdout=log, stderr=log,
    )
try:
    for _ in range(600):
        if ready.exists() or worker.poll() is not None:
            break
        time.sleep(0.05)
    assert ready.exists(), "the worker did not start"
    assert kernel32.GenerateConsoleCtrlEvent(0, 0)
    sys.exit(worker.wait(timeout=10))
finally:
    worker.kill()
"""


def _python() -> tuple[str, dict[str, str]]:
    """One process per worker: a venv's python.exe is a launcher that starts a
    second one, so a worker's parent would be that launcher and not the test's."""
    executable = str(getattr(sys, "_base_executable", sys.executable))
    path = os.pathsep.join([_WORKER_PATH, *sys.path])
    environment = {**os.environ, "PYTHONPATH": path}
    environment.pop("BROWSERFLEET_STOP_WITH_PARENT", None)
    return executable, environment


@windows_only
def test_a_worker_started_with_ctrl_c_ignored_still_stops_on_it(
    tmp_path: Path,
) -> None:
    executable, environment = _python()
    ready, stopped = tmp_path / "ready", tmp_path / "stopped"
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW  # a console that is not pytest's
    done = subprocess.run(
        [executable, "-c", _CONSOLE, _WORKER, str(ready), str(stopped)],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        creationflags=flags,
    )

    log = Path(f"{stopped}.log").read_text()
    assert done.returncode == 0, f"{done.stderr}\n{log}"
    assert stopped.read_text() == "stopped"


@pytest.fixture
def orphan(tmp_path: Path) -> Iterator[list[psutil.Process]]:
    """Kills whatever a parent test leaves running."""
    started: list[psutil.Process] = []
    try:
        yield started
    finally:
        for process in started:
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass


def _worker_under_a_parent(
    tmp_path: Path, started: list[psutil.Process], **variables: str
) -> tuple[subprocess.Popen[bytes], psutil.Process, Path]:
    executable, environment = _python()
    ready, stopped = tmp_path / "ready", tmp_path / "stopped"
    parent = subprocess.Popen(
        [executable, "-c", _PARENT, _WORKER, str(ready), str(stopped)],
        env={**environment, **variables},
    )
    started.append(psutil.Process(parent.pid))
    deadline = time.monotonic() + 30
    while not ready.exists():
        assert time.monotonic() < deadline, "the worker did not start"
        assert parent.poll() is None
        time.sleep(0.05)
    worker = psutil.Process(int(ready.read_text()))
    started.append(worker)
    assert worker.ppid() == parent.pid
    return parent, worker, stopped


@windows_only
def test_worker_stops_when_its_parent_dies(
    tmp_path: Path, orphan: list[psutil.Process]
) -> None:
    parent, worker, stopped = _worker_under_a_parent(
        tmp_path, orphan, BROWSERFLEET_STOP_WITH_PARENT="1"
    )
    with pytest.raises(psutil.TimeoutExpired):
        worker.wait(1)  # it stays while the parent lives
    assert not stopped.exists()

    parent.kill()
    parent.wait()

    # Not 0: the service wrapper's failure actions must be able to restart it.
    assert worker.wait(15) == 1
    assert stopped.read_text() == "stopped"


@windows_only
def test_a_hand_run_worker_survives_its_parent(
    tmp_path: Path, orphan: list[psutil.Process]
) -> None:
    parent, worker, stopped = _worker_under_a_parent(tmp_path, orphan)

    parent.kill()
    parent.wait()

    with pytest.raises(psutil.TimeoutExpired):
        worker.wait(3)
    assert not stopped.exists()


def _a_process_that_is_gone() -> int:
    return 0x7FFFFFF0  # not a process ID that Windows has given out


@windows_only
def test_a_parent_that_is_already_gone_stops_the_worker(
    shutdown: main_module._Shutdown, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module.os, "getppid", _a_process_that_is_gone)

    shutdown.stop_with_parent()

    assert shutdown._requested


@windows_only
def test_a_process_id_reused_since_the_parent_died_is_not_the_parent(
    shutdown: main_module._Shutdown, monkeypatch: pytest.MonkeyPatch
) -> None:
    later = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        monkeypatch.setattr(main_module.os, "getppid", lambda: later.pid)

        shutdown.stop_with_parent()

        assert shutdown._requested
    finally:
        later.kill()
        later.wait()


# ------------------------------------- the exit code once the parent is judged gone


def _main_with_parent_watch(
    monkeypatch: pytest.MonkeyPatch,
    during_run: Callable[[main_module._Shutdown], None] = lambda shutdown: None,
) -> int:
    """``main()`` with the parent watch on and nothing to run but ``during_run``."""

    async def run(config_path: Path, shutdown: main_module._Shutdown) -> None:
        during_run(shutdown)

    monkeypatch.setattr(main_module, "_run", run)
    monkeypatch.setenv("BROWSERFLEET_STOP_WITH_PARENT", "1")
    return main_module.main(["--config", "worker.json"])


@windows_only
def test_a_live_parent_judged_gone_is_a_failed_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # As after a clock step: the parent, still running, looks newer than we are.
    parent = os.getppid()
    real = psutil.Process

    class Stepped:
        def __init__(self, pid: int | None = None) -> None:
            self._process = real(pid)

        def create_time(self) -> float:
            later = 3600 if self._process.pid == parent else 0
            return self._process.create_time() + later

    monkeypatch.setattr(main_module.psutil, "Process", Stepped)

    assert _main_with_parent_watch(monkeypatch) == 1


@windows_only
def test_a_parent_that_dies_after_a_stop_was_asked_for_leaves_exit_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def stop_then_lose_the_parent(shutdown: main_module._Shutdown) -> None:
        shutdown.request_stop()
        shutdown._parent_gone()

    assert _main_with_parent_watch(monkeypatch, stop_then_lose_the_parent) == 0


@pytest.mark.parametrize("parent_gone_first", [True, False])
def test_the_forced_exit_after_the_parent_has_gone_is_a_failed_one(
    parent_gone_first: bool,
    shutdown: main_module._Shutdown,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exits: list[int] = []
    monkeypatch.setattr(main_module.os, "_exit", exits.append)
    shutdown._client_finished = True  # would be 0 for a stop that was asked for

    if not parent_gone_first:
        shutdown.request_stop()
    shutdown._parent_gone()
    shutdown._force_exit()

    assert exits == [1 if parent_gone_first else 0]


# ------------------------------------------------------------------- the session


def _session_of(pid: int) -> int:
    """Asked of PowerShell, not of the call that the worker makes."""
    done = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            f"(Get-Process -Id {pid}).SessionId",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return int(done.stdout)


@windows_only
def test_in_session_0_agrees_with_windows_about_this_process() -> None:
    # Session 0 on a runner that is a service, another one at a desk.
    assert main_module._in_session_0() == (_session_of(os.getpid()) == 0)


# ------------------------------------------------------- a real console that closes

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _StartupInfo(ctypes.Structure):
        """STARTUPINFOEXW."""

        _fields_ = [
            ("cb", wintypes.DWORD),
            ("text", wintypes.LPWSTR * 3),
            ("numbers", wintypes.DWORD * 7),
            ("flags", wintypes.DWORD),
            ("show", wintypes.WORD * 2),
            ("reserved", ctypes.c_void_p),
            ("handles", wintypes.HANDLE * 3),
            ("attributes", ctypes.c_void_p),
        ]

    class _ProcessInfo(ctypes.Structure):
        _fields_ = [("handles", wintypes.HANDLE * 2), ("ids", wintypes.DWORD * 2)]


def _close_the_console_of(
    command: list[str], environment: dict[str, str], ready: Path
) -> int:
    """Run ``command`` in a pseudo console, close that once ``ready`` exists, and
    return the exit code. Windows sends the real CTRL_CLOSE_EVENT; no window opens."""
    if sys.platform != "win32":
        raise AssertionError("Windows only")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreatePseudoConsole.argtypes = [
        wintypes.DWORD,  # COORD: columns in the low word, rows in the high one
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    kernel32.ClosePseudoConsole.argtypes = [ctypes.c_void_p]
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    pipes = [wintypes.HANDLE() for _ in range(4)]
    input_read, input_write, output_read, output_write = pipes
    assert kernel32.CreatePipe(
        ctypes.byref(input_read), ctypes.byref(input_write), None, 0
    )
    assert kernel32.CreatePipe(
        ctypes.byref(output_read), ctypes.byref(output_write), None, 0
    )
    console = ctypes.c_void_p()
    size = 120 | (30 << 16)
    assert not kernel32.CreatePseudoConsole(
        size, input_read, output_write, 0, ctypes.byref(console)
    )

    length = ctypes.c_size_t()
    kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(length))
    attributes = ctypes.create_string_buffer(length.value)
    assert kernel32.InitializeProcThreadAttributeList(
        attributes, 1, 0, ctypes.byref(length)
    )
    assert kernel32.UpdateProcThreadAttribute(
        attributes,
        0,
        0x20016,  # PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE
        console,
        ctypes.sizeof(console),
        None,
        None,
    )
    startup = _StartupInfo()
    startup.cb = ctypes.sizeof(startup)
    startup.flags = 0x100  # STARTF_USESTDHANDLES, with none: the console's, not ours
    startup.attributes = ctypes.addressof(attributes)
    block = "".join(f"{name}={value}\0" for name, value in environment.items())
    process = _ProcessInfo()
    assert kernel32.CreateProcessW(
        None,
        ctypes.create_unicode_buffer(subprocess.list2cmdline(command)),
        None,
        None,
        False,
        0x80000 | 0x400,  # extended startup information, Unicode environment
        ctypes.create_unicode_buffer(block),
        None,
        ctypes.byref(startup),
        ctypes.byref(process),
    ), ctypes.get_last_error()
    handle = wintypes.HANDLE(process.handles[0])

    def drain() -> None:  # a console that nobody reads stops its writers
        data, count = ctypes.create_string_buffer(4096), wintypes.DWORD()
        while kernel32.ReadFile(output_read, data, 4096, ctypes.byref(count), None):
            pass

    threading.Thread(target=drain, daemon=True).start()
    try:
        deadline = time.monotonic() + 30
        while not ready.exists():
            assert time.monotonic() < deadline, "the worker did not start"
            assert kernel32.WaitForSingleObject(handle, 50) != 0, "the worker ended"
        kernel32.ClosePseudoConsole(console)
        assert kernel32.WaitForSingleObject(handle, 30_000) == 0, "still running"
        code = wintypes.DWORD()
        assert kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return code.value
    finally:
        kernel32.TerminateProcess(handle, 1)  # nothing to do if it has ended
        for number in (process.handles[0], process.handles[1]):
            kernel32.CloseHandle(wintypes.HANDLE(number))
        for pipe in (input_read, input_write, output_write, output_read):
            kernel32.CloseHandle(pipe)


@windows_only
def test_closing_the_console_stops_the_worker_cleanly(tmp_path: Path) -> None:
    executable, environment = _python()
    ready, stopped = tmp_path / "ready", tmp_path / "stopped"

    code = _close_the_console_of(
        [executable, "-c", _WORKER, str(ready), str(stopped)], environment, ready
    )

    assert stopped.read_text() == "stopped"
    # Not 0xC000013A: it left by itself, before Windows had to end it.
    assert code == 0
