# pyright: reportPrivateUsage=false
"""Playwright traces of a run: what is recorded, kept, and above all removed.

A trace holds passwords and cookies, so nearly every test here ends by asking what is
left on disk. The tests that need a browser are skipped without Chromium
(``pnpm run browsers:install``).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import zipfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from uuid import UUID, uuid4

import psutil
import pytest
from browserfleet_worker import capture_folder
from browserfleet_worker import main as main_module
from browserfleet_worker.agent import trace_recorder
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
from trace_fakes import PASSWORD, RecordingEnvironment, forever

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
    read = "(Get-Acl -LiteralPath $args[0]).Sddl"
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", f"& {{{read}}} '{folder.path}'"],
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
