# pyright: reportPrivateUsage=false
"""The worker's side of the live viewer, and the viewer's own supervisor.

The two images share no code, so the entry file each job writes is a contract:
these tests write it with the worker's code and read it with the viewer's.
The viewer is checked in its real containers by
``workers/docker/viewer/check_viewer.py``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.environments.display import VirtualDisplay
from browserfleet_worker.environments.linux_headed import LinuxHeadedEnvironment
from browserfleet_worker.workflows.registry import WorkflowRegistry
from test_concurrent_jobs import Immediate
from test_execution import FakeEnvironment, dispatch_payload_for
from test_headed_startup import _command, _config, _Probe  # pyright: ignore
from test_linux_headed import chromium, linux, xvfb  # pyright: ignore

__all__ = ["chromium", "linux", "xvfb"]  # fixtures

JOB = UUID("11111111-2222-3333-4444-555555555555")


# ---------------------------------------------------------------- the job's label


class _Labelled(FakeEnvironment):
    def __init__(self, fail: bool = False) -> None:
        super().__init__()
        self.fail = fail
        self.labels: list[tuple[Any, UUID]] = []

    def label_browser(self, browser: Any, job_id: UUID) -> None:
        self.labels.append((browser, job_id))
        if self.fail:
            raise OSError("No space left on device")


def _execute(environment: FakeEnvironment) -> tuple[Any, Any]:
    registry = WorkflowRegistry()
    registry.register("immediate", "1.0.0", Immediate())
    job = dispatch_payload_for("immediate")
    result = asyncio.run(ExecutionManager(environment, registry).execute_job(job))
    return job, result


def test_a_launched_browser_is_labelled_with_its_job() -> None:
    environment = _Labelled()

    job, result = _execute(environment)

    assert result.success
    assert [label for _, label in environment.labels] == [job.job_id]


def test_a_label_that_cannot_be_written_does_not_fail_the_job(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        _, result = _execute(_Labelled(fail=True))

    assert result.success
    assert "No space left on device" in caplog.text


# ---------------------------------------------------------------- display folders


@pytest.fixture
def viewer_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "x11" / "browserfleet"
    folder.parent.mkdir()
    return folder


def test_display_folder_is_private_without_the_viewer(
    xvfb: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    async def scenario() -> None:
        display = VirtualDisplay()
        try:
            await display.start()
            display.label(JOB)  # nobody is to be told
            [folder] = tmp_path.glob("browserfleet-display-*")
            assert stat.S_IMODE(folder.stat().st_mode) == 0o700
            assert sorted(p.name for p in folder.iterdir()) == ["cookie", "errors"]
        finally:
            await display.stop()

    asyncio.run(scenario())


def test_a_viewable_display_names_its_job_until_it_ends(
    xvfb: None, viewer_folder: Path
) -> None:
    viewer_folder.mkdir(mode=0o700)

    async def scenario() -> None:
        display = VirtualDisplay(parent=viewer_folder)
        try:
            await display.start()
            [folder] = viewer_folder.iterdir()
            assert stat.S_IMODE(folder.stat().st_mode) == 0o700
            assert not (folder / "job.json").exists()  # until its browser is up
            display.label(JOB)
            entry = json.loads((folder / "job.json").read_text(encoding="utf-8"))
            assert entry["job_id"] == str(JOB)
            assert f":{entry['display']}" == display.name
            assert entry["started"] > 0
            assert sorted(p.name for p in folder.iterdir()) == [
                "cookie",
                "errors",
                "job.json",
            ]
        finally:
            await display.stop()
        assert list(viewer_folder.iterdir()) == []

    asyncio.run(scenario())


def test_a_headed_job_is_labelled_and_a_headless_one_is_not(
    chromium: None, viewer_folder: Path
) -> None:
    viewer_folder.mkdir(mode=0o700)

    async def scenario() -> None:
        environment = LinuxHeadedEnvironment(display_parent=viewer_folder)
        try:
            headless = await environment.launch_browser(headless=True)
            environment.label_browser(headless, JOB)
            assert list(viewer_folder.iterdir()) == []
            headed = await environment.launch_browser(headless=False)
            environment.label_browser(headed, JOB)
            [entry] = viewer_folder.glob("*/job.json")
            assert json.loads(entry.read_text())["job_id"] == str(JOB)
            await environment.close_browser(headed)
            assert list(viewer_folder.iterdir()) == []
        finally:
            await environment.stop()

    asyncio.run(scenario())


# ---------------------------------------------------------------- the shared folder


def test_worker_clears_old_display_folders(
    linux: None, viewer_folder: Path, tmp_path: Path
) -> None:
    from browserfleet_worker.environments.viewer_folder import take_viewer_folder

    old = viewer_folder / "browserfleet-display-old"
    old.mkdir(parents=True)
    (old / "cookie").write_bytes(b"x")
    (viewer_folder / "stray").write_bytes(b"x")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_bytes(b"x")
    (viewer_folder / "link").symlink_to(outside)

    lock = take_viewer_folder(viewer_folder)
    try:
        assert [p.name for p in viewer_folder.iterdir()] == ["lock"]
        assert (outside / "keep").exists()  # a link is removed, not followed
        assert stat.S_IMODE(viewer_folder.stat().st_mode) == 0o700
        assert not os.get_inheritable(lock)  # no display or browser may hold it
    finally:
        os.close(lock)


@pytest.mark.parametrize("old_mode", [None, 0o600])
def test_the_lock_file_cannot_be_opened_for_reading(
    linux: None, viewer_folder: Path, old_mode: int | None
) -> None:
    """A viewer has the worker's user number and reads the volume, and ``flock``
    takes any descriptor: one it can open would keep the next worker from starting.
    """
    if sys.platform == "win32":  # for the type checker; ``linux`` has skipped
        return
    import fcntl

    from browserfleet_worker.environments.viewer_folder import take_viewer_folder

    path = viewer_folder / "lock"
    if old_mode is not None:  # as an earlier worker left it
        viewer_folder.mkdir(mode=0o700)
        path.touch()
        path.chmod(old_mode)

    lock = take_viewer_folder(viewer_folder)
    try:
        assert stat.S_IMODE(path.stat().st_mode) == 0o200
        if os.geteuid() != 0:  # root ignores a file's mode
            with pytest.raises(PermissionError):
                os.open(path, os.O_RDONLY)
        assert fcntl.fcntl(lock, fcntl.F_GETFL) & os.O_ACCMODE == os.O_WRONLY
    finally:
        os.close(lock)
    os.close(take_viewer_folder(viewer_folder))  # the next worker can still open it


_HOLD = """
import sys, time
from pathlib import Path
from browserfleet_worker.environments.viewer_folder import take_viewer_folder
take_viewer_folder(Path(sys.argv[1]))
print("held", flush=True)
time.sleep(60)
"""


def test_a_second_worker_on_the_same_folder_is_refused_and_removes_nothing(
    linux: None, viewer_folder: Path
) -> None:
    from browserfleet_worker.environments.viewer_folder import take_viewer_folder

    agent = Path(__file__).parents[1]
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD, str(viewer_folder)],
        stdout=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": str(agent)},
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "held\n"
        live = viewer_folder / "browserfleet-display-live"
        live.mkdir()

        with pytest.raises(RuntimeError, match="in use by another worker"):
            take_viewer_folder(viewer_folder)

        assert live.is_dir()
    finally:
        holder.kill()
        holder.wait()
    os.close(take_viewer_folder(viewer_folder))  # the lock went with its process


def test_viewer_folder_must_be_writable(
    linux: None,
    viewer_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from browserfleet_worker import main as main_module

    viewer_folder.write_bytes(b"not a folder")
    monkeypatch.setattr(main_module, "VIEWER_FOLDER", viewer_folder)
    monkeypatch.setenv("BROWSERFLEET_VIEWER", "1")
    environment = _Probe()

    with caplog.at_level(logging.ERROR):
        code, recorder = _command(monkeypatch, _config(), environment)

    assert code == 1
    assert recorder.order == []
    assert environment.calls == []
    assert str(viewer_folder) in caplog.text


@pytest.mark.parametrize("value", [None, "", "0", "true", "1"])
def test_only_the_value_1_turns_the_viewer_on(
    monkeypatch: pytest.MonkeyPatch, viewer_folder: Path, value: str | None
) -> None:
    from browserfleet_worker import main as main_module

    taken: list[Path] = []

    def take(folder: Path) -> int:
        taken.append(folder)
        return os.open(os.devnull, os.O_RDONLY)

    monkeypatch.setattr(main_module, "take_viewer_folder", take)
    monkeypatch.setattr(main_module, "VIEWER_FOLDER", viewer_folder)
    if value is None:
        monkeypatch.delenv("BROWSERFLEET_VIEWER", raising=False)
    else:
        monkeypatch.setenv("BROWSERFLEET_VIEWER", value)
    built: list[dict[str, Any]] = []

    code, _ = _command(monkeypatch, _config(), _Probe(), built=built)

    assert code == 0
    assert taken == ([viewer_folder] if value == "1" else [])
    assert built == [{"display_parent": viewer_folder if value == "1" else None}]


@pytest.mark.parametrize(
    ("environment", "modes"),
    [("docker", ["headless"]), ("linux_headed", ["headless"])],
)
def test_the_viewer_variable_on_a_worker_without_displays_only_warns(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    environment: str,
    modes: list[str],
) -> None:
    from browserfleet_worker import main as main_module

    def take(folder: Path) -> int:
        raise AssertionError("no folder is needed")

    monkeypatch.setattr(main_module, "take_viewer_folder", take)
    monkeypatch.setenv("BROWSERFLEET_VIEWER", "1")

    with caplog.at_level(logging.WARNING):
        code, recorder = _command(monkeypatch, _config(environment, modes), _Probe())

    assert code == 0
    assert recorder.order == ["client built", "client run"]
    assert "BROWSERFLEET_VIEWER" in caplog.text


# ---------------------------------------------------------------- the viewer itself

_VIEWER_PY = Path(__file__).parents[3] / "workers" / "docker" / "viewer" / "viewer.py"


def _load_viewer() -> Any:
    """The viewer image's program, which no package holds."""
    spec = importlib.util.spec_from_file_location("browserfleet_viewer", _VIEWER_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def viewer() -> Any:
    return _load_viewer()


def _display(folder: Path, name: str, number: int, started: float, job: UUID) -> Path:
    """A display folder as a worker leaves it, written by the worker's own code."""
    display = VirtualDisplay(parent=folder)
    display._folder = folder / f"browserfleet-display-{name}"
    display._folder.mkdir(parents=True)
    display.name = f":{number}"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(time, "time", lambda: started)
        display.label(job)
    return display._folder


class _Server:
    def __init__(self, entry: Any) -> None:
        self.entry = entry
        self.ended: int | None = None
        self.stopped = False

    def poll(self) -> int | None:
        return self.ended

    def stop(self) -> None:
        self.stopped = True


class _Servers:
    """Starts stand-in VNC servers; the displays in ``dead`` cannot be opened."""

    def __init__(self) -> None:
        self.started: list[_Server] = []
        self.dead: set[int] = set()
        self.tried: list[int] = []

    def __call__(self, entry: Any) -> _Server | None:
        self.tried.append(entry.display)
        if entry.display in self.dead:
            return None
        self.started.append(_Server(entry))
        return self.started[-1]


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


OTHER = UUID("99999999-2222-3333-4444-555555555555")


def test_viewer_shows_the_oldest_job(viewer: Any, tmp_path: Path) -> None:
    newer = _display(tmp_path, "a", 0, 200.0, OTHER)
    older = _display(tmp_path, "b", 1, 100.0, JOB)
    servers = _Servers()
    supervisor = viewer.Supervisor(tmp_path, servers)

    supervisor.step()
    supervisor.step()  # it stays with the job it shows

    [first] = servers.started
    assert (first.entry.job_id, first.entry.display) == (str(JOB), 1)

    shutil.rmtree(older)  # the job ended, and the VNC server has not noticed
    supervisor.step()

    assert first.stopped
    assert servers.started[-1].entry.job_id == str(OTHER)

    servers.started[-1].ended = 1  # the VNC server died under a live job
    supervisor.step()

    assert servers.started[-1].entry.job_id == str(OTHER)
    assert len(servers.started) == 3

    shutil.rmtree(newer)
    supervisor.step()

    assert len(servers.started) == 3  # nothing to show
    assert supervisor.shown is None


def test_viewer_skips_a_dead_display(viewer: Any, tmp_path: Path) -> None:
    _display(tmp_path, "dead", 7, 100.0, OTHER)
    _display(tmp_path, "live", 1, 200.0, JOB)
    servers, clock = _Servers(), _Clock()
    servers.dead.add(7)
    supervisor = viewer.Supervisor(tmp_path, servers, clock=clock)

    supervisor.step()

    assert supervisor.shown.job_id == str(JOB)
    servers.started[-1].ended = 1
    supervisor.step()
    assert servers.tried == [7, 1, 1]  # the dead one is not tried every time


@pytest.mark.parametrize(
    "content",
    [
        None,
        "",
        "{",
        "[]",
        '{"job_id": "not-a-uuid", "display": 1, "started": 1}',
        '{"job_id": "11111111-2222-3333-4444-555555555555", "started": 1}',
        '{"job_id":"11111111-2222-3333-4444-555555555555","display":"1; rm","started":1}',
        '{"job_id":"11111111-2222-3333-4444-555555555555","display":-1,"started":1}',
    ],
)
def test_viewer_ignores_an_unfinished_entry(
    viewer: Any, tmp_path: Path, content: str | None
) -> None:
    folder = tmp_path / "browserfleet-display-a"
    folder.mkdir()
    (folder / "job.json.new").write_text("{}", encoding="utf-8")
    if content is not None:
        (folder / "job.json").write_text(content, encoding="utf-8")

    assert viewer.read_entries(tmp_path) == []
    assert viewer.read_entries(tmp_path / "not-there") == []


@pytest.mark.parametrize("ending", [b"", b"\n", b"\r\n"])
def test_viewer_password_file(viewer: Any, tmp_path: Path, ending: bytes) -> None:
    path = tmp_path / "password"
    path.write_bytes(b"aB3$ x_9" + ending)

    assert viewer.read_password(path) == "aB3$ x_9"


@pytest.mark.parametrize(
    "content",
    [
        None,
        b"",
        b"\n",
        b"secret7",
        b"secret789",
        b"secret78\n\n",
        b" secret78",
        b"secret78 ",
        b" secret7",
        b"secret7 ",
        b"secret7\t",
        "s\u00e9cret7".encode(),
    ],
)
def test_viewer_refuses_a_password_file_without_exactly_8_characters(
    viewer: Any, tmp_path: Path, content: bytes | None
) -> None:
    path = tmp_path / "password"
    if content is not None:
        path.write_bytes(content)

    with pytest.raises(viewer.ViewerError) as raised:
        viewer.read_password(path)

    assert str(path) in str(raised.value)
    assert "cret" not in str(raised.value).replace(str(path), "")


def test_viewer_exits_1_without_a_usable_password(
    viewer: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "password"
    path.write_bytes(b"short")
    previous = {n: signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGINT)}
    try:
        code = viewer.main(["--password-file", str(path)])
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)

    assert code == 1
    output = "".join(capsys.readouterr())
    assert str(path) in output
    assert "short" not in output


@pytest.mark.parametrize("minutes", ["0", "481", "-1", "x", "1.5"])
def test_viewer_time_limit_is_1_to_480_minutes(viewer: Any, minutes: str) -> None:
    with pytest.raises(SystemExit):
        viewer.parse(["--minutes", minutes])


def test_viewer_ends_after_its_time_limit(viewer: Any, tmp_path: Path) -> None:
    assert viewer.parse([]).minutes == 60
    assert viewer.parse(["--minutes", "480"]).minutes == 480
    _display(tmp_path, "a", 0, 1.0, JOB)
    servers, clock = _Servers(), _Clock()
    supervisor = viewer.Supervisor(tmp_path, servers, clock=clock)

    reason = viewer.serve(
        supervisor,
        seconds=60,
        stop_requested=lambda: False,
        web_server_alive=lambda: True,
        clock=clock,
        sleep=clock.sleep,
    )

    assert reason == "time limit"
    assert clock.now == 1060.0
    assert servers.started[-1].stopped  # whoever was watching is cut off


@pytest.mark.parametrize(
    ("stop", "alive", "expected"),
    [(True, True, "stop"), (False, False, "web server ended")],
)
def test_viewer_ends_when_told_or_without_its_web_server(
    viewer: Any, tmp_path: Path, stop: bool, alive: bool, expected: str
) -> None:
    servers = _Servers()
    supervisor = viewer.Supervisor(tmp_path, servers)

    reason = viewer.serve(
        supervisor,
        seconds=60,
        stop_requested=lambda: stop,
        web_server_alive=lambda: alive,
    )

    assert reason == expected


@pytest.mark.parametrize(
    "line",
    [
        "Path: '/websockify?password=abcdefgh'",
        '10.0.0.1 - - "GET /vnc.html?password=abcdefgh HTTP/1.1" 200 -',
    ],
)
def test_viewer_cuts_the_query_from_what_it_logs(viewer: Any, line: str) -> None:
    assert "abcdefgh" not in viewer.redact(line)
    assert viewer.redact("Listening on :6080") == "Listening on :6080"


@pytest.mark.parametrize(
    ("line", "said"),
    [  # as TigerVNC 1.13.1 writes them; only after a login does it name a format
        (
            " VNCSConnST:  Server default pixel format depth 24 (32bpp)",
            "login accepted",
        ),
        (" SConnection: AuthFailureException: Authentication failure", "login refused"),
        (" Connections: accepted: /run/viewer/vnc.sock", None),
        (" VNCSConnST:  Client pixel format depth 24 (32bpp)", None),
    ],
)
def test_viewer_says_whether_a_login_was_accepted(
    viewer: Any, line: str, said: str | None
) -> None:
    assert viewer.login_outcome(line) == said


def test_the_vnc_server_takes_no_input(viewer: Any, tmp_path: Path) -> None:
    command = viewer.server_command(3, "a name", tmp_path / "s", tmp_path / "p")

    assert command[0] == "X0tigervnc"
    for flag in (
        "-AcceptKeyEvents=0",
        "-AcceptPointerEvents=0",
        "-AcceptSetDesktopSize=0",
    ):
        assert flag in command
    assert command[command.index("-rfbport") + 1] == "-1"  # no network port
    assert command[command.index("-SecurityTypes") + 1] == "VncAuth"
    assert command[command.index("-rfbunixmode") + 1] == "0600"
    # The program has no option that could turn input on.
    assert {a.dest for a in viewer.parser()._actions} == {
        "help",
        "minutes",
        "password_file",
    }


# ---------------------------------------------------------------- the launcher


def _load_launcher() -> Any:
    spec = importlib.util.spec_from_file_location(
        "browserfleet_viewer_run", _VIEWER_PY.with_name("run.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _values(flags: list[str], name: str) -> list[str]:
    return [flags[i + 1] for i, flag in enumerate(flags) if flag == name]


def test_viewer_launchers_publish_on_loopback_only(tmp_path: Path) -> None:
    launcher = _load_launcher()
    flags: list[str] = launcher.flags(
        volume="x11",
        password_file=tmp_path / "password",
        network="net",
        port=6099,
        name="viewer",
    )

    assert _values(flags, "-p") == ["127.0.0.1:6099:6080"]
    assert not [f for f in flags if f.startswith(("--publish", "-P"))]
    assert _values(flags, "--network") == ["net"]  # its own, never the host's
    assert "--read-only" in flags
    assert _values(flags, "--cap-drop") == ["ALL"]
    profile = _VIEWER_PY.parents[1] / "seccomp_profile.json"
    assert _values(flags, "--security-opt") == [
        "no-new-privileges",
        f"seccomp={profile}",
    ]
    assert profile.is_file()
    assert _values(flags, "--cpus") == ["0.5"]
    assert _values(flags, "--memory") == _values(flags, "--memory-swap") == ["256m"]
    assert _values(flags, "--pids-limit") == ["64"]
    assert _values(flags, "-v") == [
        "x11:/tmp/.X11-unix:ro",
        f"{tmp_path / 'password'}:/run/browserfleet/viewer-password:ro",
    ]
    assert not [f for f in flags if f in ("-e", "--env", "--env-file")]
    # The test of the real containers starts the viewer with these same flags.
    check = _VIEWER_PY.with_name("check_viewer.py").read_text(encoding="utf-8")
    assert "launcher.flags(" in check
    assert '"-p"' not in check and '"--publish"' not in check


@pytest.mark.parametrize(
    ("version", "allowed"),
    [
        ("28.0.0", True),
        ("28.1.1", True),
        ("29.4.2", True),
        ("27.5.1", False),
        ("26.1.3+dfsg1", False),
        ("", False),
        ("dev", False),
    ],
)
def test_the_viewer_needs_docker_28(version: str, allowed: bool) -> None:
    assert _load_launcher().engine_is_new_enough(version) is allowed


def _fake_docker(
    monkeypatch: pytest.MonkeyPatch, launcher: Any, answers: dict[str, tuple[int, str]]
) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command[1:])
        code, output = answers.get(" ".join(command[1:3]), (0, ""))
        return subprocess.CompletedProcess(command, code, output, "")

    class Attached:
        """``docker run`` in the foreground; interrupted as often as asked."""

        def __init__(self, command: list[str], **options: Any) -> None:
            calls.append(command[1:])
            self.interrupts = int(answers.get("interrupts", (0, ""))[0])

        def wait(self, timeout: float | None = None) -> int:
            if self.interrupts:
                self.interrupts -= 1
                raise KeyboardInterrupt
            return 0

    monkeypatch.setattr(launcher.subprocess, "run", run)
    monkeypatch.setattr(launcher.subprocess, "Popen", Attached)
    return calls


@pytest.mark.parametrize(
    ("answers", "password", "said"),
    [
        ({"version --format": (0, "27.5.1\n")}, True, "28.0.0"),
        ({"version --format": (1, "")}, True, "28.0.0"),
        ({"version --format": (0, "28.1.1\n")}, False, "password"),
        (
            {"version --format": (0, "28.1.1\n"), "volume inspect": (1, "")},
            True,
            "volume",
        ),
    ],
)
def test_the_launcher_refuses_and_starts_nothing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    answers: dict[str, tuple[int, str]],
    password: bool,
    said: str,
) -> None:
    launcher = _load_launcher()
    calls = _fake_docker(monkeypatch, launcher, answers)
    path = tmp_path / "secret-file"
    if password:
        path.write_text("abcd1234", encoding="utf-8")

    code = launcher.main(["--password-file", str(path)])

    assert code == 1
    assert said in capsys.readouterr().err
    assert not [c for c in calls if c[0] in ("run", "network")]


def test_the_launcher_starts_the_viewer_on_its_own_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launcher = _load_launcher()
    calls = _fake_docker(
        monkeypatch,
        launcher,
        {"version --format": (0, "28.1.1\n"), "network inspect": (1, "")},
    )
    path = tmp_path / "password"
    path.write_text("abcd1234", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    code = launcher.main(["--password-file", "password", "--minutes", "5"])

    assert code == 0
    assert ["network", "create", "browserfleet-viewer"] in calls
    [started] = [c for c in calls if c[0] == "run"]
    assert started[-3:] == ["browserfleet-viewer", "--minutes", "5"]
    # A relative path would be taken for the name of a volume.
    assert f"{path}:/run/browserfleet/viewer-password:ro" in started
    assert "abcd1234" not in " ".join(started)


def test_ctrl_c_stops_the_container_and_not_only_the_docker_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launcher = _load_launcher()
    calls = _fake_docker(
        monkeypatch,
        launcher,
        {"version --format": (0, "28.1.1\n"), "interrupts": (1, "")},
    )
    path = tmp_path / "password"
    path.write_text("abcd1234", encoding="utf-8")

    code = launcher.main(["--password-file", str(path)])

    assert code == 0
    assert calls[-1] == ["stop", "browserfleet-viewer"]


def test_the_launcher_expands_a_home_folder_the_shell_left_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Windows PowerShell hands ``~`` to a program as it is."""
    launcher = _load_launcher()
    calls = _fake_docker(monkeypatch, launcher, {"version --format": (0, "28.1.1\n")})
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    (tmp_path / "password").write_text("abcd1234", encoding="utf-8")

    code = launcher.main(["--password-file", "~/password"])

    assert code == 0
    [started] = [c for c in calls if c[0] == "run"]
    assert f"{tmp_path / 'password'}:/run/browserfleet/viewer-password:ro" in started
