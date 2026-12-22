"""Runs functions of ``workers/windows/*.ps1`` that must not reach this machine.

CI's runners are elevated, so a test that forgot a stand-in would change the real
firewall there. Every script run through here has all commands that read or change it
replaced by ones that end the run: throwing is not enough, because the installer
catches and goes on. A test that needs the firewall defines ``FIREWALL``, or its own
stand-ins, over them.
"""

from __future__ import annotations

import os
import subprocess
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
)
_UNEXPECTED = "UNEXPECTED CALL: "
GUARD = "\n".join(
    [
        "function Stop-UnexpectedCall($What) {",
        f"    [Console]::Out.WriteLine('{_UNEXPECTED}' + $What); [Console]::Out.Flush()",
        "    [Environment]::Exit(97)",
        "}",
        *(f"function {name} {{ Stop-UnexpectedCall '{name}' }}" for name in GUARDED),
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


def quoted(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def run_functions(
    folder: Path,
    scripts: Sequence[Path],
    body: str,
    env: Mapping[str, str] | None = None,
    timeout: float = 90,
) -> str:
    """What ``body`` prints, with the functions of ``scripts`` defined and guarded.

    Nothing of the scripts themselves runs: they are dot-sourced.
    """
    script = folder / "probe.ps1"
    sources = "".join(f". {quoted(path)}\n" for path in scripts)
    script.write_text(f"{sources}{GUARD}{body}\n", encoding="utf-8-sig")
    done = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=dict(os.environ if env is None else env),
    )
    assert _UNEXPECTED not in done.stdout, done.stdout
    assert done.returncode == 0, f"{done.stdout}\n{done.stderr}"
    return done.stdout
