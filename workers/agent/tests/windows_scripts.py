"""Runs functions of ``workers/windows/*.ps1`` that must not reach this machine.

CI's runners are elevated, so a test that forgot a stand-in would change the real
firewall, or register a real scheduled task, there. Every script run through here has all commands that read or change it
replaced by ones that end the run: throwing is not enough, because the installer
catches and goes on. A test that needs the firewall defines ``FIREWALL``, or its own
stand-ins, over them, and one that needs scheduled tasks ``TASKS``. The proxy setting can
be written only below a ``$DataRoot`` of the test's own.
"""

from __future__ import annotations

import atexit
import json
import queue
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

GUARDED = (
    *(
        f"{verb}-NetFirewall{noun}"
        for noun in ("Rule", "Profile", "Setting")
        for verb in ("Get", "Set", "New", "Remove", "Enable", "Disable", "Copy")
    ),
    "Rename-NetFirewallRule",
    "Show-NetFirewallRule",
    *(
        f"{verb}-NetFirewall{kind}Filter"
        for kind in ("Address", "Application", "Port")
        for verb in ("Get", "Set")
    ),
    "netsh",
    "netsh.exe",
    # check_firewall.ps1's other changes to its machine.
    *(f"{verb}-NetAdapterBinding" for verb in ("Get", "Set", "Enable", "Disable")),
    "Read-ProxyValue",
    "Write-ProxyValue",
    "Send-ProxyChange",
    "Read-ProxyPolicy",
    "Read-WindowsProxy",
    "Set-WindowsProxy",
    "Invoke-InternetSetOption",
    # install_headed.ps1's tasks. Reading too: what is on this machine decides no test.
    *(
        f"{verb}-ScheduledTask"
        for verb in (
            *("Get", "Set", "New", "Register", "Unregister"),
            *("Start", "Stop", "Enable", "Disable", "Export"),
        )
    ),
    "Get-ScheduledTaskInfo",
    "schtasks",
    "schtasks.exe",
)
_UNEXPECTED = "UNEXPECTED CALL: "
GUARD = "\n".join(
    [
        "function Stop-UnexpectedCall($What) {",
        f"    [Console]::Out.WriteLine('{_UNEXPECTED}' + $What); [Console]::Out.Flush()",
        "    [Environment]::Exit(97)",
        "}",
        *(f"function {name} {{ Stop-UnexpectedCall '{name}' }}" for name in GUARDED),
        # install.ps1's one function that writes or removes proxy.json: allowed in a
        # folder of the test's own only.
        "$script:realWriteProxyFile = ${function:Write-ProxyFile}",
        "function Write-ProxyFile($Text) {",
        "    if ($DataRoot -like (Join-Path $env:ProgramData 'BrowserFleet*')) {",
        "        Stop-UnexpectedCall 'Write-ProxyFile'",
        "    }",
        "    & $script:realWriteProxyFile $Text",
        "}",
        "",
    ]
)

# A firewall in memory. $rules holds the rules, $calls what was asked of it, in order.
# $refuseNew and $refuseSet are asked whether a call is to fail; $keep, whether
# a new rule is there afterwards.
FIREWALL = r"""
$script:rules = @()
$script:calls = New-Object Collections.ArrayList
$script:refuseNew = { $false }
$script:refuseSet = { $false }
$script:keep = { $true }
$script:profiles = @('Domain', 'Private', 'Public' | ForEach-Object {
        New-Object PSObject -Property @{ Name = $_; Enabled = 'True'; AllowLocalFirewallRules = 'NotConfigured' } })
function Get-NetFirewallProfile {
    [CmdletBinding()] param($PolicyStore)
    if ($PolicyStore -ne 'ActiveStore') { throw "asked for $PolicyStore" }
    $script:profiles
}
function Get-NetFirewallRule {
    [CmdletBinding()] param($PolicyStore)
    if ($PolicyStore -ne 'PersistentStore') { throw "asked for $PolicyStore" }
    # Copies, as the real one gives.
    $script:rules | ForEach-Object { $_ | Select-Object * }
}
function New-NetFirewallRule {
    [CmdletBinding()] param([Parameter(Mandatory)]$Name, $DisplayName, $Group, $Direction, $Action, $Program,
        $RemoteAddress, $RemotePort, $Profile, $Protocol, $Enabled, $LocalUser, $Service)
    [void]$script:calls.Add("new $Name")
    if (@($script:rules | Where-Object { $_.Name -eq $Name }).Count) { throw "$Name exists" }
    if (& $script:refuseNew $Program $RemotePort) { throw 'refused' }
    if (-not (& $script:keep $Program)) { return }
    $script:rules += New-Object PSObject -Property @{
        Name = $Name; DisplayName = $DisplayName; Group = $Group; Direction = "$Direction"
        Action = "$Action"; Program = $Program; RemoteAddress = @($RemoteAddress)
        Profile = "$Profile"; Protocol = $Protocol; Enabled = "$Enabled"
        Identity = "$LocalUser$Service"; RemotePort = @($RemotePort | Where-Object { $_ })
    }
}
function Set-NetFirewallRule {
    [CmdletBinding()] param([Parameter(Mandatory)][string]$Name, $Enabled, $Action, $Direction, $Profile)
    [void]$script:calls.Add("set $Name")
    if (& $script:refuseSet $Name) { throw 'refused' }
    foreach ($rule in @($script:rules | Where-Object { $_.Name -eq $Name })) {
        foreach ($setting in @('Enabled', 'Action', 'Direction', 'Profile')) {
            if ($PSBoundParameters.ContainsKey($setting)) { $rule.$setting = "$($PSBoundParameters[$setting])" }
        }
    }
}
# By name only: the real one, given no selection, is not limited to these rules.
function Remove-NetFirewallRule {
    [CmdletBinding()] param([Parameter(Mandatory)][string]$Name)
    [void]$script:calls.Add("remove $Name")
    $script:rules = @($script:rules | Where-Object { $_.Name -ne $Name })
}
"""

# A Task Scheduler in memory: $tasks holds the tasks by name. $onStart is run with the
# name of a task that is started.
TASKS = r"""
$script:tasks = @{}
$script:onStart = {}
function Get-ScheduledTask {
    [CmdletBinding()] param($TaskPath, $TaskName)
    if ($TaskPath -ne '\') { throw "asked for $TaskPath" }
    if ($script:tasks.ContainsKey($TaskName)) { return $script:tasks[$TaskName] }
    Write-Error -Category ObjectNotFound "no task $TaskName"
}
function Register-ScheduledTask {
    [CmdletBinding()] param($TaskPath, [Parameter(Mandatory)]$TaskName, $Xml, [switch]$Force)
    if ($script:tasks.ContainsKey($TaskName) -and -not $Force) { throw "$TaskName exists" }
    $task = ([Xml]$Xml).Task
    $script:tasks[$TaskName] = New-Object PSObject -Property @{
        TaskName = $TaskName; Xml = $Xml; Result = 267011
        Settings = New-Object PSObject -Property @{ Enabled = $task.Settings.Enabled -eq 'true' }
        Actions = @(New-Object PSObject -Property @{ Execute = $task.Actions.Exec.Command; Arguments = $task.Actions.Exec.Arguments })
    }
}
function Unregister-ScheduledTask {
    [CmdletBinding(SupportsShouldProcess)] param($TaskPath, [Parameter(Mandatory)]$TaskName)
    if (-not $script:tasks.ContainsKey($TaskName)) { throw "there is no $TaskName" }
    $script:tasks.Remove($TaskName)
}
function Start-ScheduledTask {
    [CmdletBinding()] param($TaskPath, [Parameter(Mandatory)]$TaskName)
    if (-not $script:tasks[$TaskName].Settings.Enabled) { throw "$TaskName is disabled" }
    & $script:onStart $TaskName
}
function Get-ScheduledTaskInfo {
    [CmdletBinding()] param($TaskPath, [Parameter(Mandatory)]$TaskName)
    New-Object PSObject -Property @{ LastTaskResult = $script:tasks[$TaskName].Result }
}
"""


def quoted(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


_POWERSHELL = (
    *("powershell.exe", "-NoProfile", "-NonInteractive"),
    *("-ExecutionPolicy", "Bypass", "-File"),
)
_ENDED = "PROBE ENDED "
_FINISHED = "$global:bfHostFinished = $true\n"

# Runs one script after another, as starting PowerShell takes longer than most of them.
# Each has a script scope of its own, so its functions and variables end with it. The
# environment and the folder are put back, and new global names are removed; the values
# of global names that were there before, and .NET's own settings, are not. A script
# that ends the process (a guard, a "killed" run) ends this one, and the next gets a
# new one.
_HOST = r"""
$bfHostFolder = (Get-Location).Path
$bfHostGlobals = $null
function Get-BfHostGlobals {
    Get-ChildItem function: | Where-Object { -not $_.Source } | ForEach-Object { "function:$($_.Name)" }
    Get-ChildItem alias: | Where-Object { -not $_.Source } | ForEach-Object { "alias:$($_.Name)" }
    Get-Variable -Scope Global | ForEach-Object { "variable:$($_.Name)" }
}
function Reset-BfHost($Environment) {
    foreach ($name in @([Environment]::GetEnvironmentVariables().Keys)) {
        if (-not $Environment.Contains($name)) { [Environment]::SetEnvironmentVariable($name, $null) }
    }
    foreach ($name in @($Environment.Keys)) { [Environment]::SetEnvironmentVariable($name, $Environment[$name]) }
    Set-Location -LiteralPath $bfHostFolder
    foreach ($name in @(Get-BfHostGlobals | Where-Object { $bfHostGlobals -notcontains $_ })) {
        Remove-Item -LiteralPath $name -Force -ErrorAction SilentlyContinue
    }
}
$bfHostEnvironment = [Environment]::GetEnvironmentVariables()
$bfHostPath = $bfHostLine = $bfHostCode = $global:bfHostFinished = $null
$bfHostGlobals = @(Get-BfHostGlobals) + 'variable:Error' + 'variable:Matches'
while ($null -ne ($bfHostLine = [Console]::In.ReadLine())) {
    $bfHostPath = ConvertFrom-Json $bfHostLine
    $bfHostCode = 0
    $global:bfHostFinished = $false
    try {
        & $bfHostPath | Out-Default
        # "exit" ends only the script here, and its code cannot be told from a program's.
        if (-not $global:bfHostFinished) { throw "$bfHostPath ended before its last line" }
    } catch {
        $bfHostCode = 1
        [Console]::Error.WriteLine("$_`n$($_.InvocationInfo.PositionMessage)`n$($_.ScriptStackTrace)")
    }
    Reset-BfHost $bfHostEnvironment
    [Console]::Out.WriteLine("`nPROBE ENDED $bfHostCode")
    [Console]::Out.Flush()
}
"""


class _Host:
    def __init__(self) -> None:
        self._folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        script = Path(self._folder.name) / "host.ps1"
        script.write_text(_HOST, encoding="utf-8-sig")
        self._errors = Path(self._folder.name) / "errors.log"
        with self._errors.open("w") as errors:
            self._process = subprocess.Popen(
                [*_POWERSHELL, str(script)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errors,
                text=True,
            )
        self._lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def alive(self) -> bool:
        return self._process.poll() is None

    def run(self, script: Path, timeout: float) -> tuple[int, str, str]:
        """The exit code and what was written to each stream."""
        assert self._process.stdin is not None
        seen = self._errors.stat().st_size
        self._process.stdin.write(json.dumps(str(script)) + "\n")  # ASCII
        self._process.stdin.flush()
        said: list[str] = []
        end = time.monotonic() + timeout
        while True:
            try:
                line = self._lines.get(timeout=max(0.0, end - time.monotonic()))
            except queue.Empty:
                self.close()
                raise subprocess.TimeoutExpired(
                    str(script), timeout, "".join(said)
                ) from None
            if line is None:  # the script ended the process
                code = self._process.wait(timeout=30)
                break
            if line.startswith(_ENDED):
                code = int(line.removeprefix(_ENDED))
                break
            said.append(line)
        with self._errors.open("rb") as errors:
            errors.seek(seen)
            wrong = errors.read().decode(errors="replace")
        # Without the line break that the host puts before its own line.
        output = "".join(said)
        return code, output if line is None else output.removesuffix("\n"), wrong

    def close(self) -> None:
        self._process.kill()
        self._process.wait(timeout=30)
        self._folder.cleanup()


_hosts: list[_Host] = []


@atexit.register
def _close_hosts() -> None:
    while _hosts:
        _hosts.pop().close()


def _run_script(script: Path, timeout: float) -> tuple[int, str, str]:
    if _hosts and not _hosts[0].alive():
        _close_hosts()
    if not _hosts:
        _hosts.append(_Host())
    return _hosts[0].run(script, timeout)


def run_functions(
    folder: Path,
    scripts: Sequence[Path],
    body: str,
    env: Mapping[str, str] | None = None,
    timeout: float = 90,
) -> str:
    """What ``body`` prints, with the functions of ``scripts`` defined and guarded.

    Nothing of the scripts themselves runs: they are dot-sourced. With ``env`` it runs
    in a PowerShell of its own.
    """
    script = folder / "probe.ps1"
    sources = "".join(f". {quoted(path)}\n" for path in scripts)
    script.write_text(f"{sources}{GUARD}{body}\n{_FINISHED}", encoding="utf-8-sig")
    if env is None:
        code, said, wrong = _run_script(script, timeout)
    else:
        done = subprocess.run(
            [*_POWERSHELL, str(script)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=dict(env),
        )
        code, said, wrong = done.returncode, done.stdout, done.stderr
    assert _UNEXPECTED not in said, said
    assert code == 0, f"{said}\n{wrong}"
    return said
