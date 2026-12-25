"""The files that install a worker directly on Linux, checked as text.

Whether they work is checked on Ubuntu by ``workers/linux/check_native.sh``. These
keep the settings that must not be lost, and run on every system.
"""

from __future__ import annotations

import errno
import importlib.util
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Self

import pytest

ROOT = Path(__file__).resolve().parents[3]
NATIVE = ROOT / "workers" / "linux"
AGENT = ROOT / "workers" / "agent"
SECRET = "marker-credential-that-must-not-be-printed"


def _read(name: str) -> str:
    return (NATIVE / name).read_text(encoding="utf-8")


def _settings() -> dict[str, list[str]]:
    """The unit's [Service] settings; a key may be given more than once."""
    found: dict[str, list[str]] = {}
    section = ""
    for line in _read("browserfleet-worker.service").splitlines():
        if line.startswith("["):
            section = line
        elif section == "[Service]" and line and not line.startswith("#"):
            key, _, value = line.partition("=")
            found.setdefault(key, []).append(value)
    return found


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("User", "browserfleet"),
        ("TasksMax", "512"),
        ("MemoryMax", "2G"),
        ("MemorySwapMax", "0"),
        ("CPUQuota", "200%"),
        ("OOMPolicy", "continue"),
        ("KillMode", "mixed"),
        ("TimeoutStopSec", "15"),
        ("Type", "notify"),
        ("TimeoutStartSec", "120"),
        ("Restart", "on-failure"),
        ("RestartSec", "10"),
        ("LoadCredential", "worker.json:/etc/browserfleet/worker.json"),
        ("NoNewPrivileges", "yes"),
        ("ProtectSystem", "strict"),
        ("ProtectHome", "yes"),
        ("PrivateTmp", "yes"),
        ("PrivateDevices", "yes"),
        ("CapabilityBoundingSet", ""),
        ("RestrictNamespaces", "user pid net"),
        ("IPAddressAllow", "127.0.0.53/32"),
        ("SystemCallErrorNumber", "EPERM"),
        (
            "SystemCallFilter",
            "@system-service @chown @sandbox @pkey chroot mincore",
        ),
    ],
)
def test_unit_setting(key: str, value: str) -> None:
    assert _settings().get(key) == [value]


# What systemd's names stand for: man systemd.resource-control, IPAddressAllow=.
SYSTEMD_NAMES = {
    "localhost": ["127.0.0.0/8", "::1/128"],
    "link-local": ["169.254.0.0/16", "fe80::/64"],
}
Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def _unit_networks(key: str) -> set[Network]:
    return {
        ipaddress.ip_network(address)
        for value in _settings()[key]
        for word in value.split()
        for address in SYSTEMD_NAMES.get(word, [word])
    }


def _windows_networks() -> set[Network]:
    """The addresses that the Windows installer blocks on every port."""
    script = (ROOT / "workers/windows/install.ps1").read_text(encoding="utf-8")
    found = re.search(
        r"^\$BlockedAddresses = @\(\n(.*?)^\)", script, re.MULTILINE | re.DOTALL
    )
    assert found
    lines = [
        line for line in found[1].splitlines() if not line.lstrip().startswith("#")
    ]
    return {
        ipaddress.ip_network(address)
        for address in re.findall(r"'([^']+)'", "\n".join(lines))
    }


def test_unit_denies_the_metadata_addresses_that_the_windows_installer_blocks() -> None:
    loopback = {ipaddress.ip_network(name) for name in SYSTEMD_NAMES["localhost"]}
    windows = _windows_networks()
    # Windows names the whole block set aside for link-local, systemd the part in use.
    windows.remove(ipaddress.ip_network("fe80::/10"))
    windows.add(ipaddress.ip_network("fe80::/64"))

    denied = _unit_networks("IPAddressDeny")

    assert loopback <= denied  # which Windows does not block
    assert denied - loopback == windows


def test_unit_allows_no_metadata_address() -> None:
    """systemd lets an address on both lists through."""
    for allowed in _unit_networks("IPAddressAllow"):
        for blocked in _windows_networks():
            assert not allowed.overlaps(blocked), (allowed, blocked)


def test_unit_leaves_azures_dns_server_open() -> None:
    azure = ipaddress.ip_network("168.63.129.16")

    assert not any(azure.overlaps(net) for net in _unit_networks("IPAddressDeny"))


def _check_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("native_check", NATIVE / "check.py")
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("error", "passes", "said"),
    [
        (PermissionError(errno.EPERM, "not permitted"), True, "ok: {} is blocked"),
        (OSError(errno.ENETUNREACH, "no"), True, "not tried: {} cannot be routed to here"),
        (OSError(errno.EINVAL, "blackhole"), True, "not tried: {} cannot be routed to here"),
        (OSError(errno.EIO, "odd"), False, "FAILED: {} was not blocked: "),
        (None, False, "FAILED: {} was not blocked"),
    ],
)
def test_release_check_tries_every_metadata_address(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: OSError | None,
    passes: bool,
    said: str,
) -> None:
    tried: list[str] = []

    class Sender:
        def __init__(self, *_: object) -> None: ...

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_: object) -> None: ...

        def sendto(self, _: bytes, address: tuple[str, int]) -> None:
            tried.append(address[0])
            if error:
                raise error

    check = _check_module()
    monkeypatch.setattr(socket, "socket", Sender)

    assert check.check_metadata_blocked() is passes

    singles = {
        str(net.network_address)
        for net in _windows_networks()
        if net.prefixlen == net.max_prefixlen
    }
    assert set(tried) == {"169.254.169.254", *singles}
    output = capsys.readouterr().out
    for address in tried:
        assert said.format(address) in output


def test_unit_turns_the_sandbox_on_and_keeps_proc_whole() -> None:
    settings = _settings()

    assert "BROWSERFLEET_CHROMIUM_SANDBOX=1" in settings["Environment"]
    assert (
        "PLAYWRIGHT_BROWSERS_PATH=/opt/browserfleet/browsers"
        in (settings["Environment"])
    )
    # Hiding /proc/stat and /proc/meminfo would silently stop usage reporting.
    assert "ProcSubset" not in settings
    assert settings["ExecStart"][0].endswith("--config %d/worker.json")


def test_unit_limits_how_often_a_failing_worker_is_restarted() -> None:
    unit = _read("browserfleet-worker.service")
    head = unit.split("[Service]")[0]

    assert "StartLimitIntervalSec=300" in head
    assert "StartLimitBurst=5" in head


def test_profile_lifts_one_restriction_for_the_two_browsers_only() -> None:
    lines = [
        line.strip()
        for line in _read("apparmor-profile").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    assert lines == [
        "abi <abi/4.0>,",
        "include <tunables/global>",
        (
            "profile browserfleet-chromium /opt/browserfleet/browsers/"
            "{chromium-*/chrome-linux64/chrome,"
            "chromium_headless_shell-*/chrome-headless-shell-linux64/"
            "chrome-headless-shell} flags=(unconfined) {"
        ),
        "userns,",
        "}",
    ]


@pytest.mark.parametrize(
    "name", ["browserfleet-worker.service", "apparmor-profile", "install.sh"]
)
def test_nothing_installed_turns_the_sandbox_off(name: str) -> None:
    assert "--no-sandbox" not in _read(name)


def test_installer_stops_at_the_first_failure_and_uses_the_images_uv() -> None:
    script = _read("install.sh")
    dockerfile = (ROOT / "workers/docker/Dockerfile").read_text(encoding="utf-8")

    assert "\nset -euo pipefail\n" in script
    [version] = [
        line.partition("=")[2]
        for line in script.splitlines()
        if line.startswith("UV_VERSION=")
    ]
    assert f"ghcr.io/astral-sh/uv:{version} " in dockerfile


def test_installer_copies_what_the_image_build_is_given() -> None:
    """The image's allow-list is what keeps .env and local files out; so is this."""
    script = _read("install.sh")
    allowed = [
        line[1:].removesuffix("/**")
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.startswith("!")
    ]

    assert allowed
    for path in allowed:
        assert f"    {path}\n" in script, path


def test_native_files_keep_unix_line_endings() -> None:
    attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")

    assert "workers/linux/* text eol=lf" in attributes.splitlines()


def _worker_json(browsers: list[str] | None = None) -> dict[str, object]:
    return {
        "endpoint": "wss://control.example/api/v1/workers/connect",
        "credential": SECRET,
        "worker_id": "00000000-0000-0000-0000-000000000000",
        "worker_name": "native-check",
        "platform": "linux",
        "environment": "linux_headed",
        "worker_version": "0.1.0",
        "capabilities": {
            "browsers": ["chromium"] if browsers is None else browsers,
            "execution_modes": ["headless"],
            "session_modes": ["ephemeral"],
            "max_concurrency": 1,
        },
        "resources": {"cpu_cores": 2, "memory_mb": 2048},
    }


def _run(arguments: list[str], **environment: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", *arguments],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, **environment},
        check=False,
    )


def _installer_config_check(
    folder: Path, config: dict[str, object]
) -> subprocess.CompletedProcess[str]:
    """Run the Python that install.sh's check_config holds."""
    found = re.search(
        r"check_config\(\) \{.*?python3 -I -c '\n(.*?)\n' \"\$CONFIG\"",
        _read("install.sh"),
        re.DOTALL,
    )
    assert found
    path = folder / "worker.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return _run(["-I", "-c", found[1], str(path)])


def test_installer_accepts_a_chromium_only_config(tmp_path: Path) -> None:
    assert _installer_config_check(tmp_path, _worker_json()).returncode == 0


@pytest.mark.parametrize(
    "browsers", [["firefox"], ["webkit"], ["chromium", "firefox"], []]
)
def test_installer_refuses_browsers_it_does_not_install(
    tmp_path: Path, browsers: list[str]
) -> None:
    result = _installer_config_check(tmp_path, _worker_json(browsers))

    assert result.returncode == 1
    assert "capabilities.browsers" in result.stderr
    assert SECRET not in result.stdout + result.stderr


def test_installer_refuses_a_config_without_capabilities(tmp_path: Path) -> None:
    config = _worker_json()
    del config["capabilities"]

    result = _installer_config_check(tmp_path, config)

    assert result.returncode == 1
    assert "capabilities.browsers" in result.stderr
    assert SECRET not in result.stdout + result.stderr


def _check_config_file(
    folder: Path, content: str, package_root: Path = AGENT
) -> subprocess.CompletedProcess[str]:
    path = folder / "worker.json"
    path.write_text(content, encoding="utf-8")
    return _run(
        [str(NATIVE / "check.py"), "--config", str(path)],
        PYTHONPATH=str(package_root),
    )


def test_release_check_loads_the_worker_config(tmp_path: Path) -> None:
    result = _check_config_file(tmp_path, json.dumps(_worker_json()))

    assert result.returncode == 0, result.stderr
    assert "ok: worker.json loads" in result.stdout


@pytest.mark.parametrize(
    ("content", "named"),
    [
        # A missing field's error carries the whole file, credential included.
        (json.dumps({"credential": SECRET}), "endpoint (missing)"),
        (
            json.dumps({**_worker_json(), "credential": "short-secret"}),
            "credential (too_short)",
        ),
        (
            json.dumps({**_worker_json(), "worker_id": SECRET}),
            "worker_id (uuid_parsing)",
        ),
        (f'{{"credential": "{SECRET}"', "not a readable JSON file"),
    ],
)
def test_release_check_refuses_a_bad_config_without_printing_it(
    tmp_path: Path, content: str, named: str
) -> None:
    result = _check_config_file(tmp_path, content)
    output = result.stdout + result.stderr

    assert result.returncode == 1
    assert named in output
    assert SECRET not in output
    assert "short-secret" not in output


def test_release_check_fails_when_the_worker_cannot_be_imported(
    tmp_path: Path,
) -> None:
    shutil.copytree(
        AGENT / "browserfleet_worker",
        tmp_path / "release" / "browserfleet_worker",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    client = tmp_path / "release" / "browserfleet_worker" / "client.py"
    with client.open("a", encoding="utf-8") as file:
        file.write('\nraise ImportError("broken on purpose")\n')

    result = _check_config_file(
        tmp_path, json.dumps(_worker_json()), tmp_path / "release"
    )

    assert result.returncode == 1
    assert "broken on purpose" in result.stderr


def test_installer_checks_the_config_before_it_switches_release() -> None:
    script = _read("install.sh")
    verify = script.split("\nverify_release() {")[1].split("\n}")[0]
    install = script.split("\ndo_install() {")[1].split("\n}")[0]

    assert '--config "$CONFIG"' in verify
    assert install.index('verify_release "$release"') < install.index("switch_to ")


def _function(name: str) -> str:
    return _read("install.sh").split(f"\n{name}() {{")[1].split("\n}")[0]


def test_installer_notes_a_first_install_before_it_changes_anything() -> None:
    install = _function("do_install")

    assert '[ ! -e "$PREFIX/current" ] || first=false' in install
    assert install.index("first=false") < install.index("apt-get")


@pytest.mark.parametrize("name", ["do_check", "do_rollback"])
def test_check_and_rollback_apply_the_installers_config_rule(name: str) -> None:
    body = _function(name)

    assert body.index("check_config") < body.index("verify_release")


def test_installer_takes_only_uv_from_the_callers_path() -> None:
    script = _read("install.sh")

    assert "\nexport PATH=/usr/local/sbin:/usr/local/bin:" in script
    assert 'UV="$(PATH="$CALLER_PATH" command -v uv' in script
    assert re.search(r'^\s+"\$UV" sync ', script, re.MULTILINE)
    assert not re.search(r"^\s+uv ", script, re.MULTILINE)


def test_native_check_does_not_pipe_the_journal_into_a_quiet_grep() -> None:
    """Under pipefail grep -q stops reading, and a match then reads as none."""
    script = _read("check_native.sh")

    assert not re.search(r"(journalctl|since )[^\n]*\|\s*grep -[a-zA-Z]*q", script)


def test_native_check_stops_the_restarted_worker_only_once_it_is_up() -> None:
    after_kill = _read("check_native.sh").split('before="$(property MainPID)"')[1]
    until_stop = after_kill.split('systemctl stop "$SERVICE"')[0]

    assert until_stop.index("$(cursor)") < until_stop.index('kill -9 "$before"')
    assert until_stop.index("the restart after a kill") < until_stop.index("reconnecting")


def test_native_check_waits_long_enough_for_the_restart_after_a_kill() -> None:
    """systemd waits RestartSec, and the new start may then take TimeoutStartSec."""
    settings = _settings()
    longest = int(settings["RestartSec"][0]) + int(settings["TimeoutStartSec"][0])
    wait = re.search(
        r'^wait_for (\d+) "the restart after a kill"', _read("check_native.sh"), re.MULTILINE
    )
    assert wait
    assert int(wait.group(1)) >= longest + 10
