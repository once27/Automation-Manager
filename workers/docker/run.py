"""Start a Docker worker with every limit on.

python3 workers/docker/run.py --config <worker.json> [--name <name>]

This file holds every flag a worker's container needs, so that none is forgotten: the
protected network, CPU, memory, process and disk limits, and as few rights as
Chromium's own sandbox allows. It refuses to start a worker while the network is not
protected (workers/docker/network.py). The worker goes on in the background; stop it
with ``docker stop <name>``. Standard library only, and it runs on Python 3.10.
"""

import argparse
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any, NamedTuple

import network

_PROFILE = Path(__file__).resolve().with_name("seccomp_profile.json")
_FOLDER = "/run/browserfleet"
_DISPLAYS = "/tmp/.X11-unix"
_SECRETS = f"{_FOLDER}/secrets"
_USER = 1001  # the image's pwuser, and its group
_MEMORY_MB = 2048
_TMP_MB = 512
# With --traces. The worker's capture_folder.MIN_FREE_BYTES, which a test compares, and
# half as much again for the recordings themselves.
_FREE_FOR_TRACES_MB = 1024
_TRACES_TMP_MB = 1536
# Set here, or not to be changed: without the first, Chromium has no sandbox.
_OURS = ("BROWSERFLEET_CHROMIUM_SANDBOX", "BROWSERFLEET_VIEWER", "HOME")


class Refused(Exception):
    """Why no worker was started."""


class Worker(NamedTuple):
    """What the limits depend on."""

    headed: bool  # it offers headed jobs, each with a display of its own
    concurrency: int


def read_worker(path: Path) -> Worker:
    """From worker.json. The worker checks the rest of it when it starts.

    The file holds a credential, so no message quotes it.
    """
    if not path.is_file():  # Docker would make a folder of that name
        raise Refused(f"there is no file {path}")
    try:
        # As the worker reads it: with or without a byte order mark.
        found: Any = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as error:
        raise Refused(f"cannot read {path}: {error.strerror}") from None
    except ValueError:
        raise Refused(f"{path} is not valid JSON") from None
    environment = found.get("environment") if isinstance(found, dict) else None
    if environment not in ("docker", "linux_headed"):
        raise Refused(
            f'{path}: a container needs the environment "docker" or "linux_headed"'
        )
    capabilities = found.get("capabilities")
    if not isinstance(capabilities, dict):
        raise Refused(f"{path}: capabilities is missing")
    concurrency = capabilities.get("max_concurrency")
    if type(concurrency) is not int or concurrency < 1:
        raise Refused(f"{path}: capabilities.max_concurrency is not a number from 1")
    modes = capabilities.get("execution_modes")
    headed = environment == "linux_headed" and "headed" in (modes or ())
    return Worker(headed, concurrency)


def file_warnings(path: Path, *, owner: int, group: int, mode: int) -> "list[str]":
    """What is wrong with who may read worker.json, by its owner and mode.

    Warnings, not refusals: access lists and Docker's user namespaces are not seen.
    """
    found = []
    # As the kernel decides: only the first that fits counts.
    shift = 6 if owner == _USER else 3 if group == _USER else 0
    if not mode >> shift & 0o4:
        found.append(f"the worker (user ID {_USER}) cannot read {path} and will stop")
    if mode & 0o004:
        found.append(f"every user of this machine can read the credential in {path}")
    if found:
        found.append(
            f'give it to the worker, and to your group: sudo chown {_USER}:"$(id -g)" '
            f"{path} && sudo chmod 440 {path}"
        )
    return found


def processes(worker: Worker) -> int:
    """Headed: as ``headed_check.required_processes``, which a test compares.

    A headless job starts about half as many as a headed one.
    """
    jobs = worker.concurrency
    if worker.headed:
        return 512 if jobs <= 1 else 1024 + 200 * (jobs - 2)
    return 512 + 100 * max(0, jobs - 2)


def memory_mb(worker: Worker) -> int:
    """Two jobs, and what each further headed one was measured to need at least."""
    more = max(0, worker.concurrency - 2) if worker.headed else 0
    return _MEMORY_MB + 150 * more


def flags(
    *,
    config: Path,
    name: str,
    network_name: str,
    cpus: float,
    memory: int,
    process_limit: int,
    tmp: int,
    viewer_volume: "str | None" = None,
    ca_file: "Path | None" = None,
    hosts: "tuple[str, ...]" = (),
    settings: "tuple[str, ...]" = (),
    log_limits: bool = True,
    secrets_dir: "Path | None" = None,
) -> "list[str]":
    """The ``docker run`` flags of a worker, without the image."""
    small = "rw,noexec,nosuid,nodev"
    found = [
        *("--name", name),
        *("--network", network_name),
        *("--cpus", f"{cpus:g}"),
        *("--memory", f"{memory}m"),
        *("--memory-swap", f"{memory}m"),  # memory and swap together: no swap
        *("--pids-limit", str(process_limit)),
        # Only /tmp can be written to, and Docker's 64 MB /dev/shm. Both count as
        # memory.
        "--read-only",
        *("--tmpfs", f"/tmp:{small},size={tmp}m,mode=1777"),
        *("-e", "HOME=/tmp"),
        *("--security-opt", "no-new-privileges"),
        *("--security-opt", f"seccomp={_PROFILE}"),
        # chroot is what Chromium's sandbox needs; the seccomp profile allows the call
        # only together with this. The worker's user does not hold the right itself.
        *("--cap-drop", "ALL"),
        *("--cap-add", "SYS_CHROOT"),
        *("-v", f"{config}:{_FOLDER}/worker.json:ro"),
    ]
    if log_limits:
        found += ["--log-opt", "max-size=10m", "--log-opt", "max-file=3"]
    if viewer_volume is None:
        # Root's, as the displays want it; the image's own is hidden by /tmp.
        found += ["--tmpfs", f"{_DISPLAYS}:{small},size=1m,mode=1777"]
    else:
        found += ["-v", f"{viewer_volume}:{_DISPLAYS}", "-e", "BROWSERFLEET_VIEWER=1"]
    if ca_file is not None:
        found += ["-v", f"{ca_file}:{_FOLDER}/ca.pem:ro"]
        found += ["-e", f"SSL_CERT_FILE={_FOLDER}/ca.pem"]
    for host in hosts:
        found += ["--add-host", host]
    for setting in settings:
        found += ["-e", setting]
    if secrets_dir is not None:  # last: an --env of the same name does not count
        found += ["-v", f"{secrets_dir}:{_SECRETS}:ro"]
        found += ["-e", f"BROWSERFLEET_SECRETS_DIR={_SECRETS}"]
    return found


def _docker(*args: str) -> "subprocess.CompletedProcess[str]":
    try:
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(args, 127, "", "docker is not installed")


def _amount(text: str) -> int:
    """A limit in whole numbers. Docker reads 0 and less as "no limit"."""
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _cpus(text: str) -> float:
    number = float(text)
    if not math.isfinite(number) or number < 0.01:
        raise argparse.ArgumentTypeError("must be at least 0.01")
    return number


def _start(arguments: argparse.Namespace) -> None:
    config = arguments.config.expanduser().resolve()
    worker = read_worker(config)
    tmp = arguments.tmp_mb or (_TRACES_TMP_MB if arguments.traces else _TMP_MB)
    # /tmp counts as memory: what is left beside it stays the same.
    more = _TRACES_TMP_MB - _TMP_MB if arguments.traces else 0
    memory = arguments.memory_mb or memory_mb(worker) + more
    if arguments.traces and tmp <= _FREE_FOR_TRACES_MB:
        raise Refused(
            f"--traces needs a --tmp-mb above {_FREE_FOR_TRACES_MB}: the worker "
            f"records nothing with less than {_FREE_FOR_TRACES_MB} MB free"
        )
    if tmp >= memory:
        raise Refused(f"--tmp-mb must be below the memory limit ({memory} MB)")
    for setting in arguments.env:
        name, equals, _ = setting.partition("=")
        if not equals or name in _OURS:
            raise Refused(f"--env takes NAME=VALUE, and not {', '.join(_OURS)}")
    if arguments.viewer_volume is not None and not worker.headed:
        raise Refused("the viewer shows headed jobs, and this worker offers none")
    ca_file = None
    if arguments.ca_file is not None:
        ca_file = arguments.ca_file.expanduser().resolve()
        if not ca_file.is_file():
            raise Refused(f"there is no file {ca_file}")
    secrets_dir = None
    if arguments.secrets_dir is not None:
        secrets_dir = arguments.secrets_dir.expanduser().resolve()
        if not secrets_dir.is_dir():  # Docker would make an empty one
            raise Refused(f"there is no folder {secrets_dir}")

    if sys.platform == "linux":  # elsewhere Docker Desktop decides who may read it
        status = config.stat()
        for warning in file_warnings(
            config, owner=status.st_uid, group=status.st_gid, mode=status.st_mode
        ):
            print(f"WARNING: {warning}", file=sys.stderr)

    if arguments.unprotected_network:
        network_name = "bridge"
        print(
            "WARNING: job pages can reach your internal network, this machine and "
            "cloud metadata. For development only",
            file=sys.stderr,
        )
    else:
        network_name = network.NETWORK
        wrong = network.problem(arguments.image)
        if wrong is not None:
            raise Refused(
                f"{wrong}\nFor development only: --unprotected-network starts it in "
                "Docker's default network"
            )
    # The two drivers that write files here. Others refuse these options.
    driver = _docker("info", "--format", "{{.LoggingDriver}}").stdout.strip()

    started = _docker(
        *("run", "-d", "--pull", "never"),
        *flags(
            config=config,
            name=arguments.name,
            network_name=network_name,
            cpus=arguments.cpus,
            memory=memory,
            process_limit=arguments.processes or processes(worker),
            tmp=tmp,
            viewer_volume=arguments.viewer_volume,
            ca_file=ca_file,
            hosts=tuple(arguments.add_host),
            settings=tuple(arguments.env),
            log_limits=driver in ("json-file", "local"),
            secrets_dir=secrets_dir,
        ),
        arguments.image,
    )
    if started.returncode != 0:
        raise Refused(started.stderr.strip())
    print(f"started: {arguments.name}. Look at it with: docker logs {arguments.name}")


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(prog="run.py", allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path, help="its worker.json")
    parser.add_argument("--name", default="browserfleet-worker", help="the container's")
    parser.add_argument("--image", default=network.IMAGE)
    parser.add_argument("--cpus", type=_cpus, default=2.0, help="default 2")
    parser.add_argument(
        "--memory-mb",
        type=_amount,
        help="default 2048, more for 3 headed jobs, and 1024 more with --traces",
    )
    parser.add_argument(
        "--processes", type=_amount, help="default 512, more with max_concurrency"
    )
    parser.add_argument(
        "--tmp-mb",
        type=_amount,
        help="size of /tmp, its only disk; part of the memory (default 512, or 1536 "
        "with --traces)",
    )
    parser.add_argument(
        "--traces",
        action="store_true",
        help="make room in /tmp for Playwright traces. It switches none on: the API "
        "decides that for each tenant (set-artifact-capture)",
    )
    parser.add_argument("--ca-file", type=Path, help="certificate to trust (PEM)")
    parser.add_argument(
        "--secrets-dir",
        type=Path,
        help="folder of the secrets that jobs may name, mounted read-only; the "
        "worker's user must be able to read it",
    )
    parser.add_argument("--viewer-volume", help="turn the live viewer on, with this")
    parser.add_argument("--add-host", action="append", default=[], metavar="NAME:IP")
    parser.add_argument("--env", action="append", default=[], metavar="NAME=VALUE")
    parser.add_argument(
        "--unprotected-network",
        action="store_true",
        help="development only: job pages reach whatever this machine can",
    )
    try:
        _start(parser.parse_args(argv))
    except Refused as error:
        print(f"not started: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
