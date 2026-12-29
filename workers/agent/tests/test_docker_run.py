"""The launcher of Docker workers: every limit is passed, and what it refuses.

That Docker and the kernel then apply them, and that Chromium keeps its sandbox under
them, is shown by ``workers/docker/check_run.py`` in CI.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from browserfleet_worker.agent.trace_recorder import MAX_RECORDING_BYTES
from browserfleet_worker.capture_folder import MIN_FREE_BYTES
from browserfleet_worker.environments.headed_check import required_processes
from test_docker_network import DOCKER, load_script

CREDENTIAL = "marker-credential-that-must-not-be-printed"


def _no_problem(image: str) -> None:
    """The answer of ``network.problem`` for a protected network."""


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Any:
    """run.py, which finds network.py beside it when it is started as a script."""
    monkeypatch.setattr(sys, "path", [str(DOCKER), *sys.path])
    monkeypatch.delitem(sys.modules, "network", raising=False)
    return load_script("run")


def _config(
    folder: Path,
    *,
    environment: str = "docker",
    modes: tuple[str, ...] = ("headless",),
    concurrency: object = 1,
) -> Path:
    path = folder / "worker.json"
    path.write_text(
        json.dumps(
            {
                "credential": CREDENTIAL,
                "environment": environment,
                "capabilities": {
                    "execution_modes": list(modes),
                    "max_concurrency": concurrency,
                },
            }
        ),
        encoding="utf-8",
    )
    return path


class _Docker:
    """Remembers ``docker`` commands; the last one started a worker, or failed."""

    def __init__(self, driver: str = "json-file", code: int = 0) -> None:
        self.driver, self.code = driver, code
        self.commands: list[list[str]] = []

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        self.commands.append(list(args))
        if args[0] == "info":
            return subprocess.CompletedProcess(args, 0, self.driver + "\n", "")
        assert args[0] == "run"
        return subprocess.CompletedProcess(args, self.code, "id\n", "docker said no")

    @property
    def started(self) -> list[str]:
        """The command that starts the worker."""
        [command] = [c for c in self.commands if c[0] == "run"]
        return command


@pytest.fixture
def docker(run: Any, monkeypatch: pytest.MonkeyPatch) -> _Docker:
    """A Docker whose protected network is in order."""
    fake = _Docker()
    monkeypatch.setattr(run, "_docker", fake)
    monkeypatch.setattr(run.network, "problem", _no_problem)
    return fake


def _values(command: list[str], flag: str) -> list[str]:
    return [command[i + 1] for i, word in enumerate(command) if word == flag]


def test_every_limit_is_passed(run: Any, docker: _Docker, tmp_path: Path) -> None:
    config = _config(tmp_path)

    assert run.main(["--config", str(config)]) == 0

    command = docker.started
    assert _values(command, "--network") == ["browserfleet-workers"]
    assert _values(command, "--cpus") == ["2"]
    assert _values(command, "--memory") == ["2048m"]
    assert _values(command, "--memory-swap") == ["2048m"]  # the same: no swap
    assert _values(command, "--pids-limit") == ["512"]
    assert "--read-only" in command
    assert _values(command, "--tmpfs") == [
        "/tmp:rw,noexec,nosuid,nodev,size=512m,mode=1777",
        "/tmp/.X11-unix:rw,noexec,nosuid,nodev,size=1m,mode=1777",
    ]
    assert _values(command, "-e") == ["HOME=/tmp"]
    assert _values(command, "--cap-drop") == ["ALL"]
    assert _values(command, "--cap-add") == ["SYS_CHROOT"]
    assert _values(command, "--security-opt") == [
        "no-new-privileges",
        f"seccomp={DOCKER / 'seccomp_profile.json'}",
    ]
    assert _values(command, "--log-opt") == ["max-size=10m", "max-file=3"]
    assert _values(command, "--pull") == ["never"]
    assert _values(command, "-v") == [
        f"{config.resolve()}:/run/browserfleet/worker.json:ro"
    ]
    assert command[-1] == "browserfleet-worker"


def test_the_secrets_folder_is_mounted_read_only(
    run: Any, docker: _Docker, tmp_path: Path
) -> None:
    config = _config(tmp_path)
    folder = tmp_path / "secrets"
    folder.mkdir()

    assert run.main(["--config", str(config), "--secrets-dir", str(folder)]) == 0

    command = docker.started
    assert f"{folder.resolve()}:/run/browserfleet/secrets:ro" in _values(command, "-v")
    assert _values(command, "-e")[-1] == (
        "BROWSERFLEET_SECRETS_DIR=/run/browserfleet/secrets"
    )


def test_a_missing_secrets_folder_is_refused(
    run: Any, docker: _Docker, tmp_path: Path
) -> None:
    config = _config(tmp_path)

    code = run.main(["--config", str(config), "--secrets-dir", str(tmp_path / "none")])

    assert code == 1
    assert docker.commands == []


def test_nothing_weakens_the_container() -> None:
    text = (DOCKER / "run.py").read_text(encoding="utf-8")

    for weakening in ("unconfined", "--privileged", "--no-sandbox", '"host"'):
        assert weakening not in text
    assert text.count("--cap-add") == 1


@pytest.mark.parametrize("concurrency", [1, 2, 3, 5, 20])
def test_headed_workers_get_the_processes_the_worker_asks_for(
    run: Any, docker: _Docker, tmp_path: Path, concurrency: int
) -> None:
    config = _config(
        tmp_path,
        environment="linux_headed",
        modes=("headless", "headed"),
        concurrency=concurrency,
    )

    assert run.main(["--config", str(config)]) == 0

    expected = str(required_processes(concurrency))
    assert _values(docker.started, "--pids-limit") == [expected]


@pytest.mark.parametrize(
    ("environment", "modes", "concurrency", "processes", "memory"),
    [
        ("docker", ("headless",), 1, 512, 2048),
        ("docker", ("headless",), 2, 512, 2048),
        ("docker", ("headless",), 4, 712, 2048),
        ("linux_headed", ("headless",), 4, 712, 2048),
        ("linux_headed", ("headed",), 2, 1024, 2048),
        ("linux_headed", ("headed",), 4, 1424, 2348),
    ],
)
def test_limits_follow_the_worker(
    run: Any,
    environment: str,
    modes: tuple[str, ...],
    concurrency: int,
    processes: int,
    memory: int,
    tmp_path: Path,
) -> None:
    worker = run.read_worker(
        _config(tmp_path, environment=environment, modes=modes, concurrency=concurrency)
    )

    assert run.processes(worker) == processes
    assert run.memory_mb(worker) == memory


def test_limits_can_be_raised(run: Any, docker: _Docker, tmp_path: Path) -> None:
    options = ["--cpus", "4", "--memory-mb", "6000", "--processes", "3000"]

    assert (
        run.main(["--config", str(_config(tmp_path)), *options, "--tmp-mb", "1024"])
        == 0
    )

    command = docker.started
    assert _values(command, "--cpus") == ["4"]
    assert _values(command, "--memory") == ["6000m"]
    assert _values(command, "--memory-swap") == ["6000m"]
    assert _values(command, "--pids-limit") == ["3000"]
    assert "size=1024m" in _values(command, "--tmpfs")[0]


@pytest.mark.parametrize(
    "options",
    [
        ["--cpus", "0"],
        ["--cpus", "-1"],
        ["--cpus", "nan"],
        ["--memory-mb", "0"],  # to Docker, 0 is no limit
        ["--processes", "0"],
        ["--processes", "-1"],
        ["--tmp-mb", "0"],
        ["--tmp-mb", "2048"],  # all of the memory
    ],
)
def test_a_limit_cannot_be_turned_off(
    run: Any, docker: _Docker, tmp_path: Path, options: list[str]
) -> None:
    try:
        code = run.main(["--config", str(_config(tmp_path)), *options])
    except SystemExit as error:  # argparse
        code = error.code

    assert code not in (0, None)
    assert not [c for c in docker.commands if c[0] == "run"]


def _tmp_mb(command: list[str]) -> int:
    [size] = [
        part.removeprefix("size=").removesuffix("m")
        for part in _values(command, "--tmpfs")[0].split(",")
        if part.startswith("size=")
    ]
    return int(size)


@pytest.mark.parametrize(
    ("headed_jobs", "options", "tmp", "memory"),
    [
        (0, [], 512, 2048),
        (0, ["--traces"], 1536, 3072),
        (4, [], 512, 2348),
        (4, ["--traces"], 1536, 3372),
        (0, ["--traces", "--tmp-mb", "2000"], 2000, 3072),
        (0, ["--traces", "--tmp-mb", "1025"], 1025, 3072),
        (0, ["--traces", "--memory-mb", "2048"], 1536, 2048),
        (4, ["--traces", "--tmp-mb", "4000", "--memory-mb", "6000"], 4000, 6000),
    ],
)
def test_room_for_traces_is_made_only_when_asked(
    run: Any,
    docker: _Docker,
    tmp_path: Path,
    headed_jobs: int,
    options: list[str],
    tmp: int,
    memory: int,
) -> None:
    config = (
        _config(
            tmp_path,
            environment="linux_headed",
            modes=("headed",),
            concurrency=headed_jobs,
        )
        if headed_jobs
        else _config(tmp_path)
    )

    assert run.main(["--config", str(config), *options]) == 0

    command = docker.started
    assert _tmp_mb(command) == tmp
    assert _values(command, "--memory") == [f"{memory}m"]
    assert _values(command, "--memory-swap") == [f"{memory}m"]


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        (["--tmp-mb", "512"], "--traces needs"),
        # Nothing else could then lie in /tmp.
        (["--tmp-mb", "1024"], "--traces needs"),
        (["--memory-mb", "1536"], "below the memory limit"),
        (["--tmp-mb", "3072"], "below the memory limit"),
    ],
)
def test_too_little_room_for_traces_is_refused(
    run: Any,
    docker: _Docker,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    reason: str,
) -> None:
    assert run.main(["--config", str(_config(tmp_path)), "--traces", *options]) == 1

    assert reason in capsys.readouterr().err
    assert not docker.commands


def test_the_room_for_traces_is_what_the_recorder_wants(
    run: Any, docker: _Docker, tmp_path: Path
) -> None:
    """run.py cannot import the worker. Change both together."""
    assert run._FREE_FOR_TRACES_MB * 1024**2 == MIN_FREE_BYTES

    assert run.main(["--config", str(_config(tmp_path)), "--traces"]) == 0

    # The largest recording of one job fits, and the next one can still begin.
    room = _tmp_mb(docker.started) * 1024**2
    assert room >= MIN_FREE_BYTES + MAX_RECORDING_BYTES


def test_an_unprotected_network_is_refused(
    run: Any,
    docker: _Docker,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    asked: list[str] = []

    def problem(image: str) -> str:
        asked.append(image)
        return "the firewall rules are not in force"

    monkeypatch.setattr(run.network, "problem", problem)
    arguments = ["--config", str(_config(tmp_path)), "--image", "tag:1"]

    assert run.main(arguments) == 1
    assert asked == ["tag:1"]
    assert not [c for c in docker.commands if c[0] == "run"]
    said = capsys.readouterr().err
    assert "not in force" in said and "--unprotected-network" in said

    # The named way round it, for development: every other limit stays.
    assert run.main([*arguments, "--unprotected-network"]) == 0
    assert "WARNING" in capsys.readouterr().err
    assert _values(docker.started, "--network") == ["bridge"]
    assert _values(docker.started, "--pids-limit") == ["512"]
    assert "--read-only" in docker.started


def test_the_certificate_hosts_and_settings_are_passed(
    run: Any, docker: _Docker, tmp_path: Path
) -> None:
    certificate = tmp_path / "ca.pem"
    certificate.write_text("x", encoding="utf-8")

    assert (
        run.main(
            [
                *("--config", str(_config(tmp_path)), "--name", "w2"),
                *("--ca-file", str(certificate)),
                *("--add-host", "api.example:10.0.0.5"),
                *("--env", "BROWSERFLEET_LOG_FORMAT=text"),
            ]
        )
        == 0
    )

    command = docker.started
    assert _values(command, "--name") == ["w2"]
    assert f"{certificate.resolve()}:/run/browserfleet/ca.pem:ro" in command
    assert _values(command, "--add-host") == ["api.example:10.0.0.5"]
    assert _values(command, "-e") == [
        "HOME=/tmp",
        "SSL_CERT_FILE=/run/browserfleet/ca.pem",
        "BROWSERFLEET_LOG_FORMAT=text",
    ]


@pytest.mark.parametrize(
    "setting",
    ["BROWSERFLEET_CHROMIUM_SANDBOX=0", "HOME=/x", "BROWSERFLEET_VIEWER=1", "NAME"],
)
def test_settings_the_launcher_makes_itself_are_refused(
    run: Any, docker: _Docker, tmp_path: Path, setting: str
) -> None:
    assert run.main(["--config", str(_config(tmp_path)), "--env", setting]) == 1
    assert not docker.commands


def test_the_viewers_volume_takes_the_place_of_the_display_folder(
    run: Any, docker: _Docker, tmp_path: Path
) -> None:
    config = _config(tmp_path, environment="linux_headed", modes=("headed",))

    assert (
        run.main(["--config", str(config), "--viewer-volume", "browserfleet-x11"]) == 0
    )

    command = docker.started
    assert "browserfleet-x11:/tmp/.X11-unix" in _values(command, "-v")
    assert len(_values(command, "--tmpfs")) == 1
    assert "BROWSERFLEET_VIEWER=1" in _values(command, "-e")


def test_the_viewer_needs_a_headed_worker(
    run: Any, docker: _Docker, tmp_path: Path
) -> None:
    config = str(_config(tmp_path))

    assert run.main(["--config", config, "--viewer-volume", "v"]) == 1
    assert not docker.commands


@pytest.mark.parametrize("driver", ["journald", "syslog", "none"])
def test_another_log_driver_keeps_its_own_limits(
    run: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, driver: str
) -> None:
    """Docker refuses to start a container with an option the driver does not know."""
    docker = _Docker(driver=driver)
    monkeypatch.setattr(run, "_docker", docker)
    monkeypatch.setattr(run.network, "problem", _no_problem)

    assert run.main(["--config", str(_config(tmp_path))]) == 0
    assert "--log-opt" not in docker.started


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (None, "no file"),
        ("{", "not valid JSON"),
        ("[]", "environment"),
        ("\ufeff[]", "environment"),  # read past a byte order mark
        (json.dumps({"credential": CREDENTIAL}), "environment"),
        (
            json.dumps({"credential": CREDENTIAL, "environment": "windows_native"}),
            "environment",
        ),
        (
            json.dumps(
                {
                    "credential": CREDENTIAL,
                    "environment": "docker",
                    "capabilities": {
                        "execution_modes": ["headless"],
                        "max_concurrency": "2",
                    },
                }
            ),
            "max_concurrency",
        ),
    ],
)
def test_a_file_that_is_no_container_workers_is_refused(
    run: Any,
    docker: _Docker,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    text: str | None,
    reason: str,
) -> None:
    path = tmp_path / "worker.json"
    if text is not None:
        path.write_text(text, encoding="utf-8")

    assert run.main(["--config", str(path)]) == 1

    said = capsys.readouterr()
    assert reason in said.err
    assert CREDENTIAL not in said.err + said.out
    assert not docker.commands


@pytest.mark.parametrize(
    ("owner", "group", "mode", "unreadable", "public"),
    [
        (1001, 1000, 0o440, False, False),  # what the guide says
        (1001, 1000, 0o600, False, False),
        (1000, 1001, 0o640, False, False),
        (1000, 1000, 0o600, True, False),
        (1000, 1000, 0o640, True, False),
        (1000, 1000, 0o644, False, True),
        (1001, 1000, 0o044, True, True),  # the owner's own bits count, no others
    ],
)
def test_who_may_read_the_credential_is_looked_at(
    run: Any, owner: int, group: int, mode: int, unreadable: bool, public: bool
) -> None:
    said = " ".join(
        run.file_warnings(
            Path("worker.json"), owner=owner, group=group, mode=0o100000 | mode
        )
    )

    assert ("cannot read" in said) == unreadable
    assert ("every user" in said) == public
    assert ("sudo chown 1001" in said) == (unreadable or public)


@pytest.mark.skipif(sys.platform != "linux", reason="file modes of Linux")
def test_a_public_credential_is_warned_about_and_the_worker_starts(
    run: Any,
    docker: _Docker,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _config(tmp_path)
    config.chmod(0o644)

    assert run.main(["--config", str(config)]) == 0
    said = capsys.readouterr().err
    assert "WARNING: every user" in said
    assert CREDENTIAL not in said
    assert docker.started


def test_what_docker_says_is_passed_on(
    run: Any,
    docker: _Docker,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    docker.code = 125

    assert run.main(["--config", str(_config(tmp_path))]) == 1
    assert "docker said no" in capsys.readouterr().err
