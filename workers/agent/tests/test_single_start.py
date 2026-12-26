# pyright: reportPrivateUsage=false
"""A second start of a worker that already runs on this machine is refused."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psutil
import pytest
from browserfleet_worker import main as main_module
from browserfleet_worker.capture_folder import CaptureFolder, CaptureFolders
from test_config import config_payload

# The command, with a client that waits to be told to stop. Before that it starts a
# process that inherits all it can and outlives the worker, as a browser may.
_FIRST = """
import asyncio, os, pathlib, subprocess, sys
from browserfleet_worker import main as main_module

class Client:
    def __init__(self, config):
        self.stop = asyncio.Event()

    def request_shutdown(self):
        self.stop.set()

    async def run(self):
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, close_fds=False,
        )
        ready = pathlib.Path(sys.argv[2])
        ready.with_suffix(".tmp").write_text(f"{os.getpid()} {child.pid}")
        os.replace(ready.with_suffix(".tmp"), ready)
        await asyncio.wait_for(self.stop.wait(), 60)

main_module.WorkerClient = Client
sys.exit(main_module.main(["--config", sys.argv[1]]))
"""


class _Client:
    """Of the second start: ends at once."""

    built = 0

    def __init__(self, config: object) -> None:
        type(self).built += 1

    def request_shutdown(self) -> None:
        pass

    async def run(self) -> None:
        pass


@pytest.fixture
def temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    monkeypatch.setattr(_Client, "built", 0)
    monkeypatch.setattr(main_module, "WorkerClient", _Client)
    monkeypatch.setattr(main_module, "_SAME_WORKER_SECONDS", 0.5, raising=False)
    return folder


@pytest.fixture
def worker_id() -> UUID:
    return uuid4()


@pytest.fixture
def config(tmp_path: Path, worker_id: UUID) -> str:
    path = tmp_path / "worker.json"
    path.write_text(json.dumps({**config_payload(), "worker_id": str(worker_id)}))
    return str(path)


@pytest.fixture
def trace(temp: Path, worker_id: UUID) -> CaptureFolder:
    """A finished one of the first worker, which waits for its upload."""
    folder = CaptureFolders(worker_id).reserve()
    folder.create()
    folder.trace_file.write_bytes(b"trace")
    return folder


@pytest.fixture
def started() -> Iterator[list[psutil.Process]]:
    processes: list[psutil.Process] = []
    yield processes
    for process in processes:
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass


def test_a_second_start_is_refused_until_the_first_has_died(
    tmp_path: Path,
    config: str,
    trace: CaptureFolder,
    started: list[psutil.Process],
    caplog: pytest.LogCaptureFixture,
) -> None:
    ready, elsewhere = tmp_path / "ready", tmp_path / "elsewhere"
    elsewhere.mkdir()
    # Not a virtual environment's python.exe, which starts a second process.
    first = subprocess.Popen(
        [str(getattr(sys, "_base_executable", sys.executable)), "-c", _FIRST]
        + [config, str(ready)],
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(Path(__file__).parents[1]), *sys.path]),
            # Another temp folder, as an installed worker has: it runs all the same.
            **dict.fromkeys(("TEMP", "TMP", "TMPDIR"), str(elsewhere)),
        },
    )
    started.append(psutil.Process(first.pid))
    deadline = time.monotonic() + 30
    while not ready.exists():
        assert time.monotonic() < deadline and first.poll() is None
        time.sleep(0.05)
    worker, child = (int(number) for number in ready.read_text().split())
    started.append(psutil.Process(child))
    assert worker == first.pid

    assert main_module.main(["--config", config]) == 1

    assert _Client.built == 0
    assert trace.trace_file.exists()
    assert "already runs on this machine, so this one does not start" in caplog.text

    first.kill()
    first.wait()
    assert psutil.pid_exists(child)  # and does not hold the ID

    assert main_module.main(["--config", config]) == 0

    assert _Client.built == 1
    assert not trace.trace_file.exists()


def _hold(worker_id: UUID) -> Callable[[], None]:
    release = main_module.hold_worker_id(worker_id)
    assert release is not None
    return release


def test_a_start_waits_for_a_worker_that_is_still_leaving(
    config: str, worker_id: UUID, temp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main_module, "_SAME_WORKER_SECONDS", 20)
    leaving = threading.Timer(0.5, _hold(worker_id))
    leaving.start()

    assert main_module.main(["--config", config]) == 0

    leaving.join()
    assert _Client.built == 1


def test_a_stop_ends_the_wait_for_the_other_worker(
    config: str,
    worker_id: UUID,
    trace: CaptureFolder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main_module, "_SAME_WORKER_SECONDS", 20)
    release = _hold(worker_id)
    commands: list[main_module._Shutdown] = []

    class Shutdown(main_module._Shutdown):
        def __init__(self) -> None:
            super().__init__()
            commands.append(self)
            threading.Timer(0.5, self.request_stop).start()

    monkeypatch.setattr(main_module, "_Shutdown", Shutdown)
    begun = time.monotonic()
    try:
        assert main_module.main(["--config", config]) == 0
    finally:
        release()

    assert time.monotonic() - begun < 5
    assert len(commands) == 1
    assert _Client.built == 0
    assert trace.trace_file.exists()


def test_a_worker_starts_where_the_system_refuses_the_name(
    config: str,
    temp: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refused(_: Any) -> None:
        raise PermissionError(13, "not allowed")

    monkeypatch.setattr(main_module, "hold_worker_id", refused)

    assert main_module.main(["--config", config]) == 0

    assert _Client.built == 1
    assert "starting without knowing whether" in caplog.text
