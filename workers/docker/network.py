"""Keep Docker workers, and the pages their jobs open, off private networks.

sudo python3 workers/docker/network.py install     make the network and its rules
     python3 workers/docker/network.py check       are they in force? (needs the image)
     python3 workers/docker/network.py show        print the rules, change nothing
sudo python3 workers/docker/network.py remove      undo; keeps the file with the lists

``install`` makes the Docker network ``browserfleet-workers`` and a table of its own
in the host's firewall (nftables), and loads that table at every start. The rules
apply to containers in that network and to no others. From there a container reaches
the internet and DNS, and of the addresses inside your networks only those listed in
/etc/browserfleet/worker-network.conf. After a change to that file:

    sudo systemctl reload browserfleet-worker-network

Linux with Docker Engine only: not Docker Desktop, and not rootless Docker, whose
containers this firewall does not see. Standard library only, and it runs on
Python 3.10.
"""

import argparse
import contextlib
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

NETWORK = "browserfleet-workers"
BRIDGE = "bf-workers"  # what the rules match; at most 15 characters
BRIDGE_DEVICE = Path("/sys/class/net") / BRIDGE
TABLE = "browserfleet_workers"
IMAGE = "browserfleet-worker"
CONFIG = Path("/etc/browserfleet/worker-network.conf")
# A copy that only root can change: the service runs it as root.
INSTALLED = Path("/usr/local/lib/browserfleet/network.py")
UNIT = "browserfleet-worker-network.service"
UNIT_FILE = Path("/etc/systemd/system") / UNIT
# Ubuntu's nftables.service empties all tables when it starts, stops or reloads. Our
# unit is already active then, so depending on the other would not run it again.
DROP_IN_FILE = Path(
    "/etc/systemd/system/nftables.service.d/browserfleet-worker-network.conf"
)
_LOAD_AGAIN = f"-/usr/bin/systemctl --no-block restart {UNIT}"
DROP_IN = f"""\
# Made by BrowserFleet's workers/docker/network.py; its "remove" deletes it. Loads the
# rules of the Docker workers again after this service has emptied the firewall. The
# "-" keeps a failure of that from being one of this service.
[Service]
ExecStartPost={_LOAD_AGAIN}
ExecReload={_LOAD_AGAIN}
ExecStopPost={_LOAD_AGAIN}
"""
_LOCK = Path("/run/browserfleet-worker-network.lock")

# What a worker may not reach unless it is on the list. workers/windows/install.ps1
# has the vendors' links for the metadata addresses.
BLOCKED4 = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",  # carriers and VPNs; Alibaba's metadata is 100.100.100.200
    "127.0.0.0/8",
    "168.63.129.16/32",  # Azure's platform address
    "169.254.0.0/16",  # link-local: most clouds' metadata
    "172.16.0.0/12",
    "192.0.0.0/24",  # Oracle's older metadata address among them
    "192.168.0.0/16",
    "198.18.0.0/15",
    "224.0.0.0/3",  # multicast and reserved
)
# The network has no IPv6. These are for the case that someone turns it on.
BLOCKED6 = (
    "::/8",  # this machine, and IPv4 addresses inside IPv6 ones (NAT64 too)
    "2002::/16",  # the same, 6to4
    "fc00::/7",  # private; the metadata addresses of AWS, Google and Oracle
    "fe80::/10",
    "ff00::/8",
)
# Never let through, whatever the file says: they give out a machine's identity, or
# are no address of another machine.
_NOT_ALLOWABLE = (
    "0.0.0.0/8",
    "100.100.100.200/32",
    "127.0.0.0/8",
    "168.63.129.16/32",
    "169.254.0.0/16",
    "192.0.0.0/24",
    "224.0.0.0/3",
)
# An address from a range kept for documentation, which no machine has. The rules
# answer it with "connection refused"; without them nothing does. So this answer
# shows that these very rules see the container's traffic, which a blocked address
# alone does not: another firewall, or a missing route, can look the same.
CANARY = ("192.0.2.1", 1)

DEFAULT_CONFIG = """\
# What BrowserFleet's Docker workers, AND THE PAGES THEIR JOBS OPEN, may reach inside
# your networks. Read by browserfleet-worker-network.service. After a change:
#
#   sudo systemctl reload browserfleet-worker-network
#
# The internet and DNS (port 53) are open. Private networks, cloud metadata and this
# machine itself are blocked, except for one line here for each address and TCP port:
#
#   allow 10.0.0.5 8443      # the API, if its address is private
#   allow 10.0.0.6 9000      # artifact storage, if its address is private
#
# Use the address that the worker connects to, not a name. For a port that a
# container on this machine publishes, that is this machine's address and the
# published port. Metadata addresses cannot be allowed.
#
# Block a public address or network as well:
#
#   deny 203.0.113.0/24
"""

# Run in a container, so with that container's view of the network.
_PROBE = """
import errno, json, socket, struct, sys
gateway = "0.0.0.0"
for line in open("/proc/net/route").readlines()[1:]:
    fields = line.split()
    if fields[1] == "00000000":
        gateway = socket.inet_ntoa(struct.pack("=L", int(fields[2], 16)))
answers = []
# One after the other, and time for a second and third try: Linux limits how many "no
# route" answers it sends to one address (about 6 at once, then 1 a second).
for host, port in json.loads(sys.argv[1]):
    try:
        socket.create_connection((host or gateway, port), 5).close()
        answers.append("open")
    except TimeoutError:
        answers.append("no answer")
    except OSError as error:
        answers.append(errno.errorcode.get(error.errno, str(error)))
print(json.dumps(answers))
"""
# None: the container's gateway, which is this machine.
_PROBED = (CANARY, ("169.254.169.254", 80), (None, 1))
_PROOF = ["ECONNREFUSED", "EHOSTUNREACH", "EHOSTUNREACH"]


class ConfigError(ValueError):
    """A line of the file that cannot be used."""


class Refused(Exception):
    """Why nothing was done, or nothing more."""


class Settings(NamedTuple):
    allow: "tuple[tuple[str, int], ...]"
    deny: "tuple[str, ...]"


# ---------------------------------------------------------------- the file


def _ipv4(text: str) -> ipaddress.IPv4Address:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        raise ConfigError(
            f"{text!r} is not an address (names cannot be used)"
        ) from None
    if not isinstance(address, ipaddress.IPv4Address):
        raise ConfigError(f"{text} is not an IPv4 address: the network has no IPv6")
    return address


def _allowed(words: "list[str]") -> "tuple[str, int]":
    if len(words) != 2:
        raise ConfigError("it must be: allow <IPv4 address> <port>")
    address = _ipv4(words[0])
    if any(address in ipaddress.ip_network(net) for net in _NOT_ALLOWABLE):
        raise ConfigError(
            f"{address} cannot be allowed: it is a cloud metadata address, "
            "or no other machine's"
        )
    port = words[1]
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ConfigError(f"{port!r} is not a port from 1 to 65535")
    return str(address), int(port)


def _denied(words: "list[str]") -> str:
    if len(words) != 1:
        raise ConfigError("it must be: deny <IPv4 network>")
    _ipv4(words[0].partition("/")[0])
    try:
        return str(ipaddress.IPv4Network(words[0]))
    except ValueError as error:
        raise ConfigError(f"{words[0]!r} is not a network: {error}") from None


def parse(text: str) -> Settings:
    """Read the file's text. Raises ConfigError, which names the line."""
    allow: list[tuple[str, int]] = []
    deny: list[str] = []
    for number, line in enumerate(text.lstrip("\ufeff").splitlines(), start=1):
        words = line.partition("#")[0].split()
        if not words:
            continue
        try:
            if words[0] == "allow":
                allow.append(_allowed(words[1:]))
            elif words[0] == "deny":
                deny.append(_denied(words[1:]))
            else:
                raise ConfigError(f"{words[0]!r} is neither allow nor deny")
        except ConfigError as error:
            raise ConfigError(f"line {number}: {error}") from None
    settings = Settings(tuple(dict.fromkeys(allow)), tuple(dict.fromkeys(deny)))
    if "0.0.0.0/0" in _joined((*BLOCKED4, *settings.deny)):
        raise ConfigError("the deny lines cover everything, the internet too")
    return settings


def _read(path: Path) -> Settings:
    try:
        return parse(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as error:
        raise Refused(f"cannot read {path}: {error}") from None
    except ConfigError as error:
        raise Refused(f"{path}, {error}") from None


# ---------------------------------------------------------------- the rules


def _joined(networks: "tuple[str, ...]") -> "list[str]":
    """Without overlaps, which nft refuses in a set."""
    parsed = [ipaddress.ip_network(net) for net in networks]
    return [str(net) for net in ipaddress.collapse_addresses(parsed)]


def rules(settings: Settings) -> str:
    """The input of ``nft -f``: one transaction that replaces our table, no other.

    Another table can still drop what these rules accept; none can let through what
    they reject. ``ct original`` is the address and port a container asked for,
    before Docker or the operator rewrote them to a published port's container.
    """
    reject = "reject with icmpx type admin-prohibited"
    allowed = "".join(
        f"        meta l4proto tcp ct original ip daddr {address} "
        f"ct original proto-dst {port} accept\n"
        for address, port in settings.allow
    )
    canary, canary_port = CANARY
    return f"""\
table inet {TABLE} {{}}
delete table inet {TABLE}
table inet {TABLE} {{
    set blocked4 {{
        type ipv4_addr
        flags interval
        elements = {{ {", ".join(_joined((*BLOCKED4, *settings.deny)))} }}
    }}
    set blocked6 {{
        type ipv6_addr
        flags interval
        elements = {{ {", ".join(_joined(BLOCKED6))} }}
    }}
    chain exceptions {{
        ct direction reply accept
        udp dport 53 accept
        tcp dport 53 accept
{allowed}    }}
    chain forward {{
        type filter hook forward priority -10; policy accept;
        iifname != "{BRIDGE}" accept
        ip daddr {canary} tcp dport {canary_port} reject with tcp reset
        jump exceptions
        ip daddr @blocked4 {reject}
        ct original ip daddr @blocked4 {reject}
        ip6 daddr @blocked6 {reject}
    }}
    chain input {{
        type filter hook input priority -10; policy accept;
        iifname != "{BRIDGE}" accept
        jump exceptions
        {reject}
    }}
}}
"""


# ---------------------------------------------------------------- Docker


def create_command() -> "list[str]":
    return [
        *("network", "create", "--driver", "bridge"),
        *("--opt", f"com.docker.network.bridge.name={BRIDGE}"),
        # Workers have nothing to say to each other.
        *("--opt", "com.docker.network.bridge.enable_icc=false"),
        "--ipv6=false",  # the engine can be set to give every new network IPv6
        NETWORK,
    ]


def network_problem(found: "dict[str, Any]") -> "str | None":
    """Why a network of our name is not the one the rules are for."""
    options = found.get("Options") or {}
    bridge = options.get("com.docker.network.bridge.name")
    if found.get("Driver") != "bridge":
        why = f"its driver is {found.get('Driver')}, not bridge"
    elif bridge != BRIDGE:
        why = f"its bridge is {bridge}, not {BRIDGE}, so the rules do not apply to it"
    elif found.get("EnableIPv6"):
        why = "it has IPv6"
    elif options.get("com.docker.network.bridge.enable_icc") != "false":
        why = "its containers can reach each other"
    else:
        return None
    return (
        f"the Docker network {NETWORK} was not made by this script: {why}. Remove it "
        f"(docker network rm {NETWORK}) and run install"
    )


def engine_problem(info: "dict[str, Any]") -> "str | None":
    """Why the firewall of this machine would not see the containers' traffic."""
    if info.get("OSType") != "linux":
        return "this needs Docker Engine on Linux"
    if "Docker Desktop" in str(info.get("OperatingSystem")):
        return "Docker Desktop runs containers in a machine of its own: not supported"
    if any("rootless" in str(option) for option in info.get("SecurityOptions") or ()):
        return "rootless Docker has a network of its own: not supported"
    return None


def _docker(*args: str) -> "subprocess.CompletedProcess[str]":
    try:
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(args, 127, "", "docker is not installed")


def _inspect() -> "dict[str, Any] | None":
    done = _docker("network", "inspect", NETWORK)
    if done.returncode == 0:
        return json.loads(done.stdout)[0]
    # Only about the network: "context not found" is a broken setting of the client.
    said = done.stderr.lower()
    if "no such network" in said or f"network {NETWORK} not found" in said:
        return None
    raise Refused(f"Docker does not answer: {done.stderr.strip()}")


def problem(image: str = IMAGE) -> "str | None":
    """Why a worker started in the network now would not be protected, or None.

    Starts a container of ``image`` (for its Python) for about a second.
    """
    try:
        found = _inspect()
    except Refused as error:
        return str(error)
    if found is None:
        return (
            f"there is no network {NETWORK}: run "
            "sudo python3 workers/docker/network.py install"
        )
    wrong = network_problem(found)
    if wrong is not None:
        return wrong
    done = _docker(
        *("run", "--rm", "--pull", "never", "--network", NETWORK),
        *("--read-only", "--cap-drop", "ALL"),
        *("--security-opt", "no-new-privileges"),
        *("--memory", "128m", "--pids-limit", "32"),
        *("--entrypoint", "/app/.venv/bin/python"),
        *(image, "-I", "-c", _PROBE, json.dumps(_PROBED)),
    )
    try:
        answers = json.loads(done.stdout)
    except ValueError:
        return f"the check could not run in {image}: {done.stderr.strip()}"
    if done.returncode == 0 and answers == _PROOF:
        return None
    return (
        "the firewall rules are not in force: a container in the network got "
        f"{answers}, not {_PROOF}. Run: sudo systemctl restart {UNIT}"
    )


# ---------------------------------------------------------------- the machine


def _is_root() -> bool:
    return getattr(os, "geteuid", lambda: -1)() == 0


def _system(*command: str) -> None:
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        said = (done.stderr or done.stdout).strip()
        raise Refused(f"{' '.join(command)} failed: {said}")


def _nft(text: str, *options: str) -> None:
    nft = shutil.which("nft", path="/usr/sbin:/sbin:/usr/bin:/bin")
    if nft is None:
        raise Refused("nft is not installed (Ubuntu: sudo apt-get install nftables)")
    done = subprocess.run(
        [nft, *options, "-f", "-"],
        input=text,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise Refused(
            f"nft refused the rules, the old ones stay: {done.stderr.strip()}"
        )


def _put(path: Path, content: bytes) -> None:
    """Whole or not at all, readable by everyone, writable by root."""
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    staged = path.with_name(path.name + ".new")
    staged.write_bytes(content)
    staged.chmod(0o644)
    staged.replace(path)


@contextlib.contextmanager
def _alone() -> Iterator[None]:
    """One install or remove at a time; the second waits."""
    import fcntl

    with _LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def load() -> None:
    """Load the rules of the file. If that fails, the ones before stay."""
    _nft(rules(_read(CONFIG)))
    print(f"loaded: the rules of {CONFIG}")


def install() -> None:
    source = Path(__file__).resolve()
    unit = source.with_name(UNIT)
    if not unit.is_file():
        raise Refused(f"there is no {unit}: run install from the repository")
    if not Path("/usr/bin/python3").exists() or shutil.which("systemctl") is None:
        raise Refused("this needs systemd and /usr/bin/python3")
    done = _docker("info", "--format", "{{json .}}")
    if done.returncode != 0:
        raise Refused(f"Docker does not answer: {done.stderr.strip()}")
    wrong = engine_problem(json.loads(done.stdout))
    found = _inspect()
    if wrong is None and found is not None:
        wrong = network_problem(found)
    if wrong is not None:
        raise Refused(wrong)
    if not CONFIG.exists():
        _put(CONFIG, DEFAULT_CONFIG.encode())
        print(f"made: {CONFIG}. It allows no private address yet")
    settings = _read(CONFIG)
    _nft(rules(settings), "--check")

    _put(INSTALLED, source.read_bytes())
    _put(UNIT_FILE, unit.read_bytes())
    _put(DROP_IN_FILE, DROP_IN.encode())
    _system("systemctl", "daemon-reload")
    _system("systemctl", "enable", UNIT)
    _system("systemctl", "restart", UNIT)
    # After the rules, so that there is no moment without them.
    if found is None:
        made = _docker(*create_command())
        if made.returncode != 0:
            raise Refused(f"Docker did not make the network: {made.stderr.strip()}")
    if not BRIDGE_DEVICE.exists():
        raise Refused(
            f"the network has no bridge {BRIDGE} on this machine. Is Docker's engine "
            "on another one (DOCKER_HOST, docker context)?"
        )
    print(f"installed: network {NETWORK}, {len(settings.allow)} allowed address(es)")
    print("next: python3 workers/docker/network.py check")


def remove() -> None:
    # First: Docker refuses while a container is in it, and then nothing changes.
    if _inspect() is not None:
        done = _docker("network", "rm", NETWORK)
        if done.returncode != 0:
            raise Refused(f"nothing was removed: {done.stderr.strip()}")
    if BRIDGE_DEVICE.exists():
        raise Refused(
            f"nothing was removed: this machine still has the bridge {BRIDGE}, and "
            "workers may be in it. Is Docker's engine on another one (DOCKER_HOST, "
            "docker context)?"
        )
    if UNIT_FILE.exists():
        _system("systemctl", "disable", "--now", UNIT)
    for path in (UNIT_FILE, DROP_IN_FILE, INSTALLED):
        path.unlink(missing_ok=True)
    with contextlib.suppress(OSError):  # not there, or it has files of the operator
        DROP_IN_FILE.parent.rmdir()
    _system("systemctl", "daemon-reload")
    # Made first, so that it can be deleted when it is not there.
    _nft(f"table inet {TABLE} {{}}\ndelete table inet {TABLE}\n")
    print(f"removed: the network and its rules. Kept: {CONFIG}")


def main(argv: "list[str] | None" = None) -> int:
    parser = argparse.ArgumentParser(prog="network.py", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("install", help="make the network and load the rules (root)")
    check = commands.add_parser("check", help="exit 0 only if the rules are in force")
    check.add_argument(
        "--image", default=IMAGE, help="the worker image, for its Python"
    )
    show = commands.add_parser("show", help="print the rules, change nothing")
    show.add_argument("--config", type=Path, default=CONFIG)
    commands.add_parser("remove", help="undo install (root)")
    commands.add_parser("load", help="load the rules (root); the service runs this")
    arguments = parser.parse_args(argv)

    try:
        if arguments.command == "show":
            print(rules(_read(arguments.config)), end="")
        elif arguments.command == "check":
            wrong = problem(arguments.image)
            if wrong is not None:
                raise Refused(wrong)
            print(f"ok: the rules are in force in {NETWORK}")
        elif not _is_root():
            raise Refused(f"{arguments.command} must be run as root")
        elif arguments.command == "load":
            load()
        else:
            with _alone():
                install() if arguments.command == "install" else remove()
    except Refused as error:
        print(f"FAILED: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
