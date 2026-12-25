# pyright: reportPrivateUsage=false
"""The protected network of Docker workers, checked as text on every system.

Whether the rules work is shown on Linux by ``workers/docker/check_network.py``, in
CI only. These tests keep what must not be lost from them, and what the script
refuses.
"""

from __future__ import annotations

import importlib.util
import ipaddress
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]
DOCKER = ROOT / "workers" / "docker"
WORKFLOW = ROOT / ".github" / "workflows" / "worker-isolation.yml"


def load_script(name: str) -> Any:
    """A script of ``workers/docker``, which is not a package."""
    spec = importlib.util.spec_from_file_location(
        f"browserfleet_docker_{name}", DOCKER / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


network = load_script("network")


def _rules(text: str = "") -> str:
    return network.rules(network.parse(text))


def _chain(rules: str, name: str) -> list[str]:
    """The lines of one chain, without its braces."""
    match = re.search(
        rf"^    chain {name} {{\n(.*?)^    }}", rules, re.MULTILINE | re.DOTALL
    )
    assert match is not None, name
    return [line.strip() for line in match[1].splitlines()]


def _blocked(rules: str, version: int) -> list[Any]:
    match = re.search(
        rf"set blocked{version} {{.*?elements = {{(.*?)}}", rules, re.DOTALL
    )
    assert match is not None
    return [ipaddress.ip_network(part.strip()) for part in match[1].split(",")]


def _is_blocked(rules: str, address: str) -> bool:
    parsed = ipaddress.ip_address(address)
    return any(parsed in net for net in _blocked(rules, parsed.version))


# ---------------------------------------------------------------- the rules


def test_blocks_what_the_windows_installer_blocks() -> None:
    """One list of metadata addresses for every kind of worker."""
    installer = (ROOT / "workers/windows/install.ps1").read_text(encoding="utf-8")
    lists = re.search(r"\$BlockedAddresses = @\((.*?)\n\)", installer, re.DOTALL)
    azure = re.search(r"\$AzureAddress = '([^']+)'", installer)
    assert lists is not None and azure is not None
    # Quoted values of the lines that are not comments.
    code = "\n".join(
        line for line in lists[1].splitlines() if not line.strip().startswith("#")
    )
    wanted = [ipaddress.ip_network(v) for v in re.findall(r"'([^']+)'", code)]
    wanted.append(ipaddress.ip_network(azure[1]))
    assert len(wanted) >= 8

    rules = _rules()
    for net in wanted:
        assert any(net.subnet_of(b) for b in _blocked(rules, net.version)), net


@pytest.mark.parametrize(
    "address",
    [
        "10.1.2.3",
        "172.16.0.1",
        "172.31.255.255",
        "192.168.1.1",
        "100.64.0.1",
        "100.100.100.200",
        "169.254.169.254",
        "169.254.170.2",
        "168.63.129.16",
        "192.0.0.192",
        "198.19.255.255",
        "0.0.0.0",
        "127.0.0.1",
        "224.0.0.1",
        "255.255.255.255",
        "fd00:ec2::254",
        "fe80::1",
        "::1",
        "::ffff:10.0.0.1",
        "64:ff9b::a9fe:a9fe",
        "2002:a9fe:a9fe::",
    ],
)
def test_an_internal_address_is_in_the_blocked_set(address: str) -> None:
    assert _is_blocked(_rules(), address)


@pytest.mark.parametrize(
    "address",
    ["1.1.1.1", "172.32.0.1", "100.128.0.1", "168.63.129.17", "198.20.0.1", "2600::1"],
)
def test_a_public_address_is_not_in_the_blocked_set(address: str) -> None:
    assert not _is_blocked(_rules(), address)


def test_the_order_of_the_rules() -> None:
    rules = _rules("allow 10.0.0.5 8443\n")

    assert _chain(rules, "forward") == [
        "type filter hook forward priority -10; policy accept;",
        'iifname != "bf-workers" accept',
        "ip daddr 192.0.2.1 tcp dport 1 reject with tcp reset",
        "jump exceptions",
        "ip daddr @blocked4 reject with icmpx type admin-prohibited",
        "ct original ip daddr @blocked4 reject with icmpx type admin-prohibited",
        "ip6 daddr @blocked6 reject with icmpx type admin-prohibited",
    ]
    assert _chain(rules, "input") == [
        "type filter hook input priority -10; policy accept;",
        'iifname != "bf-workers" accept',
        "jump exceptions",
        "reject with icmpx type admin-prohibited",
    ]
    assert _chain(rules, "exceptions") == [
        "ct direction reply accept",
        "udp dport 53 accept",
        "tcp dport 53 accept",
        (
            "meta l4proto tcp ct original ip daddr 10.0.0.5 "
            "ct original proto-dst 8443 accept"
        ),
    ]


def test_a_new_set_replaces_the_old_one_in_one_transaction() -> None:
    lines = _rules().splitlines()

    assert lines[0] == "table inet browserfleet_workers {}"
    assert lines[1] == "delete table inet browserfleet_workers"
    assert lines[2] == "table inet browserfleet_workers {"
    assert "flush" not in _rules()  # it would empty other programs' tables


def test_the_probe_address_is_not_one_that_the_rules_block() -> None:
    address, port = network.CANARY

    assert not _is_blocked(_rules(), address)
    assert port != 53


# ---------------------------------------------------------------- the file


def test_reads_allow_and_deny_lines() -> None:
    settings = network.parse(
        "\ufeff# the API\nallow 10.0.0.5 8443  # by address\n\n"
        "deny 203.0.113.0/24\ndeny 203.0.114.9\nallow 10.0.0.5 8443\n"
    )

    assert settings.allow == (("10.0.0.5", 8443),)
    rules = network.rules(settings)
    assert _is_blocked(rules, "203.0.113.77")
    assert _is_blocked(rules, "203.0.114.9")
    assert rules.count("8443") == 1


def test_overlapping_networks_are_joined() -> None:
    """nft refuses a set whose ranges overlap."""
    found = _blocked(_rules("deny 10.1.0.0/16\ndeny 11.0.0.0/8\n"), 4)

    assert ipaddress.ip_network("10.0.0.0/7") in found
    for index, one in enumerate(found):
        assert not any(one.overlaps(other) for other in found[index + 1 :])


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ("allow api.example 8443", "address"),
        ("allow 10.0.0.5", "allow <IPv4 address> <port>"),
        ("allow 10.0.0.0/24 443", "address"),
        ("allow 10.0.0.5 0", "port"),
        ("allow 10.0.0.5 65536", "port"),
        ("allow 10.0.0.5 https", "port"),
        ("allow 10.0.0.5 +443", "port"),
        ("allow 10.0.0.5 443 accept", "allow <IPv4 address> <port>"),
        ("allow fd00::5 443", "IPv4"),
        ("deny fd00::/8", "IPv4"),
        ("deny 203.0.113.1/24", "network"),
        ("permit 10.0.0.5 443", "permit"),
        ("deny 10.0.0.0/8 }", "deny <IPv4 network>"),
    ],
)
def test_a_line_that_is_not_understood_is_refused(line: str, reason: str) -> None:
    with pytest.raises(network.ConfigError) as caught:
        network.parse(f"# first\n{line}\n")

    assert "line 2" in str(caught.value)
    assert reason in str(caught.value)


@pytest.mark.parametrize(
    "address",
    [
        "169.254.169.254",
        "169.254.170.2",
        "100.100.100.200",
        "168.63.129.16",
        "192.0.0.192",
        "127.0.0.1",
        "0.0.0.0",
        "224.0.0.1",
    ],
)
def test_metadata_services_cannot_be_allowed(address: str) -> None:
    with pytest.raises(network.ConfigError, match="cannot be allowed"):
        network.parse(f"allow {address} 80\n")


def test_the_file_that_is_installed_allows_nothing() -> None:
    settings = network.parse(network.DEFAULT_CONFIG)

    assert settings.allow == () and settings.deny == ()


@pytest.mark.parametrize(
    "text", ["deny 0.0.0.0/0\n", "deny 0.0.0.0/1\ndeny 128.0.0.0/1\n"]
)
def test_the_whole_internet_cannot_be_denied(text: str) -> None:
    with pytest.raises(network.ConfigError, match="everything"):
        network.parse(text)


def test_show_prints_the_rules_of_a_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "network.conf"
    config.write_text("allow 10.0.0.5 8443\n", encoding="utf-8")

    assert network.main(["show", "--config", str(config)]) == 0
    assert "10.0.0.5" in capsys.readouterr().out

    config.write_text("allow nonsense 1\n", encoding="utf-8")
    assert network.main(["show", "--config", str(config)]) == 1
    assert "line 1" in capsys.readouterr().err

    assert network.main(["show", "--config", str(tmp_path / "none")]) == 1


# ---------------------------------------------------------------- Docker


def _inspected(**changes: Any) -> dict[str, Any]:
    found: dict[str, Any] = {
        "Name": "browserfleet-workers",
        "Driver": "bridge",
        "EnableIPv6": False,
        "Options": {
            "com.docker.network.bridge.name": "bf-workers",
            "com.docker.network.bridge.enable_icc": "false",
        },
    }
    options = changes.pop("Options", {})
    found.update(changes)
    found["Options"].update(options)
    return found


def test_a_network_made_by_the_script_is_accepted() -> None:
    assert network.network_problem(_inspected()) is None
    command = " ".join(network.create_command())
    for name, value in _inspected()["Options"].items():
        assert f"--opt {name}={value}" in command
    # Stated, because the engine can be set to give new networks IPv6.
    assert "--ipv6=false" in command


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"Driver": "macvlan"}, "macvlan"),
        ({"EnableIPv6": True}, "IPv6"),
        ({"Options": {"com.docker.network.bridge.name": "br-1"}}, "br-1"),
        ({"Options": {"com.docker.network.bridge.enable_icc": "true"}}, "each other"),
    ],
)
def test_a_network_of_that_name_with_other_settings_is_refused(
    changes: dict[str, Any], reason: str
) -> None:
    assert reason in network.network_problem(_inspected(**changes))


@pytest.mark.parametrize(
    ("info", "reason"),
    [
        ({"OSType": "linux", "OperatingSystem": "Docker Desktop"}, "Docker Desktop"),
        (
            {"OSType": "linux", "SecurityOptions": ["name=seccomp", "name=rootless"]},
            "rootless",
        ),
        ({"OSType": "windows"}, "Linux"),
    ],
)
def test_an_engine_whose_containers_the_rules_cannot_see_is_refused(
    info: dict[str, Any], reason: str
) -> None:
    assert reason in network.engine_problem(info)


def test_an_ordinary_engine_is_accepted() -> None:
    info = {
        "OSType": "linux",
        "OperatingSystem": "Ubuntu 24.04.1 LTS",
        "SecurityOptions": ["name=apparmor", "name=seccomp,profile=builtin"],
    }
    assert network.engine_problem(info) is None


class _Docker:
    """Answers ``docker`` commands and remembers them."""

    def __init__(self, *, found: Any = None, probe: Any = None, code: int = 0) -> None:
        self.found, self.probe, self.code = found, probe, code
        self.commands: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        self.commands.append(args)
        if args[:2] == ("network", "inspect"):
            if self.found is None:
                return subprocess.CompletedProcess(args, 1, "", "no such network")
            return subprocess.CompletedProcess(args, 0, json.dumps([self.found]), "")
        assert args[0] == "run"
        out = self.probe if isinstance(self.probe, str) else json.dumps(self.probe)
        return subprocess.CompletedProcess(args, self.code, out, "docker said no")


BLOCKED = ["ECONNREFUSED", "EHOSTUNREACH", "EHOSTUNREACH"]


def test_check_passes_only_on_the_answers_that_the_rules_give(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker = _Docker(found=_inspected(), probe=BLOCKED)
    monkeypatch.setattr(network, "_docker", docker)

    assert network.problem("worker-image") is None

    command = docker.commands[-1]
    assert command[command.index("--network") + 1] == "browserfleet-workers"
    assert command[command.index("--pull") + 1] == "never"
    assert "worker-image" in command


@pytest.mark.parametrize(
    "answers",
    [
        ["open", "EHOSTUNREACH", "EHOSTUNREACH"],
        ["ECONNREFUSED", "open", "EHOSTUNREACH"],
        ["ECONNREFUSED", "EHOSTUNREACH", "ECONNREFUSED"],
        # Nothing answers there anyway: that is no proof of a rule.
        ["no answer", "no answer", "EHOSTUNREACH"],
        ["EHOSTUNREACH", "EHOSTUNREACH", "EHOSTUNREACH"],
        [],
    ],
)
def test_check_fails_on_any_other_answer(
    monkeypatch: pytest.MonkeyPatch, answers: list[str]
) -> None:
    monkeypatch.setattr(network, "_docker", _Docker(found=_inspected(), probe=answers))

    assert "not in force" in network.problem("worker-image")


@pytest.mark.parametrize(
    ("docker", "reason"),
    [
        (_Docker(), "no network"),
        (_Docker(found=_inspected(EnableIPv6=True), probe=BLOCKED), "IPv6"),
        (_Docker(found=_inspected(), probe="", code=125), "docker said no"),
        (_Docker(found=_inspected(), probe="not json"), "docker said no"),
    ],
)
def test_check_fails_when_it_cannot_look(
    monkeypatch: pytest.MonkeyPatch, docker: _Docker, reason: str
) -> None:
    monkeypatch.setattr(network, "_docker", docker)

    assert reason in network.problem("worker-image")


@pytest.mark.parametrize("command", ["install", "remove", "load"])
def test_changing_the_machine_needs_root(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"ran {args}")

    monkeypatch.setattr(network, "_is_root", lambda: False)
    monkeypatch.setattr(network.subprocess, "run", forbidden)

    assert network.main([command]) == 1
    assert "root" in capsys.readouterr().err


# ---------------------------------------------------------------- the unit


def _unit() -> str:
    path = DOCKER / "browserfleet-worker-network.service"
    return path.read_text(encoding="utf-8")


def test_the_unit_loads_the_rules_before_docker_and_after_a_flush() -> None:
    lines = _unit().splitlines()

    assert "Before=docker.service" in lines
    assert "After=nftables.service" in lines
    assert "WantedBy=multi-user.target" in lines
    # Three restarts of nftables.service are six of this, past systemd's usual 5.
    assert "StartLimitIntervalSec=0" in lines


def test_the_rules_come_back_each_time_nftables_empties_the_firewall() -> None:
    """A start, a reload and a stop of Ubuntu's nftables.service all do."""
    again = "-/usr/bin/systemctl --no-block restart browserfleet-worker-network.service"
    lines = [line for line in network.DROP_IN.splitlines() if line[0] != "#"]

    assert network.DROP_IN_FILE.parent.name == "nftables.service.d"
    assert network.DROP_IN_FILE.suffix == ".conf"  # systemd reads no others
    # ExecStart is not among them: that one is the operator's firewall.
    assert lines == [
        "[Service]",
        f"ExecStartPost={again}",
        f"ExecReload={again}",
        f"ExecStopPost={again}",
    ]


@pytest.mark.parametrize("others", [False, True])
def test_remove_deletes_what_install_made_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, others: bool
) -> None:
    unit, drop_in, script, config = (
        tmp_path / "unit",
        tmp_path / "nftables.service.d" / "ours.conf",
        tmp_path / "network.py",
        tmp_path / "network.conf",
    )
    drop_in.parent.mkdir()
    for path in (unit, drop_in, script, config):
        path.write_text("x", encoding="utf-8")
    theirs = drop_in.with_name("theirs.conf")
    if others:
        theirs.write_text("x", encoding="utf-8")
    for name, path in (
        ("UNIT_FILE", unit),
        ("DROP_IN_FILE", drop_in),
        ("INSTALLED", script),
        ("CONFIG", config),
    ):
        monkeypatch.setattr(network, name, path)
    monkeypatch.setattr(network, "_docker", _Docker())
    done: list[str] = []

    def system(*command: str) -> None:
        done.append(" ".join(command))

    def nft(text: str) -> None:
        done.append(text)

    monkeypatch.setattr(network, "_system", system)
    monkeypatch.setattr(network, "_nft", nft)

    network.remove()

    assert not any(path.exists() for path in (unit, drop_in, script))
    assert config.exists()
    assert drop_in.parent.exists() == theirs.exists() == others
    assert "systemctl daemon-reload" in done
    assert "delete table inet browserfleet_workers" in done[-1]


@pytest.mark.parametrize(
    ("said", "bridge"),
    [
        # A setting of the operator that is broken: says nothing about the network.
        ('unable to resolve docker endpoint: context "x": context not found', False),
        # Another engine answers (DOCKER_HOST), and the workers here still run.
        ("Error response from daemon: network browserfleet-workers not found", True),
    ],
)
def test_remove_keeps_the_rules_unless_the_network_is_known_to_be_gone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, said: str, bridge: bool
) -> None:
    def docker(*args: str) -> subprocess.CompletedProcess[str]:
        assert args[:2] == ("network", "inspect")
        return subprocess.CompletedProcess(args, 1, "", said)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"changed the machine: {args}")

    if bridge:
        (tmp_path / "bf-workers").mkdir()
    monkeypatch.setattr(network, "BRIDGE_DEVICE", tmp_path / "bf-workers")
    monkeypatch.setattr(network, "_docker", docker)
    monkeypatch.setattr(network, "_system", forbidden)
    monkeypatch.setattr(network, "_nft", forbidden)

    with pytest.raises(network.Refused):
        network.remove()


def test_the_unit_runs_the_installed_copy_and_a_stop_keeps_the_rules() -> None:
    unit = _unit()
    command = f"/usr/bin/python3 -I {network.INSTALLED.as_posix()} load"

    assert f"ExecStart={command}" in unit
    assert f"ExecReload={command}" in unit
    assert "ExecStop" not in unit


def test_scripts_for_linux_keep_linux_line_ends() -> None:
    attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")

    assert "workers/docker/*.service text eol=lf" in attributes.splitlines()


# ---------------------------------------------------------------- the CI workflow


def test_the_workflow_is_pinned_read_only_and_checks_both_systems() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")

    uses = re.findall(r"uses: (\S+)", text)
    assert uses
    for action in uses:
        assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", action), action
    assert re.search(r"^permissions:\n  contents: read$", text, re.MULTILINE)
    assert "ubuntu-22.04" in text and "ubuntu-24.04" in text
    assert "workers/docker/check_network.py" in text


def load_check() -> Any:
    monkey = sys.path.copy()
    sys.path.insert(0, str(DOCKER))
    try:
        return load_script("check_network")
    finally:
        sys.path[:] = monkey


def test_the_check_tries_an_address_of_every_blocked_network() -> None:
    check = load_check()
    # Addresses no packet can be sent to: this host, loopback, multicast, reserved.
    skipped = {"0.0.0.0/8", "127.0.0.0/8", "224.0.0.0/3"}
    assert set(check.SAMPLES) == set(network.BLOCKED4) - skipped
    for net, address in check.SAMPLES.items():
        assert ipaddress.ip_address(address) in ipaddress.ip_network(net)


def test_the_check_takes_only_the_name_servers_out_of_dockers_settings() -> None:
    """Some of GitHub's runners have them, and Docker then ignores resolv.conf."""
    check = load_check()

    given = '{"dns": ["168.63.129.16"], "cgroup-parent": "/actions_job"}'
    assert json.loads(check.without_dns(given)) == {"cgroup-parent": "/actions_job"}
    assert json.loads(check.without_dns("{}")) == {}


@pytest.mark.parametrize("name", ["network", "check_network"])
def test_scripts_for_the_worker_machine_need_only_python(name: str) -> None:
    """Ubuntu 22.04 has Python 3.10, and nothing may have to be installed."""
    text = (DOCKER / f"{name}.py").read_text(encoding="utf-8")
    top = re.findall(r"^(?:import|from) (\w+)", text, re.MULTILINE)

    assert set(top) <= sys.stdlib_module_names | {"network"}
