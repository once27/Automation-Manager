"""The Windows release check, ``workers/windows/check.py``."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import playwright
import pytest
from browserfleet_worker.environments.windows_native import WindowsNativeEnvironment
from playwright.async_api import Error as PlaywrightError

ROOT = Path(__file__).resolve().parents[3]
CHECK = ROOT / "workers" / "windows" / "check.py"
FIREWALL = ROOT / "workers" / "windows" / "check_firewall.ps1"
DENIED = "net::ERR_NETWORK_ACCESS_DENIED"
SECRET = "marker-credential-that-must-not-be-printed"
windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="reads Windows process tokens"
)


def _load() -> ModuleType:
    specification = importlib.util.spec_from_file_location("windows_check", CHECK)
    assert specification and specification.loader
    module = importlib.util.module_from_spec(specification)
    path = list(sys.path)
    try:
        specification.loader.exec_module(module)
    finally:
        sys.path[:] = path  # it adds its own folder, for the service's sake
    return module


class _Anything:
    """A browser, context and page that do nothing."""

    def __getattr__(self, name: str) -> Any:
        async def nothing(*args: object, **kwargs: object) -> _Anything:
            return _Anything()

        return nothing


class _Environment:
    def __init__(self) -> None:
        self.closed = self.stopped = False

    async def start(self) -> None:
        pass

    async def launch_browser(self, name: str = "chromium") -> _Anything:
        return _Anything()

    async def create_context(self, browser: object) -> _Anything:
        return _Anything()

    async def close_browser(self, browser: object) -> None:
        self.closed = True

    async def stop(self) -> None:
        self.stopped = True


def _check_with(
    monkeypatch: pytest.MonkeyPatch, levels: list[int] | Exception
) -> tuple[bool, _Environment]:
    check = _load()

    def read() -> list[int]:
        if isinstance(levels, Exception):
            raise levels
        return levels

    monkeypatch.setattr(check, "renderer_levels", read)
    environment = _Environment()
    return asyncio.run(check.check_browser(environment)), environment


def test_check_passes_when_every_renderer_is_untrusted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    passed, environment = _check_with(monkeypatch, [0, 0])

    assert passed
    assert capsys.readouterr().out.startswith("ok: headless Chromium")
    assert environment.closed and environment.stopped


@pytest.mark.parametrize(
    ("levels", "reason"),
    [
        ([0, 0x2000], "0x2000"),
        ([0x3000], "0x3000"),
        ([], "no renderer"),
        (OSError("access is denied"), "access is denied"),
    ],
)
def test_check_fails_when_a_renderer_is_not_untrusted(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    levels: list[int] | Exception,
    reason: str,
) -> None:
    passed, environment = _check_with(monkeypatch, levels)

    output = capsys.readouterr().out
    assert not passed
    assert output.startswith("FAILED: ") and reason in output
    assert "ok:" not in output
    assert environment.closed and environment.stopped


@windows_only
def test_real_unsandboxed_chromium_fails_the_check(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The control: without it, a reading that is always 0 would pass for a sandbox."""

    class Unsandboxed(WindowsNativeEnvironment):
        def _sandbox_enabled(self) -> bool:
            return False

    passed = asyncio.run(_load().check_browser(Unsandboxed()))

    output = capsys.readouterr().out
    assert not passed
    assert "integrity" in output, output


def _run(*arguments: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", str(CHECK), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        cwd=cwd,
        env={**os.environ},
        check=False,
    )


@windows_only
def test_real_check_opens_a_sandboxed_chromium(tmp_path: Path) -> None:
    result = _run(cwd=tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok: headless Chromium opens, sandboxed (renderer 0x0)" in result.stdout


def _worker_json(**changes: object) -> dict[str, object]:
    return {
        "endpoint": "wss://control.example/api/v1/workers/connect",
        "credential": SECRET,
        "worker_id": "00000000-0000-0000-0000-000000000000",
        "worker_name": "windows-check",
        "platform": "windows",
        "environment": "windows_native",
        "worker_version": "0.1.0",
        "capabilities": {
            "browsers": ["chromium"],
            "execution_modes": ["headless"],
            "session_modes": ["ephemeral"],
            "max_concurrency": 1,
        },
        "resources": {"cpu_cores": 2, "memory_mb": 2048},
    } | changes


def _check_config(folder: Path, content: str) -> subprocess.CompletedProcess[str]:
    path = folder / "worker.json"
    path.write_text(content, encoding="utf-8")
    return _run("--config", str(path), cwd=folder)


def test_check_loads_a_windows_native_config(tmp_path: Path) -> None:
    result = _check_config(tmp_path, json.dumps(_worker_json()))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok: worker.json loads" in result.stdout
    assert SECRET not in result.stdout + result.stderr


def test_bad_config_names_fields_and_no_values(tmp_path: Path) -> None:
    content = json.dumps(
        _worker_json(endpoint=f"ws://{SECRET}", worker_id=SECRET, extra=SECRET)
    )

    result = _check_config(tmp_path, content)

    assert result.returncode == 1
    for field in ("endpoint", "worker_id", "extra"):
        assert f"FAILED: worker.json: {field} (" in result.stdout
    assert SECRET not in result.stdout + result.stderr


@pytest.mark.parametrize("environment", ["docker", "linux_headed"])
def test_config_for_another_environment_is_refused(
    tmp_path: Path, environment: str
) -> None:
    # It loads, and the worker would then run without the Windows adapter's
    # startup check and forced sandbox.
    content = json.dumps(_worker_json(platform="linux", environment=environment))

    result = _check_config(tmp_path, content)

    assert result.returncode == 1
    assert "FAILED: worker.json: environment (" in result.stdout
    assert "ok:" not in result.stdout
    assert SECRET not in result.stdout + result.stderr


@pytest.mark.parametrize("content", [f'{{"credential": "{SECRET}"', "[]"])
def test_unreadable_config_is_refused_without_quoting_it(
    tmp_path: Path, content: str
) -> None:
    result = _check_config(tmp_path, content)

    assert result.returncode == 1
    assert "FAILED: worker.json" in result.stdout
    assert SECRET not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "arguments", [("--config",), ("--blocked", "1"), ("--confg", "worker.json")]
)
def test_arguments_it_does_not_know_never_report_success(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    result = _run(*arguments, cwd=tmp_path)

    assert result.returncode == 1
    assert "FAILED: usage" in result.stdout
    assert "ok:" not in result.stdout


# ---- --blocked: link-local is kept from job pages


class _Request:
    def __init__(self, failure: str) -> None:
        self.failure = failure


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status


class _Page:
    """Ends each navigation as the outcome for its address says.

    A number is an HTTP status, "net::..." a failed request, "silent" a navigation
    that gives up with no failed request.
    """

    def __init__(self, outcomes: dict[str, int | str]) -> None:
        self.outcomes = outcomes
        self.handlers: dict[str, Any] = {}

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    async def goto(self, url: str, **options: object) -> None:
        outcome = self.outcomes["IPv6" if "[" in url else "IPv4"]
        if isinstance(outcome, int):
            self.handlers["response"](_Response(outcome))
        elif outcome == "silent":
            raise PlaywrightError("Page.goto: Timeout 30000ms exceeded.")
        else:
            self.handlers["requestfailed"](_Request(outcome))
            raise PlaywrightError(f"Page.goto: {outcome} at {url}")


class _PageEnvironment(_Environment):
    def __init__(self, outcomes: dict[str, int | str]) -> None:
        super().__init__()
        self.outcomes = outcomes

    async def create_context(self, browser: object) -> Any:
        outcomes = self.outcomes

        class Context:
            async def new_page(self) -> _Page:
                return _Page(outcomes)

        return Context()


def _blocked(
    ipv4: int | str, ipv6: int | str, capsys: pytest.CaptureFixture[str]
) -> tuple[bool, list[str]]:
    environment = _PageEnvironment({"IPv4": ipv4, "IPv6": ipv6})
    passed = asyncio.run(_load().check_blocked(environment))
    assert environment.closed and environment.stopped
    return passed, capsys.readouterr().out.splitlines()


def test_blocked_passes_only_on_the_firewalls_own_refusal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    passed, lines = _blocked(DENIED, DENIED, capsys)

    assert passed
    assert [line.split(" (")[0] for line in lines] == [
        "ok: link-local IPv4",
        "ok: link-local IPv6",
    ]


@pytest.mark.parametrize(
    ("outcome", "said"),
    [
        # Any answer is the address being reached, whatever its status.
        (200, "is not blocked: a page answered with HTTP 200"),
        (400, "is not blocked: a page answered with HTTP 400"),
        # What an address with nothing there, or no route, gives without a rule.
        ("net::ERR_CONNECTION_TIMED_OUT", "not shown to be blocked"),
        ("net::ERR_CONNECTION_REFUSED", "not shown to be blocked"),
        ("net::ERR_ACCESS_DENIED", "not shown to be blocked"),
        ("silent", "not shown to be blocked: Page.goto: Timeout"),
    ],
)
@pytest.mark.parametrize("family", ["IPv4", "IPv6"])
def test_blocked_fails_when_either_address_is_not_shown_to_be_refused(
    capsys: pytest.CaptureFixture[str],
    family: str,
    outcome: int | str,
    said: str,
) -> None:
    outcomes: dict[str, int | str] = {"IPv4": DENIED, "IPv6": DENIED}
    outcomes[family] = outcome

    passed, lines = _blocked(outcomes["IPv4"], outcomes["IPv6"], capsys)

    assert not passed
    wrong = [line for line in lines if line.startswith(f"FAILED: link-local {family}")]
    assert len(wrong) == 1 and said in wrong[0], lines
    assert len([line for line in lines if line.startswith("ok:")]) == 1


UNREACHABLE = "net::ERR_ADDRESS_UNREACHABLE"


def test_blocked_accepts_unroutable_ipv4_only_beside_an_ipv6_refusal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    passed, lines = _blocked(UNREACHABLE, DENIED, capsys)

    assert passed
    ipv4 = lines[0]
    assert ipv4.startswith("ok: link-local IPv4 (169.254.169.254) has no route")
    assert "only IPv6 proved the rule" in ipv4
    assert "is blocked" not in ipv4


@pytest.mark.parametrize("ipv6", [200, UNREACHABLE, "net::ERR_CONNECTION_TIMED_OUT"])
def test_unroutable_ipv4_is_no_proof_without_an_ipv6_refusal(
    capsys: pytest.CaptureFixture[str], ipv6: int | str
) -> None:
    passed, lines = _blocked(UNREACHABLE, ipv6, capsys)

    assert not passed
    assert not any(line.startswith("ok:") for line in lines), lines


def test_unroutable_ipv6_is_never_accepted(
    capsys: pytest.CaptureFixture[str],
) -> None:
    passed, lines = _blocked(DENIED, UNREACHABLE, capsys)

    assert not passed
    assert any(line.startswith("FAILED: link-local IPv6") for line in lines)


def test_blocked_fails_when_chromium_cannot_be_started(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Broken(_Environment):
        async def launch_browser(self, name: str = "chromium") -> _Anything:
            raise RuntimeError("no browser here")

    assert not asyncio.run(_load().check_blocked(Broken()))

    output = capsys.readouterr().out
    assert output.startswith("FAILED: link-local block: no browser here")
    assert "ok:" not in output


@windows_only
def test_real_blocked_check_fails_where_there_is_no_rule(tmp_path: Path) -> None:
    result = _run("--blocked", cwd=tmp_path)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAILED: link-local IPv4 (169.254.169.254)" in result.stdout
    assert "FAILED: link-local IPv6 (fe80::a9fe:a9fe)" in result.stdout
    assert "ok:" not in result.stdout


@pytest.mark.parametrize("arguments", [(), ("--blocked",)])
@pytest.mark.parametrize(
    "setting", ["BROWSERFLEET_BROWSER_PROXY_URL", "BROWSERFLEET_BROWSER_PROXY_BYPASS"]
)
def test_a_bad_proxy_setting_is_a_failed_line_without_its_value(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: tuple[str, ...],
    setting: str,
) -> None:
    monkeypatch.setenv("BROWSERFLEET_BROWSER_PROXY_URL", "http://127.0.0.1:1")
    monkeypatch.setenv(setting, f"<{SECRET}>")

    result = _run(*arguments, cwd=tmp_path)

    assert result.returncode == 1
    assert result.stdout.startswith("FAILED: ") and setting in result.stdout
    assert "Traceback" not in result.stderr
    assert SECRET not in result.stdout + result.stderr


# ---- check_firewall.ps1; nothing here changes the firewall


def _powershell(
    *arguments: str, **environment: str
) -> subprocess.CompletedProcess[str]:
    # Without CI, whatever the tests themselves run under.
    values = {name: value for name, value in os.environ.items() if name != "CI"}
    return subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", *arguments],
        capture_output=True,
        text=True,
        timeout=120,
        env=values | environment,
        check=False,
    )


@windows_only
def test_firewall_script_refuses_to_run_outside_ci() -> None:
    result = _powershell("-File", str(FIREWALL))

    assert result.returncode == 1, result.stdout + result.stderr
    assert "FAILED: for CI only" in result.stdout


@windows_only
def test_the_proof_finds_every_function_it_takes_from_the_installer() -> None:
    # Only CI runs the proof, on a machine of its own. PowerShell looks a function
    # up when it is called, so nothing here would notice one that was renamed.
    result = _powershell(
        "-Command",
        """
. $env:BF_SCRIPT
. $env:BF_INSTALLER
$tree = [Management.Automation.Language.Parser]::ParseFile($env:BF_SCRIPT, [ref]$null, [ref]$null)
$calls = $tree.FindAll({ $args[0] -is [Management.Automation.Language.CommandAst] }, $true)
$names = @($calls | ForEach-Object { $_.GetCommandName() } | Where-Object { $_ } | Select-Object -Unique)
"calls New-Release: $($names -contains 'New-Release')"
$names | Where-Object { -not (Get-Command $_ -ErrorAction SilentlyContinue) } | ForEach-Object { "missing: $_" }
""",
        BF_SCRIPT=str(FIREWALL),
        BF_INSTALLER=str(FIREWALL.with_name("install.ps1")),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.split("\n")[0].strip() == "calls New-Release: True"
    assert "missing" not in result.stdout


_STUBS = """
$ErrorActionPreference = 'Stop'
. $env:BF_SCRIPT
$global:made = @()
function New-NetFirewallRule {
    param($Name, $DisplayName, $Group, $Direction, $Action, $Program,
        $RemoteAddress, $RemotePort, $Profile, $Protocol, $Enabled, $LocalUser,
        $Service, $ErrorAction)
    if ($env:BF_FAIL -and $Program -like '*node.exe' -and
        ($env:BF_FAIL -ne 'ports' -or $RemotePort)) { throw 'refused' }
    $global:made += @{ Name = $Name; Group = $Group; Direction = $Direction
        Action = $Action; Program = $Program; RemoteAddress = $RemoteAddress
        Profile = $Profile; Protocol = $Protocol; Identity = "$LocalUser$Service"
        RemotePort = @($RemotePort | Where-Object { $_ }) }
}
function Get-NetFirewallRule { param($PolicyStore, $ErrorAction) $global:made }
# By name only: the real one, given no selection, is not limited to these rules.
function Remove-NetFirewallRule {
    param([Parameter(Mandatory)][string]$Name)
    $global:made = @($global:made | Where-Object { $_.Name -ne $Name })
}
"""


def _release(folder: Path) -> tuple[Path, Path, list[Path]]:
    release = folder / "release"
    programs = [
        folder / "python" / "python.exe",
        release / "browsers" / "chromium-1" / "chrome-win64" / "chrome.exe",
        release / "browsers" / "chromium_headless_shell-1" / "x" / "headless.exe",
        release / ".venv/Lib/site-packages/playwright/driver/node.exe",
    ]
    for program in programs:
        program.parent.mkdir(parents=True, exist_ok=True)
        program.touch()
    return release, programs[0], programs


def _rules(commands: str, release: Path, python: Path, **extra: str) -> Any:
    result = _powershell(
        "-Command",
        _STUBS + commands + "\nConvertTo-Json -Depth 4 @($global:made)",
        BF_SCRIPT=str(FIREWALL),
        BF_RELEASE=str(release),
        BF_PYTHON=str(python),
        **extra,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout or "[]")


ADD = "Add-BrowserFleetFirewallRules $env:BF_RELEASE $env:BF_PYTHON"


# Single addresses of metadata services outside link-local, each from its vendor's
# documentation (the sources are beside the list in check_firewall.ps1).
BLOCKED = [
    "169.254.0.0/16",
    "fe80::/10",
    "fd00:ec2::254",
    "fd00:ec2::23",
    "fd20:ce::254",
    "fd00:c1::a9fe:a9fe",
    "100.100.100.200",
]


@windows_only
def test_rules_block_metadata_addresses_for_every_program_of_a_release(
    tmp_path: Path,
) -> None:
    release, python, programs = _release(tmp_path.resolve())

    rules = _rules(f"{ADD}\n{ADD}", release, python)  # twice: no rule is doubled

    for rule in rules:
        assert (rule["Direction"], rule["Action"]) == ("Outbound", "Block")
        assert rule["Profile"] == "Any"
        # By program: the worker's and the check service's accounts alike.
        assert rule["Identity"] == ""
    everything = [rule for rule in rules if not rule["RemotePort"]]
    azure = [rule for rule in rules if rule["RemotePort"]]
    for group in (everything, azure):
        assert sorted(rule["Program"] for rule in group) == sorted(map(str, programs))
    for rule in everything:
        assert rule["Protocol"] == "Any"
        assert rule["RemoteAddress"] == BLOCKED
    # Azure's address also answers DNS and DHCP: only the agent's ports are blocked.
    for rule in azure:
        assert rule["Protocol"] == "TCP"
        assert rule["RemotePort"] == ["80", "32526"]
        assert rule["RemoteAddress"] in ("168.63.129.16", ["168.63.129.16"])
    assert len({rule["Name"] for rule in rules}) == len(rules)


@windows_only
def test_removing_a_releases_rules_leaves_all_others(tmp_path: Path) -> None:
    release, python, _ = _release(tmp_path.resolve() / "old")
    other, other_python, programs = _release(tmp_path.resolve() / "new")

    rules = _rules(
        "$global:made = @(@{ Name = 'another-product'; Group = 'Another'; "
        "Program = 'other.exe' })\n"
        f"{ADD}\n"
        "Add-BrowserFleetFirewallRules $env:BF_OTHER $env:BF_OTHER_PYTHON\n"
        "Remove-BrowserFleetFirewallRules $env:BF_RELEASE\n"
        # Again, with nothing left of it to remove.
        "Remove-BrowserFleetFirewallRules $env:BF_RELEASE",
        release,
        python,
        BF_OTHER=str(other),
        BF_OTHER_PYTHON=str(other_python),
    )

    assert sorted(rule["Program"] for rule in rules) == sorted(
        ["other.exe", *map(str, programs), *map(str, programs)]
    )


@windows_only
@pytest.mark.parametrize("failing", ["any", "ports"])
def test_a_rule_that_cannot_be_made_leaves_none(tmp_path: Path, failing: str) -> None:
    release, python, _ = _release(tmp_path.resolve())

    rules = _rules(
        f"try {{ {ADD}; throw 'no error' }} catch "
        "{ if (\"$_\" -notlike '*refused*') { throw } }",
        release,
        python,
        BF_FAIL=failing,
    )

    assert rules == []


@windows_only
@pytest.mark.parametrize("missing", ["chrome.exe", "node.exe"])
def test_rules_are_refused_for_an_incomplete_release(
    tmp_path: Path, missing: str
) -> None:
    release, python, programs = _release(tmp_path.resolve())
    for program in programs:
        if program.name in (missing, "headless.exe" if missing == "chrome.exe" else ""):
            program.unlink()

    rules = _rules(
        f"try {{ {ADD}; throw 'no error' }} catch "
        "{ if (\"$_\" -notlike '*incomplete release*') { throw } }",
        release,
        python,
    )

    assert rules == []


# ---- check_firewall.ps1: how the CI proof judges what it sees

REFUSED = ("10013", "EACCES")


@windows_only
def test_the_proofs_verdicts() -> None:
    # (expectation, without the rules, with them or "" for that phase, verdict)
    cases = [
        ("open", "connected", "", "ok"),
        ("open", "timeout", "", "failed"),
        ("open", "connected", "connected", "ok"),
        ("open", "connected", "10013", "failed"),
        # Left alone by the rules, but it need not answer at all.
        ("spared", "timeout", "", "ok"),
        ("spared", "10013", "", "failed"),
        ("spared", "connected", "connected", "ok"),
        ("spared", "timeout", "timeout", "ok"),
        ("spared", "timeout", "10013", "failed"),
        ("spared", "connected", "EACCES", "failed"),
        # A positive control: it must answer without the rules.
        ("control", "connected", "", "ok"),
        ("control", "timeout", "", "failed"),
        ("control", "10051", "", "failed"),
        ("control", "connected", "10013", "ok"),
        ("control", "connected", "EACCES", "ok"),
        ("control", "connected", "connected", "failed"),
        ("control", "connected", "timeout", "failed"),
        # Nothing listens: the refusal itself is the proof.
        ("refused", "timeout", "", "ok"),
        ("refused", "10013", "", "failed"),
        ("refused", "timeout", "10013", "ok"),
        ("refused", "timeout", "timeout", "failed"),
        ("refused", "10051", "10051", "failed"),
        # An address that the machine may have no route to.
        ("routed", "timeout", "10013", "ok"),
        ("routed", "timeout", "timeout", "failed"),
        ("routed", "connected", "connected", "failed"),
        ("routed", "10051", "10051", "unproven"),
        ("routed", "ENETUNREACH", "ENETUNREACH", "unproven"),
        ("routed", "10051", "connected", "failed"),
        ("routed", "10051", "timeout", "failed"),
        ("routed", "EACCES", "", "failed"),
    ]
    commands = "\n".join(
        f"Get-ProbeVerdict '{expect}' '{without}' '{with_rules}'"
        for expect, without, with_rules, _ in cases
    )

    result = _powershell(
        "-Command", f". $env:BF_SCRIPT\n{commands}", BF_SCRIPT=str(FIREWALL)
    )

    assert result.returncode == 0, result.stdout + result.stderr
    found = result.stdout.split()
    assert [(*case[:3], verdict) for case, verdict in zip(cases, found)] == cases
    assert len(found) == len(cases)


def _probe_script(name: str, folder: Path, suffix: str) -> Path:
    result = _powershell(
        "-Command", f". $env:BF_SCRIPT\n${name}", BF_SCRIPT=str(FIREWALL)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    path = folder / f"probe{suffix}"
    path.write_text(result.stdout, encoding="utf-8")
    return path


@windows_only
@pytest.mark.parametrize("runtime", ["python", "node"])
def test_the_proofs_probes_reach_an_ipv4_mapped_address(
    tmp_path: Path, runtime: str
) -> None:
    # A plain IPv6 socket refuses these on Windows, which would pass for a block.
    if runtime == "python":
        command = [sys.executable, str(_probe_script("PythonProbe", tmp_path, ".py"))]
    else:
        node = Path(playwright.__file__).parent / "driver" / "node.exe"
        command = [str(node), str(_probe_script("NodeProbe", tmp_path, ".js"))]

    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = str(listener.getsockname()[1])
        for address in ("127.0.0.1", "::ffff:127.0.0.1"):
            result = subprocess.run(
                [*command, address, port],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            assert result.stdout.strip() == "connected", result.stderr


def test_ci_runs_the_firewall_proof_in_a_job_of_its_own() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    job = re.search(r"(?ms)^  windows-firewall:\n(.*?)(?=^  [a-z-]+:\n|\Z)", workflow)

    assert job, "no windows-firewall job"
    assert "runs-on: windows-latest" in job[1]
    assert "workers/windows/check_firewall.ps1" in job[1]
    # Never skipped here: `changes` on main may gate it on workers/ later.
    assert not re.search(r"(?m)^    if:", job[1])
