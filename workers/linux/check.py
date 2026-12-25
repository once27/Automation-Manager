"""Check what a natively installed worker needs, without connecting to anything.

check.py                   open Chromium headless and headed, sandboxed
check.py --blocked <port>  this machine's own loopback and the cloud metadata
                           addresses must be out of reach
check.py --config <path>   the worker must accept this worker.json

install.sh runs the first two inside a unit with the service's hardening, and the
last as root, which alone can read the file. It needs the worker package on the import path (PYTHONPATH, or the working directory when the
script is piped to ``python -``).
"""

import asyncio
import errno
import importlib
import ipaddress
import os
import socket
import sys
from contextlib import suppress
from pathlib import Path

from browserfleet_worker.config import ConfigError, load_config
from browserfleet_worker.environments.headed_check import require_sandbox
from browserfleet_worker.environments.linux_headed import LinuxHeadedEnvironment

# Everything the worker imports to run: a release that cannot start fails here,
# though opening a browser needs little of it.
importlib.import_module("browserfleet_worker.main")

_REASON_CHARACTERS = 600  # Playwright's launch errors run to a page
_CONNECT_SECONDS = 3
_UNIT = Path(__file__).with_name("browserfleet-worker.service")
_DISCARD_PORT = 9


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


def check_metadata_blocked() -> bool:
    """True if no cloud metadata address can be sent to.

    Nothing answers there on most machines, so a connection that fails shows
    nothing. A datagram does: the kernel refuses to send it if it is filtered.
    """
    passed = True
    for host in _metadata_addresses():
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as sender:
                sender.sendto(b"", (host, _DISCARD_PORT))
        except PermissionError:
            print(f"ok: {host} is blocked", flush=True)
        except OSError as error:
            # The route is looked up before the filter.
            if error.errno in (
                errno.EINVAL,  # a "blackhole" route
                errno.EAFNOSUPPORT,
                errno.EADDRNOTAVAIL,
                errno.ENETUNREACH,
                errno.EHOSTUNREACH,
            ):
                print(f"not tried: {host} cannot be routed to here", flush=True)
            else:
                print(f"FAILED: {host} was not blocked: {error}", flush=True)
                passed = False
        else:
            print(f"FAILED: {host} was not blocked", flush=True)
            passed = False
    return passed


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
    return 0 if asyncio.run(check_browsers()) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
