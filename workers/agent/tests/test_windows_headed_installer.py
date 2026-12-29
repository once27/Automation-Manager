"""The decisions of ``workers/windows/install_headed.ps1``, tried without administrator
rights and without touching this machine's scheduled tasks or firewall.

What it shares with install.ps1 is tested in ``test_windows_installer.py``. That a task
starts a worker in the user's session is ``check_headed.ps1``'s to show, in CI.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from windows_scripts import FIREWALL, GUARDED, TASKS, quoted, run_functions

ROOT = Path(__file__).resolve().parents[3]
WINDOWS = ROOT / "workers" / "windows"
INSTALLER = WINDOWS / "install_headed.ps1"
CI_SCRIPT = WINDOWS / "check_headed.ps1"
WORKER, CHECK = "browserfleet-headed-worker", "browserfleet-headed-check"
USER = "S-1-5-21-7-7-7-1001"
OTHER = "S-1-5-21-7-7-7-1002"

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")


def _run(
    tmp_path: Path, body: str, script: Path = INSTALLER, timeout: float = 90
) -> str:
    """What ``body`` prints, with the installer's functions defined and its two roots
    under ``tmp_path``. The space and the ampersand are deliberate."""
    return run_functions(
        tmp_path,
        [script],
        f"$InstallRoot = {quoted(tmp_path / 'Program Files & co')}\n"
        f"$DataRoot = {quoted(tmp_path / 'data')}\n$HeadedSid = '{USER}'\n{body}",
        timeout=timeout,
    )


def _result(expression: str) -> str:
    return (
        f"'RESULT ' + (ConvertTo-Json -Compress -Depth 6 -InputObject ({expression}))"
    )


def _read(said: str) -> Any:
    lines = [line for line in said.splitlines() if line.startswith("RESULT ")]
    assert lines, said
    return json.loads(lines[-1].removeprefix("RESULT "))


# --- the script itself


def test_dot_sourcing_runs_nothing_and_leaves_the_service_install_alone(
    tmp_path: Path,
) -> None:
    said = run_functions(
        tmp_path,
        [INSTALLER],
        _result(
            "@($InstallRoot, $DataRoot, $ServiceName, $CheckName, $InstallerLock, $AllowAdministrator)"
        ),
    )

    assert said.startswith("RESULT ")  # and printed nothing before that
    install, data, worker, check, lock, administrator = _read(said)
    assert install == f"{os.environ['ProgramFiles']}\\BrowserFleetHeaded"
    assert data == f"{os.environ['ProgramData']}\\BrowserFleetHeaded"
    assert (worker, check) == (WORKER, CHECK)
    assert lock == "Global\\BrowserFleetHeadedInstall"
    assert administrator is False


def test_no_test_can_reach_the_real_scheduled_tasks(tmp_path: Path) -> None:
    found = _read(
        _run(
            tmp_path,
            f"""
$names = foreach ($script in @({quoted(INSTALLER)}, {quoted(CI_SCRIPT)})) {{
    $tree = [Management.Automation.Language.Parser]::ParseFile($script, [ref]$null, [ref]$null)
    $tree.FindAll({{ $args[0] -is [Management.Automation.Language.CommandAst] }}, $true) |
        ForEach-Object {{ $_.GetCommandName() }}
}}
"""
            + _result("@($names | Select-Object -Unique)"),
        )
    )

    risky = {
        name
        for name in found
        if "scheduledtask" in name.lower() or "netfirewall" in name.lower()
    }
    assert {"Register-ScheduledTask", "Start-ScheduledTask"} <= risky
    assert risky <= set(GUARDED)
    with pytest.raises(AssertionError, match="UNEXPECTED CALL: Get-ScheduledTask"):
        _run(tmp_path, "Invoke-Cleanup @({ Remove-Task 'x' }); 'went on'")


@pytest.mark.parametrize("name", ["install_headed.ps1", "check_headed.ps1"])
def test_every_function_that_the_script_calls_exists(tmp_path: Path, name: str) -> None:
    missing = _read(
        _run(
            tmp_path,
            f"""
$tree = [Management.Automation.Language.Parser]::ParseFile({quoted(WINDOWS / name)}, [ref]$null, [ref]$null)
$names = $tree.FindAll({{ $args[0] -is [Management.Automation.Language.CommandAst] }}, $true) |
    ForEach-Object {{ $_.GetCommandName() }} | Where-Object {{ $_ }} | Select-Object -Unique
"""
            + _result(
                "@($names | Where-Object { -not (Get-Command $_ -ErrorAction SilentlyContinue) })"
            ),
            WINDOWS / name,
        )
    )

    assert missing == []


@pytest.mark.parametrize(
    ("arguments", "complaint"),
    [
        (("-Check", "-Uninstall"), "one of -Check, -Rollback and -Uninstall"),
        (("-Check", "-User", "x"), "-User goes with an install only"),
        # Its options are not lost to install.ps1's parameters of the same names.
        (("-Check", "-Proxy", "http://p:1"), "go with an install or update"),
        (("-ClearProxy", "-Proxy", "http://p:1"), "-ClearProxy goes with neither"),
    ],
)
def test_options_that_do_not_go_together_are_refused(
    arguments: tuple[str, ...], complaint: str
) -> None:
    # Before anything is looked at: CI's runner is elevated.
    done = subprocess.run(
        [
            *("powershell.exe", "-NoProfile", "-NonInteractive"),
            *("-ExecutionPolicy", "Bypass", "-File", str(INSTALLER), *arguments),
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )

    assert done.returncode == 1
    assert complaint in done.stdout, done.stdout + done.stderr


def test_powershell_7_is_answered_with_the_options_it_was_given(tmp_path: Path) -> None:
    # The installer and what it dot-sources, told that they run in PowerShell 7.
    for name in ("install.ps1", "install_headed.ps1"):
        text = (WINDOWS / name).read_text(encoding="utf-8")
        text = text.replace("$PSVersionTable.PSEdition", "'Core'")
        (tmp_path / name).write_text(text, encoding="utf-8-sig")
    (tmp_path / "a" / "b").mkdir(parents=True)
    for name in ("install.ps1", "install_headed.ps1"):
        (tmp_path / "a" / "b" / name).write_bytes((tmp_path / name).read_bytes())
    script = tmp_path / "a" / "b" / "install_headed.ps1"
    text = script.read_text(encoding="utf-8-sig")
    marker = "\nif ($HeadedRunsNow) {"
    assert text.count(marker) == 1
    script.write_text(
        text.replace(
            marker,
            "\nfunction Invoke-InWindowsPowerShell($Script, $Bound) { [Console]::WriteLine("
            '"$Script|$(@($Bound.Keys | Sort-Object | ForEach-Object { "$_=$($Bound[$_])" }) -join \'|\')"); 7 }'
            + marker,
        ),
        encoding="utf-8-sig",
    )

    done = subprocess.run(
        [
            *("powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command"),
            f"& {quoted(script)} -User 'PC\\a b' -Proxy http://p:1 -NoProxy a.b,c.d; exit $LASTEXITCODE",
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )

    assert done.returncode == 7, done.stdout + done.stderr
    assert f"{script}|NoProxy=a.b c.d|Proxy=http://p:1|User=PC\\a b" in done.stdout


# --- the task


def test_the_task_is_one_that_windows_takes_and_is_never_elevated(
    tmp_path: Path,
) -> None:
    # Windows reads it, and nothing is registered.
    task = _read(
        _run(
            tmp_path,
            """
$xml = New-TaskXml 'one & two' 'C:\\p & q\\pythonw.exe' '"-I" "a & b"' $true $false
$scheduler = New-Object -ComObject Schedule.Service
$scheduler.Connect()
$task = $scheduler.NewTask(0)
$task.XmlText = $xml
$check = $scheduler.NewTask(0)
$check.XmlText = New-TaskXml 'x' 'p' 'a' $false $true
"""
            + _result(
                "@{ priority = $task.Settings.Priority; limit = $task.Settings.ExecutionTimeLimit; "
                "enabled = $task.Settings.Enabled; battery = $task.Settings.DisallowStartIfOnBatteries; "
                "stops = $task.Settings.StopIfGoingOnBatteries; instances = $task.Settings.MultipleInstances; "
                "user = $task.Principal.UserId; logon = $task.Principal.LogonType; level = $task.Principal.RunLevel; "
                "trigger = $task.Triggers.Item(1).Type; of = $task.Triggers.Item(1).UserId; "
                "program = $task.Actions.Item(1).Path; arguments = $task.Actions.Item(1).Arguments; "
                "check = $check.Triggers.Count; checkEnabled = $check.Settings.Enabled }"
            ),
        )
    )

    assert task == {
        "priority": 5,  # 7, the usual one, is below normal
        "limit": "PT0S",
        "enabled": False,
        "battery": False,
        "stops": False,
        "instances": 2,  # IgnoreNew
        "user": USER,
        "logon": 3,  # TASK_LOGON_INTERACTIVE_TOKEN: only while signed in, no password
        "level": 0,  # least privilege
        "trigger": 9,  # at sign-in
        "of": USER,
        "program": "C:\\p & q\\pythonw.exe",
        "arguments": '"-I" "a & b"',
        "check": 0,
        "checkEnabled": True,
    }


def _split(command_line: str) -> list[str]:
    """As Windows gives a program its arguments."""
    if sys.platform != "win32":
        raise AssertionError
    shell32 = ctypes.WinDLL("shell32")
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    count = ctypes.c_int()
    found = shell32.CommandLineToArgvW(f"p {command_line}", ctypes.byref(count))
    return [str(found[index]) for index in range(1, count.value)]


def test_the_task_starts_the_releases_own_session_with_its_settings(
    tmp_path: Path,
) -> None:
    install = tmp_path / "Program Files & co"
    (install / "releases" / "r1").mkdir(parents=True)
    (install / "releases" / "r1" / ".complete").write_text("3.12.16")
    program, arguments = _read(
        _run(
            tmp_path,
            "$state = New-State 'r1' '' (New-ProxySetting 'http://p:1' 'a.b,c.d')\n"
            "$ExtraEnvironment = @{ SSL_CERT_FILE = 'C:\\c & d\\cert.pem' }\n"
            + _result(
                "@((Get-SessionProgram $state.Release), (Get-WorkerArguments $state))"
            ),
        )
    )

    python = install / "python" / "cpython-3.12.16-windows-x86_64-none"
    assert program == str(python / "pythonw.exe")
    script = install / "releases" / "r1" / "workers" / "windows" / "session.py"
    assert _split(arguments) == [
        *("-I", "-S", "-B", "-X", "utf8", str(script)),
        *("--data", str(tmp_path / "data")),
        *("--env", "BROWSERFLEET_BROWSER_PROXY_BYPASS=localhost,a.b,c.d"),
        *("--env", "BROWSERFLEET_BROWSER_PROXY_URL=http://p:1"),
        *("--env", f"BROWSERFLEET_SECRETS_DIR={tmp_path / 'data' / 'secrets'}"),
        *("--env", "HTTP_PROXY=http://p:1", "--env", "HTTPS_PROXY=http://p:1"),
        *("--env", "NO_PROXY=localhost,a.b,c.d"),
        *("--env", "SSL_CERT_FILE=C:\\c & d\\cert.pem"),
    ]


@pytest.mark.parametrize("argument", ['a"b', "C:\\folder\\"])
def test_an_argument_that_cannot_be_quoted_is_refused(
    tmp_path: Path, argument: str
) -> None:
    with pytest.raises(AssertionError, match="cannot be quoted"):
        _run(tmp_path, f"Join-Arguments @('a', {quoted(argument)})")


def test_the_installer_and_the_release_agree_on_names() -> None:
    session = (WINDOWS / "session.py").read_text(encoding="utf-8")
    installer = INSTALLER.read_text(encoding="utf-8")

    assert f'LOG_NAME = "{WORKER}.log"' in session
    assert f"$ServiceName = '{WORKER}'" in installer
    for name in ("stop-request.txt", "worker.failed", "check-temp", "check.log"):
        assert name in session and name in installer
    # A release holds what the task and the check start, and the whole browser.
    assert "+ 'workers\\windows\\session.py'" in installer
    assert "$BrowserArguments = @('chromium')" in installer


# --- the account and its session


def test_an_account_is_found_by_its_name(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        """
$me = [Security.Principal.WindowsIdentity]::GetCurrent()
"full=$((ConvertTo-UserSid $me.Name) -eq $me.User.Value)"
"back=$((Get-AccountName $me.User.Value) -eq $me.Name)"
if ($me.Name.Split('\\')[0] -eq $env:COMPUTERNAME) {
    "local=$((ConvertTo-UserSid ".\\$($me.Name.Split('\\')[1])") -eq $me.User.Value)"
} else { 'local=True' }
$administrators = (New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')).Translate([Security.Principal.NTAccount]).Value
foreach ($name in @($administrators, 'SYSTEM', 'no-such-account-here')) {
    try { ConvertTo-UserSid $name } catch { "refused: $($_.Exception.Message)" }
}
"unknown=$(Get-AccountName 'S-1-5-21-1-2-3-4')"
""",
    )

    assert "full=True" in said and "back=True" in said and "local=True" in said
    assert said.count("is not the account of a user") == 2
    assert "there is no Windows account 'no-such-account-here'" in said
    assert "unknown=S-1-5-21-1-2-3-4" in said


def test_administrators_and_sessions_are_read_from_windows(tmp_path: Path) -> None:
    administrators, sessions = _read(
        _run(tmp_path, _result("@(@(Get-AdministratorSids), @(Read-Sessions))"))
    )

    assert administrators
    assert all(sid.startswith("S-1-") for sid in administrators)
    # On a machine where nobody is signed in there is none.
    for line in sessions:
        assert re.fullmatch(r"\d+\|\d+\|-?\d+\|[^|]*\\[^|]+", line)


@pytest.mark.parametrize(
    ("sessions", "problem"),
    [
        (["1|0|1|PC\\user"], ""),
        ([], "it is not signed in"),
        (["1|0|1|PC\\other"], "it is not signed in"),
        (["1|0|1|PC\\other", "2|4|1|PC\\user"], "its desktop is not shown"),
        (["1|0|0|PC\\user"], "its session is locked"),
        (["1|0|-1|PC\\user"], "its session is locked"),  # Windows does not say
        (["2|4|0|PC\\user", "3|0|1|PC\\user"], ""),
        (["9|0|1|PC\\gone", "3|0|1|PC\\user"], ""),
    ],
)
def test_the_user_must_be_signed_in_shown_and_unlocked(
    tmp_path: Path, sessions: list[str], problem: str
) -> None:
    said = _run(
        tmp_path,
        f"""
function Read-Sessions {{ {", ".join(quoted(line) for line in sessions) or "@()"} }}
function ConvertTo-UserSid($Name) {{
    if ($Name -eq 'PC\\gone') {{ throw 'no such account' }}
    if ($Name -eq 'PC\\user') {{ '{USER}' }} else {{ '{OTHER}' }}
}}
"problem=[$(Get-SessionProblem '{USER}')]"
""",
    ).strip()

    assert (problem in said) if problem else said == "problem=[]"


# --- the whole installer, around tasks, processes and a build that are only pretended

# $sim.Running is the release whose worker runs, with what its task gives it. A release in
# $sim.Bad, or a proxy, does not stay up. $sim.Throws says which steps throw, how often;
# $sim.Kill, before which call the run ends as if it was killed.
_PRETENDED = (
    f"""{FIREWALL}{TASKS}
$sim = @{{ Running = ''; Arguments = ''; Pid = 9000001; Bad = @(); Throws = @{{}}; Kill = ''; Id = 'r1'; Age = 60
    Sessions = @('1|0|1|PC\\user'); Administrators = @('{OTHER}'); Checks = $true }}
$script:steps = New-Object Collections.ArrayList
function Note($What) {{
    [void]$script:steps.Add($What)
    if ($sim.Kill -eq $What) {{ throw (New-Object OperationCanceledException 'KILLED') }}
    $step = $What.Split(' ')[0]
    if ($sim.Throws[$step] -gt 0) {{ $sim.Throws[$step]--; throw "$step refused" }}
}}
"""
    r"""
foreach ($program in @('sc.exe', 'icacls.exe', 'taskkill.exe', 'Start-Process', 'Get-Uv')) {
    Set-Item "function:$program" ([scriptblock]::Create("Stop-UnexpectedCall '$program'"))
}
function Test-Elevated { $true }
function Lock-Installer { 'lock' }
function Unlock-Installer {}
function Read-Sessions { $sim.Sessions }
function Get-AdministratorSids { $sim.Administrators }
function ConvertTo-UserSid($Name) {
    $known = @{ 'PC\user' = 'S-1-5-21-7-7-7-1001'; 'PC\other' = 'S-1-5-21-7-7-7-1002' }
    if (-not $known.ContainsKey($Name)) { throw "there is no Windows account '$Name' here" }
    $known[$Name]
}
function Get-AccountName($Sid) { if ($Sid -like '*1001') { 'PC\user' } else { 'PC\other' } }
function Get-Uv { 'uv' }
function Invoke-Native {}
function Start-Sleep {}
function Get-FolderOwner { 'S-1-5-32-544' }
function Protect-File {}
function Grant-Listing {}
function Grant-Folder($Folder, $Sid, $Rights) { Note "grant $(Split-Path -Leaf $Folder) $Rights" }
function Remove-Access($Folder, $Sid) { Note "revoke $(Split-Path -Leaf $Folder)" }
function Reset-FolderAccess {}
function Initialize-DataFolders {
    New-Item -ItemType Directory -Force $DataRoot, "$DataRoot\config", "$DataRoot\logs", "$DataRoot\temp" | Out-Null
    Assert-SafeFolders
}
function New-Program($Path) { New-Item -ItemType Directory -Force (Split-Path $Path) | Out-Null; Write-Utf8 $Path '' }
function New-Release {
    $id = $sim.Id
    $release = Get-ReleasePath $id
    if (Get-ReleaseVersion $id) { return $id }
    New-Program "$release\.venv\Lib\site-packages\playwright\driver\node.exe"
    New-Program "$release\browsers\chromium\chrome.exe"
    New-Item -ItemType Directory -Force "$release\workers\windows" | Out-Null
    Write-Utf8 "$release\workers\windows\check.py" '["--all"]'
    Write-Utf8 "$release\.complete" '3.12.16'
    New-Program (Get-ReleasePython $id)
    $id
}
function Test-Guarded($Id) {
    $good = @($script:rules | Where-Object { Test-BlockingRule $_ } | ForEach-Object { $_.Name })
    @(Get-ExpectedRule $Id | Where-Object { $good -notcontains $_.Name }).Count -eq 0
}
function Get-ProcessesUnder($Folder) {
    if (-not $sim.Running) { return }
    $python = Get-ReleasePython $sim.Running
    New-Object PSObject -Property @{
        ProcessId = $sim.Pid; Name = 'python.exe'; ExecutablePath = $python; CreationDate = (Get-Date).AddSeconds(-$sim.Age)
        CommandLine = "$python `"$(Get-ReleasePath $sim.Running)\workers\windows\launch.py`""
    }
}
function Stop-SessionWorker {
    if ($sim.Running) { Note "stop $($sim.Running)" }
    $sim.Running = ''
}
function Get-Setting($Arguments) { if ($Arguments -match 'HTTPS_PROXY=([^"]*)') { $Matches[1] } }
$script:onStart = {
    param($Name)
    $id = [regex]::Match($script:tasks[$Name].Actions[0].Arguments, 'releases\\([^\\]+)').Groups[1].Value
    if (-not (Test-Guarded $id)) { Stop-UnexpectedCall "the start of $id without its rules" }
    $proxy = Get-Setting $script:tasks[$Name].Actions[0].Arguments
    Note "start $($Name.Split('-')[-1]) $id $proxy".Trim()
    if ($Name -eq $CheckName) {
        Write-Utf8 "$DataRoot\check-temp\check.log" $(if ($sim.Checks) { "ok: one`n$AllChecksPassed" } else { 'FAILED: one' })
        $script:tasks[$Name].Result = 0
        return
    }
    $sim.Pid++
    $sim.Running = if ($sim.Bad -contains $id -or ($proxy -and $sim.Bad -contains $proxy)) { '' } else { $id }
}
function Test-StaysRunning { Start-ScheduledTask -TaskPath '\' -TaskName $ServiceName -ErrorAction Stop; [bool]$sim.Running }
$registerTask = ${function:Register-Task}
function Register-Task($Name, $Xml) {
    if ($Name -eq $ServiceName) { Note 'register' }
    & $registerTask $Name $Xml
}
$writeRecord = ${function:Write-Record}
function Write-Record([hashtable]$State, [hashtable]$Back, [switch]$Settled) {
    Note "record $($State.Release)$(if ($Settled) { ' settled' })"
    & $writeRecord $State $Back -Settled:$Settled
}
function Show-WorkerLog {}
function Add-Config { Initialize-DataFolders; Write-Utf8 "$DataRoot\config\worker.json" '{}' }
# One run: $Id is what the checkout would build. Its steps, exit code and words.
$script:last = @{}
function Invoke-Run([string]$Action, [string]$Id = '', [hashtable]$Options = @{}, [string]$User = '') {
    if ($Id) { $sim.Id = $Id }
    $script:HeadedOptions = @{}
    if ($User) { $script:HeadedOptions['User'] = $User }
    $script:steps.Clear()
    $said = @(Invoke-Installer $Action $Options 6>&1)
    $script:last = @{ code = $said[-1]; steps = @($script:steps); said = (($said | Select-Object -SkipLast 1) -join "`n") }
}
function Get-Picture {
    $record = if (Test-Path (Get-RecordPath)) { ConvertFrom-Json (Read-Shared (Get-RecordPath)) } else { $null }
    $task = $script:tasks[$ServiceName]
    @{
        code = $script:last.code; steps = $script:last.steps; said = $script:last.said; running = $sim.Running
        tasks = @($script:tasks.Keys)
        task = $(if ($task) { [regex]::Match($task.Actions[0].Arguments, 'releases\\([^\\]+)').Groups[1].Value })
        proxy = $(if ($task) { "$(Get-Setting $task.Actions[0].Arguments)" })
        record = $record
        releases = @(Get-ChildItem (Join-Path $InstallRoot 'releases') -ErrorAction SilentlyContinue | ForEach-Object { $_.Name })
        ruled = @($script:rules | ForEach-Object { Split-Path -Leaf $_.Group } | Sort-Object -Unique)
        kept = @(Get-ChildItem $DataRoot -ErrorAction SilentlyContinue | ForEach-Object { $_.Name })
    }
}
"""
)


def _install(tmp_path: Path, body: str) -> Any:
    """The picture after ``body``, a list of runs, on a machine of its own."""
    tmp_path.mkdir(exist_ok=True)
    return _read(_run(tmp_path, _PRETENDED + body + "\n" + _result("Get-Picture")))


_FIRST = "Add-Config; Invoke-Run 'Install' 'r1' @{} 'PC\\user'\n"


def test_a_first_install_is_checked_before_the_task_exists(tmp_path: Path) -> None:
    found = _install(tmp_path, _FIRST)

    assert found["code"] == 0, found["said"]
    assert found["steps"] == [
        "grant check-temp M",
        "start check r1",
        "revoke data",  # nothing is installed yet, so the user keeps no access
        "record r1",
        "grant config RX",
        "grant logs M",
        "grant temp M",
        "grant secrets RX",
        "register",
        "start worker r1",
        "record r1 settled",
    ]
    assert found["running"] == found["task"] == "r1"
    assert found["tasks"] == [WORKER]  # the check's is gone
    assert found["record"]["user"] == USER
    assert found["record"]["settled"] and found["record"]["back"] is None
    assert "installed: release r1, for PC\\user" in found["said"]


def test_without_a_config_there_is_no_task(tmp_path: Path) -> None:
    found = _install(tmp_path, "Invoke-Run 'Install' 'r1' @{} 'PC\\user'")

    assert found["code"] == 0
    assert "there is no worker.json" in found["said"]
    assert "start check r1" in found["steps"]
    assert found["tasks"] == [] and found["record"] is None
    assert found["ruled"] == ["r1"]


@pytest.mark.parametrize(
    ("before", "user", "complaint"),
    [
        ("", "", "-User <account>"),
        ("", "PC\\nobody", "no Windows account"),
        (f"$sim.Administrators = @('{USER}')", "PC\\user", "is an administrator"),
        ("$sim.Sessions = @()", "PC\\user", "not signed in"),
        ("$sim.Sessions = @('1|4|1|PC\\user')", "PC\\user", "not shown"),
        ("$sim.Sessions = @('1|0|0|PC\\user')", "PC\\user", "is locked"),
    ],
)
def test_a_user_that_will_not_do_is_refused_before_anything_is_touched(
    tmp_path: Path, before: str, user: str, complaint: str
) -> None:
    found = _install(tmp_path, f"{before}\nInvoke-Run 'Install' 'r1' @{{}} '{user}'")

    assert found["code"] == 1 and complaint in found["said"]
    assert found["steps"] == [] and found["ruled"] == []
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "Program Files & co").exists()


@pytest.mark.parametrize("action", ["Install", "Check", "Rollback"])
def test_each_action_needs_the_user_and_a_standard_account(
    tmp_path: Path, action: str
) -> None:
    body = f"""{_FIRST}Invoke-Run 'Install' 'r2'
$sim.Sessions = @()
Invoke-Run '{action}' 'r3'
$first = $script:last.said
$sim.Sessions = @('1|0|1|PC\\user'); $sim.Administrators = @('{USER}')
Invoke-Run '{action}' 'r3'
$script:last.said = "$first`n$($script:last.said)"
"""
    found = _install(tmp_path, body)

    assert found["code"] == 1 and found["steps"] == []
    assert "not signed in" in found["said"] and "is an administrator" in found["said"]
    assert found["running"] == "r2"


def test_only_a_script_can_allow_an_administrator(tmp_path: Path) -> None:
    text = INSTALLER.read_text(encoding="utf-8")
    parameters = text[text.index("\nparam(") : text.index("\n)")]
    assert "dministrator" not in parameters

    found = _install(
        tmp_path,
        f"$sim.Administrators = @('{USER}'); $AllowAdministrator = $true\n"
        "$script:given = ''\n"
        "$start = $script:onStart\n"
        "$script:onStart = { param($Name) if ($Name -eq $CheckName) { $script:given = $script:tasks[$Name].Actions[0].Arguments }; & $start $Name }\n"
        + _FIRST
        + "$script:last.said = $script:given",
    )

    assert found["running"] == "r1"
    assert '"--check" "--any-account"' in found["said"]


def test_members_that_cannot_be_read_are_left_to_the_check(tmp_path: Path) -> None:
    found = _install(
        tmp_path, "function Get-AdministratorSids { throw 'not now' }\n" + _FIRST
    )

    assert found["code"] == 0
    assert "only the check will tell: not now" in found["said"]


def test_another_account_needs_an_uninstall_first(tmp_path: Path) -> None:
    found = _install(tmp_path, _FIRST + "Invoke-Run 'Install' 'r2' @{} 'PC\\other'")

    assert found["code"] == 1 and found["steps"] == []
    assert "is installed for PC\\user" in found["said"]
    assert found["running"] == "r1"


def test_an_update_replaces_the_release_and_keeps_one_before(tmp_path: Path) -> None:
    found = _install(
        tmp_path,
        _FIRST + "Invoke-Run 'Install' 'r2'\nInvoke-Run 'Install' 'r3'\n",
    )

    assert found["code"] == 0, found["said"]
    assert found["steps"] == [
        "grant check-temp M",
        "start check r3",
        "record r3",
        "stop r2",
        "grant config RX",
        "grant logs M",
        "grant temp M",
        "grant secrets RX",
        "register",
        "start worker r3",
        "record r3 settled",
    ]
    assert found["record"]["state"]["previous"] == "r2"
    assert found["releases"] == found["ruled"] == ["r2", "r3"]


def test_a_failed_check_changes_nothing(tmp_path: Path) -> None:
    found = _install(
        tmp_path, _FIRST + "$sim.Checks = $false\nInvoke-Run 'Install' 'r2'\n"
    )

    assert found["code"] == 1
    assert "nothing was switched" in found["said"] and "FAILED: one" in found["said"]
    assert found["steps"] == ["grant check-temp M", "start check r2"]
    assert found["running"] == found["task"] == "r1"
    assert found["tasks"] == [WORKER]
    assert "check-temp" not in found["kept"]


@pytest.mark.parametrize("fails", ["", "stop", "grant", "register", "start"])
def test_an_update_that_fails_puts_back_the_release_and_its_proxy(
    tmp_path: Path, fails: str
) -> None:
    # The step throws, or with none the worker does not stay up.
    failing = "$sim.Bad = @('r2')"
    if fails:
        failing = (
            "$check = ${function:Invoke-CheckService}\n"
            f"function Invoke-CheckService {{ & $check @args; $sim.Throws['{fails}'] = 1 }}"
        )
    found = _install(
        tmp_path,
        "Add-Config; Invoke-Run 'Install' 'r1' @{ Proxy = 'http://good:1' } 'PC\\user'\n"
        f"{failing}\nInvoke-Run 'Install' 'r2' @{{ Proxy = 'http://new:2' }}\n",
    )

    assert found["code"] == 1
    assert "Went back: release r1 is running again" in found["said"]
    if fails:
        assert f"{fails} refused" in found["said"]
    assert found["steps"][-1] == "start worker r1 http://good:1"
    # Recorded as the good one before the worker is touched again.
    settled = found["steps"].index("record r1 settled")
    assert "register" in found["steps"][settled:]
    assert (found["running"], found["task"], found["proxy"]) == (
        "r1",
        "r1",
        "http://good:1",
    )
    assert found["record"]["settled"]
    assert found["record"]["state"]["url"] == "http://good:1"
    assert "r2" in found["releases"]  # until a run that succeeds


def test_a_release_gone_back_to_gets_its_rules_first(tmp_path: Path) -> None:
    # They went between the start of the run and the going back.
    lose = "function Show-WorkerLog { Remove-BrowserFleetFirewallRules 'r1' }\n"
    found = _install(
        tmp_path, f"{_FIRST}{lose}$sim.Bad = @('r2')\nInvoke-Run 'Install' 'r2'\n"
    )

    # A start without its rules would have ended the script.
    assert found["running"] == "r1" and "r1" in found["ruled"]


def test_a_proxy_alone_that_fails_is_put_back(tmp_path: Path) -> None:
    found = _install(
        tmp_path,
        "$sim.Bad = @('http://bad:9')\n"
        "Add-Config; Invoke-Run 'Install' 'r1' @{ Proxy = 'http://good:1' } 'PC\\user'\n"
        "Invoke-Run 'Install' 'r1' @{ Proxy = 'http://bad:9' }\n",
    )

    assert found["code"] == 1 and found["proxy"] == "http://good:1"
    assert found["running"] == "r1"
    assert "http://" not in found["said"].replace("http://host:port", "")


def test_a_go_back_that_fails_too_says_what_runs(tmp_path: Path) -> None:
    found = _install(
        tmp_path, _FIRST + "$sim.Bad = @('r1', 'r2')\nInvoke-Run 'Install' 'r2'\n"
    )

    assert found["code"] == 1
    assert "did not stay running either" in found["said"]
    assert "No worker is running." in found["said"]
    assert found["record"]["state"]["release"] == "r1" and found["record"]["settled"]


@pytest.mark.parametrize("how", ["$sim.Bad = @('r1')", "$sim.Throws['start'] = 1"])
def test_a_first_install_that_fails_starts_nothing_at_sign_in(
    tmp_path: Path, how: str
) -> None:
    if "Throws" in how:
        how = (
            "$check = ${function:Invoke-CheckService}\n"
            f"function Invoke-CheckService {{ & $check @args; {how} }}\n"
        )
    found = _install(tmp_path, f"{how}\n{_FIRST}")

    assert found["code"] == 1
    assert "There is no earlier release to go back to" in found["said"]
    assert found["tasks"] == [] and found["record"] is None and not found["running"]


# A killed run cleans up nothing, so nothing after the kill may run.
_KILLED = r"""
$cleanup = ${function:Invoke-Cleanup}
function Invoke-Cleanup { if (-not $script:killed) { & $cleanup @args } }
$script:killed = $false
$realNote = ${function:Note}
function Note($What) {
    if ($script:killed) { throw 'KILLED' }
    try { & $realNote $What } catch { if ("$_" -like '*KILLED*') { $script:killed = $true }; throw }
}
"""


@pytest.mark.parametrize("bad", [True, False])
@pytest.mark.parametrize(
    "when", ["record r2", "stop r1", "register", "start worker r2", "record r2 settled"]
)
def test_a_run_killed_during_the_switch_is_finished_or_undone_by_the_next(
    tmp_path: Path, when: str, bad: bool
) -> None:
    body = f"""{_FIRST}{_KILLED}$sim.Kill = '{when}'
Invoke-Run 'Install' 'r2'
$sim.Kill = ''; $script:killed = $false; $sim.Running = ''
{"$sim.Bad = @('r2')" if bad else ""}
$between = "$($script:tasks[$ServiceName].Actions[0].Arguments -match 'r1') $(Test-Guarded 'r1')"
Invoke-Run 'Install' 'r2'
$script:last.said += "`nbetween=$between"
"""
    found = _install(tmp_path, body)

    # Whatever the task named meanwhile had its rules.
    assert re.search(r"between=\w+ True", found["said"])
    if bad:
        assert found["code"] == 1 and "Went back: release r1" in found["said"]
        assert found["running"] == found["task"] == "r1"
    else:
        assert found["code"] == 0, found["said"]
        assert found["running"] == found["task"] == "r2"
        assert found["record"]["state"]["previous"] == "r1"
    assert found["record"]["settled"]


@pytest.mark.parametrize("age", [60, 5])
def test_a_release_seen_to_stay_up_is_the_one_to_go_back_to(
    tmp_path: Path, age: int
) -> None:
    # The run that installed r2 was cut off before it could record that r2 stayed up. A
    # worker that has only just started shows nothing.
    found = _install(
        tmp_path,
        f"""{_FIRST}$sim.Throws['record'] = 0
Invoke-Run 'Install' 'r2'
$sim.Age = {age}
$record = Read-Record
Write-Record $record.State (New-State 'r1' '' (New-ProxySetting))
$sim.Bad = @('r3')
Invoke-Run 'Install' 'r3'
""",
    )

    assert found["running"] == ("r2" if age == 60 else "r1")


def test_a_disabled_task_stays_disabled(tmp_path: Path) -> None:
    disable = "$script:tasks[$ServiceName].Settings.Enabled = $false\n"
    found = _install(
        tmp_path,
        f"{_FIRST}$sim.Running = ''\n{disable}Invoke-Run 'Install' 'r2'\n",
    )

    assert found["code"] == 0
    assert "disabled by choice" in found["said"]
    assert "start worker r2" not in found["steps"]
    assert found["task"] == "r2" and not found["running"]
    # Never run, so r1 is still what a later failure goes back to.
    assert not found["record"]["settled"]
    assert found["record"]["back"]["release"] == "r1"

    found = _install(
        tmp_path / "running", _FIRST + disable + "Invoke-Run 'Install' 'r3'\n"
    )
    assert found["code"] == 1 and "disabled but still running" in found["said"]
    assert found["running"] == "r1"
    assert "register" not in found["steps"]


@pytest.mark.parametrize("ran", [True, False])
def test_a_failed_update_leaves_a_disabled_task_disabled(
    tmp_path: Path, ran: bool
) -> None:
    # Without "ran", r2 was installed while the task was disabled: nothing shows that it
    # works, so it is not what to go back to.
    before = "" if ran else "Invoke-Run 'Install' 'r2'\n"
    found = _install(
        tmp_path,
        f"{_FIRST}$sim.Running = ''\n$script:tasks[$ServiceName].Settings.Enabled = $false\n"
        f"{before}$check = ${{function:Invoke-CheckService}}\n"
        "function Invoke-CheckService { & $check @args; $sim.Throws['register'] = 1 }\n"
        "Invoke-Run 'Install' 'r3'\n"
        '$script:last.said += "`nenabled=$($script:tasks[$ServiceName].Settings.Enabled)"\n',
    )

    assert found["code"] == 1 and "register refused" in found["said"]
    assert "Went back to release r1 and left it stopped" in found["said"]
    assert "is running again" not in found["said"]
    assert "enabled=False" in found["said"]
    assert found["task"] == "r1" and not found["running"]
    assert not [step for step in found["steps"] if step.startswith("start worker")]
    record = found["record"]
    assert record["state"]["release"] == "r1" and record["back"] is None
    assert record["settled"]  # it ran, before the task was disabled


@pytest.mark.parametrize("cut_off", [True, False])
def test_a_rollback_leaves_a_disabled_task_disabled(
    tmp_path: Path, cut_off: bool
) -> None:
    # Also by the run after one that ended between the record and the task: the record
    # names r1, so that run goes to r2.
    kill = (
        f"{_KILLED}$sim.Kill = 'register'; Invoke-Run 'Rollback'\n"
        "$sim.Kill = ''; $script:killed = $false\n"
    )
    found = _install(
        tmp_path,
        f"{_FIRST}Invoke-Run 'Install' 'r2'\n$sim.Running = ''\n"
        "$script:tasks[$ServiceName].Settings.Enabled = $false\n"
        f"{kill if cut_off else ''}Invoke-Run 'Rollback'\n"
        '$script:last.said += "`nenabled=$($script:tasks[$ServiceName].Settings.Enabled)"\n',
    )

    assert found["code"] == 0 and "enabled=False" in found["said"]
    assert found["task"] == ("r2" if cut_off else "r1") and not found["running"]
    assert not [step for step in found["steps"] if step.startswith("start worker")]


def test_a_worker_started_before_the_task_was_changed_is_not_taken_for_the_new_one(
    tmp_path: Path,
) -> None:
    # The user starts the old task just before that. The release is the same, so only the
    # proxy setting tells the two workers apart.
    found = _install(
        tmp_path,
        _FIRST
        + """
$change = ${function:Register-Task}
function Register-Task($Name, $Xml) {
    if ($Name -eq $ServiceName) { $sim.Running = 'r1' }
    & $change $Name $Xml
}
Invoke-Run 'Install' 'r1' @{ Proxy = 'http://p:1' }
""",
    )

    assert found["code"] == 0 and found["proxy"] == "http://p:1"
    steps = found["steps"]
    changed = steps.index("register")
    assert steps[changed + 1 : changed + 3] == ["stop r1", "start worker r1 http://p:1"]


def test_a_task_that_someone_planted_is_not_taken_for_the_workers(
    tmp_path: Path,
) -> None:
    # Any user can register one. This one is disabled, as if by choice.
    plant = (
        "Register-ScheduledTask -TaskPath '\\' -TaskName $ServiceName "
        "-Xml (New-TaskXml 'x' 'p' 'a' $true $false)\n"
        "$script:removed = 0\n$remove = ${function:Unregister-ScheduledTask}\n"
        "function Unregister-ScheduledTask { param($TaskPath, $TaskName, [switch]$Confirm) "
        "if ($TaskName -eq $ServiceName) { $script:removed++ }; & $remove -TaskPath $TaskPath -TaskName $TaskName }\n"
    )
    found = _install(
        tmp_path, f'{plant}{_FIRST}$script:last.said += "`nremoved=$script:removed"\n'
    )

    assert found["code"] == 0 and found["running"] == "r1"
    assert "though no worker is installed" in found["said"]
    assert "removed=1" in found["said"]  # not replaced: its maker keeps rights to it


def test_rules_that_fail_at_the_switch_leave_the_worker_alone(tmp_path: Path) -> None:
    found = _install(
        tmp_path,
        _FIRST
        + """
$check = ${function:Invoke-CheckService}
function Invoke-CheckService { & $check @args; $script:rules = @($script:rules | Where-Object { $_.Group -notlike '*r2' }); $script:refuseNew = { $true } }
Invoke-Run 'Install' 'r2'
""",
    )

    assert found["code"] == 1
    assert (
        "nothing was switched" in found["said"]
        and "A worker is running." in found["said"]
    )
    assert found["running"] == found["task"] == "r1"
    assert not [step for step in found["steps"] if step.startswith(("record", "stop"))]


def test_a_rollback_swaps_the_two_releases_and_keeps_the_proxy(tmp_path: Path) -> None:
    runs = (
        _FIRST + "Invoke-Run 'Install' 'r2' @{ Proxy = 'http://p:1' }\n"
        "Invoke-Run 'Rollback'\n"
    )
    found = _install(tmp_path, runs)

    assert found["code"] == 0, found["said"]
    assert found["running"] == "r1" and found["proxy"] == "http://p:1"
    assert found["record"]["state"]["previous"] == "r2"

    found = _install(tmp_path / "again", runs + "Invoke-Run 'Rollback'\n")
    assert found["running"] == "r2"


@pytest.mark.parametrize("before", ["", _FIRST])
def test_a_rollback_with_nothing_before_is_refused(tmp_path: Path, before: str) -> None:
    found = _install(tmp_path, f"{before}Invoke-Run 'Rollback'\n")

    assert found["code"] == 1 and found["steps"] == []
    assert "no earlier release" in found["said"]


def test_the_check_leaves_the_worker_and_notices_another_task(tmp_path: Path) -> None:
    found = _install(tmp_path, _FIRST + "Invoke-Run 'Check'\n")
    assert found["code"] == 0 and "ok: release r1 passes its check" in found["said"]
    assert found["steps"] == ["grant check-temp M", "start check r1"]
    assert found["running"] == "r1"

    edited = "$script:tasks[$ServiceName].Actions[0].Arguments += ' --more'\n"
    gone = "$script:tasks.Remove($ServiceName); $sim.Running = ''\n"
    for number, change in enumerate((edited, gone)):
        found = _install(
            tmp_path / str(number), f"{_FIRST}{change}Invoke-Run 'Check'\n"
        )
        assert found["code"] == 1
        assert "does not start it as recorded" in found["said"]

    found = _install(tmp_path / "none", "Invoke-Run 'Check'\n")
    assert found["code"] == 1 and "nothing is installed" in found["said"]


def test_a_check_accepts_a_task_from_before_the_secrets_folder(tmp_path: Path) -> None:
    older = (
        "$action = $script:tasks[$ServiceName].Actions[0]\n"
        "$action.Arguments = $action.Arguments.Replace("
        """' "--env" "BROWSERFLEET_SECRETS_DIR=' + (Get-SecretsFolder) + '"', '')\n"""
    )
    note = "does not give the worker the secrets folder yet"

    found = _install(tmp_path / "older", f"{_FIRST}{older}Invoke-Run 'Check'\n")

    assert found["code"] == 0, found["said"]
    assert "ok: release r1 passes its check" in found["said"]
    assert note in found["said"]

    found = _install(tmp_path / "now", f"{_FIRST}Invoke-Run 'Check'\n")
    assert found["code"] == 0 and note not in found["said"]


def test_an_uninstall_keeps_config_logs_and_the_proxy_for_the_next(
    tmp_path: Path,
) -> None:
    first = (
        "Add-Config; Invoke-Run 'Install' 'r1' @{ Proxy = 'http://p:1' } 'PC\\user'\n"
    )
    # Nobody need be signed in for it.
    found = _install(tmp_path, first + "$sim.Sessions = @()\nInvoke-Run 'Uninstall'\n")

    assert found["code"] == 0, found["said"]
    assert found["steps"] == ["stop r1"]
    assert found["tasks"] == [] and found["ruled"] == []
    assert sorted(found["kept"]) == ["config", "logs", "proxy.json"]
    assert not (tmp_path / "Program Files & co").exists()

    found = _install(
        tmp_path / "again",
        first
        + "Invoke-Run 'Uninstall'\nInvoke-Run 'Uninstall'\nInvoke-Run 'Install' 'r2' @{} 'PC\\other'\n",
    )
    # Not refused for being another account, which may have it now.
    assert found["code"] == 1 and "PC\\other is an administrator" in found["said"]

    found = _install(
        tmp_path / "same",
        first + "Invoke-Run 'Uninstall'\nInvoke-Run 'Install' 'r2' @{} 'PC\\user'\n",
    )
    assert found["code"] == 0 and found["proxy"] == "http://p:1"
    assert "proxy.json" not in found["kept"]


def test_a_damaged_record_is_named_and_an_uninstall_goes_through_it(
    tmp_path: Path,
) -> None:
    damage = 'Write-Utf8 (Get-RecordPath) \'{"user": "secret-proxy"}\'\n'
    found = _install(
        tmp_path,
        f"{_FIRST}{damage}Invoke-Run 'Install' 'r2'\n$first = $script:last\n"
        "Invoke-Run 'Uninstall'\n$script:last.said = $first.said + $script:last.said\n",
    )

    assert "installed.json cannot be used" in found["said"]
    assert "-Uninstall" in found["said"] and "secret-proxy" not in found["said"]
    assert found["code"] == 0
    assert found["tasks"] == [] and found["releases"] == []


# --- the check's task, and what is real of the switch


@pytest.mark.parametrize(
    ("said", "code", "passes"),
    [
        ("ok: one`nok: every check passed", 0, True),
        ("ok: one", 0, False),
        ("FAILED: account: it is an administrator", 1, False),
        ("", -2147024894, False),  # the program is not there
        (None, 267011, False),  # Windows never starts it
    ],
)
def test_the_check_task_is_judged_and_always_removed(
    tmp_path: Path, said: str | None, code: int, passes: bool
) -> None:
    write = f'Write-Utf8 "$DataRoot\\check-temp\\check.log" "{said}"' if said else ""
    found = _run(
        tmp_path,
        f"""{_PRETENDED}
$realWait = ${{function:Wait-Until}}
function Wait-Until($Seconds, $What, $Condition) {{ & $realWait 0 $What $Condition }}
Initialize-DataFolders
New-Release | Out-Null
Protect-Release 'r1' 6>$null
$script:onStart = {{ param($Name) {write}; $script:tasks[$Name].Result = {code} }}
try {{ Invoke-CheckService 'r1' (New-ProxySetting); 'accepted' }} catch {{ "error: $($_.Exception.Message)" }}
"tasks=$($script:tasks.Count) temp=$(Test-Path (Join-Path $DataRoot 'check-temp'))"
""",
    )

    assert "tasks=0 temp=False" in found
    assert ("accepted" in found.split()) == passes
    if said is None:
        assert "the check starting in the session of PC\\user did not happen" in found
    elif not passes:
        assert (
            f"the check failed in the session of PC\\user (exit code {code})" in found
        )


@pytest.mark.parametrize(
    ("does", "stays"),
    [
        ("Write-Utf8 $ready $PID", True),
        # Its first attempt failed, and session.py starts it again.
        ("Write-Utf8 $failed '1'", False),
        # Another process later: it was started again meanwhile.
        ("Write-Utf8 $ready $PID; $script:then = { Write-Utf8 $ready '0' }", False),
        ("Write-Utf8 $ready $PID; $script:then = { Write-Utf8 $failed '1' }", False),
        ("", False),
    ],
)
def test_a_worker_stays_up_only_as_one_process(
    tmp_path: Path, does: str, stays: bool
) -> None:
    said = _run(
        tmp_path,
        f"""{TASKS}
$ready = Join-Path $DataRoot 'temp\\worker.ready'; $failed = Join-Path $DataRoot 'temp\\worker.failed'
New-Item -ItemType Directory (Split-Path $ready) | Out-Null
$ReadySeconds = 1; $script:then = {{}}; $script:slept = 0
function Start-Sleep {{ param($Seconds, $Milliseconds) if ($Seconds) {{ $script:slept++; if ($script:slept -eq 3) {{ & $script:then }} }} }}
$script:onStart = {{ {does} }}
function Get-CommandLine {{ "python.exe $(Get-ReleasePath 'r1')\\workers\\windows\\launch.py" }}
Register-ScheduledTask -TaskName $ServiceName -Xml '<Task><Settings><Enabled>true</Enabled></Settings><Actions><Exec><Command>p</Command><Arguments>a</Arguments></Exec></Actions></Task>'
"stays=$(Test-StaysRunning 'r1') slept=$script:slept"
try {{ Test-StaysRunning 'r2' }} catch {{ "another: $($_.Exception.Message)" }}
""",
    )

    assert f"stays={stays}" in said
    if stays:
        assert "slept=20" in said
        # The user started the task while it still named the release before.
        assert "another: the worker that started is of another release" in said


def test_the_ready_limit_leaves_time_for_both_startup_checks(tmp_path: Path) -> None:
    # Of the worker: headless and headed, 60 s each, and up to 20 s to close a browser.
    assert _read(_run(tmp_path, _result("$ReadySeconds"))) >= 2 * (60 + 20)


def test_a_command_line_is_read_from_windows(tmp_path: Path) -> None:
    said = _run(
        tmp_path, '"mine=$(Get-CommandLine $PID)"; "none=[$(Get-CommandLine 1)]"'
    )

    assert "mine=" in said and "powershell" in said.lower() and "none=[]" in said


@pytest.mark.parametrize("leaves", [True, False])
def test_a_worker_is_asked_to_stop_before_it_is_ended(
    tmp_path: Path, leaves: bool
) -> None:
    # A real process, which has nothing to do with the install but its folder's name.
    program = tmp_path / "Program Files & co" / "python.exe"
    program.parent.mkdir(parents=True)
    program.write_bytes(
        Path(os.environ["SystemRoot"], "System32/PING.EXE").read_bytes()
    )
    (tmp_path / "data").mkdir()
    said = _run(
        tmp_path,
        f"""
$process = Start-Process -FilePath {quoted(program)} -ArgumentList '-n', '60', '127.0.0.1' -PassThru -WindowStyle Hidden
[void]$process.Handle
$request = Join-Path $DataRoot 'stop-request.txt'
$script:asked = @{{}}
function Start-Sleep {{
    param($Seconds, $Milliseconds)
    $script:asked[(Read-Shared $request)] = 1
    if (${str(leaves).lower()}) {{ $process.Kill(); [void]$process.WaitForExit(5000) }}
    [Threading.Thread]::Sleep(100)
}}
# Two seconds pass between two looks.
$source = ${{function:Stop-SessionWorker}}.ToString().Replace('$watch.Elapsed.TotalSeconds', '($script:clock += 2)')
$script:clock = -2
Set-Item function:Stop-SessionWorker ([scriptblock]::Create($source))
Stop-SessionWorker
"ended=$($process.WaitForExit(5000)) asked=$($script:asked.Count)"
Stop-SessionWorker
'nothing left to stop'
""",
    )

    assert "ended=True" in said and "nothing left to stop" in said
    assert ("which did not stop" in said) == (not leaves)
    asked = int(said.split("asked=")[1].split()[0])
    assert asked == 1 if leaves else asked > 1


# --- what the user can do to the folders it may write in

# The user's program takes its step just before a file is opened to be deleted or read.
# In a PowerShell of its own, because a type can be defined only once in one.
_HOOKED = r"""
$DataFileOperations = $DataFileOperations.Replace('    const uint Folder =', '    public static Action<string> Hook; const uint Folder =')
foreach ($use in @('file = Open(data, path, DeleteAccess | WriteAttributes)', 'file = Open(data, path, ReadData)',
        'folder = Open(data, path, ReadData)', 'folder = Open(data, path, ChangeAccess)')) {
    $open = "using (SafeFileHandle $use)"
    if (-not $DataFileOperations.Contains($open)) { throw "nothing opens with $use" }
    $DataFileOperations = $DataFileOperations.Replace($open, "Hook(path); $open")
}
Add-DataFileOperations
$outside = Join-Path (Split-Path $DataRoot) 'protected'
New-Item -ItemType Directory $outside | Out-Null
Write-Utf8 "$outside\file.txt" 'only for administrators'
"""


@pytest.mark.parametrize("swapped", ["check-temp\\sub", "check-temp"])
def test_a_folder_swapped_during_a_removal_leads_nowhere(
    tmp_path: Path, swapped: str
) -> None:
    found = _read(
        run_functions(
            tmp_path,
            [INSTALLER],
            f"$DataRoot = {quoted(tmp_path / 'data')}\n{_HOOKED}\n"
            f"$folder = Join-Path $DataRoot '{swapped}'\n"
            r"""
New-Item -ItemType Directory $folder | Out-Null
Write-Utf8 "$folder\file.txt" 'of the user'
$swapped = $false
[BrowserFleetDataFiles]::Hook = [Action[string]] {
    param($Path)
    if ($script:swapped -or $Path -ne "$folder\file.txt") { return }
    $script:swapped = $true
    [IO.Directory]::Move($folder, "$DataRoot\moved")
    New-Item -ItemType Junction -Path $folder -Target $outside | Out-Null
}
$said = ''
try { Remove-Tree "$DataRoot\check-temp" } catch { $said = $_.Exception.Message }
"""
            + _result(
                "@{ swapped = $swapped; said = $said; link = (Test-Path $folder); "
                'kept = (Test-Path "$outside\\file.txt") }'
            ),
            env=os.environ,
        )
    )

    assert found["swapped"] and found["kept"]
    # Named, as it was not deleted. The junction itself is, so nothing is in the way.
    assert "file.txt: the path leads elsewhere" in found["said"]
    assert not found["link"]


@pytest.mark.parametrize(
    "step",
    ['Remove-Tree "$DataRoot\\temp"', 'Set-UserAccess "$DataRoot\\temp" "M"'],
    ids=["listing", "permissions"],
)
def test_a_folder_swapped_before_it_is_opened_leads_nowhere(
    tmp_path: Path, step: str
) -> None:
    found = _read(
        run_functions(
            tmp_path,
            [INSTALLER],
            f"$DataRoot = {quoted(tmp_path / 'data')}\n{_HOOKED}\n"
            r"""
$HeadedSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$folder = "$DataRoot\temp"
New-Item -ItemType Directory $folder | Out-Null
Write-Utf8 "$folder\file.txt" 'of the user'
function Get-Sddl { @($outside, "$outside\file.txt" | ForEach-Object { (Get-Acl -LiteralPath $_).Sddl }) -join ' ' }
$sddl = Get-Sddl
$swapped = $false
[BrowserFleetDataFiles]::Hook = [Action[string]] {
    param($Path)
    if ($script:swapped -or $Path -ne $folder) { return }
    $script:swapped = $true
    [IO.Directory]::Move($folder, "$DataRoot\moved")
    New-Item -ItemType Junction -Path $folder -Target $outside | Out-Null
}
"""
            f"try {{ {step} }} catch {{ }}\n"
            + _result(
                "@{ swapped = $swapped; same = (Get-Sddl) -ceq $sddl; "
                'kept = (Test-Path "$outside\\file.txt") }'
            ),
            env=os.environ,
        )
    )

    assert found == {"swapped": True, "same": True, "kept": True}


def test_a_stop_request_from_before_the_install_is_removed(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        r"""
$HeadedSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
function Get-FolderOwner { 'S-1-5-32-544' }
New-Item -ItemType Directory "$DataRoot\config", "$DataRoot\logs", "$DataRoot\temp", "$DataRoot\secrets" | Out-Null
Write-Utf8 "$DataRoot\stop-request.txt" 'of another user'
Invoke-Native 'icacls.exe' @($DataRoot, '/grant', "*${HeadedSid}:(RX)", '/q') | Out-Null
foreach ($folder in @('config', 'logs', 'temp', 'secrets')) { Invoke-Native 'icacls.exe' @("$DataRoot\$folder", '/grant', "*${HeadedSid}:(OI)(CI)RX", '/q') | Out-Null }
Initialize-DataFolders 6>&1 | Out-Null
"left=$(Test-Path "$DataRoot\stop-request.txt")"
""",
    )

    assert "left=False" in said


def test_a_log_swapped_before_it_is_read_is_not_shown(tmp_path: Path) -> None:
    said = run_functions(
        tmp_path,
        [INSTALLER],
        f"$DataRoot = {quoted(tmp_path / 'data')}\n{_HOOKED}\n"
        r"""
$log = "$DataRoot\logs\$ServiceName.log"
New-Item -ItemType Directory (Split-Path $log) | Out-Null
Write-Utf8 $log 'of the worker'
Write-Utf8 "$outside\$ServiceName.log" 'only for administrators'
[BrowserFleetDataFiles]::Hook = [Action[string]] {
    param($Path)
    [IO.Directory]::Move("$DataRoot\logs", "$DataRoot\moved")
    New-Item -ItemType Junction -Path "$DataRoot\logs" -Target $outside | Out-Null
    [BrowserFleetDataFiles]::Hook = [Action[string]] {}
}
try { Show-WorkerLog } catch { "refused: $($_.Exception.Message)" }
""",
        env=os.environ,
    )

    assert "was not read: the path leads elsewhere" in said
    assert "only for administrators" not in said


def test_a_file_that_is_really_another_is_not_read(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        r"""
$outside = Join-Path (Split-Path $DataRoot) 'protected'
New-Item -ItemType Directory $outside, "$DataRoot\logs", "$DataRoot\check-temp" | Out-Null
Write-Utf8 "$outside\file.txt" 'secret'
New-Item -ItemType HardLink -Path "$DataRoot\logs\hard" -Target "$outside\file.txt" | Out-Null
New-Item -ItemType Junction -Path "$DataRoot\logs\junction" -Target $outside | Out-Null
foreach ($name in @('hard', 'junction', 'junction\file.txt')) {
    try { Read-Shared "$DataRoot\logs\$name" } catch { "refused: $($_.Exception.Message)" }
}
"none=[$(Read-Shared "$DataRoot\logs\none")]"
Write-Utf8 "$DataRoot\logs\plain" 'café'
"plain=$((Read-Shared "$DataRoot\logs\plain") -ceq 'café')"
""",
    )

    assert "secret" not in said and said.count("refused: ") == 3
    assert "none=[]" in said and "plain=True" in said


def test_permissions_reach_nothing_outside_the_users_folders(tmp_path: Path) -> None:
    found = _read(
        _run(
            tmp_path,
            r"""
$HeadedSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
function Get-FolderOwner { 'S-1-5-32-544' }
function Get-Entries($Path, $Sid) {
    # Unlike Get-Acl, it needs no more than an owner has.
    @([IO.File]::GetAccessControl($Path, 'Access').GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) |
        Where-Object { $_.IdentityReference.Value -eq $Sid } | ForEach-Object { "$($_.FileSystemRights)" } | Select-Object -Unique)
}
function Get-Sddl { @($outside, "$outside\file.txt" | ForEach-Object { (Get-Acl -LiteralPath $_).Sddl }) -join ' ' }
$users = 'S-1-5-32-545'
$outside = Join-Path (Split-Path $DataRoot) 'protected'
New-Item -ItemType Directory $outside, "$DataRoot\config", "$DataRoot\logs", "$DataRoot\temp", "$DataRoot\secrets" | Out-Null
foreach ($file in @("$outside\file.txt", "$DataRoot\config\worker.json", "$DataRoot\logs\old.log")) { Write-Utf8 $file 'x' }
Invoke-Native 'icacls.exe' @($DataRoot, '/grant', "*${HeadedSid}:(RX)", '/q') | Out-Null
foreach ($folder in @('config', 'logs', 'temp', 'secrets')) { Invoke-Native 'icacls.exe' @("$DataRoot\$folder", '/grant', "*${HeadedSid}:(OI)(CI)RX", '/q') | Out-Null }
Invoke-Native 'icacls.exe' @("$DataRoot\logs", '/grant', "*${users}:(OI)(CI)R", '/q') | Out-Null
New-Item -ItemType HardLink -Path "$DataRoot\logs\hard" -Target "$outside\file.txt" | Out-Null
$sddl = Get-Sddl
Initialize-DataFolders 6>&1 | Out-Null
Grant-WorkerAccess 6>&1 | Out-Null
Initialize-DataFolders 6>&1 | Out-Null
$result = @{ outside = (Get-Sddl) -ceq $sddl; others = @(); user = @{} }
foreach ($name in @('', 'config', 'config\worker.json', 'logs', 'logs\old.log', 'temp')) {
    $path = "$DataRoot\$name".TrimEnd('\')
    $result.others += @(Get-Entries $path $users)
    $result.user["in $name"] = @(Get-Entries $path $HeadedSid)
}
Reset-FolderAccess "$DataRoot\logs" $ServiceSids 6>&1 | Out-Null
$result.after = @(Get-Entries "$DataRoot\logs" $HeadedSid) + @(Get-Entries "$DataRoot\logs\old.log" $HeadedSid)
# Who may write in a folder can make the folder itself a junction, while it is empty.
# This test may not write in the data folder either, so it opens that first, without the
# hard link: icacls would reach the file outside through it.
Invoke-Native 'icacls.exe' @($DataRoot, '/reset', '/q') | Out-Null
[IO.File]::Delete("$DataRoot\logs\hard")
[IO.Directory]::Delete("$DataRoot\temp")
New-Item -ItemType Junction -Path "$DataRoot\temp" -Target $outside | Out-Null
$result.refused = ''
try { Grant-Folder "$DataRoot\temp" $HeadedSid 'M' } catch { $result.refused = $_.Exception.Message }
$result.still = (Get-Sddl) -ceq $sddl
[IO.Directory]::Delete("$DataRoot\temp")
Invoke-Native 'icacls.exe' @($DataRoot, '/reset', '/t', '/q') | Out-Null
"""
            + _result("$result"),
        )
    )

    assert found["outside"] and found["still"]
    assert found["others"] == [] and found["after"] == []
    reads, changes = ["ReadAndExecute, Synchronize"], ["Modify, Synchronize"]
    assert found["user"] == {
        "in ": reads,
        "in config": reads,
        "in config\\worker.json": reads,
        "in logs": changes,
        "in logs\\old.log": changes,
        "in temp": changes,
    }
    assert "was not changed: it is a link" in found["refused"]


def test_what_the_user_left_is_removed_and_what_it_holds_is_named(
    tmp_path: Path,
) -> None:
    found = _read(
        _run(
            tmp_path,
            r"""
$outside = Join-Path (Split-Path $DataRoot) 'protected'
$temp = "$DataRoot\temp"
$deep = "\\?\$temp\" + (('d' * 200), ('e' * 200), 'odd. ' -join '\')
New-Item -ItemType Directory $outside, "$temp\sub" | Out-Null
Write-Utf8 "$outside\file.txt" 'keep'
New-Item -ItemType Junction -Path "$temp\sub\link" -Target $outside | Out-Null
foreach ($name in @('read-only', 'open', 'held')) { Write-Utf8 "$temp\sub\$name" 'x' }
(Get-Item "$temp\sub\read-only").IsReadOnly = $true
cmd.exe /c "mkdir `"$deep`"" | Out-Null
$open = New-Object IO.FileStream("$temp\sub\open", 'Open', 'Read', 'ReadWrite, Delete')
$held = New-Object IO.FileStream("$temp\sub\held", 'Open', 'Read', 'None')
$said = ''
try { Remove-Tree $temp } catch { $said = $_.Exception.Message }
$left = @(Get-ChildItem $temp -Recurse | ForEach-Object { $_.Name })
$held.Dispose(); $open.Dispose()
Remove-Tree $temp
Remove-Tree $temp
"""
            + _result(
                "@{ said = $said; left = $left; gone = -not (Test-Path $temp); "
                'kept = (Test-Path "$outside\\file.txt") }'
            ),
        )
    )

    assert "temp\\sub\\held" in found["said"]
    assert "sign that user out" in found["said"]
    assert found["left"] == ["sub", "held"]
    assert found["gone"] and found["kept"]


def test_a_removal_outside_the_data_folder_is_the_other_installers(
    tmp_path: Path,
) -> None:
    said = _run(
        tmp_path,
        """
function Add-DataFileOperations { throw 'not for this' }
New-Item -ItemType Directory "$InstallRoot\\a\\b", "$DataRoot-more" | Out-Null
Remove-Tree $InstallRoot
Remove-Tree "$DataRoot-more"
"left=$(Test-Path $InstallRoot)$(Test-Path "$DataRoot-more")"
""",
    )

    assert "left=FalseFalse" in said


def test_a_file_that_the_user_holds_stops_no_uninstall(tmp_path: Path) -> None:
    hold = (
        "$held = New-Object IO.FileStream(\"$DataRoot\\temp\\held\", 'Create', "
        "'Write', 'None')\n"
    )
    first = f"{_FIRST}{hold}Invoke-Run 'Uninstall'\n"
    found = _install(tmp_path, f"{first}$held.Dispose()\n")

    assert found["code"] == 1 and "temp\\held" in found["said"]
    assert found["tasks"] == [] and found["ruled"] == []
    assert not (tmp_path / "Program Files & co").exists()

    # It keeps neither the next uninstall nor the next install from its work.
    found = _install(
        tmp_path / "again", f"{first}$held.Dispose()\nInvoke-Run 'Uninstall'\n"
    )
    assert found["code"] == 0 and "temp" not in found["kept"]
    found = _install(
        tmp_path / "install",
        f"{first}Invoke-Run 'Install' 'r2' @{{}} 'PC\\user'\n$held.Dispose()\n",
    )
    assert found["code"] == 0 and found["running"] == "r2"


# --- the CI script


def test_the_ci_script_run_directly_refuses_outside_ci() -> None:
    done = subprocess.run(
        [
            *("powershell.exe", "-NoProfile", "-NonInteractive"),
            *("-ExecutionPolicy", "Bypass", "-File", str(CI_SCRIPT)),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={**os.environ, "CI": "false"},
    )

    assert done.returncode == 1
    assert "FAILED: for CI only" in done.stdout


def test_ci_runs_the_headed_check_after_the_services() -> None:
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    job = ci.split("\n  windows-native-worker:\n")[1].split("\n  dashboard:\n")[0]

    assert job.index("check_native.ps1") < job.index("check_headed.ps1")


# What check_headed.ps1 looks at, around the same pretended machine. The real run takes
# minutes to find a step that expects the wrong release.
_CI = r"""
function Get-ReadyPid($File) { if ($sim.Running) { $sim.Pid } else { 0 } }
function Get-WorkerProcesses($Python) { Get-ProcessesUnder | Where-Object { $_.ExecutablePath -eq $Python } }
function Get-SessionProcesses { Get-ProcessesUnder }
function Get-Process { param($Id) New-Object PSObject -Property @{ SessionId = 1; PriorityClass = 'Normal' } }
function Get-ProcessToken { @{ User = $HeadedSid } }
function Stop-Process { param($Id, [switch]$Force) $sim.Pid++ }
function Assert-HeadedAccess {}
function Get-AccessRules {}
function Wait-Until($Seconds, $What, $Condition) { Assert-That ((& $Condition) -or (& $Condition)) "$What did not happen" }
function Get-FakeApiEvents {}
function Wait-FakeApiEvent($Api, $From, $Pattern) { if ($Pattern -like 'registered*') { Assert-That ([bool]$sim.Running) 'no worker registered' } }
function Send-Command($Api, $Command) { if ($Command -eq 'shutdown') { $sim.Running = ''; $script:tasks[$ServiceName].Result = 267009 } }
# The result comes a moment after the process has ended.
$pretendedInfo = ${function:Get-ScheduledTaskInfo}
function Get-ScheduledTaskInfo { param($TaskPath, $TaskName) & $pretendedInfo -TaskName $TaskName; if ($TaskName -eq $ServiceName) { $script:tasks[$TaskName].Result = 0 } }
function Start-StandInProxy { $script:ProxyValues += '127.0.0.1:1111'; @{ Port = 1111; Log = '' } }
function Assert-ProxyUsed { Assert-That ((Get-Setting $script:tasks[$ServiceName].Actions[0].Arguments) -eq 'http://127.0.0.1:1111') 'the proxy was not used' }
"""


def test_the_ci_script_expects_the_releases_that_the_installer_leaves(
    tmp_path: Path,
) -> None:
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "cert.pem").write_text("", encoding="utf-8")
    said = _run(
        tmp_path,
        f"""{_PRETENDED}
$pretendedRelease = ${{function:New-Release}}
{_CI}
# Named for what is in the checkout: A, and B with the changed launcher. The launcher that
# does not start is one that says so.
function New-Release {{
    $source = [IO.File]::ReadAllText((Join-Path $SourceRoot 'workers\\windows\\launch.py'))
    $sim.Id = if ($source.Contains('# newer')) {{ 'B' }} else {{ 'A' }}
    & $pretendedRelease | Out-Null
    $launcher = Join-Path (Get-ReleasePath $sim.Id) 'workers\\windows\\launch.py'
    if (-not (Test-Path $launcher)) {{ Write-Utf8 $launcher $source }}
    $sim.Id
}}
$pretendedStart = $script:onStart
$script:onStart = {{
    param($Name)
    $sim.Bad = @('A', 'B' | Where-Object {{ (Read-Shared (Join-Path (Get-ReleasePath $_) 'workers\\windows\\launch.py')).Contains('raise SystemExit(1)') }})
    & $pretendedStart $Name
    if ($Name -eq $CheckName) {{ Write-Utf8 "$DataRoot\\check-temp\\check.log" "ok: desktop: x`nok: headed Chromium opens, sandboxed (renderer 0x0)`nok: link-local IPv4 (169.254.169.254) is blocked`n$AllChecksPassed" }}
    else {{ Write-Utf8 "$DataRoot\\logs\\$ServiceName.log" 'x' }}
}}
function ConvertTo-UserSid {{ '{USER}' }}
$sim.Administrators = @('{USER}')
$table = New-Object Collections.ArrayList
$realStep = ${{function:Step-Installer}}
function Step-Installer {{
    & $realStep @args
    $record = Read-Record
    $state = if ($record) {{ "$($record.State.Release) $($record.State.Previous)" }} else {{ '-' }}
    [void]$table.Add("$($args[0]) $state $($sim.Running)".Trim())
}}
try {{ Invoke-HeadedChecks {quoted(tmp_path / "work")} @{{ Port = 1; Events = ''; Commands = ''; Proxies = @() }}; 'ALL PASSED' }}
catch {{ "STOPPED: $($_.Exception.Message)`n$($_.ScriptStackTrace)" }}
'TABLE'
$table
""",
        CI_SCRIPT,
    )

    checks, _, table = said.partition("\nTABLE\n")
    assert checks.rstrip().endswith("ALL PASSED"), said[-3000:]
    # The action, then the recorded release, the one before it, and the one that runs.
    assert table.splitlines() == [
        "Install -",  # an administrator
        "Install -",  # no worker.json
        "Install A  A",
        "Check A  A",
        "Install A  A",  # with a proxy, during a job
        "Install B A B",
        "Rollback B A B",  # went back
        "Rollback A B A",
        "Uninstall -",
        "Uninstall -",
    ]
