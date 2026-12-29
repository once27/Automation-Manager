"""The Windows release check, ``workers/windows/check.py``."""

from __future__ import annotations

import asyncio
import ctypes
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

import playwright
import pytest
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.environments.windows_native import WindowsNativeEnvironment
from playwright.async_api import Error as PlaywrightError
from test_execution import dispatch_payload_for
from windows_scripts import GUARD, GUARDED, run_functions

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

    async def anything(self, *args: object, **kwargs: object) -> None:
        pass

    def __getattr__(self, name: str) -> Any:
        async def nothing(*args: object, **kwargs: object) -> _Anything:
            return _Anything()

        return nothing


class _Environment:
    def __init__(self) -> None:
        self.closed = self.stopped = False

    def public_error(self, error: BaseException) -> str:
        return str(error)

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


@pytest.mark.parametrize("settles", [True, False])
def test_check_waits_for_a_renderer_that_is_still_starting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], settles: bool
) -> None:
    check = _load()
    readings = [[0, 0x1000, 0], [0, 0x1000, 0]]

    def read() -> list[int]:
        return readings.pop() if readings else [0, 0 if settles else 0x1000, 0]

    monkeypatch.setattr(check, "renderer_levels", read)
    monkeypatch.setattr(sys.modules["smoke"], "_SETTLE_SECONDS", 5 if settles else 0.2)

    passed = asyncio.run(check.check_browser(_Environment()))

    assert passed == settles
    assert ("integrity 0x0, 0x1000, 0x0" in capsys.readouterr().out) != settles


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
def test_real_check_opens_a_sandboxed_chromium(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The installer runs this file itself, not launch.py: it too must start the
    # release's own Node, whatever the machine's variables say.
    monkeypatch.setenv("PLAYWRIGHT_NODEJS_PATH", str(tmp_path / "node.exe"))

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


def test_check_loads_a_secrets_folder_and_refuses_broken_rules(tmp_path: Path) -> None:
    rules = tmp_path / "secrets.json"
    rules.write_text('{"version": 1, "secrets": {}}', encoding="utf-8")
    result = _run("--secrets", str(tmp_path), cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok: the secrets folder loads (0 secrets)" in result.stdout

    rules.write_text("made-up-value", encoding="utf-8")
    result = _run("--secrets", str(tmp_path), cwd=tmp_path)
    assert result.returncode == 1
    assert "FAILED: " in result.stdout and "made-up-value" not in result.stdout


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
    "arguments",
    [
        ("--config",),
        ("--blocked", "1"),
        ("--all", "--blocked"),
        ("--headed",),
        ("--all", "--any-account"),
        ("--all", "--any-account", "--headed"),
        ("--confg", "worker.json"),
    ],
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


def test_blocked_accepts_unroutable_ipv6_only_beside_an_ipv4_refusal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # IPv6 is switched off on this machine (owner, 2026-12-22).
    passed, lines = _blocked(DENIED, UNREACHABLE, capsys)

    assert passed
    ipv6 = lines[1]
    assert ipv6.startswith("ok: link-local IPv6 (fe80::a9fe:a9fe) has no route")
    assert "only IPv4 proved the rule" in ipv6
    assert "is blocked" not in ipv6


@pytest.mark.parametrize("ipv4", [200, UNREACHABLE, "net::ERR_CONNECTION_TIMED_OUT"])
def test_unroutable_ipv6_is_no_proof_without_an_ipv4_refusal(
    capsys: pytest.CaptureFixture[str], ipv4: int | str
) -> None:
    passed, lines = _blocked(ipv4, UNREACHABLE, capsys)

    assert not passed
    assert not any(line.startswith("ok:") for line in lines), lines


@pytest.mark.parametrize(
    "ipv6",
    [
        "net::ERR_ADDRESS_INVALID",
        "net::ERR_INTERNET_DISCONNECTED",
        "net::ERR_NETWORK_UNREACHABLE",
        "net::ERR_FAILED",
        "silent",
    ],
)
def test_no_other_ipv6_error_is_taken_for_no_route(
    capsys: pytest.CaptureFixture[str], ipv6: str
) -> None:
    passed, lines = _blocked(DENIED, ipv6, capsys)

    assert not passed
    # What was measured is said: it is what CI and an operator have to go by.
    assert ipv6 == "silent" or lines[1].endswith(f"not shown to be blocked: {ipv6}")


def test_a_machine_with_neither_route_is_told_why_it_cannot_pass(
    capsys: pytest.CaptureFixture[str],
) -> None:
    passed, lines = _blocked(UNREACHABLE, UNREACHABLE, capsys)

    assert not passed
    assert lines[-1].startswith("FAILED: link-local block: ")
    assert "Switch IPv6 on" in lines[-1]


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


# ---- --all, which the check service runs

ALL_PASSED = "ok: every check passed"


@pytest.mark.parametrize("sandbox", [True, False])
@pytest.mark.parametrize("blocked", [True, False])
def test_all_passes_only_if_both_checks_do(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sandbox: bool,
    blocked: bool,
) -> None:
    check = _load()
    environments: list[_PageEnvironment] = []

    def build() -> _PageEnvironment:
        outcome = DENIED if blocked else 200
        environments.append(_PageEnvironment({"IPv4": outcome, "IPv6": outcome}))
        return environments[-1]

    monkeypatch.setattr(check, "WindowsNativeEnvironment", build)
    monkeypatch.setattr(check, "renderer_levels", lambda: [0 if sandbox else 0x2000])
    monkeypatch.setattr(_Page, "set_content", _Anything().anything, raising=False)

    code = check.main(["--all"])

    lines = capsys.readouterr().out.splitlines()
    assert code == (0 if sandbox and blocked else 1)
    assert (lines[-1] == ALL_PASSED) == (sandbox and blocked)
    assert (ALL_PASSED in lines) == (sandbox and blocked)
    # Both run whatever the first says, each with an adapter of its own.
    assert any("headless Chromium" in line for line in lines)
    assert any("link-local IPv4" in line for line in lines)
    assert len(environments) == 2
    assert all(environment.stopped for environment in environments)


def test_the_installer_knows_the_last_line_and_the_mode() -> None:
    installer = (ROOT / "workers/windows/install.ps1").read_text(encoding="utf-8")

    assert f"$AllChecksPassed = '{ALL_PASSED}'" in installer
    # How Test-BlockCheck tells a release that has the mode from one that has not.
    assert '"--all"' in CHECK.read_text(encoding="utf-8")


class _Refuses:
    """Stands in for Playwright: records what a browser was launched with."""

    def __init__(self) -> None:
        self.options: list[dict[str, Any]] = []
        self.chromium = self

    async def launch(self, **options: Any) -> object:
        self.options.append(options)
        raise PlaywrightError("recorded")


@pytest.mark.parametrize("proxy", [None, "http://proxy.corp.example:3128"])
def test_the_check_and_the_worker_launch_chromium_the_same_way(
    monkeypatch: pytest.MonkeyPatch, proxy: str | None
) -> None:
    """What the check shows of a proxy or a direct connection holds for job pages."""
    monkeypatch.delenv("BROWSERFLEET_BROWSER_PROXY_URL", raising=False)
    monkeypatch.setenv("BROWSERFLEET_BROWSER_PROXY_BYPASS", "intranet.example")
    if proxy:
        monkeypatch.setenv("BROWSERFLEET_BROWSER_PROXY_URL", proxy)
    launches = _Refuses()

    async def start(self: Any) -> None:
        self._playwright = launches

    monkeypatch.setattr(WindowsNativeEnvironment, "start", start)

    assert _load().main(["--all"]) == 1
    checks = len(launches.options)
    manager = ExecutionManager(environment=WindowsNativeEnvironment())
    asyncio.run(manager.execute_job(dispatch_payload_for()))

    assert checks == 2 and len(launches.options) == 3
    sandbox, blocked, worker = launches.options
    assert sandbox == blocked == worker
    assert ("proxy" in worker) == bool(proxy)
    assert ("--proxy-server=direct://" in worker["args"]) == (not proxy)


@pytest.mark.parametrize("arguments", [(), ("--blocked",), ("--all",)])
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


@pytest.mark.parametrize("mode", [None, "--blocked"])
def test_a_browser_that_does_not_start_does_not_tell_the_proxy(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str | None,
) -> None:
    # Playwright's error quotes Chromium's command line, and install.ps1 shows this.
    monkeypatch.setenv("BROWSERFLEET_BROWSER_PROXY_URL", "http://egress.example:3128")
    monkeypatch.setenv("BROWSERFLEET_BROWSER_PROXY_BYPASS", "intranet.example")

    async def start(self: Any) -> None:
        raise PlaywrightError(
            "launch failed: chrome --proxy-server=http://egress.example:3128 "
            "--proxy-bypass-list=localhost;intranet.example --headless"
        )

    monkeypatch.setattr(WindowsNativeEnvironment, "start", start)

    assert _load().main([mode] if mode else []) == 1

    said = capsys.readouterr().out
    assert "--proxy-server=[redacted]" in said and "--headless" in said
    assert "egress" not in said and "intranet" not in said


@windows_only
@pytest.mark.parametrize("alive", [True, False])
def test_the_block_check_does_not_ask_the_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alive: bool
) -> None:
    """So a proxy can neither pass it nor fail it, and one that is down is not noticed.
    Without rules, as here, it fails with what the machine itself answers."""
    with _fake_proxy() as (port, heard):
        if not alive:
            with socket.create_server(("127.0.0.1", 0)) as free:
                port = free.getsockname()[1]
        monkeypatch.setenv("BROWSERFLEET_BROWSER_PROXY_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("BROWSERFLEET_BROWSER_PROXY_BYPASS", "localhost")
        result = _run("--all", cwd=tmp_path)

    assert "ok: headless Chromium opens" in result.stdout
    # An answer says nothing: a cloud machine's metadata service gives one itself.
    assert "ERR_PROXY" not in result.stdout
    assert result.stdout.count("link-local IPv") == 2
    assert [line for line in heard if "169.254" in line or "fe80" in line] == []


# ---- check_firewall.ps1; nothing here changes the firewall


def _powershell(
    *arguments: str, **environment: str
) -> subprocess.CompletedProcess[str]:
    # Without CI, whatever the tests themselves run under.
    values = {name: value for name, value in os.environ.items() if name != "CI"}
    if arguments[0] == "-Command":  # nothing dot-sourced may reach this machine
        arguments = ("-Command", GUARD + arguments[1])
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
@pytest.mark.parametrize("script", ["check_firewall.ps1", "check_native.ps1"])
def test_the_proof_finds_every_function_it_takes_from_the_installer(
    script: str,
) -> None:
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
"calls the installer: $(@($names | Where-Object { @('New-Release', 'Invoke-Installer') -contains $_ }).Count)"
$names | Where-Object { -not (Get-Command $_ -ErrorAction SilentlyContinue) } | ForEach-Object { "missing: $_" }
""",
        BF_SCRIPT=str(FIREWALL.with_name(script)),
        BF_INSTALLER=str(FIREWALL.with_name("install.ps1")),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.split("\n")[0].strip() == "calls the installer: 1"
    assert "missing" not in result.stdout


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


@windows_only
@pytest.mark.parametrize("how", ["plain", "worker"])
def test_the_proofs_chromium_says_what_each_address_gave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.delenv("BROWSERFLEET_BROWSER_PROXY_URL", raising=False)
    script = _probe_script("ChromiumProbe", tmp_path, ".py")

    with _fake_proxy() as (port, heard):
        page = f"http://127.0.0.1:{port}/page"
        result = subprocess.run(
            [
                sys.executable,
                *("-I", "-B", "-X", "utf8"),
                *(str(script), str(ROOT), how, page, "http://no-such.invalid/"),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    assert result.returncode == 0, result.stderr
    # The second is what the proof requires of a browser that connects directly.
    assert result.stdout.splitlines() == [
        f"{page} 200",
        "http://no-such.invalid/ net::ERR_NAME_NOT_RESOLVED",
    ]
    assert heard[0].startswith("page /page ")


# ---- check_firewall.ps1: that job pages ignore Windows' own proxy settings


@contextmanager
def _fake_proxy(*mode: str) -> Generator[tuple[int, list[str]]]:
    """The stand-in proxy as CI runs it, and what it heard, once it has ended."""
    process = subprocess.Popen(
        [
            *(sys.executable, "-I", "-S", "-B"),
            *(str(FIREWALL.with_name("fake_proxy.py")), *mode),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    heard: list[str] = []
    try:
        first = process.stdout.readline()
        assert first.startswith("listening port="), first
        yield int(first.split("=")[1]), heard
    finally:
        process.kill()
        heard += process.stdout.read().splitlines()
        process.wait()


def test_the_stand_in_proxy_says_what_it_is_asked_for() -> None:
    with _fake_proxy() as (port, heard):
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": f"http://127.0.0.1:{port}"})
        )
        opener.addheaders = [("User-Agent", "the test")]
        page = opener.open("http://asked.invalid/", timeout=20).read()
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        script = direct.open(f"http://127.0.0.1:{port}/proxy.pac", timeout=20)
        kind, body = script.headers["Content-Type"], script.read().decode()
        with socket.create_connection(("127.0.0.1", port), timeout=20) as tunnel:
            tunnel.sendall(b"CONNECT secure.invalid:443 HTTP/1.1\r\n\r\n")
            refused = tunnel.recv(100)

    assert b"proxied" in page
    assert kind == "application/x-ns-proxy-autoconfig"
    assert f'"PROXY 127.0.0.1:{port}"' in body and '"DIRECT"' in body
    assert b" 502 " in refused
    assert heard[0] == "page http://asked.invalid/ the test"
    assert heard[1].startswith("script /proxy.pac ")
    assert heard[2] == "connect secure.invalid:443 -"


def _answer(port: int, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=20) as connection:
        connection.sendall(request)
        return connection.recv(100)


def test_the_stand_in_proxy_tunnels_to_this_machine_only_if_told() -> None:
    with (
        socket.create_server(("127.0.0.1", 0)) as server,
        _fake_proxy("--tunnel") as (
            port,
            heard,
        ),
    ):
        server.settimeout(20)
        target = f"127.0.0.1:{server.getsockname()[1]}"
        with socket.create_connection(("127.0.0.1", port), timeout=20) as worker:
            worker.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
            assert worker.recv(200).startswith(b"HTTP/1.1 200 ")
            api, _ = server.accept()
            with api:
                api.settimeout(20)
                worker.sendall(b"from the worker")
                assert api.recv(100) == b"from the worker"
                api.sendall(b"from the server")
                assert worker.recv(100) == b"from the server"
            assert worker.recv(100) == b""  # one side closed: so is the other
        other = _answer(port, b"CONNECT secure.invalid:443 HTTP/1.1\r\n\r\n")
        page = _answer(port, b"GET http://asked.invalid/ HTTP/1.1\r\n\r\n")

    assert b" 502 " in other and b" 200 " in page
    assert [line.rsplit(" ", 1)[0] for line in heard] == [
        f"connect {target}",
        "connect secure.invalid:443",
        "page http://asked.invalid/",
    ]


def test_the_stand_in_proxy_asks_for_a_login_if_told() -> None:
    with _fake_proxy("--login") as (port, heard):
        tunnel = _answer(port, b"CONNECT 127.0.0.1:1 HTTP/1.1\r\n\r\n")
        page = _answer(port, b"GET http://asked.invalid/ HTTP/1.1\r\n\r\n")

    assert tunnel.startswith(b"HTTP/1.1 407 ") and b" 407 " in page
    assert len(heard) == 2 and heard[0].startswith("connect 127.0.0.1:1 ")


@windows_only
def test_the_direct_connection_proofs_verdicts() -> None:
    plain = "page http://static-plain.invalid/ Agent"
    cases: list[tuple[list[str], str]] = [
        ([plain], "ok"),
        ([plain, "script /proxy.pac Agent", "page http://elsewhere.invalid/ x"], "ok"),
        # The control was not heard: whatever else was, nothing is shown.
        ([], "NO"),
        (["script /proxy.pac Agent"], "NO"),
        (["page http://script-plain.invalid/ Agent"], "NO"),
        (["page http://static-worker.invalid/ Agent"], "NO"),
        ([plain, "page http://static-worker.invalid/ Agent"], "a"),
        ([plain, "page http://static-worker.invalid/"], "a"),
    ]
    commands = "\n".join(
        "Get-ProxyVerdict 'static' @(" + ", ".join(f"'{line}'" for line in heard) + ")"
        for heard, _ in cases
    )

    result = _powershell(
        "-Command", f". $env:BF_SCRIPT\n{commands}", BF_SCRIPT=str(FIREWALL)
    )

    assert result.returncode == 0, result.stdout + result.stderr
    found = [line.split()[0] for line in result.stdout.splitlines()]
    assert found == [verdict for _, verdict in cases]
    # A silent control: the setting was in force, so it is Chromium that ignored it.
    silent = [line for line in result.stdout.splitlines() if line.startswith("NO")]
    assert all("Windows did report the proxy" in line for line in silent)


# The account's settings, in memory. Nothing here reads or writes the registry. As on
# the CI runner, what Windows reports follows its record, not the plain values.
_SETTINGS = """
$InstallRoot = 'none'
function Assert-ThrowawayMachine {}
$record = 'Connections\\DefaultConnectionSettings'
$script:store = @{
    ProxyEnable = @{ Value = 0; Kind = 'DWord' }
    ProxyOverride = @{ Value = 'before'; Kind = 'String' }
    $record = @{ Value = 'as before'; Kind = 'String' }
}
$script:stuck = ''; $script:deaf = $false; $script:policy = $null
function Read-ProxyPolicy { $script:policy }
function Read-ProxyValue($Name) { $script:store[$Name] }
function Write-ProxyValue($Name, $Entry) {
    if ($Name -eq $script:stuck) { throw 'denied' }
    if ($Entry) { $script:store[$Name] = $Entry } else { $script:store.Remove($Name) }
}
function Read-WindowsProxy { $script:store[$record].Value }
function Set-WindowsProxy($Proxy, $Script) {
    # As Windows does: the values and its record, and one that was not there.
    $script:store['ProxyEnable'] = @{ Value = 1; Kind = 'DWord' }
    $script:store['ProxyServer'] = @{ Value = $Proxy; Kind = 'String' }
    $script:store['AutoDetect'] = @{ Value = 0; Kind = 'DWord' }
    $script:store.Remove('ProxyOverride')
    if (-not $script:deaf) {
        $script:store[$record] = @{ Value = "detect=no script='$Script' proxy='$Proxy' bypass=''"; Kind = 'String' }
    }
}
$script:sent = 0
function Send-ProxyChange { $script:sent++ }
function Show($When) {
    $all = $script:store.Keys | Sort-Object | ForEach-Object { "$_=$($script:store[$_].Value)" }
    Write-Output "$When $($all -join ' ') sent=$($script:sent) failures=$($Failures.Count)"
}
"""
_BEFORE = (
    "Connections\\DefaultConnectionSettings=as before"
    " ProxyEnable=0 ProxyOverride=before"
)


def _use_windows_proxy(tmp_path: Path, change: str, body: str = "'ran'") -> list[str]:
    return run_functions(
        tmp_path,
        [FIREWALL.with_name("install.ps1"), FIREWALL],
        f"""{_SETTINGS}
{change}
try {{ Use-WindowsProxy @{{ Proxy = 'p:1' }} {{ {body} }} }} catch {{ "caught $_" }}
Show 'after'
"failures: $($Failures -join ' | ')"
""",
    ).splitlines()


@windows_only
@pytest.mark.parametrize("fails", [False, True])
def test_the_proof_puts_windows_proxy_settings_back(
    tmp_path: Path, fails: bool
) -> None:
    said = _use_windows_proxy(
        tmp_path,
        "",
        "Show 'during'" + ("; throw 'the browser died'" if fails else ""),
    )

    # Only what was asked for: the exceptions of the account must not hide the control.
    during = next(line for line in said if line.startswith("during"))
    assert "script='' proxy='p:1' bypass=''" in during
    assert "ProxyOverride" not in during
    assert ("caught the browser died" in said) == fails
    assert f"after {_BEFORE} sent=1 failures=0" in said
    # The log shows that the setting was in force before the control ran.
    reported = "Windows reports: detect=no script='' proxy='p:1' bypass=''"
    assert said.index(reported) < said.index(during)


@windows_only
def test_the_proof_says_what_windows_reports_if_it_is_not_what_was_set(
    tmp_path: Path,
) -> None:
    said = _use_windows_proxy(tmp_path, "$script:deaf = $true")

    assert "ran" not in said
    caught = next(line for line in said if line.startswith("caught"))
    assert "NOT IN FORCE" in caught and "NO POSITIVE CONTROL" not in caught
    assert "proxy='p:1'" in caught and "as before" in caught
    assert f"after {_BEFORE} sent=1 failures=0" in said


@windows_only
def test_the_proof_notices_a_proxy_setting_that_did_not_last(tmp_path: Path) -> None:
    # Else the worker's page could be direct only because the setting had gone.
    said = _use_windows_proxy(
        tmp_path, "", "$script:store[$record] = @{ Value = 'gone'; Kind = 'String' }"
    )

    caught = next(line for line in said if line.startswith("caught"))
    assert "NOT IN FORCE" in caught and "gone" in caught
    assert f"after {_BEFORE} sent=1 failures=0" in said


@windows_only
@pytest.mark.parametrize(
    ("change", "complaint"),
    [
        ("$script:stuck = 'ProxyOverride'", "ProxyOverride was not put back: denied"),
        ("$script:stuck = $record", "reports other proxy settings than before"),
        ("$script:stuck = 'AutoDetect'", "AutoDetect is not as it was"),
    ],
)
def test_the_proof_notices_proxy_settings_that_are_not_as_before(
    tmp_path: Path, change: str, complaint: str
) -> None:
    said = _use_windows_proxy(tmp_path, change)

    assert "ran" in said
    assert complaint in said[-1]


@windows_only
@pytest.mark.parametrize(
    ("policy", "runs"), [("$null", True), ("1", True), ("0", False)]
)
def test_the_proof_leaves_a_machine_wide_proxy_setting_alone(
    tmp_path: Path, policy: str, runs: bool
) -> None:
    said = _use_windows_proxy(tmp_path, f"$script:policy = {policy}")

    assert ("ran" in said) == runs
    shown = [line for line in said if line.startswith("policy ProxySettingsPerUser")]
    assert bool(shown) == (policy != "$null")
    if not runs:
        assert "ProxySettingsPerUser" in next(x for x in said if x.startswith("caught"))
        assert f"after {_BEFORE} sent=0 failures=0" in said


def _with_fake_api(tmp_path: Path, body: str, ci: str, elevated: bool) -> str:
    """What ``body`` prints with the script's own functions, which can set nothing.

    Not through run_functions, which replaces the functions this is about. The type
    that changes settings is defined first, by one that only says what it was given;
    the run ends if that fails.
    """
    script = tmp_path / "probe.ps1"
    script.write_text(
        """$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class BrowserFleetInternet
{
    public static int Set(int option, IntPtr buffer, int length)
    {
        Console.Out.WriteLine("reached " + option + " " + length);
        if (buffer == IntPtr.Zero) return 0;
        Console.Out.WriteLine("list " + Marshal.ReadInt32(buffer, 0) + " " + Marshal.ReadInt64(buffer, 8)
            + " " + Marshal.ReadInt32(buffer, 16) + " " + Marshal.ReadInt32(buffer, 20));
        IntPtr options = Marshal.ReadIntPtr(buffer, 24);
        for (int i = 0; i < Marshal.ReadInt32(buffer, 16); i++)
        {
            int kind = Marshal.ReadInt32(options, 16 * i);
            string value = kind == 1 ? Marshal.ReadInt32(options, 16 * i + 8).ToString()
                : Marshal.PtrToStringUni(Marshal.ReadIntPtr(options, 16 * i + 8)) ?? "null";
            Console.Out.WriteLine("option " + kind + " " + value);
        }
        Marshal.WriteInt32(buffer, 20, 3);
        return Environment.GetEnvironmentVariable("BF_REFUSE") == "" + option ? 87 : 0;
    }
}
"@
"""
        + "".join(
            f". '{FIREWALL.with_name(n)}'\n" for n in ("install.ps1", FIREWALL.name)
        )
        + f"function Test-Elevated {{ ${str(elevated).lower()} }}\n"
        f"$env:CI = '{ci}'\n"
        "$ProxyKey = 'Software\\BrowserFleet-no-such-key'\n"
        "function Get-NetAdapterBinding { 'reached' }\n"
        f"try {{ {body}; 'went on' }} catch {{ $_.Exception.Message }}\n",
        encoding="utf-8-sig",
    )
    result = _powershell("-File", str(script))
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@windows_only
@pytest.mark.parametrize(
    ("arguments", "options"),
    [
        (
            "'http=127.0.0.1:1' ''",
            [
                "option 1 3",
                "option 2 http=127.0.0.1:1",
                "option 3 null",
                "option 4 null",
            ],
        ),
        (
            "'' 'http://127.0.0.1:1/proxy.pac'",
            [
                "option 1 5",
                "option 2 null",
                "option 3 null",
                "option 4 http://127.0.0.1:1/proxy.pac",
            ],
        ),
    ],
)
def test_the_proxy_is_given_to_windows_as_it_documents(
    tmp_path: Path, arguments: str, options: list[str]
) -> None:
    # Read from the memory at the offsets of a 64-bit INTERNET_PER_CONN_OPTION_LISTW:
    # dwSize 0, pszConnection 8 (null: the LAN), dwOptionCount 16, dwOptionError 20,
    # pOptions 24; each option takes 16 bytes, with its value at 8.
    said = _with_fake_api(
        tmp_path,
        f"Set-WindowsProxy {arguments}",
        "true",
        True,
    ).splitlines()

    assert said == [
        "reached 75 32",
        "list 32 0 4 0",
        *options,
        "reached 39 0",
        "reached 37 0",
        "went on",
    ]


@windows_only
def test_a_proxy_that_windows_refuses_names_the_error_and_the_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BF_REFUSE", "75")
    said = _with_fake_api(tmp_path, "Set-WindowsProxy 'p:1' ''", "true", True)

    assert "went on" not in said and "reached 39" not in said
    assert "InternetSetOption 75 failed: error 87, at option 3" in said


class _IEProxyConfig(ctypes.Structure):
    _fields_ = [
        ("detect", ctypes.c_int),
        ("script", ctypes.c_void_p),
        ("proxy", ctypes.c_void_p),
        ("bypass", ctypes.c_void_p),
    ]


@windows_only
def test_the_proof_reads_what_windows_reports() -> None:
    # Read only, on this machine: the same question asked by other means.
    assert sys.platform == "win32"
    winhttp = ctypes.WinDLL("winhttp", use_last_error=True)
    config = _IEProxyConfig()
    if winhttp.WinHttpGetIEProxyConfigForCurrentUser(ctypes.byref(config)):

        def text(pointer: int | None) -> str:
            return ctypes.wstring_at(pointer) if pointer else ""

        expected = (
            f"detect={'yes' if config.detect else 'no'} script='{text(config.script)}'"
            f" proxy='{text(config.proxy)}' bypass='{text(config.bypass)}'"
        )
    else:
        expected = f"nothing (error {ctypes.get_last_error()})"

    result = _powershell(
        "-Command", ". $env:BF_SCRIPT\nRead-WindowsProxy", BF_SCRIPT=str(FIREWALL)
    )

    assert result.returncode == 0, result.stdout + result.stderr
    # Compared without showing either: they are this account's own settings.
    same = result.stdout.strip() == expected
    assert same, "the script and ctypes read different proxy settings"


@windows_only
def test_only_guarded_functions_can_set_an_internet_option(tmp_path: Path) -> None:
    # A call of a .NET type is no command, so no stand-in would stop it by itself.
    said = run_functions(
        tmp_path,
        [],
        f"""
$tree = [Management.Automation.Language.Parser]::ParseFile('{FIREWALL}', [ref]$null, [ref]$null)
$uses = $tree.FindAll({{ $args[0] -is [Management.Automation.Language.TypeExpressionAst] -and
    $args[0].TypeName.Name -eq 'BrowserFleetInternet' }}, $true)
foreach ($use in $uses) {{
    $at = $use
    while ($at -and $at -isnot [Management.Automation.Language.FunctionDefinitionAst]) {{ $at = $at.Parent }}
    if ($at) {{ "$($at.Name) $($at.Body.EndBlock.Statements[0].Extent.Text)" }} else {{ 'no function' }}
}}
""",
    ).splitlines()

    assert said
    for line in said:
        name, first = line.split(" ", 1)
        assert name in GUARDED and first == "Assert-ThrowawayMachine"


# Four adapters, in memory: the last has no IPv6 from the start. $stuck throws when it
# is switched on, $silent stays off and says nothing, $gone is away afterwards.
_ADAPTERS = """
$InstallRoot = 'none'
function Assert-ThrowawayMachine {}
$script:on = [ordered]@{ first = $true; second = $true; third = $true; never = $false }
$script:stuck = ''; $script:silent = ''; $script:gone = ''; $script:unread = $false
$script:changed = $false
function Get-NetAdapterBinding {
    [CmdletBinding()] param($ComponentID)
    if ($ComponentID -ne 'ms_tcpip6') { throw "asked for $ComponentID" }
    if ($script:changed -and $script:unread) { throw 'cannot be read' }
    foreach ($name in $script:on.Keys) {
        if ($script:changed -and $name -eq $script:gone) { continue }
        New-Object PSObject -Property @{ Name = $name; Enabled = $script:on[$name] }
    }
}
function Disable-NetAdapterBinding {
    [CmdletBinding()] param([Parameter(ValueFromPipeline)]$InputObject)
    process { $script:changed = $true; $script:on[$InputObject.Name] = $false }
}
function Enable-NetAdapterBinding {
    [CmdletBinding()] param([Parameter(ValueFromPipeline)]$InputObject)
    process {
        if ($InputObject.Name -eq $script:stuck) { Write-Error 'denied'; return }
        if ($InputObject.Name -ne $script:silent) { $script:on[$InputObject.Name] = $true }
    }
}
function Wait-MetadataAnswer {}
# One look, not a minute of them.
function Wait-Until($Seconds, $What, $Condition) {
    if (-not (& $Condition)) { throw "$What did not happen in $Seconds seconds" }
}
$script:dies = $false
function Invoke-BlockedCheck {
    if (@($script:on.Values | Where-Object { $_ }).Count) { throw 'IPv6 is still on' }
    if ($script:dies) { throw 'the browser died' }
    @{ Status = 0; Said = "ok: link-local IPv4 (169.254.169.254) is blocked: net::ERR_NETWORK_ACCESS_DENIED`n" +
        'ok: link-local IPv6 (fe80::a9fe:a9fe) has no route from this machine (net::ERR_ADDRESS_UNREACHABLE): only IPv4 proved the rule' }
}
"""


@windows_only
@pytest.mark.parametrize(
    ("change", "complaint", "left_off"),
    [
        ("", "", []),
        ("$script:dies = $true", "", []),
        ("$script:stuck = 'first'", "first was not switched on again", ["first"]),
        ("$script:silent = 'second'", "IPv6 of second", ["second"]),
        ("$script:gone = 'third'", "IPv6 of third", []),
        ("$script:unread = $true", "cannot be read", []),
        (
            "$script:dies = $true; $script:stuck = 'first'",
            "first was not switched on again",
            ["first"],
        ),
    ],
)
def test_the_proof_notices_ipv6_that_is_not_on_again(
    tmp_path: Path, change: str, complaint: str, left_off: list[str]
) -> None:
    said = run_functions(
        tmp_path,
        [FIREWALL.with_name("install.ps1"), FIREWALL],
        f"""{_ADAPTERS}
{change}
try {{ Assert-WithoutIPv6 'r' 'p'; 'passed' }} catch {{ "caught $_" }}
"off: $(@($script:on.Keys | Where-Object {{ -not $script:on[$_] }}) -join ' ')"
"failures: $($Failures -join ' | ')"
""",
    ).splitlines()

    # What the check itself found is not hidden by what could not be put back.
    assert ("caught the browser died" in said) == ("dies" in change)
    assert ("passed" in said) == ("dies" not in change)
    # One adapter that fails keeps no other off, and none is switched on that was off.
    assert f"off: {' '.join([*left_off, 'never'])}" in said
    failures = said[-1].removeprefix("failures: ")
    assert (complaint in failures) if complaint else failures == ""


@windows_only
def test_the_proof_waits_for_the_only_adapter_to_come_back(tmp_path: Path) -> None:
    # With nothing to list, the real cmdlet does not return nothing: it fails.
    said = run_functions(
        tmp_path,
        [FIREWALL.with_name("install.ps1"), FIREWALL],
        f"""$realWait = ${{function:Wait-Until}}
{_ADAPTERS}
${{function:Wait-Until}} = $realWait
$script:looks = 0
function Get-NetAdapterBinding {{
    [CmdletBinding()] param($ComponentID)
    if ($script:changed) {{
        $script:looks++
        if ($script:looks -le 2) {{ throw 'No MSFT_NetAdapterBindingSettingData objects found' }}
    }}
    New-Object PSObject -Property @{{ Name = 'first'; Enabled = $script:on['first'] }}
}}
$script:on = [ordered]@{{ first = $true }}
try {{ Assert-WithoutIPv6 'r' 'p'; 'passed' }} catch {{ "caught $_" }}
"looks: $script:looks"
"failures: $($Failures -join ' | ')"
""",
    ).splitlines()

    assert "passed" in said
    assert "looks: 3" in said
    assert said[-1].strip() == "failures:"


@windows_only
@pytest.mark.parametrize(
    "call",
    [
        "Use-WindowsProxy @{} { 'ran' }",
        "Write-ProxyValue 'ProxyEnable' $null",
        "Set-WindowsProxy 'p:1' ''",
        "Send-ProxyChange",
        "Invoke-InternetSetOption 39 ([IntPtr]::Zero) 0",
        "Assert-WithoutIPv6 'r' 'p'",
    ],
)
@pytest.mark.parametrize(("ci", "elevated"), [("true", False), ("false", True)])
def test_the_proof_changes_settings_only_on_a_throwaway_machine(
    tmp_path: Path, call: str, ci: str, elevated: bool
) -> None:
    said = _with_fake_api(tmp_path, call, ci, elevated)

    assert said.startswith("for CI only, elevated"), said


def test_ci_runs_the_firewall_proof_in_a_job_of_its_own() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    job = re.search(r"(?ms)^  windows-firewall:\n(.*?)(?=^  [a-z-]+:\n|\Z)", workflow)

    assert job, "no windows-firewall job"
    assert "runs-on: windows-latest" in job[1]
    assert "workers/windows/check_firewall.ps1" in job[1]


# ---- --all --headed: what install_headed.ps1 runs in the session of the worker's user


def _headed(
    monkeypatch: pytest.MonkeyPatch,
    *arguments: str,
    administrator: bool | OSError = False,
    problem: str | None = None,
    levels: tuple[int, ...] = (0,),
) -> tuple[int, list[str]]:
    """The exit code, and how each browser was opened. Only the desktop, the token and
    the browsers are pretended."""
    check = _load()
    opened: list[str] = []

    class Environment(_PageEnvironment):
        def __init__(self) -> None:
            super().__init__({"IPv4": DENIED, "IPv6": DENIED})

        async def launch_browser(
            self, name: str = "chromium", headless: bool = True
        ) -> _Anything:
            opened.append("headless" if headless else "headed")
            return _Anything()

        async def create_context(self, browser: object) -> Any:
            page = _Page(self.outcomes)

            async def set_content(content: str) -> None:
                pass

            monkeypatch.setattr(page, "set_content", set_content, raising=False)

            class Context:
                async def new_page(self) -> _Page:
                    return page

            return Context()

    def in_administrators() -> bool:
        if isinstance(administrator, OSError):
            raise administrator
        return administrator

    desktop = ModuleType("windows_desktop")
    state = type("State", (), {"problem": problem})
    monkeypatch.setattr(desktop, "read_desktop", state, raising=False)
    monkeypatch.setitem(
        sys.modules, "browserfleet_worker.environments.windows_desktop", desktop
    )
    monkeypatch.setattr(check, "WindowsNativeEnvironment", Environment)
    monkeypatch.setattr(check, "in_administrators", in_administrators)
    monkeypatch.setattr(check, "renderer_levels", lambda: list(levels))
    return check.main(["--all", "--headed", *arguments]), opened


@windows_only
def test_the_headed_check_opens_both_kinds_of_browser(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, opened = _headed(monkeypatch)

    lines = capsys.readouterr().out.splitlines()
    assert code == 0, lines
    assert opened == ["headless", "headless", "headed", "headed"]
    assert lines[:2] == [
        "ok: account: not an administrator",
        "ok: desktop: signed in, connected and unlocked",
    ]
    assert "ok: headed Chromium opens, sandboxed (renderer 0x0)" in lines
    assert lines[-1] == "ok: every check passed"


@windows_only
@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"administrator": True}, "FAILED: account: it is an administrator"),
        ({"administrator": OSError("no")}, "FAILED: account: its groups cannot"),
        ({"problem": "the session is locked"}, "FAILED: desktop: the session is"),
        ({"levels": (0, 0x2000)}, "FAILED: headed Chromium: "),
    ],
)
def test_the_headed_check_fails_for_each_fault(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: dict[str, Any],
    said: str,
) -> None:
    code, opened = _headed(monkeypatch, **change)

    output = capsys.readouterr().out
    assert code == 1 and said in output
    assert "every check passed" not in output
    # No window for a session or an account that will not do.
    assert ("headed" in opened) == ("levels" in change)


@windows_only
def test_only_the_test_option_lets_an_administrator_through(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _headed(monkeypatch, "--any-account", administrator=True)

    assert code == 0
    assert "an administrator, let through for a test" in capsys.readouterr().out


@windows_only
def test_membership_is_read_as_windows_reports_it() -> None:
    listed = subprocess.run(
        ["whoami.exe", "/groups", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
        check=True,
    ).stdout

    assert _load().in_administrators() == ('"S-1-5-32-544"' in listed)
