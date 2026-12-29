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
        (
            OSError(errno.ENETUNREACH, "no"),
            True,
            "not tried: {} cannot be routed to here",
        ),
        (
            OSError(errno.EINVAL, "blackhole"),
            True,
            "not tried: {} cannot be routed to here",
        ),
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
    assert re.search(
        rf"ghcr\.io/astral-sh/uv:{re.escape(version)}(@sha256:[0-9a-f]{{64}})? ", dockerfile
    )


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
    assert until_stop.index("the restart after a kill") < until_stop.index(
        "reconnecting"
    )


def test_native_check_waits_long_enough_for_the_restart_after_a_kill() -> None:
    """systemd waits RestartSec, and the new start may then take TimeoutStartSec."""
    settings = _settings()
    longest = int(settings["RestartSec"][0]) + int(settings["TimeoutStartSec"][0])
    wait = re.search(
        r'^wait_for (\d+) "the restart after a kill"',
        _read("check_native.sh"),
        re.MULTILINE,
    )
    assert wait
    assert int(wait.group(1)) >= longest + 10


def test_native_check_removes_a_drop_in_that_would_hide_the_next_one() -> None:
    """smoke.conf sorts after reach.conf, and sets ExecStart= too."""
    script = _read("check_native.sh")
    last = None
    state: list[str] = []
    for line in script.splitlines():
        if re.match(r"\s*smoke_drop_in ", line):
            last = "smoke.conf"
        elif re.match(r'\s*rm -f "\$DROP_IN/smoke.conf"', line):
            last = None
        elif re.match(r"try_private$", line):
            state.append(last or "clean")

    assert state == ["clean", "clean"]


PRIVATE_NETWORKS = {
    ipaddress.ip_network(address)
    for address in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "192.0.0.0/24",
        "198.18.0.0/15",
        "fc00::/7",
    )
}


def test_private_networks_file_denies_the_private_ranges_and_allows_nothing() -> None:
    denied, allowed = _check_module().address_lists(NATIVE / "private-networks.conf")

    assert set(denied) == PRIVATE_NETWORKS
    assert allowed == []
    lines = _read("private-networks.conf").splitlines()
    settings = [line for line in lines if line and not line.startswith("#")]
    assert settings[0] == "[Service]"
    # An empty value would clear the unit's own list, the metadata addresses included.
    assert all(re.match(r"IPAddressDeny=\S", line) for line in settings[1:])


def test_a_release_holds_the_private_networks_file_but_never_installs_it() -> None:
    script = _read("install.sh")

    assert "    workers/linux/private-networks.conf\n" in script
    # The operator's copy is only ever read: no command may write, move or delete it.
    commands = re.findall(
        r"^\s*(?:rm|mv|cp|ln|install|sed|tee|chmod|chown)\b.*PRIVATE_NETWORKS.*",
        script,
        re.MULTILINE,
    )
    assert [line.strip() for line in commands] == [
        'install -m 644 "$PRIVATE_NETWORKS" "$file" || return 1'
    ]
    assert not re.search(r">\s*\"?\$PRIVATE_NETWORKS", script)
    assert "$UNIT.d" not in _function("do_uninstall").split("echo ")[0]


def test_installer_checks_private_networks_before_it_switches_release() -> None:
    assert "check_private_networks" in _function("verify_release")


def test_installer_does_not_ask_an_older_release_for_the_private_check() -> None:
    """Its check.py would take the unknown option for a browser check, and pass."""
    body = _function("check_private_networks")

    guard = body.index('[ ! -e "$release/workers/linux/private-networks.conf" ]')
    assert guard < body.index("run_check")


def _sender(answers: dict[str, OSError | None], tried: list[str]) -> type:
    """A socket whose sends to the networks given fail as said."""

    class Sender:
        def __init__(self, *_: object) -> None: ...

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_: object) -> None: ...

        def sendto(self, _: bytes, address: tuple[str, int]) -> None:
            tried.append(address[0])
            for network, error in answers.items():
                ip, net = (
                    ipaddress.ip_address(address[0]),
                    ipaddress.ip_network(network),
                )
                if ip in net and error:
                    raise error

    return Sender


BLOCKED = PermissionError(errno.EPERM, "not permitted")
ALL_BLOCKED: dict[str, OSError | None] = {"0.0.0.0/0": BLOCKED, "::/0": BLOCKED}


def _private_file(folder: Path, extra: str = "") -> Path:
    path = folder / "private-networks.conf"
    path.write_text(_read("private-networks.conf") + extra, encoding="utf-8")
    return path


def test_private_check_tries_an_address_of_each_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    tried: list[str] = []
    check = _check_module()
    monkeypatch.setattr(socket, "socket", _sender(ALL_BLOCKED, tried))
    # The middle of what is left of 10.0.0.0/8, so the first guess is on the list.
    path = _private_file(tmp_path, "IPAddressAllow=10.128.0.1 10.0.0.5/32\n")

    assert check.check_private_blocked(path, path) is True

    addresses = [ipaddress.ip_address(address) for address in tried]
    for network in PRIVATE_NETWORKS:
        assert any(address in network for address in addresses), network
    assert "10.128.0.1" not in tried
    output = capsys.readouterr().out
    assert "ok: private network 10.0.0.0/8 (tried 10." in output
    assert "ok: private network fc00::/7 (tried fd" in output


@pytest.mark.parametrize(
    ("answer", "passes", "said"),
    [
        (
            None,
            False,
            "FAILED: private network 10.0.0.0/8 (tried 10.128.0.1) was not blocked",
        ),
        (OSError(errno.EIO, "odd"), False, "FAILED: private network 10.0.0.0/8"),
        (
            OSError(errno.ENETUNREACH, "no"),
            True,
            "not tried: private network 10.0.0.0/8",
        ),
        # A broadcast address or a "prohibit" route, not systemd's block.
        (
            PermissionError(errno.EACCES, "no"),
            True,
            "not tried: private network 10.0.0.0/8",
        ),
    ],
)
def test_private_check_reports_what_is_not_blocked(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    answer: OSError | None,
    passes: bool,
    said: str,
) -> None:
    check = _check_module()
    answers = {"10.0.0.0/8": answer, "128.0.0.0/1": BLOCKED, "::/0": BLOCKED}
    answers |= {"100.64.0.0/10": BLOCKED}
    monkeypatch.setattr(socket, "socket", _sender(answers, []))
    path = _private_file(tmp_path)

    assert check.check_private_blocked(path, path) is passes
    assert said in capsys.readouterr().out


def test_private_check_says_when_a_whole_network_is_allowed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    check = _check_module()
    monkeypatch.setattr(socket, "socket", _sender(ALL_BLOCKED, []))
    path = _private_file(tmp_path, "IPAddressAllow=192.168.0.0/16\n")

    assert check.check_private_blocked(path, path) is True
    output = capsys.readouterr().out
    assert "WARNING: private network 192.168.0.0/16 is NOT blocked" in output


def test_private_check_names_what_is_allowed_inside_a_denied_network(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    check = _check_module()
    monkeypatch.setattr(socket, "socket", _sender(ALL_BLOCKED, []))
    path = _private_file(tmp_path)
    effective = tmp_path / "effective.conf"
    # The last holds a denied network, and more. It is not inside 10.0.0.0/8.
    effective.write_text(
        "[Service]\nIPAddressAllow=10.9.0.5 10.0.0.0/16 192.0.0.0/23\n",
        encoding="utf-8",
    )

    assert check.check_private_blocked(path, effective) is True

    lines = capsys.readouterr().out.splitlines()
    assert (
        "ok: private network 10.0.0.0/8 (tried 10.192.0.1) is blocked, except"
        " 10.0.0.0/16, 10.9.0.5/32 (IPAddressAllow=)"
    ) in lines
    warnings = [line for line in lines if line.startswith("WARNING")]
    assert len(warnings) == 2
    assert "opens 10.0.0.0/16 inside 10.0.0.0/8, to job pages too" in warnings[0]
    assert "private network 192.0.0.0/24 is NOT blocked" in warnings[1]
    assert "ok: private network 172.16.0.0/12 (tried 172.24.0.1) is blocked" in lines


UNIT_LISTS = (
    "IPAddressDeny=localhost link-local fd00:ec2::254 fd00:ec2::23 fd20:ce::254"
    " fd00:c1::a9fe:a9fe 100.100.100.200\nIPAddressAllow=127.0.0.53/32\n"
)


@pytest.mark.parametrize(
    ("lists", "passes", "said"),
    [
        (UNIT_LISTS, True, []),
        # systemd need not name a network that another one covers, or in one piece.
        ("IPAddressDeny=0.0.0.0/1 128.0.0.0/1 ::/0\n", True, []),
        (
            "IPAddressDeny=\n",
            False,
            ["FAILED: 127.0.0.0/8, which browserfleet-worker.service denies, is not"]
            + ["FAILED: 169.254.0.0/16, which", "FAILED: 100.100.100.200/32, which"],
        ),
        # A proxy on this machine: the guide's own example.
        (UNIT_LISTS + "IPAddressAllow=127.0.0.1\n", True, []),
        (
            UNIT_LISTS + "IPAddressAllow=localhost\n",
            True,
            ["WARNING: IPAddressAllow= opens 127.0.0.0/8 inside 127.0.0.0/8"],
        ),
        (
            UNIT_LISTS + "IPAddressAllow=100.64.0.0/10\n",
            False,
            [
                "FAILED: IPAddressAllow= opens the cloud metadata address 100.100.100.200",
                "Allow the single addresses that the worker needs",
            ],
        ),
        (
            UNIT_LISTS + "IPAddressAllow=link-local\n",
            False,
            [
                "FAILED: IPAddressAllow= opens the cloud metadata address 169.254.169.254"
            ],
        ),
    ],
)
def test_lists_check_without_the_private_file(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    lists: str,
    passes: bool,
    said: list[str],
) -> None:
    path = tmp_path / "lists.conf"
    path.write_text(f"[Service]\n{lists}", encoding="utf-8")

    assert _check_module().main(["--lists", str(path)]) == (0 if passes else 1)

    output = capsys.readouterr().out
    for text in said:
        assert text in output
    assert said or not output


def test_lists_check_misses_a_private_network_that_was_cleared(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = tmp_path / "lists.conf"
    path.write_text(
        f"[Service]\n{UNIT_LISTS}IPAddressDeny=10.0.0.0/9 172.16.0.0/12"
        " 192.168.0.0/16 100.64.0.0/10 192.0.0.0/24 198.18.0.0/15 fc00::/7\n",
        encoding="utf-8",
    )

    assert _check_module().check_lists(path, _private_file(tmp_path)) is False

    [line] = capsys.readouterr().out.splitlines()
    assert "FAILED: 10.0.0.0/8, which private-networks.conf denies, is not" in line


@pytest.mark.parametrize(
    ("content", "said"),
    [
        # systemd logs a value it cannot read, and goes on without it.
        (
            "[Service]\nIPAddressDeny=10.0.0.0/8\nIPAddressAllow=api.internal\n",
            "api.internal",
        ),
        ("[Service]\nIPAddressDeny=10.0.0.0/33\n", "10.0.0.0/33"),
        ("[Service]\n#IPAddressDeny=10.0.0.0/8\n", "denies nothing"),
        ("IPAddressDeny=10.0.0.0/8\n", "denies nothing"),
        ("[Service]\nIPAddressDeny=10.0.0.0/8\nIPAddressDeny=\n", "denies nothing"),
    ],
)
def test_private_check_refuses_a_file_that_does_not_do_what_it_says(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, content: str, said: str
) -> None:
    path = tmp_path / "private-networks.conf"
    path.write_text(content, encoding="utf-8")

    assert _check_module().check_private_blocked(path, path) is False
    assert said in capsys.readouterr().out


def test_address_lists_read_what_systemd_reads(tmp_path: Path) -> None:
    path = tmp_path / "lists.conf"
    path.write_text(
        "[Service]\nIPAddressDeny = 10.1.2.3/8 \\\n  link-local\n; note\n"
        "IPAddressAllow=10.9.9.9\nIPAddressAllow=\nIPAddressAllow=10.0.0.5\n",
        encoding="utf-8",
    )

    denied, allowed = _check_module().address_lists(path)

    assert [str(network) for network in denied] == [
        "10.0.0.0/8",
        "169.254.0.0/16",
        "fe80::/64",
    ]
    assert [str(network) for network in allowed] == ["10.0.0.5/32"]


def test_private_check_also_tries_the_metadata_addresses(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """An allowed network that holds one opens it, whatever the unit denies."""
    check = _check_module()
    # The first match decides nothing here: 100.64.0.0/10 simply gets through.
    answers: dict[str, OSError | None] = {
        "0.0.0.0/2": BLOCKED,
        "128.0.0.0/1": BLOCKED,
        "::/0": BLOCKED,
    }
    monkeypatch.setattr(socket, "socket", _sender(answers, []))
    path = _private_file(tmp_path, "IPAddressAllow=100.64.0.0/10\n")

    assert check.main(["--private", str(path), str(path)]) == 1
    assert "FAILED: 100.100.100.200 was not blocked" in capsys.readouterr().out


def _cut_off(
    monkeypatch: pytest.MonkeyPatch, folder: Path, address: str, extra: str = ""
) -> int:
    def resolve(host: str, *_: object, **__: object) -> list[object]:
        assert host == "control.example"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]

    check = _check_module()
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    resolv = folder / "resolv.conf"
    resolv.write_text(
        "# note\nnameserver 127.0.0.53\nnameserver 10.0.0.2\nnameserver 9.9.9.9\n"
        "nameserver fe80::1%eth0\nsearch example\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(check, "_RESOLV_CONF", resolv)
    config = folder / "worker.json"
    config.write_text(json.dumps(_worker_json()), encoding="utf-8")
    path = str(_private_file(folder, extra))
    return check.main(["--cut-off", path, path, str(config)])


def test_cut_off_names_the_blocked_dns_server_and_api(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert _cut_off(monkeypatch, tmp_path, "192.168.1.9") == 0

    output = capsys.readouterr().out
    assert output.count("WARNING") == 2
    assert "IPAddressAllow=10.0.0.2" in output
    assert "IPAddressAllow=192.168.1.9" in output
    assert SECRET not in output


def test_cut_off_is_silent_when_what_is_needed_is_open(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    extra = "IPAddressAllow=10.0.0.2\n"

    assert _cut_off(monkeypatch, tmp_path, "203.0.113.9", extra) == 0
    assert capsys.readouterr().out == ""


def test_cut_off_goes_on_when_the_apis_name_does_not_resolve(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    def fail(*_: object, **__: object) -> list[object]:
        raise socket.gaierror(-2, "unknown")

    check = _check_module()
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    monkeypatch.setattr(check, "_RESOLV_CONF", tmp_path / "missing")
    config = tmp_path / "worker.json"
    config.write_text(json.dumps(_worker_json()), encoding="utf-8")

    path = str(_private_file(tmp_path))
    assert check.main(["--cut-off", path, path, str(config)]) == 0
    assert "control.example" in capsys.readouterr().out


def test_native_check_shows_private_addresses_open_before_the_file_blocks_them() -> (
    None
):
    script = _read("check_native.sh")
    control = script.index('reached "$REFUSED4" "$REFUSED6" "$ALLOWED4" "$ALLOWED6"')

    assert control < script.index('"$DROP_IN/private-networks.conf"\n')
    # Kept through update, rollback and uninstall.
    assert script.index("== rollback") < script.rindex("private_file_kept")
    assert script.index("--uninstall\n") < script.rindex("private_file_kept")


MOUNT_UNIT = "run-browserfleet-tmp.mount"
TMP_FOLDER = "/run/browserfleet/tmp"


def test_the_mount_unit_is_a_memory_file_system_of_a_fixed_size() -> None:
    lines = _read(MOUNT_UNIT).splitlines()

    assert "Type=tmpfs" in lines
    assert f"Where={TMP_FOLDER}" in lines
    assert "Options=mode=1777,size=512M,nosuid,nodev" in lines
    # systemd takes the name of a mount unit from where it mounts.
    assert MOUNT_UNIT == TMP_FOLDER.strip("/").replace("/", "-") + ".mount"
    # Other users of the machine must not get to the jobs' files.
    assert "DirectoryMode=0700" in lines
    assert "StopWhenUnneeded=yes" in lines
    assert "StartLimitIntervalSec=0" in lines


def test_the_unit_uses_the_mount_as_both_temporary_folders() -> None:
    unit = _read("browserfleet-worker.service")

    assert f"RequiresMountsFor={TMP_FOLDER}\n" in unit.split("[Service]")[0]
    assert _settings()["BindPaths"] == [f"{TMP_FOLDER}:/tmp {TMP_FOLDER}:/var/tmp"]


def test_the_unit_empties_tmp_before_it_makes_the_display_folder() -> None:
    before = _settings()["ExecStartPre"]

    # As the service's user, and never a reason not to start.
    assert before[0] == "-/usr/bin/find /tmp/ -mindepth 1 -user browserfleet -delete"
    assert before[1].endswith("/tmp/.X11-unix")


def test_the_installer_ships_the_mount_unit_and_uninstall_removes_it() -> None:
    assert f"    workers/linux/{MOUNT_UNIT}\n" in _read("install.sh")
    uninstall = _function("do_uninstall")
    assert 'systemctl stop "$MOUNT"' in uninstall
    assert '"${UNIT%/*}/$MOUNT"' in uninstall


def test_unit_and_installer_name_the_same_secrets_folder() -> None:
    folder = "/etc/browserfleet/secrets"

    assert f"BROWSERFLEET_SECRETS_DIR={folder}" in _settings()["Environment"]
    assert f"\nSECRETS={folder}\n" in _read("install.sh")


def test_release_check_loads_the_secrets_folder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    check = _check_module()
    environment = {"BROWSERFLEET_SECRETS_DIR": str(tmp_path)}
    (tmp_path / "secrets.json").write_text(
        json.dumps(
            {
                "version": 1,
                "secrets": {
                    "portal": {
                        "file": "portal",
                        "workflows": ["demo_extraction"],
                        "origins": ["https://example.com"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    assert check.check_secrets({}) is True
    assert capsys.readouterr().out == ""
    # A value that is missing fails its jobs, not the worker.
    assert check.check_secrets(environment) is True
    output = capsys.readouterr().out
    assert "WARNING: secret portal: this account cannot read it" in output
    assert "ok: the secrets folder loads (1 secrets)" in output
    (tmp_path / "secrets.json").write_text(SECRET, encoding="utf-8")
    assert check.check_secrets(environment) is False
    output = capsys.readouterr().out
    assert output.startswith("FAILED: ") and SECRET not in output
