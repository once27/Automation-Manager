"""Fail when Ubuntu offers another version than one the viewer image pins.

python3 workers/docker/viewer/check_pins.py [Dockerfile]

Ubuntu keeps a release's old versions installable, so an exact pin goes on building
after a security update. This asks apt, in the image's own base with its updates and
security pockets, what it would install today. The pins are read from the Dockerfile,
and anything it cannot read there or ask Ubuntu about is a failure. Needs Docker and
the network. Standard library only, and Python 3.10: CI runs it with system Python.
"""

import re
import shlex
import subprocess
import sys
from pathlib import Path

_DOCKERFILE = Path(__file__).resolve().parent / "Dockerfile"
_UNPINNED = {"python3"}  # follows the release on purpose
# Without Error-Mode=any, apt-get update exits 0 when it cannot fetch a list, and the
# candidates are then the versions of whatever lists are left. A phased update is one
# apt offers only to some machines at first: it counts as offered.
SCRIPT = """set -e
apt-get -o APT::Update::Error-Mode=any -o Acquire::Retries=3 update >&2
apt-cache policy
echo ::packages::
apt-cache -o APT::Get::Always-Include-Phased-Updates=true policy "$@"
. /etc/os-release
echo "::codename::$VERSION_CODENAME"
"""
_PIN = re.compile(r"([a-z0-9][a-z0-9+.-]+)=([A-Za-z0-9.+:~-]+)")


class CheckFailed(Exception):
    pass


def read_dockerfile(text: str) -> tuple[str, dict[str, str]]:
    """The base image, and each package's pinned version."""
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    bases: set[str] = set()
    pins: dict[str, str] = {}
    for instruction in re.sub(r"\\[ \t]*\n", " ", "\n".join(lines)).splitlines():
        keyword, _, rest = instruction.strip().partition(" ")
        if keyword.upper() == "FROM":
            bases.add(rest.split()[0])
        if keyword.upper() != "RUN":
            continue
        for command in re.split(r"&&|\|\||;|\|", rest):
            words = shlex.split(command)
            if not any("apt-get" in word or word == "apt" for word in words):
                continue
            if words[0] not in ("apt-get", "apt"):
                raise CheckFailed(f"cannot read the packages of: {command.strip()}")
            arguments = [word for word in words[1:] if not word.startswith("-")]
            if arguments == ["update"]:
                continue
            if not arguments or arguments[0] not in ("install", "download"):
                raise CheckFailed(f"cannot read the packages of: {command.strip()}")
            for package in arguments[1:]:
                if package in _UNPINNED:
                    continue
                pin = _PIN.fullmatch(package)
                if pin is None:
                    raise CheckFailed(f"{package} is not pinned to one exact version")
                name, version = pin.groups()
                if pins.setdefault(name, version) != version:
                    raise CheckFailed(f"{name} is pinned to two versions")
    if len(bases) != 1:
        raise CheckFailed(f"expected one base image, found {sorted(bases)}")
    if not pins:
        raise CheckFailed("found no pinned package in the Dockerfile")
    return bases.pop(), pins


def ask_ubuntu(image: str, names: list[str]) -> str:
    done = subprocess.run(
        ["docker", "run", "--rm", "-e", "LC_ALL=C", image]
        + ["sh", "-c", SCRIPT, "sh", *names],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )
    if done.returncode != 0:
        raise CheckFailed(
            f"could not ask Ubuntu (exit {done.returncode}):\n{done.stderr}"
        )
    return done.stdout


def candidates(answer: str) -> dict[str, str]:
    """What apt would install of each package it knows."""
    sources, found_packages, rest = answer.partition("::packages::\n")
    policy, found_codename, codename = rest.partition("::codename::")
    if not (found_packages and found_codename and codename.strip()):
        raise CheckFailed(f"cannot read what apt answered:\n{answer}")
    for pocket in ("updates", "security"):
        suite = f"{codename.strip()}-{pocket}"
        if f"a={suite}," not in sources:
            raise CheckFailed(f"the image does not take packages from {suite}")
    found: dict[str, str] = {}
    name = ""
    for line in policy.splitlines():
        if line and not line[0].isspace():
            name = line.rstrip(":")
        elif line.strip().startswith("Candidate:"):
            version = line.split("Candidate:", 1)[1].strip()
            if version != "(none)":
                found[name] = version
    return found


def main(arguments: list[str]) -> int:
    dockerfile = Path(arguments[0]) if arguments else _DOCKERFILE
    try:
        image, pins = read_dockerfile(dockerfile.read_text("utf-8"))
        offered = candidates(ask_ubuntu(image, sorted(pins)))
    except (CheckFailed, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"FAILED: {error}", file=sys.stderr)
        return 1
    stale = False
    for name, pinned in sorted(pins.items()):
        candidate = offered.get(name)
        if candidate == pinned:
            print(f"ok: {name} {pinned}", flush=True)
            continue
        stale = True
        problem = (
            f"{name}: pinned {pinned}, candidate {candidate}"
            if candidate
            else f"{name}: no candidate (pinned {pinned})"
        )
        print(f"FAILED: {problem}", file=sys.stderr)
    if stale:
        print(
            f"Ubuntu offers another version. Raise the pins in {dockerfile}, build the "
            "viewer and run check_viewer.py.",
            file=sys.stderr,
        )
    return 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
