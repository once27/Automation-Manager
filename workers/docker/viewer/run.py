"""Start the live viewer beside a container worker.

python3 workers/docker/viewer/run.py --password-file <file>

This file holds every flag the viewer needs, so that it is not started without
them: its port is published on this machine's loopback only, on a network of its
own, with no capabilities, a read-only root and the display volume read-only. Reach
it from your own machine through an SSH tunnel. Ctrl+C stops it; it also stops by
itself (--minutes). Standard library only, and it runs on Python 3.10.
"""

import argparse
import subprocess
import sys
from pathlib import Path

# The worker's profile (owner's choice): one profile for both containers.
_PROFILE = Path(__file__).resolve().parents[1] / "seccomp_profile.json"
# Older engines let other machines on the same network reach a port that is
# published on 127.0.0.1 (moby#45610).
_MINIMUM_ENGINE = 28
NAME = "browserfleet-viewer"  # of the container, its network and its image
VOLUME = "browserfleet-x11"


def flags(
    *, volume: str, password_file: Path, network: str, port: int, name: str
) -> list[str]:
    """The ``docker run`` flags of a viewer, without the image."""
    return [
        *("--name", name),
        *("--network", network),
        *("-p", f"127.0.0.1:{port}:6080"),
        "--read-only",
        *("--cap-drop", "ALL"),
        *("--security-opt", "no-new-privileges"),
        *("--security-opt", f"seccomp={_PROFILE}"),
        *("--cpus", "0.5"),
        *("--memory", "256m"),
        *("--memory-swap", "256m"),
        *("--pids-limit", "64"),
        *(
            "--tmpfs",
            "/run/viewer:rw,noexec,nosuid,size=1m,mode=0700,uid=1001,gid=1001",
        ),
        *("-v", f"{volume}:/tmp/.X11-unix:ro"),
        *("-v", f"{password_file}:/run/browserfleet/viewer-password:ro"),
    ]


def engine_is_new_enough(version: str) -> bool:
    major = version.strip().partition(".")[0]
    return major.isdecimal() and int(major) >= _MINIMUM_ENGINE


def _docker(*args: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=False
    )


def _refuse(reason: str) -> int:
    print(f"not started: {reason}", file=sys.stderr)
    return 1


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(prog="run.py", allow_abbrev=False)
    parser.add_argument(
        "--password-file",
        required=True,
        type=Path,
        help="exactly 8 printable characters, readable by user 1001",
    )
    parser.add_argument("--volume", default=VOLUME, help="the worker's display volume")
    parser.add_argument("--image", default=NAME)
    parser.add_argument("--port", type=int, default=6080, help="on 127.0.0.1")
    parser.add_argument("--minutes", type=int, default=60, help="1 to 480")
    arguments = parser.parse_args(argv)

    version = _docker("version", "--format", "{{.Server.Version}}")
    if version.returncode != 0 or not engine_is_new_enough(version.stdout):
        found = version.stdout.strip() or version.stderr.strip() or "none found"
        return _refuse(
            f"the viewer needs Docker Engine {_MINIMUM_ENGINE}.0.0 or newer "
            f"(found: {found}). An older one lets other machines on the network "
            "reach its port"
        )
    # Docker would make a folder for a missing file, and an empty volume for a
    # missing name.
    password_file = arguments.password_file.expanduser().resolve()
    if not password_file.is_file():
        return _refuse(f"there is no password file at {password_file}")
    if _docker("volume", "inspect", arguments.volume).returncode != 0:
        return _refuse(
            f"there is no volume {arguments.volume}: create it and start the worker "
            "with it first"
        )
    if _docker("network", "inspect", NAME).returncode != 0:
        created = _docker("network", "create", NAME)
        if created.returncode != 0:
            return _refuse(created.stderr.strip())

    command = [
        "docker",
        "run",
        "--rm",
        *flags(
            volume=arguments.volume,
            password_file=password_file,
            network=NAME,
            port=arguments.port,
            name=NAME,
        ),
        arguments.image,
        *("--minutes", str(arguments.minutes)),
    ]
    viewer = subprocess.Popen(command)
    try:
        return viewer.wait()
    except KeyboardInterrupt:
        # The docker command may end without the container: stop that by name.
        _docker("stop", NAME)
        viewer.wait()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
