"""The files that install the Windows worker, and the stand-in server that CI uses.

Whether an install works is checked on Windows by ``workers/windows/check_native.ps1``.
These keep the service definition's settings that must not be lost, and run on every
system.
"""

from __future__ import annotations

import asyncio
import csv
import importlib.util
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from uuid import uuid4
from xml.etree import ElementTree

import pytest
from browserfleet_worker.client import (
    ConnectionRejectedError,
    WorkerClient,
    WorkerTransport,
)
from browserfleet_worker.config import WorkerConfig
from windows_scripts import FIREWALL, quoted, run_functions

ROOT = Path(__file__).resolve().parents[3]
WINDOWS = ROOT / "workers" / "windows"
DEFINITION = WINDOWS / "browserfleet-worker.xml"


def _definition() -> ElementTree.Element:
    return ElementTree.fromstring(DEFINITION.read_bytes())


def _text(tag: str) -> list[str]:
    return [element.text or "" for element in _definition().iter(tag)]


@pytest.mark.parametrize(
    ("tag", "values"),
    [
        ("id", ["browserfleet-worker"]),
        ("executable", ["@PYTHON@"]),
        ("domain", ["NT SERVICE"]),
        ("user", ["browserfleet-worker"]),
        ("privilege", ["SeChangeNotifyPrivilege"]),
        ("startmode", ["Automatic"]),
        ("depend", ["Tcpip", "Dnscache"]),
        ("stopparentprocessfirst", ["true"]),
        ("stoptimeout", ["15 sec"]),
        ("resetfailure", ["5 min"]),
        ("logpath", ["@DATA@\\logs"]),
        # Never given, so that the definition cannot hold a password, nor ask for a
        # logon right for a service that does not exist yet.
        ("password", []),
        ("allowservicelogon", []),
        # Each would run something, or fetch something, beside the worker.
        ("download", []),
        ("extensions", []),
        ("stopexecutable", []),
        ("stoparguments", []),
    ],
)
def test_service_definition_setting(tag: str, values: list[str]) -> None:
    assert _text(tag) == values


def test_service_starts_the_launcher_in_isolation() -> None:
    assert _text("argument") == [
        "-I",
        "-S",
        "-B",
        "-X",
        "utf8",
        "@RELEASE@\\workers\\windows\\launch.py",
        "--config",
        "@DATA@\\config\\worker.json",
        "--log-timestamps",
    ]


def test_service_environment_is_the_agreed_one() -> None:
    environment = {
        element.attrib["name"]: element.attrib["value"]
        for element in _definition().iter("env")
    }

    assert environment == {
        "PLAYWRIGHT_BROWSERS_PATH": "@RELEASE@\\browsers",
        "TEMP": "@DATA@\\temp",
        "TMP": "@DATA@\\temp",
        "BROWSERFLEET_READY_FILE": "@DATA@\\temp\\worker.ready",
        "BROWSERFLEET_STOP_WITH_PARENT": "1",
    }


def test_service_restarts_five_times_and_then_gives_up() -> None:
    actions = [element.attrib for element in _definition().iter("onfailure")]

    assert actions == [{"action": "restart", "delay": "10 sec"}] * 5 + [
        {"action": "none"}
    ]


def test_service_definition_rotates_logs() -> None:
    [log] = _definition().iter("log")

    assert log.attrib == {"mode": "roll-by-size"}
    # The threshold is in KB. Nothing disables a stream.
    assert {child.tag: child.text for child in log} == {
        "sizeThreshold": "10240",
        "keepFiles": "8",
    }


def test_placeholders_are_the_three_the_installer_fills() -> None:
    text = DEFINITION.read_text(encoding="utf-8")

    assert set(re.findall(r"@[A-Z_]+@", text)) == {"@PYTHON@", "@RELEASE@", "@DATA@"}
    # WinSW expands %NAME% in every value.
    assert "%" not in text
    assert "--no-sandbox" not in text


def test_definition_holds_no_credential() -> None:
    names = [element.tag.lower() for element in _definition().iter()]
    names += [element.attrib["name"].lower() for element in _definition().iter("env")]

    assert not [
        name
        for name in names
        if any(word in name for word in ("credential", "password", "token", "secret"))
    ]


# --- fake_api.py, the server that check_native.ps1 runs the installed worker against


def _fake_api() -> ModuleType:
    specification = importlib.util.spec_from_file_location(
        "windows_fake_api", WINDOWS / "fake_api.py"
    )
    assert specification and specification.loader
    module = importlib.util.module_from_spec(specification)
    path = list(sys.path)
    try:
        specification.loader.exec_module(module)
    finally:
        sys.path[:] = path
    return module


CREDENTIAL = "not-a-real-windows-check-credential"


def _config(credential: str = CREDENTIAL) -> WorkerConfig:
    return WorkerConfig.model_validate(
        {
            "endpoint": "wss://localhost/api/v1/workers/connect",
            "credential": credential,
            "worker_id": str(uuid4()),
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
        }
    )


class _Executions:
    """Stands for the execution manager: a job runs until the worker is stopped."""

    def __init__(self) -> None:
        self.urls: list[str] = []
        self.workflows: list[str] = []

    def approved_workflows(self) -> list[tuple[str, str]]:
        return [("demo_extraction", "1.0.0"), ("side_effect_demo", "1.0.0")]

    def workflow_checksums(self) -> dict[str, dict[str, str]]:
        return {}

    def secret_names(self) -> list[str]:
        return []

    async def execute_job(
        self,
        dispatch: Any,
        report: Any,
        shutdown: asyncio.Event,
        cancel: asyncio.Event,
        captures: Any = None,
    ) -> Any:
        from datetime import UTC, datetime

        from browserfleet_worker.agent.execution_manager import ExecutionResult

        self.urls.append(dispatch.input["url"])
        self.workflows.append(dispatch.workflow.name)
        await shutdown.wait()
        now = datetime.now(UTC)
        return ExecutionResult(
            success=False,
            result={},
            error_code="WORKER_SHUTDOWN",
            error_message="the worker is shutting down",
            screenshot=None,
            started_at=now,
            finished_at=now,
            duration_ms=0,
        )

    async def close(self) -> None:
        pass


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(20):
        while not condition():
            await asyncio.sleep(0.05)


def _client(url: str, config: WorkerConfig, executions: _Executions) -> WorkerClient:
    """The real client, over plain ws: TLS is the script's --cert, not the protocol."""
    from websockets.asyncio.client import connect

    async def connector(config: WorkerConfig) -> WorkerTransport:
        connection = await connect(
            url,
            additional_headers={
                "Authorization": f"Worker {config.credential.get_secret_value()}"
            },
        )
        return cast(WorkerTransport, connection)

    return WorkerClient(
        config, connector=connector, execution_manager=cast(Any, executions)
    )


def test_fake_api_holds_a_job_and_hears_how_it_ended(tmp_path: Path) -> None:
    events: list[str] = []
    commands = tmp_path / "commands.txt"

    async def scenario() -> None:
        api = _fake_api().FakeApi(CREDENTIAL, commands, events.append)
        async with api.serving("127.0.0.1", 0, None) as port:
            executions = _Executions()
            client = _client(f"ws://127.0.0.1:{port}/", _config(), executions)
            running = asyncio.create_task(client.run())
            # A BOM and CRLF, as PowerShell 5.1 writes them.
            commands.write_bytes(b"\xef\xbb\xbfjob\r\n")
            await _until(lambda: bool(executions.urls))
            assert "holding" not in events  # accepted is not yet at its page
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", int(executions.urls[0].split(":")[2].split("/")[0])
            )
            writer.write(b"GET /hold HTTP/1.1\r\nHost: x\r\n\r\n")
            await _until(lambda: "holding" in events)
            with pytest.raises(TimeoutError):  # the page is never answered
                await asyncio.wait_for(reader.read(1), 0.5)
            client.request_shutdown()
            await running
            await _until(lambda: "disconnected" in events)
            writer.close()

    asyncio.run(scenario())

    assert [event.split()[0] for event in events] == [
        "registered",
        "dispatched",
        "accepted",
        "started",
        "holding",
        "failed",
        "disconnected",
    ]
    assert "failed error_code=WORKER_SHUTDOWN" in events
    assert CREDENTIAL not in json.dumps(events)


def test_fake_api_tells_the_worker_to_shut_down(tmp_path: Path) -> None:
    events: list[str] = []
    commands = tmp_path / "commands.txt"
    commands.write_text("shutdown\n", encoding="utf-8")  # before anyone is connected

    async def scenario() -> None:
        api = _fake_api().FakeApi(CREDENTIAL, commands, events.append)
        async with api.serving("127.0.0.1", 0, None) as port:
            client = _client(f"ws://127.0.0.1:{port}/", _config(), _Executions())
            async with asyncio.timeout(20):
                await client.run()  # returns by itself: the worker exits 0

    asyncio.run(scenario())

    assert "draining" in events


def test_fake_api_has_a_job_open_a_page_elsewhere(tmp_path: Path) -> None:
    events: list[str] = []
    commands = tmp_path / "commands.txt"
    commands.write_text("page\npage http://job.invalid/a\n", encoding="utf-8")
    executions = _Executions()

    async def scenario() -> None:
        api = _fake_api().FakeApi(CREDENTIAL, commands, events.append)
        async with api.serving("127.0.0.1", 0, None) as port:
            client = _client(f"ws://127.0.0.1:{port}/", _config(), executions)
            running = asyncio.create_task(client.run())
            await _until(lambda: bool(executions.urls))
            client.request_shutdown()
            await running

    asyncio.run(scenario())

    assert executions.urls == ["http://job.invalid/a"]
    # It ends with the page, unlike the one that waits for an answer.
    assert executions.workflows == ["demo_extraction"]
    assert events.count("dispatched") == 1
    assert "unknown command page" in events


def test_fake_api_shows_the_offered_modes_and_sends_headed_jobs(tmp_path: Path) -> None:
    """How a lock is followed by hand: which modes, and what became of a headed job."""
    events: list[str] = []
    commands = tmp_path / "commands.txt"
    config = _config()
    config.capabilities.execution_modes = ["headless", "headed"]
    problem: list[str | None] = [None]
    dispatched: list[Any] = []

    class Executions(_Executions):
        def headed_problem(self) -> str | None:
            return problem[0]

        async def execute_job(
            self,
            dispatch: Any,
            report: Any,
            shutdown: asyncio.Event,
            cancel: asyncio.Event,
            captures: Any = None,
        ) -> Any:
            dispatched.append(dispatch)
            return await super().execute_job(dispatch, report, shutdown, cancel)

    async def scenario() -> None:
        api = _fake_api().FakeApi(CREDENTIAL, commands, events.append)
        async with api.serving("127.0.0.1", 0, None) as port:
            client = _client(f"ws://127.0.0.1:{port}/", config, Executions())
            running = asyncio.create_task(client.run())
            problem[0] = "locked"
            commands.write_text("headed\n", encoding="utf-8")
            await _until(lambda: "refused" in events)
            client.renew_registration(["headless"])
            await _until(lambda: len(_registered(events)) == 2)
            client.renew_registration([])
            await _until(lambda: len(_registered(events)) == 3)
            problem[0] = None
            client.renew_registration(["headless", "headed"])
            await _until(lambda: len(_registered(events)) == 4)
            with commands.open("a", encoding="utf-8") as file:
                file.write("headed http://job.invalid/a\n")
            await _until(lambda: bool(dispatched))
            client.request_shutdown()
            await running

    asyncio.run(scenario())

    assert _registered(events) == [
        "headless,headed",
        "headless",
        "none",
        "headless,headed",
    ]
    [job] = dispatched
    assert job.execution.mode == "headed"
    assert (job.workflow.name, job.input["url"]) == (
        "demo_extraction",
        "http://job.invalid/a",
    )


def _registered(events: list[str]) -> list[str]:
    return [e.split(" modes=")[1] for e in events if e.startswith("registered ")]


def test_fake_api_rejects_another_credential(tmp_path: Path) -> None:
    events: list[str] = []
    wrong = "another-credential-that-is-long-enough"

    async def scenario() -> None:
        api = _fake_api().FakeApi(CREDENTIAL, tmp_path / "none.txt", events.append)
        async with api.serving("127.0.0.1", 0, None) as port:
            client = _client(f"ws://127.0.0.1:{port}/", _config(wrong), _Executions())
            with pytest.raises(ConnectionRejectedError, match="HTTP 401"):
                async with asyncio.timeout(20):
                    await client.run()

    asyncio.run(scenario())

    assert events == ["rejected"]


def test_fake_api_ignores_a_command_until_its_line_is_complete(tmp_path: Path) -> None:
    fake = _fake_api()
    commands = tmp_path / "commands.txt"
    commands.write_text("job\nshut", encoding="utf-8")

    assert fake.complete_lines(commands) == ["job"]
    assert fake.complete_lines(tmp_path / "none.txt") == []


# --- what the installer pins


def test_installer_pins_uv_and_an_exact_python() -> None:
    installer = (WINDOWS / "install.ps1").read_text(encoding="utf-8")
    pins = dict(
        re.findall(
            r"(?m)^\$(UvVersion|PythonVersion|WrapperSha256) = '([^']+)'", installer
        )
    )
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

    assert re.fullmatch(r"3\.12\.\d+", pins["PythonVersion"])
    assert f'version: "{pins["UvVersion"]}"' in ci
    assert re.fullmatch(r"[0-9a-f]{64}", pins["WrapperSha256"])
    assert "/releases/download/v2.15.0/WinSW.NET462.exe" in installer
    # One copy of the pins and of the list of files a release holds.
    check = (WINDOWS / "check_native.ps1").read_text(encoding="utf-8")
    assert not re.search(r"(?m)^\$(UvVersion|WrapperSha256|ReleaseFiles) =", check)


# --- check_native.ps1's look at the running worker's token

CHECK_SCRIPT = WINDOWS / "check_native.ps1"
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")
_SERVICE = "S-1-5-80-1-2-3-4-5"
_ADMINISTRATORS = "S-1-5-32-544"


def _powershell(tmp_path: Path, body: str) -> str:
    """What ``body`` prints, with the check's functions defined; dot-sourcing the
    script runs nothing else of it."""
    return run_functions(tmp_path, [CHECK_SCRIPT], body)


@windows_only
def test_check_native_reads_the_token_of_a_process(tmp_path: Path) -> None:
    # Its own, which whoami, started by the same process, also reports.
    found = json.loads(
        _powershell(
            tmp_path,
            """
$token = Get-ProcessToken $PID
# By its path: Git's whoami can come first on PATH.
$whoami = Join-Path $env:SystemRoot 'System32\\whoami.exe'
@{
    User       = $token.User
    Groups     = @($token.Groups)
    Privileges = @($token.Privileges)
    WhoUser    = @(& $whoami /user /fo csv /nh)
    WhoGroups  = @(& $whoami /groups /fo csv /nh)
    WhoPriv    = @(& $whoami /priv /fo csv /nh)
} | ConvertTo-Json
""",
        )
    )

    def column(lines: list[str], number: int) -> list[str]:
        return [row[number] for row in csv.reader(lines) if row]

    assert [found["User"]] == column(found["WhoUser"], 1)
    assert sorted(found["Privileges"]) == sorted(column(found["WhoPriv"], 0))
    # The integrity label is not one of the token's groups.
    groups = {
        sid for sid in column(found["WhoGroups"], 2) if not sid.startswith("S-1-16-")
    }
    assert groups and groups <= set(found["Groups"])


@windows_only
@pytest.mark.parametrize(
    ("user", "groups", "privileges", "complaint"),
    [
        (_SERVICE, ["S-1-1-0"], ["SeChangeNotifyPrivilege"], ""),
        ("S-1-5-18", ["S-1-1-0"], ["SeChangeNotifyPrivilege"], "runs as S-1-5-18"),
        (
            _SERVICE,
            ["S-1-1-0", _ADMINISTRATORS],
            ["SeChangeNotifyPrivilege"],
            "Administrators",
        ),
        (
            _SERVICE,
            ["S-1-1-0"],
            ["SeChangeNotifyPrivilege", "SeImpersonatePrivilege"],
            "SeImpersonatePrivilege",
        ),
        (_SERVICE, ["S-1-1-0"], [], "privileges are"),
    ],
)
def test_check_native_judges_the_token_of_the_worker(
    tmp_path: Path,
    user: str,
    groups: list[str],
    privileges: list[str],
    complaint: str,
) -> None:
    def array(values: list[str]) -> str:
        return "@(" + ", ".join(f"'{value}'" for value in values) + ")"

    said = _powershell(
        tmp_path,
        f"""
function Get-ProcessToken([int]$Id) {{
    @{{ User = '{user}'; Groups = {array(groups)}; Privileges = {array(privileges)} }}
}}
try {{ Assert-WorkerToken 1 '{_SERVICE}'; 'passed' }} catch {{ $_.Exception.Message }}
""",
    ).strip()

    if complaint:
        assert complaint in said
    else:
        assert said == "passed"


# --- check_native.ps1's look at the services' profiles

_LOADED_WARNING = "WARNING: $(Get-LoadedProfileWarning $CheckName 'S-1-5-80-2')"
_REMOVING = "removing the profile of $CheckName, try 1 (Loaded=False, )"


@windows_only
@pytest.mark.parametrize(
    ("installer_says", "mounted", "left", "was_there", "none_left"),
    [
        # Removed, as it should be.
        (_REMOVING, "", False, True, True),
        # The one that is accepted: loaded now, and the installer said so.
        (_LOADED_WARNING, "S-1-5-80-2", True, True, True),
        (_LOADED_WARNING, "S-1-5-80-2_Classes", True, True, True),
        # Loaded, but the installer did not say so.
        (_REMOVING, "S-1-5-80-2", True, True, False),
        ("nothing", "S-1-5-80-2", True, False, False),
        # Said, but not loaded now, or another account's.
        (_LOADED_WARNING, "", True, False, False),
        (_LOADED_WARNING, "S-1-5-80-1", True, False, False),
        (
            "WARNING: $(Get-LoadedProfileWarning $ServiceName 'S-1-5-80-1')",
            "S-1-5-80-2",
            True,
            False,
            False,
        ),
        # Never there: its absence shows nothing.
        ("nothing", "", False, False, True),
    ],
)
def test_check_native_accepts_only_a_profile_that_is_loaded_and_said_to_be(
    tmp_path: Path,
    installer_says: str,
    mounted: str,
    left: bool,
    was_there: bool,
    none_left: bool,
) -> None:
    said = _powershell(
        tmp_path,
        f"""
function Get-ServiceSid($Name) {{ if ($Name -eq $CheckName) {{ 'S-1-5-80-2' }} else {{ 'S-1-5-80-1' }} }}
function Get-MountedHives {{ 'S-1-5-18', '{mounted}' }}
function Test-ServiceProfile($Name) {{ ${str(left).lower()} }}
function Invoke-Installer($Action) {{ Write-Host 'before'; Write-Host "{installer_says}"; return 0 }}
Step-Installer 'Install' | Out-Null
try {{ Assert-ProfileWasThere $CheckName; 'there=True' }} catch {{ "there=False $($_.Exception.Message)" }}
try {{ Assert-NoServiceProfile $CheckName; 'none=True' }} catch {{ "none=False $($_.Exception.Message)" }}
# A later step that says nothing of it does not inherit the warning.
function Invoke-Installer($Action) {{ return 0 }}
Step-Installer 'Uninstall'
try {{ Assert-NoServiceProfile $CheckName; 'later=True' }} catch {{ 'later=False' }}
""",
    )

    assert f"there={was_there}" in said
    assert f"none={none_left}" in said
    assert f"later={not left}" in said


# --- check_native.ps1's look at what went through the stand-in proxy

_WORKER = "connect 127.0.0.1:7 Python/3.12 websockets/15"
_PAGE = "page http://a.invalid/ HeadlessChrome"


@windows_only
@pytest.mark.parametrize(
    ("heard", "ended", "complaint"),
    [
        ([_WORKER, _PAGE], "completed", ""),
        # Nothing, or only from before: the proxy was not used.
        ([], "completed", "connection did not go through"),
        ([_PAGE], "completed", "connection did not go through"),
        (["connect 127.0.0.1:77 x", _PAGE], "completed", "connection did not go"),
        ([_WORKER], "completed", "page did not go through"),
        ([_WORKER, "page http://b.invalid/ x"], "completed", "page did not go"),
        ([_WORKER, _PAGE], "failed error_code=X", "ended with failed"),
        ([_WORKER, _PAGE, "page http://169.254.169.254/ x"], "completed", "link-local"),
        ([_WORKER, _PAGE, "connect [fe80::a9fe:a9fe]:80 x"], "completed", "link-local"),
    ],
)
def test_check_native_shows_that_the_proxy_was_used(
    tmp_path: Path, heard: list[str], ended: str, complaint: str
) -> None:
    said = _judge(tmp_path, "Assert-ProxyUsed", [_WORKER, _PAGE], heard, ended)

    assert (complaint in said) if complaint else said == "passed"


@windows_only
@pytest.mark.parametrize(
    ("heard", "ended", "control", "complaint"),
    [
        ([], "failed error_code=WORKFLOW_ERROR", True, ""),
        ([_PAGE], "failed error_code=X", True, "went through the proxy"),
        ([_WORKER], "failed error_code=X", True, "went through the proxy"),
        # The name does not exist: a job that opened it went some other way.
        ([], "completed", True, "ended with completed"),
        # A proxy that hears nothing at all shows nothing.
        ([], "failed error_code=X", False, "NO POSITIVE CONTROL"),
    ],
)
def test_check_native_shows_that_the_proxy_was_not_used(
    tmp_path: Path, heard: list[str], ended: str, control: bool, complaint: str
) -> None:
    said = _judge(tmp_path, "Assert-ProxyUnused", [_PAGE], heard, ended, control)

    assert (complaint in said) if complaint else said == "passed"


def _judge(
    folder: Path,
    judge: str,
    before: list[str],
    heard: list[str],
    ended: str,
    control: bool = True,
) -> str:
    """What the function says of ``heard``, after what the log held ``before``."""
    log = folder / "proxy.log"
    log.write_text("".join(f"{line}\n" for line in before), encoding="utf-8")
    added = folder / "heard.txt"
    added.write_text("".join(f"{line}\n" for line in heard), encoding="utf-8")
    return _powershell(
        folder,
        f"""
$stand = @{{ Log = '{log}'; Port = 9 }}
function Add-Line($Text) {{ [IO.File]::AppendAllText($stand.Log, $Text) }}
function Open-Page($Api, $Url) {{ Add-Line ([IO.File]::ReadAllText('{added}')); '{ended}' }}
function Invoke-WebRequest {{
    param($Uri, $Proxy, [switch]$UseBasicParsing, $TimeoutSec)
    if (${str(control).lower()}) {{ Add-Line "page $Uri PowerShell`n" }}
}}
try {{ {judge} @{{ Port = 7 }} $stand {len(before)} 'http://a.invalid/' 6>$null; 'passed' }} catch {{ $_.Exception.Message }}
""",
    ).strip()


@windows_only
def test_check_native_notices_a_proxy_that_the_installer_tells(tmp_path: Path) -> None:
    said = _powershell(
        tmp_path,
        """
$ProxyValues = @('127.0.0.1:4711')
$script:text = 'proxy: the one stored'
function Invoke-Installer($Action, $Options) { Write-Host "$script:text $($Options['Proxy'])"; return 0 }
Step-Installer 'Install' 0 'the one stored' @{ Proxy = 'given' } | Out-Null
"given=$($StepSaid -join '|')"
$script:text = 'using http://127.0.0.1:4711/'
try { Step-Installer 'Install' | Out-Null; 'passed' } catch { $_.Exception.Message }
""",
    )

    assert "given=proxy: the one stored given" in said
    assert "told a proxy setting" in said and "passed" not in said.split()


# --- the whole of check_native.ps1's order of steps

# Its Invoke-Checks and the installer's own decisions, around a service, a build and a
# proxy that are only pretended. The CI job takes 13 minutes to find a step that expects
# the wrong release.
_PRETENDED = r"""
$sim = @{ State = 'Absent'; Mode = 'Absent'; Pid = 9000001; Settings = ''; Release = ''; Locked = $false; Added = '' }
foreach ($program in @('sc.exe', 'icacls.exe', 'reg.exe', 'taskkill.exe', 'Invoke-WebRequest', 'Start-Process', 'Get-WinEvent')) {
    Set-Item "function:$program" ([scriptblock]::Create("Stop-UnexpectedCall '$program'"))
}
function powershell.exe {
    $global:LASTEXITCODE = 1
    if ($sim.Locked) { 'ERROR: another install.ps1 is running' }
}
function Start-Pretended {
    $sim.Pid++
    $sim.Release = Get-CurrentRelease
    $launcher = [IO.File]::ReadAllText((Join-Path (Get-ReleasePath $sim.Release) 'workers\windows\launch.py'))
    $stays = -not $launcher.Contains('raise SystemExit(1)') -and -not (Get-AppliedProxy).Url.EndsWith(':2222') -and
        -not (Read-Shared (Join-Path $DataRoot 'config\worker.json')).Contains($WrongCredential)
    [IO.File]::AppendAllText((Join-Path $DataRoot "logs\$ServiceName.err.log"), '{"timestamp":"2026-12-23T10:00:00.000Z","level":"INFO","service":"worker","logger":"browserfleet_worker.main","message":"started"}' + "`n")
    $sim.State = if ($stays) { 'Running' } else { 'Stopped' }
}
function Invoke-Native($Program, $Arguments) {
    if ($Program -ne 'sc.exe') { return }
    switch ($Arguments[0]) {
        'start' { Assert-That ($sim.Mode -ne 'Disabled') 'started a disabled service'; Start-Pretended }
        'stop' { $sim.State = 'Stopped' }
        'config' { if ($Arguments[2] -eq 'start=') { $sim.Mode = @{ auto = 'Auto'; demand = 'Manual'; disabled = 'Disabled' }[$Arguments[3]] } }
    }
}
function Get-NativeOutput($Program, $Arguments) { Stop-UnexpectedCall $Program }
function Start-Sleep {}
function Stop-Process { param($Id, [switch]$Force) $sim.Pid++ }
function Get-CimInstance($Class, $Filter) { New-Object PSObject -Property @{ ProcessId = 8000001 } }
function Wait-Until($Seconds, $What, $Condition) { Assert-That (& $Condition) "$What did not happen" }
function Test-Elevated { $true }
function Lock-Installer { $sim.Locked = $true; 'lock' }
function Unlock-Installer($Mutex) { $sim.Locked = $false }
function Get-ServiceSid($Name) { if ($Name -eq $CheckName) { 'S-1-5-80-2' } else { 'S-1-5-80-1' } }
function Get-ServiceState($Name) { if ($Name -eq $ServiceName) { $sim.State } else { 'Absent' } }
function Get-ServiceMode($Name) { $sim.Mode }
function Get-ReadyPid($ReadyFile) { if ($sim.State -eq 'Running') { $sim.Pid } else { 0 } }
function Get-ProcessesUnder($Folder) {
    if ($sim.State -ne 'Running') { return }
    $python = Get-ReleasePython $sim.Release
    New-Object PSObject -Property @{
        ProcessId = $sim.Pid; Name = 'python.exe'; ExecutablePath = $python; CreationDate = (Get-Date).AddSeconds(-60)
        CommandLine = "$python $(Get-ReleasePath $sim.Release)\workers\windows\launch.py"
    }
}
function Get-WorkerProcesses($Python) { Get-ProcessesUnder | Where-Object { $_.ExecutablePath -eq $Python } }
function Get-ProcessHandle($Id) { New-Object PSObject | Add-Member -PassThru ScriptMethod WaitForExit { $true } }
function Assert-ExitedCleanly {}
function Assert-WorkerToken {}
function Assert-SecretAccess {}
function Assert-MemoryLimit {}
function Stop-WorkerService { if ($sim.State -ne 'Absent') { $sim.State = 'Stopped' } }
function Remove-ServiceByName($Name) { $sim.State = $sim.Mode = 'Absent' }
function Register-WorkerService($Definition) {
    if ($sim.State -eq 'Absent') { $sim.State = 'Stopped'; $sim.Mode = 'Auto' }
    $reset = ConvertTo-Seconds $Definition.DocumentElement.SelectSingleNode('resetfailure').InnerText
    $sim.Settings = "RESET_PERIOD (in seconds)    : $reset`n$('RESTART ' * 5)SeChangeNotifyPrivilege Dnscache,Tcpip"
}
function Get-Registration { $sim.Settings }
function Test-StaysRunning { Invoke-Native 'sc.exe' @('start'); $sim.State -eq 'Running' }
# Folders and who may use them.
function Get-FolderOwner { 'S-1-5-32-544' }
function Get-AccessRules {}
function Assert-Access {}
function Protect-File {}
function Remove-Access {}
function Grant-WorkerAccess {}
function Grant-Folder($Folder, $Sid) { $sim.Added = $Sid }
function Initialize-DataFolders {
    New-Item -ItemType Directory -Force $DataRoot, "$DataRoot\config", "$DataRoot\logs", "$DataRoot\temp", (Get-SecretsFolder) | Out-Null
    Assert-SafeFolders
    if ($sim.Added) { Write-Host "removed access to it: $($sim.Added)"; $sim.Added = '' }
}
# The build and the check.
function Get-MachineVariable {}
function Get-Uv { 'uv' }
function New-Program($Path) { New-Item -ItemType Directory -Force (Split-Path $Path) | Out-Null; Write-Utf8 $Path '' }
function Install-Python($Uv) {
    $python = Join-Path $InstallRoot "python\cpython-$PythonVersion-windows-x86_64-none\python.exe"
    New-Program $python
    $python
}
function Install-Dependencies($Uv, $Python, $Release) {
    if ([IO.File]::ReadAllText("$Release\workers\agent\pyproject.toml").Contains('psutil==7.2.1')) { throw 'uv sync --directory exited 1' }
    New-Program "$Release\.venv\Lib\site-packages\playwright\driver\node.exe"
    New-Program "$Release\browsers\shell\chrome-headless-shell.exe"
}
function Invoke-CheckService {
    Write-Host "removing the event log source $CheckName`nremoving the profile of $CheckName, try 1"
    Write-Host "ok: link-local IPv4 (169.254.169.254) is blocked`nok: link-local IPv6 (fe80::a9fe:a9fe) is blocked`n$AllChecksPassed"
}
function Remove-CheckService {}
function Add-ProfileLeftovers {}
function Remove-EventSource {}
function Get-MountedHives {}
function Test-ServiceProfile($Name) { $Name -eq $ServiceName -and $sim.State -ne 'Absent' }
function Test-EventSource($Name) { $Name -eq $ServiceName -and $sim.State -ne 'Absent' }
function Set-NetFirewallProfile {
    [CmdletBinding()] param($Name, $Enabled)
    ($script:profiles | Where-Object { $_.Name -eq $Name }).Enabled = "$Enabled"
}
# The server and the proxies: a worker uses the one that its definition names.
function Send-Command($Api, $Command) { if ($Command -eq 'shutdown') { $sim.State = 'Stopped' } }
function Get-FakeApiEvents {}
function Wait-FakeApiEvent {}
function Find-FakeApiEvent($Path, $From, $Pattern) {
    if ($Pattern -eq 'rejected') { 1..6 } elseif ($Pattern -like 'connect *') { 'connect' }
}
function Start-StandInProxy($Folder, $Mode) {
    $port = if ($Mode -eq '--login') { 2222 } else { 1111 }
    $script:ProxyValues += "127.0.0.1:$port"
    @{ Port = $port; Log = '' }
}
function Open-Page { 'failed ' }
function Assert-ProxyUsed($Api, $Stand) {
    Assert-That ((Get-AppliedProxy).Url -eq "http://127.0.0.1:$($Stand.Port)" -and $sim.State -eq 'Running') 'the proxy was not used'
}
function Assert-ProxyUnused { Assert-That (-not (Get-AppliedProxy).Url) 'the proxy was used' }

$names = @{}
function Get-ShortName($Id) {
    if (-not $Id) { return '-' }
    if (-not $names.ContainsKey($Id)) { $names[$Id] = [string][char](65 + $names.Count) }
    $names[$Id]
}
$table = New-Object Collections.ArrayList
$realStep = ${function:Step-Installer}
function Step-Installer {
    & $realStep @args
    $current = Get-ShortName (Get-CurrentRelease)
    $previous = Get-ShortName (Get-PreviousRelease)
    $there = @(Get-ChildItem (Join-Path $InstallRoot 'releases') -Force -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -ne '.staging' } | ForEach-Object { Get-ShortName $_.Name } | Sort-Object) -join ''
    [void]$table.Add("$($args[0]) $current $previous $there")
}
$checks = ${function:Invoke-Checks}.ToString().Replace('[Diagnostics.EventLog]::SourceExists(', '(Test-EventSource ')
Set-Item function:Invoke-Checks ([scriptblock]::Create($checks))
"""


@windows_only
def test_check_native_expects_the_releases_that_the_installer_leaves(
    tmp_path: Path,
) -> None:
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "cert.pem").write_text("", encoding="utf-8")
    said = run_functions(
        tmp_path,
        [CHECK_SCRIPT],
        f"""{FIREWALL}
$InstallRoot = {quoted(tmp_path / "install")}
$DataRoot = {quoted(tmp_path / "data")}
{_PRETENDED}
try {{ Invoke-Checks {quoted(tmp_path / "work")} @{{ Port = 1; Events = ''; Commands = ''; Proxies = @() }}; 'ALL PASSED' }}
catch {{ "STOPPED: $($_.Exception.Message)`n$($_.ScriptStackTrace)" }}
'TABLE'
$table
""",
    )

    checks, _, table = said.partition("\nTABLE\n")
    assert checks.rstrip().endswith("ALL PASSED"), said[-3000:]
    # The action, then the current release, the one before it, and those on disk: A is the
    # checkout's, B cannot be built, C is the newer one with the other Python, and D does
    # not start. What failed stays on disk until the next switch that succeeds.
    assert table.splitlines() == [
        "Install A - A",  # no worker.json
        "Install A - A",
        "Check A - A",  # access added by hand
        "Check A - A",  # rules taken away
        "Install A - A",  # a junction
        "Install A - A",  # the firewall is off
        "Check A - A",
        "Install A - AB",  # the build fails
        "Install C A AC",  # the update
        "Rollback A C AC",
        "Install A C ACD",  # went back
        "Rollback A C ACD",  # refused: from before the firewall check
        "Rollback A C ACD",  # went back
        "Install A - ACD",  # a cut-off switch: went back
        "Install C A ACD",  # disabled
        "Install C A ACD",  # refused: disabled and running
        "Install A C AC",
        "Install A C AC",  # with a proxy
        "Rollback C A AC",  # keeps it
        "Install C A AC",  # a proxy that wants a login: went back
        "Uninstall - - ",
        "Uninstall - - ",
        "Uninstall - - ",
        "Install A - A",
        "Install A - A",  # -ClearProxy
    ]
