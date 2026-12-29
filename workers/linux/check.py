"""Check what a natively installed worker needs, without connecting to anything.

check.py                   open Chromium headless and headed, sandboxed, and load the
                           secrets folder that the unit names, if any
check.py --blocked <port>  this machine's own loopback and the cloud metadata
                           addresses must be out of reach
check.py --lists <effective> [<file>]
                           what the unit and this drop-in deny (see
                           private-networks.conf) must still be on the service's
                           own list, and no metadata address may be allowed
check.py --private <file> <effective>
                           the networks that the drop-in denies must be out of
                           reach, and the metadata addresses still
check.py --cut-off <file> <effective> [<worker.json>]
                           warn if the drop-in blocks the DNS server or the API
check.py --config <path>   the worker must accept this worker.json

<effective> is a file that install.sh writes: the address lists that systemd gives the
service, with all its drop-ins.

install.sh runs the first two and --private inside a unit with the service's hardening,
and the others as root, which alone can read worker.json. The worker package must be on
the import path (PYTHONPATH, or the working directory when the script is piped to
``python -``).
"""

import asyncio
import errno
import importlib
import ipaddress
import os
import socket
import sys
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from browserfleet_worker.config import ConfigError, load_config
from browserfleet_worker.environments.headed_check import require_sandbox
from browserfleet_worker.environments.linux_headed import LinuxHeadedEnvironment
from browserfleet_worker.job_secrets import (
    SECRETS_DIR_ENV,
    SecretFolderError,
    load_secret_folder,
)

# Everything the worker imports to run: a release that cannot start fails here,
# though opening a browser needs little of it.
importlib.import_module("browserfleet_worker.main")

_REASON_CHARACTERS = 600  # Playwright's launch errors run to a page
_CONNECT_SECONDS = 3
_UNIT = Path(__file__).with_name("browserfleet-worker.service")
_DISCARD_PORT = 9
_RESOLV_CONF = Path("/etc/resolv.conf")

_Address = ipaddress.IPv4Address | ipaddress.IPv6Address
_Network = ipaddress.IPv4Network | ipaddress.IPv6Network
# The names systemd knows: man systemd.resource-control, IPAddressAllow=.
_NAMED_NETWORKS = {
    "any": ("0.0.0.0/0", "::/0"),
    "localhost": ("127.0.0.0/8", "::1/128"),
    "link-local": ("169.254.0.0/16", "fe80::/64"),
    "multicast": ("224.0.0.0/4", "ff00::/8"),
}


def _renderers() -> list[bytes]:
    """The command lines of the renderers this process started, however deep."""
    parents: dict[int, int] = {}
    for path in Path("/proc").glob("[0-9]*"):
        with suppress(OSError):  # it has just ended
            after_name = (path / "stat").read_text().rpartition(")")[2]
            parents[int(path.name)] = int(after_name.split()[1])
    found: list[bytes] = []
    for pid in parents:
        ancestor = pid
        while ancestor > 1 and ancestor != os.getpid():
            ancestor = parents.get(ancestor, 0)
        if ancestor == os.getpid():
            with suppress(OSError):
                command = Path(f"/proc/{pid}/cmdline").read_bytes()
                if b"--type=renderer" in command:
                    found.append(command)
    return found


async def _open(environment: LinuxHeadedEnvironment, headless: bool) -> None:
    browser = await environment.launch_browser("chromium", headless=headless)
    try:
        context = await environment.create_context(browser)
        await (await context.new_page()).set_content("<p>check</p>")
        renderers = _renderers()
        if not renderers:
            raise RuntimeError("no renderer process was found")
        if any(b"--no-sandbox" in command for command in renderers):
            raise RuntimeError("Chromium is running without its sandbox")
    finally:
        await environment.close_browser(browser)


async def check_browsers() -> bool:
    """Both modes are tried: they are two different programs."""
    require_sandbox()
    environment = LinuxHeadedEnvironment()
    passed = True
    try:
        for mode, headless in (("headless", True), ("headed", False)):
            try:
                await _open(environment, headless)
            except Exception as error:  # noqa: BLE001
                reason = " ".join(str(error).split())[:_REASON_CHARACTERS]
                print(f"FAILED: {mode}: {reason or type(error).__name__}", flush=True)
                passed = False
            else:
                print(f"ok: {mode} Chromium opens, sandboxed", flush=True)
    finally:
        await environment.stop()
    return passed


def check_secrets(environment: Mapping[str, str]) -> bool:
    """False if the worker would not start with its secrets folder. A value's file
    that this account cannot read is only a warning: its jobs fail, not the worker.
    """
    try:
        folder = load_secret_folder(environment)
    except SecretFolderError as error:
        print(f"FAILED: {error}", flush=True)
        return False
    if folder is None:
        return True
    for warning in folder.warnings():
        print(f"WARNING: {warning}", flush=True)
    path = Path(environment[SECRETS_DIR_ENV].strip())
    for name in folder.names:
        rule = folder.rule(name)
        if rule is not None and not os.access(path / rule.file, os.R_OK):
            print(f"WARNING: secret {name}: this account cannot read it", flush=True)
    print(f"ok: the secrets folder loads ({len(folder.names)} secrets)", flush=True)
    return True


def check_blocked(port: int) -> bool:
    """True if nothing listening on this machine's loopback can be reached.

    The caller listens on ``port`` there. A refusal by the listener's machine
    counts as reached: the packet got through.
    """
    passed = True
    # 0.0.0.0 and :: also mean this machine.
    for host in ("127.0.0.1", "0.0.0.0", "::1", "::"):
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        try:
            with socket.socket(family) as connection:
                connection.settimeout(_CONNECT_SECONDS)
                connection.connect((host, port))
        except (PermissionError, TimeoutError):
            print(f"ok: {host} is blocked", flush=True)
        except OSError as error:
            no_ipv6 = family == socket.AF_INET6 and error.errno in (
                errno.EAFNOSUPPORT,
                errno.EADDRNOTAVAIL,
                errno.ENETUNREACH,
            )
            if no_ipv6:
                print(f"ok: {host} does not exist here", flush=True)
            else:
                print(f"FAILED: {host} was not blocked: {error}", flush=True)
                passed = False
        else:
            print(f"FAILED: {host} was reached", flush=True)
            passed = False
    return passed


def _metadata_addresses() -> list[str]:
    """The single addresses the unit denies, and one that ``link-local`` covers."""
    addresses = ["169.254.169.254"]
    for line in _UNIT.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key == "IPAddressDeny":
            for word in value.split():
                with suppress(ValueError):  # a name, such as link-local
                    addresses.append(str(ipaddress.ip_address(word)))
    return addresses


def _send(host: str) -> OSError | None:
    """The error of sending a datagram there; none if the kernel sent it.

    A connection that fails shows nothing where nothing answers. A datagram does:
    the kernel refuses to send it if it is filtered.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as sender:
            sender.sendto(b"", (host, _DISCARD_PORT))
    except OSError as error:
        return error
    return None


def _report_blocked(name: str, error: OSError | None, but: str = "") -> bool:
    """Say whether ``_send`` was stopped by the filter. False if it got through.

    ``but`` names what is open all the same.
    """
    # The route is looked up before the filter.
    no_route = (
        errno.EACCES,  # a "prohibit" route, or a broadcast address
        errno.EINVAL,  # a "blackhole" route
        errno.EAFNOSUPPORT,
        errno.EADDRNOTAVAIL,
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
    )
    if error is not None and error.errno == errno.EPERM:
        print(f"ok: {name} is blocked{but}", flush=True)
        return True
    if error is not None and error.errno in no_route:
        print(f"not tried: {name} cannot be routed to here", flush=True)
        return True
    reason = f": {error}" if error else ""
    print(f"FAILED: {name} was not blocked{reason}", flush=True)
    return False


def check_metadata_blocked() -> bool:
    """True if no cloud metadata address can be sent to."""
    results = [_report_blocked(host, _send(host)) for host in _metadata_addresses()]
    return all(results)


def address_lists(path: Path) -> tuple[list[_Network], list[_Network]]:
    """The networks a drop-in denies and allows, as systemd reads them.

    Raises ValueError for a value that is no address, which systemd only logs.
    """
    lists: dict[str, list[_Network]] = {"IPAddressDeny": [], "IPAddressAllow": []}
    section = ""
    text = path.read_text(encoding="utf-8").replace("\\\n", " ")
    for line in map(str.strip, text.splitlines()):
        if line.startswith("["):
            section = line
        key, _, value = line.partition("=")
        networks = lists.get(key.strip())
        if section != "[Service]" or networks is None:
            continue
        if not value.strip():
            networks.clear()  # an empty value empties the list
        for word in value.split():
            for address in _NAMED_NETWORKS.get(word, (word,)):
                networks.append(ipaddress.ip_network(address, strict=False))
    return lists["IPAddressDeny"], lists["IPAddressAllow"]


def _without(network: _Network, other: _Network) -> list[_Network]:
    """What is left of ``network`` when ``other`` is taken out."""
    if isinstance(network, ipaddress.IPv4Network):
        if not isinstance(other, ipaddress.IPv4Network) or not network.overlaps(other):
            return [network]
        return [] if network.subnet_of(other) else [*network.address_exclude(other)]
    if not isinstance(other, ipaddress.IPv6Network) or not network.overlaps(other):
        return [network]
    return [] if network.subnet_of(other) else [*network.address_exclude(other)]


def _outside(network: _Network, allowed: list[_Network]) -> _Address | None:
    """An address in ``network`` that is on no allow list, if there is one."""
    left = [network]
    for other in allowed:
        left = [rest for part in left for rest in _without(part, other)]
    if not left:
        return None
    largest = min(left, key=lambda part: part.prefixlen)
    # From the middle: the first and last can be a local network's own or broadcast.
    count = largest.num_addresses
    return largest[count // 2 + 1 if count > 2 else 0]


def _opened(network: _Network, allowed: list[_Network]) -> list[_Network]:
    """The parts of ``network`` that are allowed all the same."""
    # Of two networks that overlap, one holds the other.
    parts = {
        max(network, other, key=lambda part: part.prefixlen)
        for other in allowed
        if _without(network, other) != [network]
    }
    return sorted(parts, key=lambda part: int(part.network_address))


def _warn_opened(network: _Network, allowed: list[_Network]) -> list[_Network]:
    """Warn of every allowed range in ``network`` that is more than one address."""
    opened = _opened(network, allowed)
    for part in opened:
        if part.num_addresses > 1:
            print(
                f"WARNING: IPAddressAllow= opens {part} inside {network}, to job pages"
                " too. Allow single addresses only",
                flush=True,
            )
    return opened


def check_lists(effective: Path, private: Path | None) -> bool:
    """True if the service still denies all that its unit and ``private`` deny.

    A drop-in can clear a list, or allow what is denied. An allowed address that is
    denied too is the operator's choice (a proxy on this machine, for example), but
    never a cloud metadata address.
    """
    denied, allowed = address_lists(effective)
    passed = True
    for path in (_UNIT, private):
        if path is None:
            continue
        try:
            wanted, _ = address_lists(path)
        except (OSError, ValueError):
            continue  # check_private_blocked reports it
        for network in wanted:
            # systemd leaves out a network that another one on the list covers.
            if _outside(network, denied) is not None:
                print(
                    f"FAILED: {network}, which {path.name} denies, is not on the"
                    " service's list. An empty IPAddressDeny= in a drop-in clears the"
                    " list",
                    flush=True,
                )
                passed = False
            elif path == _UNIT:  # the others: check_private_blocked
                _warn_opened(network, allowed)
    for text in _metadata_addresses():
        address = ipaddress.ip_address(text)
        for network in allowed:
            if address in network:
                print(
                    f"FAILED: IPAddressAllow= opens the cloud metadata address"
                    f" {address} ({network} is allowed). Allow the single addresses"
                    " that the worker needs, not the whole network",
                    flush=True,
                )
                passed = False
    return passed


def check_private_blocked(path: Path, effective: Path) -> bool:
    """True if every network the drop-in denies is out of reach.

    One address is tried in each, chosen outside what the service allows.
    """
    try:
        denied, _ = address_lists(path)
        _, allowed = address_lists(effective)
    except (OSError, ValueError) as error:
        print(f"FAILED: the private networks file: {error}", flush=True)
        return False
    if not denied:
        print(
            "FAILED: the private networks file denies nothing. To turn it off, delete it",
            flush=True,
        )
        return False
    passed = True
    for network in denied:
        address = _outside(network, allowed)
        if address is None:
            print(
                f"WARNING: private network {network} is NOT blocked: IPAddressAllow="
                " lets all of it through",
                flush=True,
            )
            continue
        opened = ", ".join(map(str, _warn_opened(network, allowed)))
        passed = (
            _report_blocked(
                f"private network {network} (tried {address})",
                _send(str(address)),
                f", except {opened} (IPAddressAllow=)" if opened else "",
            )
            and passed
        )
    return passed


def warn_cut_off(path: Path, effective: Path, config: Path | None) -> None:
    """Name the DNS servers and the API's addresses that the drop-in blocks.

    A warning only: this looks from outside the service, which may use a proxy.
    """
    try:
        denied, _ = address_lists(path)
        _, allowed = address_lists(effective)
    except (OSError, ValueError):
        return  # check_private_blocked has reported it

    def warn(what: str, text: str, effect: str) -> None:
        address = ipaddress.ip_address(text)
        if any(address in network for network in denied) and not any(
            address in network for network in allowed
        ):
            print(
                f"WARNING: {what} has the blocked address {address}, so {effect}."
                f" To let the worker, and job pages, reach it: IPAddressAllow={address}",
                flush=True,
            )

    with suppress(OSError):
        for line in _RESOLV_CONF.read_text(encoding="utf-8").splitlines():
            words = line.split()
            if words[:1] == ["nameserver"] and len(words) > 1:
                with suppress(ValueError):
                    warn(
                        "a DNS server",
                        words[1],
                        "the worker cannot look up names there",
                    )
    if config is None:
        return
    host = urlsplit(load_config(config).endpoint).hostname or ""
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        print(f"not compared: {host} (the API) does not resolve here", flush=True)
        return
    for address in sorted({str(entry[4][0]) for entry in found}):
        warn(f"{host} (the API)", address, "the worker cannot connect to it")


def check_config(path: Path) -> bool:
    """Names the fields that are wrong and never their values: one is a credential."""
    try:
        load_config(path)
    except ConfigError as error:
        for field, kind in error.problems:
            print(f"FAILED: worker.json: {field} ({kind})", flush=True)
        return False
    except ValueError:
        print("FAILED: worker.json: not a readable JSON file", flush=True)
        return False
    print("ok: worker.json loads", flush=True)
    return True


def main(arguments: list[str]) -> int:
    if arguments[:1] == ["--config"]:
        return 0 if check_config(Path(arguments[1])) else 1
    if arguments[:1] == ["--blocked"]:
        results = [check_blocked(int(arguments[1])), check_metadata_blocked()]
        return 0 if all(results) else 1
    if arguments[:1] == ["--lists"]:
        private = Path(arguments[2]) if len(arguments) > 2 else None
        return 0 if check_lists(Path(arguments[1]), private) else 1
    if arguments[:1] == ["--private"]:
        paths = Path(arguments[1]), Path(arguments[2])
        results = [check_private_blocked(*paths), check_metadata_blocked()]
        return 0 if all(results) else 1
    if arguments[:1] == ["--cut-off"]:
        config = Path(arguments[3]) if len(arguments) > 3 else None
        warn_cut_off(Path(arguments[1]), Path(arguments[2]), config)
        return 0
    results = [check_secrets(os.environ), asyncio.run(check_browsers())]
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
