"""What a headed worker checks, and says, before it connects."""

from __future__ import annotations

import asyncio
import logging
import signal
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from browserfleet_worker import main as main_module
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.environments.base import BrowserEnvironment
from browserfleet_worker.environments.display import DisplayError
from browserfleet_worker.environments.headed_check import (
    HeadedCheckError,
    check_headed,
    process_limit,
    process_limit_warning,
    required_processes,
)
from test_config import config_payload
from test_execution import FakeEnvironment


class _Probe(FakeEnvironment):
    """Records what the check did, and fails or waits as told."""

    supports_headed = True

    def __init__(self, fail: BaseException | None = None, hang: bool = False) -> None:
        super().__init__()
        self.fail = fail
        self.hang = hang
        self.calls: list[tuple[str, Any]] = []
        self.launched = asyncio.Event()

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Any:
        self.calls.append(("launch", (browser_name, headless)))
        self.launched.set()
        if self.hang:  # not for ever: a missed cancel must fail, not hang
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                self.calls.append(("cancelled", None))
                raise
        if self.fail is not None:
            raise self.fail
        return await super().launch_browser(browser_name, headless, extra_args)

    async def close_browser(self, browser: Any) -> None:
        self.calls.append(("close", None))
        await super().close_browser(browser)

    async def stop(self) -> None:
        self.calls.append(("stop", None))
        await super().stop()


def test_the_check_opens_every_advertised_browser_headed_and_closes_it() -> None:
    environment = _Probe()

    asyncio.run(check_headed(environment, ["chromium", "firefox"]))

    assert environment.calls == [
        ("launch", ("chromium", False)),
        ("close", None),
        ("launch", ("firefox", False)),
        ("close", None),
    ]


def test_the_check_names_the_browser_and_why_it_failed() -> None:
    environment = _Probe(fail=DisplayError("Xvfb ended without starting a display: x"))

    with pytest.raises(HeadedCheckError, match="firefox.*Xvfb ended"):
        asyncio.run(check_headed(environment, ["firefox"]))


# ---------------------------------------------------------------- process limit


def test_required_processes_follow_the_documented_figures() -> None:
    assert [required_processes(n) for n in (1, 2, 3, 4)] == [512, 1024, 1224, 1424]


def _cgroup(tmp_path: Path, membership: str, **files: str) -> tuple[Path, Path]:
    root = tmp_path / "cgroup"
    for name, text in files.items():
        path = root / name.replace("__", "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    proc = tmp_path / "proc_cgroup"
    proc.write_text(membership, encoding="utf-8")
    return root, proc


def test_process_limit_is_read_from_the_containers_own_cgroup(tmp_path: Path) -> None:
    root, proc = _cgroup(tmp_path, "0::/\n", **{"pids.max": "512\n"})

    assert process_limit(root, proc) == 512


def test_process_limit_follows_the_cgroup_path_of_a_service(tmp_path: Path) -> None:
    root, proc = _cgroup(
        tmp_path,
        "0::/system.slice/worker.service\n",
        **{"system.slice__worker.service__pids.max": "300\n", "pids.max": "max\n"},
    )

    assert process_limit(root, proc) == 300


def test_process_limit_of_cgroup_v1(tmp_path: Path) -> None:
    root, proc = _cgroup(
        tmp_path, "4:pids:/docker/abc\n1:name=systemd:/\n", **{"pids__pids.max": "256\n"}
    )

    assert process_limit(root, proc) == 256


@pytest.mark.parametrize("text", ["max\n", "garbage\n", ""])
def test_no_limit_or_an_unreadable_one_is_unknown(tmp_path: Path, text: str) -> None:
    root, proc = _cgroup(tmp_path, "0::/\n", **{"pids.max": text})

    assert process_limit(root, proc) is None


def test_missing_cgroup_files_are_unknown(tmp_path: Path) -> None:
    assert process_limit(tmp_path / "none", tmp_path / "none2") is None


def test_low_process_limit_is_reported() -> None:
    warning = process_limit_warning(max_concurrency=3, limit=512)

    assert warning is not None
    assert "512" in warning and "1224" in warning and "3" in warning
    assert "--pids-limit" in warning
    assert "TasksMax" in warning  # a worker installed directly on Linux


@pytest.mark.parametrize(
    ("jobs", "limit"), [(1, 512), (2, 1024), (3, 1224), (2, None), (1, 4096)]
)
def test_enough_or_unknown_process_limit_is_not_reported(
    jobs: int, limit: int | None
) -> None:
    assert process_limit_warning(max_concurrency=jobs, limit=limit) is None


# ---------------------------------------------------------------- the command


def _config(
    environment: str = "linux_headed", modes: list[str] | None = None
) -> WorkerConfig:
    payload = config_payload()
    payload["environment"] = environment
    payload["capabilities"] = {
        "browsers": ["chromium"],
        "execution_modes": modes or ["headless", "headed"],
        "session_modes": ["ephemeral"],
        "max_concurrency": 1,
    }
    return WorkerConfig.model_validate(payload)


class _Recorder:
    """Stands in for WorkerClient: records that, and in what order, it was run."""

    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.built: list[Any] = []

    def __call__(self, config: WorkerConfig, **options: Any) -> _Recorder:
        self.order.append("client built")
        self.built.append(options)
        return self

    def request_shutdown(self) -> None:
        pass

    async def run(self) -> None:
        self.order.append("client run")


def _command(
    monkeypatch: pytest.MonkeyPatch,
    config: WorkerConfig,
    environment: BrowserEnvironment,
    *,
    limit: int | None = None,
    load: Callable[[Path], WorkerConfig] | None = None,
    real_sandbox_check: bool = False,
    built: list[dict[str, Any]] | None = None,
) -> tuple[int, _Recorder]:
    """Run the command with these stand-ins: its exit code, and what built the client."""
    recorder = _Recorder([])
    if not real_sandbox_check:
        monkeypatch.setattr(main_module, "require_sandbox", lambda: None)

    def load_config(path: Path) -> WorkerConfig:
        return config

    monkeypatch.setattr(main_module, "load_config", load or load_config)
    monkeypatch.setattr(main_module, "WorkerClient", recorder)
    def build_environment(**options: Any) -> BrowserEnvironment:
        if built is not None:
            built.append(options)
        return environment

    monkeypatch.setattr(main_module, "LinuxHeadedEnvironment", build_environment)
    monkeypatch.setattr(main_module, "process_limit", lambda: limit)
    previous = {n: signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGINT)}
    try:
        code = main_module.main(["--config", "worker.json"])
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    return code, recorder


def test_headed_is_registered_only_after_the_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = _Probe()
    code, recorder = _command(monkeypatch, _config(), environment)

    assert code == 0
    assert [name for name, _ in environment.calls[:2]] == ["launch", "close"]
    assert recorder.order == ["client built", "client run"]
    # The client gets the manager over the very environment that was checked.
    [options] = recorder.built
    manager = options["execution_manager"]
    assert isinstance(manager, ExecutionManager)
    assert manager._environment is environment  # pyright: ignore[reportPrivateUsage]
    assert ("stop", None) not in environment.calls  # the client stops it


def test_worker_does_not_start_when_headed_check_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    environment = _Probe(fail=DisplayError("Xvfb is not installed"))
    with caplog.at_level(logging.ERROR):
        code, recorder = _command(monkeypatch, _config(), environment)

    assert code == 1
    assert recorder.order == []  # nothing was built, so nothing registered
    assert ("stop", None) in environment.calls  # the driver is not left running
    assert "Xvfb is not installed" in caplog.text
    assert "chromium" in caplog.text
    assert "SECRET" not in caplog.text


def test_a_playwright_failure_is_also_a_clean_exit_one(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from playwright.async_api import Error as PlaywrightError

    environment = _Probe(fail=PlaywrightError("Missing X server or $DISPLAY"))
    with caplog.at_level(logging.ERROR):
        code, _ = _command(monkeypatch, _config(), environment)

    assert code == 1
    assert "Missing X server" in caplog.text


@pytest.mark.parametrize(
    ("kind", "modes"),
    [("linux_headed", ["headless"]), ("docker", ["headless"])],
)
def test_no_check_without_headed(
    monkeypatch: pytest.MonkeyPatch, kind: str, modes: list[str]
) -> None:
    environment = _Probe(fail=RuntimeError("must not be launched"))
    code, recorder = _command(monkeypatch, _config(kind, modes), environment)

    assert code == 0
    assert environment.calls == []
    assert recorder.order == ["client built", "client run"]


def test_docker_worker_is_built_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    _, recorder = _command(monkeypatch, _config("docker", ["headless"]), _Probe())

    assert recorder.built == [{}]  # WorkerClient(config), with its own environment


def test_stop_during_the_startup_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """SIGTERM while a browser is starting: exit 0, no client, driver stopped."""
    environment = _Probe(hang=True)

    original = environment.launch_browser

    async def launch_then_signal(*args: Any, **kwargs: Any) -> Any:
        asyncio.get_running_loop().call_later(0.1, signal.raise_signal, signal.SIGTERM)
        return await original(*args, **kwargs)

    environment.launch_browser = launch_then_signal  # type: ignore[method-assign]
    code, recorder = _command(monkeypatch, _config(), environment)

    assert code == 0
    assert recorder.order == []
    assert ("cancelled", None) in environment.calls
    assert ("stop", None) in environment.calls


def test_a_signal_before_the_check_starts_means_no_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment = _Probe()

    def load_and_signal(path: Path) -> WorkerConfig:
        signal.raise_signal(signal.SIGTERM)
        return _config()

    code, recorder = _command(monkeypatch, _config(), environment, load=load_and_signal)

    assert code == 0
    assert recorder.order == []
    assert environment.calls in ([], [("stop", None)])


def test_a_low_process_limit_is_warned_about_at_startup(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    config = _config().model_copy(deep=True)
    config.capabilities.max_concurrency = 3
    with caplog.at_level(logging.WARNING):
        code, recorder = _command(monkeypatch, config, _Probe(), limit=512)

    assert code == 0
    assert "--pids-limit" in caplog.text
    assert recorder.order == ["client built", "client run"]  # a warning, not a refusal


@pytest.mark.parametrize("sandbox", [None, "0", "true", "1"])
@pytest.mark.parametrize("modes", [["headless"], ["headless", "headed"]])
def test_headed_worker_needs_the_sandbox(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sandbox: str | None,
    modes: list[str],
) -> None:
    if sandbox is None:
        monkeypatch.delenv("BROWSERFLEET_CHROMIUM_SANDBOX", raising=False)
    else:
        monkeypatch.setenv("BROWSERFLEET_CHROMIUM_SANDBOX", sandbox)
    environment = _Probe()
    with caplog.at_level(logging.ERROR):
        code, recorder = _command(
            monkeypatch,
            _config("linux_headed", modes),
            environment,
            real_sandbox_check=True,
        )

    if sandbox == "1":
        assert code == 0
        assert recorder.order == ["client built", "client run"]
        return
    assert code == 1
    assert recorder.order == []  # nothing was built, so nothing connected
    assert environment.calls == []  # and nothing was launched
    assert "BROWSERFLEET_CHROMIUM_SANDBOX=1" in caplog.text
    assert "SECRET" not in caplog.text


def test_a_docker_worker_does_not_need_the_sandbox_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BROWSERFLEET_CHROMIUM_SANDBOX", raising=False)
    code, recorder = _command(
        monkeypatch,
        _config("docker", ["headless"]),
        _Probe(),
        real_sandbox_check=True,
    )

    assert code == 0
    assert recorder.order == ["client built", "client run"]


def test_a_container_without_limits_is_warned_about_at_startup(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(main_module, "missing_limits", lambda: ["memory", "process"])
    with caplog.at_level(logging.WARNING):
        code, recorder = _command(
            monkeypatch, _config("docker", ["headless"]), _Probe()
        )

    assert code == 0
    assert "this container has no memory and no process limit" in caplog.text
    assert recorder.order == ["client built", "client run"]  # a warning, no more


@pytest.mark.skipif(sys.platform != "linux", reason="systemd's socket is Linux's")
@pytest.mark.parametrize(
    ("environment", "modes", "fail"),
    [
        ("linux_headed", ["headless", "headed"], False),
        ("linux_headed", ["headless"], False),
        ("docker", ["headless"], False),
        ("linux_headed", ["headless", "headed"], True),
    ],
)
def test_systemd_is_told_the_worker_started_only_once_its_check_passed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    environment: str,
    modes: list[str],
    fail: bool,
) -> None:
    assert sys.platform != "win32"  # for the type checker
    probe = _Probe(fail=RuntimeError("no display") if fail else None)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as systemd:
        systemd.bind(str(tmp_path / "notify"))
        systemd.setblocking(False)
        monkeypatch.setenv("NOTIFY_SOCKET", str(tmp_path / "notify"))

        _command(monkeypatch, _config(environment, modes), probe)

        if fail:
            with pytest.raises(BlockingIOError):
                systemd.recv(64)
        else:
            assert systemd.recv(64) == b"READY=1"
