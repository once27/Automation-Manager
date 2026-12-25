# pyright: reportPrivateUsage=false
"""Playwright traces of a run: what is recorded, kept, and above all removed.

A trace holds passwords and cookies, so nearly every test here ends by asking what is
left on disk. The tests that need a browser are skipped without Chromium
(``pnpm run browsers:install``).
"""

from __future__ import annotations

import asyncio
import http.server
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import tracemalloc
import zipfile
from collections.abc import Awaitable, Callable
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import Any, Literal
from uuid import UUID, uuid4

import browserfleet_worker
import playwright
import psutil
import pytest
from browserfleet_worker import capture_folder
from browserfleet_worker import main as main_module
from browserfleet_worker.agent import trace_cleaner, trace_recorder
from browserfleet_worker.agent.artifact_uploader import StoredFile
from browserfleet_worker.agent.execution_manager import (
    ExecutionManager,
    ExecutionResult,
)
from browserfleet_worker.capture_folder import CaptureFolders
from browserfleet_worker.environments.base import BrowserEnvironment
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.environments.linux_headed import LinuxHeadedEnvironment
from browserfleet_worker.environments.windows_native import WindowsNativeEnvironment
from browserfleet_worker.job_log import current_job_log, start_job_log
from browserfleet_worker.protocol import JobDispatchPayload
from browserfleet_worker.workflows.registry import WorkflowRegistry
from test_browser_processes import Drivers
from test_concurrent_jobs import Immediate, until
from test_config import config_payload
from test_execution import dispatch_payload_for
from trace_fakes import PASSWORD, RecordingEnvironment, forever, zipped

Policy = Literal["always", "on_failure", "never"]
WORKER_ID = UUID(int=7)


@pytest.fixture(autouse=True)
def temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The temporary folder of the worker, and nothing else in it."""
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


@pytest.fixture
def folders(temp: Path) -> CaptureFolders:
    del temp
    return CaptureFolders(WORKER_ID)


def files_in(folder: Path) -> list[str]:
    return sorted(
        path.relative_to(folder).as_posix()
        for path in folder.rglob("*")
        if path.is_file()
    )


def runs_in(folders: CaptureFolders) -> list[Path]:
    return list(folders.root.iterdir()) if folders.root.exists() else []


def junction(link: Path, target: Path) -> None:
    """A link that needs no special right: a junction on Windows."""
    if sys.platform == "win32":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(target, target_is_directory=True)


# ---------------------------------------------------------------------- the folders


def test_only_the_workers_user_can_read_a_folder(folders: CaptureFolders) -> None:
    folder = folders.reserve()
    folder.create()

    if sys.platform != "win32":
        assert folder.path.stat().st_mode & 0o777 == 0o700
        assert folders.root.stat().st_mode & 0o777 == 0o700
        return
    # Not Get-Acl: started from PowerShell 7, as in CI, Windows PowerShell cannot load it.
    read = f"[IO.Directory]::GetAccessControl('{folder.path}').Sddl"
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", read],
        check=True,
        capture_output=True,
        text=True,
    )
    rights = done.stdout.strip().split("D:", 1)[1]
    # Protected from what the parent grants; then system, administrators, owner.
    assert rights.startswith("P")
    assert {part.split(";")[-1] for part in rights.split(")") if ";" in part} == {
        "SY",
        "BA",
        "OW",
    }


def test_a_sweep_removes_all_but_folders_in_use(
    folders: CaptureFolders, tmp_path: Path
) -> None:
    """And removes a link itself, not what it leads to."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not ours")
    in_use = folders.reserve()
    in_use.create()
    old = folders.root / "old"
    (old / "recording" / "resources").mkdir(parents=True)
    (old / "recording" / "resources" / "x").write_bytes(PASSWORD)
    (folders.root / "loose.zip").write_bytes(PASSWORD)
    junction(folders.root / "link", outside)
    junction(old / "link", outside)

    folders.sweep()

    assert runs_in(folders) == [in_use.path]
    assert files_in(outside) == ["keep.txt"]


def test_a_root_that_is_a_link_is_neither_emptied_nor_used(
    folders: CaptureFolders, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Another user of a shared temp folder can make it first."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not ours")
    junction(folders.root, outside)

    folders.sweep()
    with pytest.raises(capture_folder.NoCaptureError):
        folders.reserve().create()
    folders.close()

    assert files_in(outside) == ["keep.txt"]
    assert "is not a folder" in caplog.text


@pytest.mark.skipif(sys.platform == "win32", reason="owners are checked on Linux")
def test_a_root_of_another_user_is_not_used(
    folders: CaptureFolders, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders.root.mkdir()
    (folders.root / "x").write_bytes(b"theirs")
    owner = folders.root.stat().st_uid
    monkeypatch.setattr(os, "getuid", lambda: owner + 1)

    folders.sweep()
    with pytest.raises(capture_folder.NoCaptureError):
        folders.reserve().create()

    assert files_in(folders.root) == ["x"]


def test_what_could_not_be_removed_is_tried_again(
    folders: CaptureFolders,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    folder = folders.reserve()
    folder.create()
    folder.trace_file.write_bytes(PASSWORD)
    with monkeypatch.context() as stuck:
        stuck.setattr(capture_folder, "_remove", lambda path: False)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
        folder.remove()
    assert "could not be removed yet" in caplog.text
    assert folder.trace_file.exists()

    folders.reserve().create()

    assert not folder.path.exists()


def test_the_command_first_removes_what_a_killed_worker_left(
    folders: CaptureFolders, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also if the worker then cannot start."""
    config = {**config_payload(), "worker_id": str(WORKER_ID)}
    path = tmp_path / "worker.json"
    path.write_text(json.dumps(config))
    folder = folders.reserve()
    folder.create()
    folder.trace_file.write_bytes(PASSWORD)
    other = CaptureFolders(uuid4()).reserve()  # of another worker on this host
    other.create()

    def broken(_: object) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr(main_module, "WorkerClient", broken)

    assert main_module.main(["--config", str(path)]) == 1

    assert not folder.path.exists()
    assert other.path.exists()


# ------------------------------------------------------- when a trace is kept or not


class Fails:
    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("no such button")


class Hangs:
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        self.started.set()
        await forever()
        return {}


def job(
    trace: Policy, kinds: list[str] | None = None, timeout_seconds: int = 10
) -> JobDispatchPayload:
    dispatch = dispatch_payload_for(timeout_seconds=timeout_seconds)
    dispatch.artifact_kinds = ["log", "trace"] if kinds is None else kinds
    dispatch.artifact_policy.trace = trace
    dispatch.artifact_policy.screenshots = "never"
    return dispatch


def manager_for(environment: BrowserEnvironment, workflow: Any) -> ExecutionManager:
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", workflow)
    return ExecutionManager(environment, registry)


class Run:
    """The outcome of one job, and its log."""

    def __init__(self, result: ExecutionResult, log: bytes) -> None:
        self.result = result
        self.lines: list[dict[str, Any]] = [
            json.loads(line) for line in log.splitlines()
        ]

    def said(self, event: str) -> list[str]:
        return [line["message"] for line in self.lines if line["event"] == event]


async def execute(
    environment: BrowserEnvironment,
    workflow: Any,
    dispatch: JobDispatchPayload,
    folders: CaptureFolders,
    shutdown: asyncio.Event | None = None,
    cancel: asyncio.Event | None = None,
) -> Run:
    start_job_log(job_id=dispatch.job_id)
    result = await manager_for(environment, workflow).execute_job(
        dispatch, None, shutdown, cancel, folders
    )
    log = current_job_log()
    assert log is not None
    return Run(result, log.content())


@pytest.mark.parametrize(
    ("policy", "ended", "kept"),
    [
        ("on_failure", "succeeds", False),
        ("on_failure", "fails", True),
        ("on_failure", "times out", True),
        ("on_failure", "is cancelled", False),
        ("always", "succeeds", True),
        ("always", "fails", True),
        ("always", "is cancelled", True),
    ],
)
def test_which_runs_keep_their_trace(
    folders: CaptureFolders, policy: Policy, ended: str, kept: bool
) -> None:
    environment = RecordingEnvironment()

    async def main() -> Run:
        cancel = asyncio.Event()
        workflow: Any = {"succeeds": Immediate, "fails": Fails}.get(ended, Hangs)()
        if ended == "is cancelled":
            asyncio.get_running_loop().call_later(0.3, cancel.set)
        dispatch = job(policy, timeout_seconds=1 if ended == "times out" else 10)
        return await execute(environment, workflow, dispatch, folders, cancel=cancel)

    run = asyncio.run(main())

    assert run.result.success is (ended == "succeeds")
    assert run.result.cancelled is (ended == "is cancelled")
    # Pages, their text and pictures, but never the worker's source files.
    assert environment.options == [
        {"screenshots": True, "snapshots": True, "sources": False}
    ]
    assert environment.pages == [1]  # begun before the first page
    trace = run.result.trace
    if not kept:
        assert trace is None
        assert runs_in(folders) == []
        assert len(run.said("trace.dropped")) == 1
        return
    assert trace is not None
    assert (trace.kind, trace.size_bytes) == ("trace", len(environment.trace))
    # Only the finished file is left, and it goes with the folder.
    assert [files_in(folder) for folder in runs_in(folders)] == [["trace.zip"]]
    assert not environment.folders[0] or not environment.folders[0].exists()
    trace.discard()
    trace.discard()
    assert runs_in(folders) == []
    assert run.said("trace.saved") == ["the trace was saved"]


@pytest.mark.parametrize(
    ("policy", "kinds"),
    [("never", ["log", "trace"]), ("always", ["log"]), ("always", [])],
)
def test_nothing_is_recorded_unless_both_sides_want_it(
    folders: CaptureFolders, policy: Policy, kinds: list[str]
) -> None:
    environment = RecordingEnvironment()

    run = asyncio.run(execute(environment, Fails(), job(policy, kinds), folders))

    assert environment.folders == [None]
    assert environment.options == []
    assert run.result.trace is None
    assert run.said("trace.dropped") == []
    assert not folders.root.exists()


def test_a_dispatch_of_an_older_server_records_nothing(
    folders: CaptureFolders,
) -> None:
    environment = RecordingEnvironment()
    dispatch = job("always")
    dispatch.artifact_kinds = None

    asyncio.run(execute(environment, Fails(), dispatch, folders))

    assert environment.options == []


def test_a_trace_does_not_count_into_the_duration_of_the_run(
    folders: CaptureFolders,
) -> None:
    environment = RecordingEnvironment()

    async def slow() -> None:
        await asyncio.sleep(0.5)

    environment.on_stop = slow

    run = asyncio.run(execute(environment, Immediate(), job("always"), folders))

    assert run.result.trace is not None
    assert run.result.duration_ms < 400


# ------------------------------------------------------------------------- failures


def test_no_capture_without_free_disk(
    folders: CaptureFolders, monkeypatch: pytest.MonkeyPatch
) -> None:
    def nearly_full(_: object) -> Any:
        return SimpleNamespace(free=capture_folder.MIN_FREE_BYTES - 1)

    monkeypatch.setattr(shutil, "disk_usage", nearly_full)
    environment = RecordingEnvironment()

    run = asyncio.run(execute(environment, Immediate(), job("always"), folders))

    assert run.result.success
    assert environment.folders == [None]
    assert environment.options == []
    assert run.said("trace.dropped") == [
        "trace not kept: the worker's disk is nearly full"
    ]


async def _refuses() -> None:
    raise RuntimeError(PASSWORD.decode())


@pytest.mark.parametrize("step", ["start", "stop"])
@pytest.mark.parametrize("how", ["hangs", "fails"])
def test_a_hung_or_failing_trace_does_not_hold_the_job(
    folders: CaptureFolders,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    step: str,
    how: str,
) -> None:
    monkeypatch.setattr(trace_recorder, "START_SECONDS", 0.2)
    monkeypatch.setattr(trace_recorder, "SAVE_SECONDS", 0.3)
    environment = RecordingEnvironment()
    setattr(environment, f"on_{step}", forever if how == "hangs" else _refuses)

    began = time.monotonic()
    run = asyncio.run(execute(environment, Immediate(), job("always"), folders))

    assert time.monotonic() - began < 5
    assert run.result.success
    assert run.result.trace is None
    what = "started" if step == "start" else "saved"
    assert run.said("trace.dropped") == [
        f"trace not kept: the recording could not be {what}"
    ]
    assert runs_in(folders) == []
    assert PASSWORD.decode() not in caplog.text


def test_a_trace_that_is_written_late_is_removed(
    folders: CaptureFolders, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The driver goes on with a file that the worker has given up waiting for."""
    monkeypatch.setattr(trace_recorder, "SAVE_SECONDS", 0.2)
    environment = RecordingEnvironment()
    written = asyncio.Event()

    async def main() -> None:
        release = asyncio.Event()

        async def slow() -> None:
            await release.wait()
            stop = environment.stops[-1]
            assert stop is not None
            stop.parent.mkdir(parents=True, exist_ok=True)  # as the driver does
            stop.with_name("late").write_bytes(PASSWORD)
            written.set()

        environment.on_stop = slow
        run = await execute(environment, Immediate(), job("always"), folders)
        assert run.result.trace is None
        assert runs_in(folders) == []
        release.set()
        async with asyncio.timeout(5):
            await written.wait()
            await until(lambda: runs_in(folders) == [])

    asyncio.run(main())

    assert trace_recorder._late == set()


@pytest.mark.parametrize("when", ["before", "during"])
def test_a_shutdown_skips_the_trace(folders: CaptureFolders, when: str) -> None:
    """Of a job that has just finished: it keeps its result."""
    environment = RecordingEnvironment()

    async def main() -> Run:
        shutdown = asyncio.Event()

        class Workflow:
            async def run(self, page: Any, payload: dict[str, Any]) -> dict[str, Any]:
                return {"ok": True}

        async def stopping() -> None:
            shutdown.set()
            await forever()

        environment.on_stop = stopping
        if when == "before":

            async def screenshot(page: Any) -> bytes:
                shutdown.set()
                return b"png"

            environment.capture_screenshot = screenshot
        dispatch = job("always")
        dispatch.artifact_policy.screenshots = "always"
        async with asyncio.timeout(3):
            return await execute(environment, Workflow(), dispatch, folders, shutdown)

    run = asyncio.run(main())

    assert run.result.success
    assert run.result.trace is None
    assert len(environment.stops) == (0 if when == "before" else 1)
    if when == "before":
        assert run.said("trace.dropped") == [
            "trace not kept: the worker is shutting down"
        ]


def test_a_file_over_the_upload_limit_is_dropped(
    folders: CaptureFolders, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trace_recorder, "MAX_UPLOAD_BYTES", 1024**2)
    environment = RecordingEnvironment(trace=b"x" * (1024**2 + 1))

    run = asyncio.run(execute(environment, Fails(), job("always"), folders))

    assert run.result.error_code == "EXECUTION_ERROR"
    assert run.said("trace.dropped") == ["trace not kept: larger than 1 MB"]
    assert runs_in(folders) == []


@pytest.mark.parametrize("seen", ["while it runs", "at its end"])
def test_a_trace_over_its_disk_limit_is_dropped_and_the_job_goes_on(
    folders: CaptureFolders, monkeypatch: pytest.MonkeyPatch, seen: str
) -> None:
    monkeypatch.setattr(trace_recorder, "MAX_RECORDING_BYTES", 1024**2)
    if seen == "while it runs":
        monkeypatch.setattr(trace_recorder, "LOOK_SECONDS", 0.05)
    environment = RecordingEnvironment()

    class Heavy:
        async def run(self, page: Any, payload: dict[str, Any]) -> dict[str, Any]:
            folder = environment.folders[0]
            assert folder is not None
            environment.write_recording(b"x" * (1024**2 + 1))
            if seen == "while it runs":
                async with asyncio.timeout(5):
                    await until(lambda: not folder.exists())
                # What comes after that goes too.
                environment.write_recording(PASSWORD)
                async with asyncio.timeout(5):
                    await until(lambda: not folder.exists())
            return {"ok": True}

    run = asyncio.run(execute(environment, Heavy(), job("always"), folders))

    assert run.result.result == {"ok": True}
    assert run.result.trace is None
    assert run.said("trace.dropped") == ["trace not kept: larger than 1 MB"]
    assert environment.stops == ([None] if seen == "while it runs" else [])
    assert runs_in(folders) == []


# ------------------------------------------------------------------- every adapter


class _Engine:
    def __init__(self) -> None:
        self.options: dict[str, Any] = {}

    async def launch(self, **given: Any) -> object:
        self.options = given
        return object()


@pytest.mark.parametrize(
    "kind", [DockerLinuxEnvironment, LinuxHeadedEnvironment, WindowsNativeEnvironment]
)
@pytest.mark.parametrize("given", [True, False])
def test_every_adapter_passes_the_folder_on(
    tmp_path: Path, kind: type[DockerLinuxEnvironment], given: bool
) -> None:
    environment = kind()
    engine: Any = _Engine()
    environment._playwright = type("Playwright", (), {"chromium": engine})()  # pyright: ignore[reportAttributeAccessIssue]

    asyncio.run(environment.launch_browser(traces_dir=tmp_path if given else None))

    assert engine.options.get("traces_dir") == (tmp_path if given else None)
    assert ("traces_dir" in engine.options) is given


def test_a_headed_launch_passes_the_folder_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from browserfleet_worker.environments import linux_headed

    class Display:
        def __init__(self, **_: Any) -> None:
            pass

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        def browser_environment(self) -> dict[str, str]:
            return {"DISPLAY": ":1"}

    monkeypatch.setattr(linux_headed, "VirtualDisplay", Display)
    environment = LinuxHeadedEnvironment()
    engine: Any = _Engine()
    environment._playwright = type("Playwright", (), {"chromium": engine})()  # pyright: ignore[reportAttributeAccessIssue]

    asyncio.run(environment.launch_browser(headless=False, traces_dir=tmp_path))

    assert engine.options["traces_dir"] == tmp_path
    assert engine.options["env"] == {"DISPLAY": ":1"}


# ------------------------------------------------------------------- a real browser

_PAGE = "data:text/html,<title>{0}</title><input id=p type=password><p>{0}</p>"


async def _require_chromium() -> None:
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("run `pnpm run browsers:install` to run this test")


class Types:
    """Fills in a password, then does ``after``."""

    def __init__(self, name: str, after: Callable[[Any], Awaitable[None]]) -> None:
        self.name = name
        self.after = after

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        await page.goto(_PAGE.format(f"page-of-{self.name}"))
        await page.fill("#p", f"password-of-{self.name}")
        await self.after(page)
        return {}


async def _raises(_: Any) -> None:
    raise RuntimeError("no such button")


def test_a_real_trace_is_full_but_holds_nothing_of_the_worker_or_of_other_jobs(
    folders: CaptureFolders,
) -> None:
    """Two jobs at once share one driver, which mixes their call stacks."""

    async def main() -> list[dict[str, bytes]]:
        await _require_chromium()
        environment = DockerLinuxEnvironment()
        both = asyncio.Barrier(2)

        async def fails_after_both(page: Any) -> None:
            async with asyncio.timeout(20):
                await both.wait()
            await page.title()
            await _raises(page)

        try:
            runs = await asyncio.gather(
                *(
                    execute(
                        environment,
                        Types(name, fails_after_both),
                        job("on_failure", timeout_seconds=40),
                        folders,
                    )
                    for name in ("one", "two")
                )
            )
        finally:
            await environment.stop()
        traces: list[dict[str, bytes]] = []
        for run in runs:
            trace = run.result.trace
            assert trace is not None, run.lines
            with trace.open() as content, zipfile.ZipFile(content) as archive:
                traces.append({n: archive.read(n) for n in archive.namelist()})
            trace.discard()
        return traces

    one, two = asyncio.run(main())

    assert runs_in(folders) == []
    for trace, mine, other in ((one, b"one", b"two"), (two, b"two", b"one")):
        assert {"trace.trace", "trace.network"} <= set(trace)
        everything = b"".join(trace.values())
        assert b"page-of-" + mine in everything
        assert b"password-of-" + mine in everything  # so it has to be protected
        assert b"page-of-" + other not in everything
        assert b"password-of-" + other not in everything
        # Neither source files nor the paths of any.
        assert not [name for name in trace if name.startswith("src/")]
        assert "trace.stacks" not in trace
        assert b"test_traces.py" not in everything


def test_a_real_recording_over_its_limit_is_removed_while_the_job_runs(
    folders: CaptureFolders, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trace_recorder, "MAX_RECORDING_BYTES", 1024)
    monkeypatch.setattr(trace_recorder, "LOOK_SECONDS", 0.3)

    async def main() -> Run:
        await _require_chromium()
        environment = DockerLinuxEnvironment()

        async def goes_on(page: Any) -> None:
            async with asyncio.timeout(20):
                await until(lambda: [files_in(r) for r in runs_in(folders)] == [[]])
            await page.goto(_PAGE.format("later"))
            await page.fill("#p", "later")
            await asyncio.sleep(0.5)
            assert [files_in(run) for run in runs_in(folders)] == [[]]

        try:
            return await execute(
                environment, Types("one", goes_on), job("always", None, 40), folders
            )
        finally:
            await environment.stop()

    run = asyncio.run(main())

    assert (run.result.success, run.result.error_message) == (True, None)
    assert run.result.trace is None
    assert runs_in(folders) == []


@pytest.mark.parametrize("killed", ["browser", "driver"])
def test_a_crash_leaves_no_trace_and_no_files(
    folders: CaptureFolders, monkeypatch: pytest.MonkeyPatch, killed: str
) -> None:
    async def main() -> Run:
        await _require_chromium()
        drivers = Drivers(monkeypatch)
        environment = DockerLinuxEnvironment()

        async def crash(page: Any) -> None:
            assert files_in(folders.root) != []
            if killed == "browser":
                await environment.kill_browser(page.context.browser)
            else:
                drivers.processes[0].kill()  # the one this test started
            await page.title()

        try:
            async with asyncio.timeout(50):
                return await execute(
                    environment, Types("one", crash), job("always", None, 40), folders
                )
        finally:
            await environment.stop()

    run = asyncio.run(main())

    assert run.result.error_code == "EXECUTION_ERROR"
    assert run.result.trace is None
    assert run.said("trace.dropped") == [
        "trace not kept: the recording could not be saved"
    ]
    assert files_in(folders.root) == []


def _files(trace: StoredFile) -> dict[str, bytes]:
    with trace.open() as content, zipfile.ZipFile(content) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _host_folders() -> list[bytes]:
    """The driver's and the worker's, as JSON writes them."""
    folders = [Path(m.__file__ or "").parent for m in (playwright, browserfleet_worker)]
    return [json.dumps(str(folder))[1:-1].encode() for folder in folders]


async def _clicks_what_is_not_there(page: Any) -> None:
    await page.click("#missing", timeout=300)


def test_a_failed_playwright_call_leaves_no_folder_of_this_host_in_the_trace(
    folders: CaptureFolders, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The driver records its own error, whose stack names its folder."""
    monkeypatch.setenv("NODE_OPTIONS", "--stack-trace-limit=20")  # the operator's

    async def main() -> tuple[dict[str, bytes], dict[str, bytes]]:
        await _require_chromium()
        environment = DockerLinuxEnvironment()
        try:
            run = await execute(
                environment,
                Types("one", _clicks_what_is_not_there),
                job("on_failure", None, 40),
                folders,
            )
        finally:
            await environment.stop()
        # As ever: the driver's message does not depend on its stacks.
        assert run.result.error_message == (
            "unexpected browser execution error: TimeoutError"
        )
        trace = run.result.trace
        assert trace is not None, run.lines
        recorded = _files(trace)
        trace.describe()
        sent = _files(trace)
        trace.discard()
        return recorded, sent

    recorded, sent = asyncio.run(main())

    assert os.environ["NODE_OPTIONS"].startswith("--stack-trace-limit=20 ")
    for trace in (recorded, sent):  # not only once it was cleaned
        everything = b"".join(trace.values())
        assert b"Timeout 300ms exceeded." in everything
        assert b"coreBundle.js" not in everything
        assert not [folder for folder in _host_folders() if folder in everything]


class _Proxy(http.server.BaseHTTPRequestHandler):
    """Names itself as Squid does: in a header, and in a page of its own."""

    def do_GET(self) -> None:
        assert isinstance(self.server, http.server.HTTPServer)
        host, port = "127.0.0.1", self.server.server_port
        body = f"<title>t</title><p>Generated by {host}:{port} (squid)</p>".encode()
        self.send_response(200)
        self.send_header("Via", f"1.1 {host}:{port}")
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def proxy() -> Any:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Proxy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_port
    server.shutdown()
    server.server_close()


async def _shown_by_the_viewer(trace: bytes) -> str:
    """The text of Playwright's own viewer, with this trace open in it."""
    from playwright.async_api import async_playwright

    viewer = Path(playwright.__file__).parent / "driver/package/lib/vite/traceViewer"

    class Files(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args, directory=str(viewer))

        def do_GET(self) -> None:
            if self.path.split("?")[0] != "/trace.zip":
                return super().do_GET()
            self.send_response(200)
            self.send_header("Content-Length", str(len(trace)))
            self.end_headers()
            self.wfile.write(trace)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Files)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        async with async_playwright() as driver:
            browser = await driver.chromium.launch()
            page = await browser.new_page()
            await page.goto(f"{url}/index.html?trace={url}/trace.zip")
            await page.get_by_text("Click").first.wait_for(timeout=20_000)
            return await page.locator("body").inner_text()
    finally:
        server.shutdown()
        server.server_close()


def test_a_trace_does_not_name_the_browser_proxy(
    folders: CaptureFolders, monkeypatch: pytest.MonkeyPatch, proxy: int
) -> None:
    kind: type[DockerLinuxEnvironment]
    if sys.platform == "win32":
        kind = WindowsNativeEnvironment
        monkeypatch.setenv(
            "BROWSERFLEET_BROWSER_PROXY_URL", f"http://127.0.0.1:{proxy}"
        )
    else:  # where Chromium takes the variable itself
        kind = DockerLinuxEnvironment
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy}")

    async def visits(page: Any) -> None:
        await page.goto("http://site.example/start")
        await _clicks_what_is_not_there(page)

    async def main() -> tuple[dict[str, bytes], dict[str, bytes], str]:
        await _require_chromium()
        environment = kind()
        try:
            run = await execute(
                environment, Types("one", visits), job("always", None, 40), folders
            )
        finally:
            await environment.stop()
        trace = run.result.trace
        assert trace is not None, run.lines
        recorded = _files(trace)
        described = trace.describe()
        with trace.open() as content:
            whole = content.read()
        assert described.size_bytes == trace.size_bytes == len(whole)
        sent = _files(trace)
        trace.discard()
        return recorded, sent, await _shown_by_the_viewer(whole)

    recorded, sent, shown = asyncio.run(main())

    before = b"".join(recorded.values())
    assert b'"serverIPAddress":"127.0.0.1"' in before  # so there is something to do
    assert b"Generated by 127.0.0.1" in before
    everything = b"".join(sent.values())
    assert b"127.0.0.1" not in everything
    assert str(proxy).encode() not in everything
    assert b"Generated by redacted (squid)" in everything
    assert b"http://site.example/start" in everything
    assert set(sent) == set(recorded)
    for name in ("trace.trace", "trace.network"):
        lines = [json.loads(line) for line in sent[name].splitlines()]
        assert len(lines) == len(recorded[name].splitlines()) > 0
    assert "#missing" in shown
    assert runs_in(folders) == []


# ------------------------------------------------------------- what a trace is sent as


def cleaned(
    proxies: list[tuple[str, int | None]] | None = None, **files: bytes
) -> dict[str, bytes]:
    target = io.BytesIO()
    trace_cleaner.clean_trace(
        io.BytesIO(zipped(**files)),
        target,
        proxies=[("proxy.corp", 3128)] if proxies is None else proxies,
        max_bytes=10**9,
    )
    with zipfile.ZipFile(target) as archive:
        assert archive.testzip() is None
        return {name: archive.read(name) for name in archive.namelist()}


@pytest.mark.parametrize("folder", _host_folders())
def test_the_folders_of_this_host_are_taken_out_of_a_trace(folder: bytes) -> None:
    """A second line: the driver is told to leave out its stacks."""
    line = b'{"type":"after","error":{"stack":"Error: x\\n    at f (%s/a.js:1:2)"}}\n'

    trace = cleaned([], trace_trace=line % folder)["trace.trace"]

    assert trace == line % b"redacted"


def test_a_folder_with_a_letter_beyond_ascii_is_taken_out_of_a_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The driver writes the letter itself, where Python's JSON writes ``\\u00f6``."""
    folder = PureWindowsPath("C:\\Users\\J\u00f6rg\\venv\\playwright")
    monkeypatch.setattr(trace_cleaner, "_FOLDERS", [folder])
    # Written out as the driver's JSON.stringify does it, not made with Python's.
    line = b'{"stack":"at f (C:\\\\Users\\\\J\xc3\xb6rg\\\\venv\\\\playwright\\\\a.js:1)"}\n'

    trace = cleaned([], trace_trace=line)["trace.trace"]

    assert trace == b'{"stack":"at f (redacted\\\\a.js:1)"}\n'


def test_every_mention_of_the_proxy_is_taken_out_of_a_trace() -> None:
    """Also the address of a server where no proxy is known of."""
    network = (
        b'{"serverIPAddress":"10.0.0.7","_serverPort":3128,"v":"1.1 Proxy.Corp:3128"}'
    )
    text = (
        b'{"proxy.corp":"key","a":"\\nproxy.corp","b":"\\u001bproxy.corp:31280",'
        b'"c":"http://proxy.corp:80/","d":"my-proxy.corp proxy.corporation",'
        b'"e":"{\\"serverIPAddress\\":\\"1.2.3.4\\"}"}'
    )
    page = b"proxy.corp:3128 [::1]:3128 port 3128"

    trace = cleaned(
        [("proxy.corp", 3128), ("::1", 3128)],
        trace_network=network,
        trace_trace=text,
        page_html=page,
        page_png=b"\x89PNG\x00proxy.corp",
    )

    assert trace == {
        "trace.network": b'{"serverIPAddress":"","_serverPort":0,"v":"1.1 redacted"}',
        # Not a key, which would break the file, nor a part of another name.
        "trace.trace": b'{"proxy.corp":"key","a":"\\nredacted","b":"\\u001bredacted:31280",'
        b'"c":"http://redacted:80/","d":"my-proxy.corp proxy.corporation",'
        b'"e":"{\\"serverIPAddress\\":\\"1.2.3.4\\"}"}',
        "page.html": b"redacted [redacted port 3128",
        "page.png": b"\x89PNG\x00proxy.corp",  # a picture stays whole
    }
    assert cleaned([], trace_network=network)["trace.network"] == (
        b'{"serverIPAddress":"","_serverPort":0,"v":"1.1 Proxy.Corp:3128"}'
    )


def test_a_mention_across_two_pieces_is_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trace_cleaner, "_PIECE_BYTES", 97)
    entry = b'{"serverIPAddress":"10.0.0.7","_serverPort":3128,"v":"proxy.corp:3128"}\n'
    clean = b'{"serverIPAddress":"","_serverPort":0,"v":"redacted"}\n'

    trace = cleaned(
        trace_network=entry * 500, page_txt=b"xproxy.corp proxy.corp " * 500
    )

    assert trace["trace.network"] == clean * 500
    assert trace["page.txt"] == b"xproxy.corp redacted " * 500


def test_a_large_trace_is_copied_in_little_memory_and_never_for_long(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = io.BytesIO(zipped(page_txt=b"proxy.corp and more text " * 500_000))
    copy = {"proxies": [("proxy.corp", 3128)], "max_bytes": 10**9}
    with tempfile.TemporaryFile() as target:
        tracemalloc.start()
        try:
            trace_cleaner.clean_trace(source, target, **copy)  # type: ignore[arg-type]
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert peak < 8 * 1024**2  # of 12

    with pytest.raises(ValueError, match="too large"):
        trace_cleaner.clean_trace(source, io.BytesIO(), proxies=[], max_bytes=1024)
    monkeypatch.setattr(trace_cleaner, "REWRITE_SECONDS", -1)
    with pytest.raises(TimeoutError):
        trace_cleaner.clean_trace(source, io.BytesIO(), proxies=[], max_bytes=10**9)


@pytest.mark.parametrize("limit", ["size", "time"])
def test_many_small_files_do_not_get_past_the_limits_of_the_copy(
    monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    """Each is read in one piece, so a check only between pieces never happens."""
    small = {f"picture{number}_jpeg": b"\0" * 20_000 for number in range(100)}
    ticks = iter(range(10_000))
    monkeypatch.setattr(
        trace_cleaner, "time", SimpleNamespace(monotonic=ticks.__next__)
    )
    monkeypatch.setattr(
        trace_cleaner, "REWRITE_SECONDS", 5 if limit == "time" else 10_000
    )
    target = io.BytesIO()

    with pytest.raises(TimeoutError if limit == "time" else ValueError):
        trace_cleaner.clean_trace(
            io.BytesIO(zipped(**small)),
            target,
            proxies=[],
            max_bytes=100_000 if limit == "size" else 10**9,
        )

    assert 0 < len(target.getvalue()) < 150_000  # of 2 million


def test_a_trace_discarded_while_it_is_copied_leaves_nothing(
    folders: CaptureFolders,
) -> None:
    """Windows does not remove a file that is still being written."""
    folder = folders.reserve()
    folder.create()
    folder.trace_file.write_bytes(PASSWORD)
    copying, go_on = threading.Event(), threading.Event()

    def slow(source: Any, target: Any) -> None:
        target.write(source.read())
        copying.set()
        assert go_on.wait(5)
        target.write(PASSWORD)

    file = StoredFile("trace", folder.trace_file, 1, folder.remove, slow)
    failed: list[Exception] = []

    def describe() -> None:
        try:
            file.describe()
        except Exception as error:  # noqa: BLE001
            failed.append(error)

    thread = threading.Thread(target=describe)
    thread.start()
    assert copying.wait(5)
    file.discard()
    assert runs_in(folders) == []
    go_on.set()
    thread.join(5)

    assert len(failed) == 1
    assert runs_in(folders) == []


def test_every_adapter_names_its_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("http_proxy", "https_proxy", "all_proxy", "socks_server"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.delenv("BROWSERFLEET_BROWSER_PROXY_URL", raising=False)
    kinds = (DockerLinuxEnvironment, LinuxHeadedEnvironment, WindowsNativeEnvironment)
    assert [kind().browser_proxies() for kind in kinds] == [[], [], []]

    # Chromium on Linux takes these by itself, whoever they were meant for.
    monkeypatch.setenv("HTTPS_PROXY", "http://user:secret@proxy.corp:3128")
    monkeypatch.setenv("SOCKS_SERVER", "[0:0::1]:1080")
    linux = [("proxy.corp", 3128), ("0:0::1", 1080), ("::1", 1080)]
    monkeypatch.setenv("BROWSERFLEET_BROWSER_PROXY_URL", "http://[0::2]:8080")
    windows = [("0::2", 8080), ("::2", 8080)]
    found = [kind().browser_proxies() for kind in kinds]
    assert list(map(set, found)) == [set(linux), set(linux), set(windows)]


_KILLED_WORKER = """
import asyncio, sys, tempfile
from uuid import UUID
tempfile.tempdir = sys.argv[1]
from browserfleet_worker.capture_folder import CaptureFolders
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from test_traces import Types, execute, job

async def hang(page):
    print("recording", flush=True)
    await asyncio.Event().wait()

asyncio.run(execute(
    DockerLinuxEnvironment(), Types("one", hang), job("always", None, 60),
    CaptureFolders(UUID(int=7)),
))
"""


def test_start_removes_what_a_killed_worker_left(
    folders: CaptureFolders, temp: Path
) -> None:
    asyncio.run(_require_chromium())
    paths = os.pathsep.join(
        [str(Path(__file__).parent), str(Path(__file__).parents[1])]
    )
    with subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(_KILLED_WORKER), str(temp)],
        env={**os.environ, "PYTHONPATH": paths},
        stdout=subprocess.PIPE,
        text=True,
    ) as worker:
        try:
            assert worker.stdout is not None
            assert worker.stdout.readline().strip() == "recording"
        finally:
            process = psutil.Process(worker.pid)
            family = [process, *process.children(recursive=True)]
            for member in family:
                member.kill()
            psutil.wait_procs(family, timeout=10)
    assert files_in(folders.root) != []

    folders.sweep()

    assert runs_in(folders) == []
