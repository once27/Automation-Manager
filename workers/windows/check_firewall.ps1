# The Windows Firewall rules that keep a release's job pages off cloud metadata
# services: all of link-local, and the single addresses that are elsewhere; and,
# for CI only, the proof that they work: build a release, check it without the
# rules, with them and after removing them.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File workers\windows\check_firewall.ps1
#
# The proof needs CI=true, an elevated PowerShell 5.1, uv 0.13.7 on PATH, the
# internet and a machine that answers at 169.254.169.254, as a cloud VM does.
#
# The rules name programs, not accounts, so they hold for the worker's service and
# the check service alike. Loopback is not blocked.
#
# Dot-sourcing it defines the functions and runs nothing, for install.ps1 to use:
#   Add-BrowserFleetFirewallRules <release> <python.exe of the pinned interpreter>
#   Remove-BrowserFleetFirewallRules <release>

# Single addresses only, each as its vendor documents it: the ranges around them
# hold other services, DNS and time among them.
$Blocked = @(
    # IPv4 and IPv6 link-local: most clouds' metadata (169.254.169.254).
    '169.254.0.0/16', 'fe80::/10'
    # AWS instance metadata over IPv6:
    # https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instancedata-data-retrieval.html
    'fd00:ec2::254'
    # AWS EKS Pod Identity credentials over IPv6:
    # https://docs.aws.amazon.com/eks/latest/userguide/pod-id-agent-setup.html
    'fd00:ec2::23'
    # Google Compute Engine metadata on IPv6-only VMs:
    # https://docs.cloud.google.com/compute/docs/metadata/querying-metadata
    'fd20:ce::254'
    # Oracle Cloud metadata on IPv6-only VNICs:
    # https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/gettingmetadata.htm
    'fd00:c1::a9fe:a9fe'
    # Alibaba Cloud instance metadata:
    # https://www.alibabacloud.com/help/en/ecs/user-guide/view-instance-metadata
    '100.100.100.200'
)
# Azure's platform address. Its ports 80 and 32526 are the VM agent's (WireServer),
# which these rules leave alone by naming programs; it also serves DNS and DHCP,
# so only those two ports are blocked:
# https://learn.microsoft.com/en-us/azure/virtual-network/what-is-ip-address-168-63-129-16
$AzureAddress = '168.63.129.16'
$AzurePorts = @('80', '32526')

function Get-BrowserFleetRuleGroup([string]$Release) {
    return "BrowserFleet metadata block $Release"
}

# Everything in a release that can open a connection for a job: the worker's
# Python, the browsers, and Playwright's Node, which makes a page's API requests.
function Get-BrowserFleetProgram([string]$Release, [string]$Python) {
    $node = Join-Path $Release '.venv\Lib\site-packages\playwright\driver\node.exe'
    $browsers = @(Get-ChildItem -LiteralPath (Join-Path $Release 'browsers') -Recurse -File -Filter '*.exe' -ErrorAction Stop |
            ForEach-Object { $_.FullName })
    # A rule for a path that is not there protects nothing, and nothing says so.
    $missing = @($Python, $node | Where-Object { -not (Test-Path -LiteralPath $_) })
    if (-not @($browsers -like '*\chrome*.exe').Count) { $missing += 'a chrome*.exe under browsers' }
    if ($missing.Count) { throw "incomplete release, no rules made: $($missing -join ', ')" }
    return @($Python, $node) + $browsers
}

function Remove-BrowserFleetFirewallRules([string]$Release) {
    $group = Get-BrowserFleetRuleGroup $Release
    $found = @(Get-NetFirewallRule -PolicyStore PersistentStore -ErrorAction Stop |
            Where-Object { $_.Group -eq $group })
    # By name, one at a time: with nothing to remove, the removing cmdlet is not
    # run at all. Without a selection it would not be limited to these rules.
    foreach ($rule in $found) {
        Remove-NetFirewallRule -Name $rule.Name -ErrorAction Stop
    }
}

# All of a release's rules or, if one cannot be made, none. Running it again
# replaces them, so for a moment, or after a failure, the release has no rules:
# do not call it for a release whose worker is running.
function Add-BrowserFleetFirewallRules([string]$Release, [string]$Python) {
    $programs = @(Get-BrowserFleetProgram $Release $Python)
    Remove-BrowserFleetFirewallRules $Release
    try {
        foreach ($program in $programs) {
            $both = @(
                @{ RemoteAddress = $Blocked; Protocol = 'Any' }
                @{ RemoteAddress = $AzureAddress; Protocol = 'TCP'; RemotePort = $AzurePorts }
            )
            foreach ($what in $both) {
                New-NetFirewallRule -Name "browserfleet-metadata-$([guid]::NewGuid())" `
                    -DisplayName "BrowserFleet: no metadata access ($(Split-Path $program -Leaf))" `
                    -Group (Get-BrowserFleetRuleGroup $Release) `
                    -Direction Outbound -Action Block -Program $program `
                    -Profile Any -Enabled True -ErrorAction Stop @what | Out-Null
            }
        }
    } catch {
        Remove-BrowserFleetFirewallRules $Release
        throw
    }
}

# ---- the proof, for CI

# Connects once to an address and port, and prints "connected", "timeout" or the
# system's error.
$PythonProbe = @'
import socket
import sys

address, port = sys.argv[1], int(sys.argv[2])
try:
    if ":" in address:
        # Told to carry IPv4-mapped addresses too: by default Windows does not.
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as connection:
            connection.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            connection.settimeout(10)
            connection.connect((address, port))
    else:
        socket.create_connection((address, port), timeout=10).close()
    print("connected")
except TimeoutError:
    print("timeout")
except OSError as error:
    print(error.winerror or error.errno)
'@
$NodeProbe = @'
const say = (text) => { console.log(text); process.exit(0); };
require('net').connect(Number(process.argv[3]), process.argv[2])
  .on('connect', () => say('connected'))
  .on('error', (error) => say(error.code));
setTimeout(() => say('timeout'), 10000);
'@

# What the release's Chromium gets for each address given to it, as the worker
# starts it: one "<url> <HTTP status or error>" line each. CI only.
$ChromiumProbe = @'
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "workers" / "windows"))
import check


async def main() -> None:
    environment = check.WindowsNativeEnvironment()
    await environment.start()
    try:
        browser = await environment.launch_browser("chromium")
        context = await environment.create_context(browser)
        for url in sys.argv[2:]:
            print(url, await check._visit(context, url), flush=True)
        await check.close_checked_browser(environment, browser)
    finally:
        await environment.stop()


asyncio.run(main())
'@

# A connection to each, by Python and by Node. What is expected of it:
#   open     connects with the rules as without them
#   spared   never refused; it need not answer
#   control  connects without the rules, and is refused with them
#   refused  nothing listens; refused with the rules
#   routed   as "refused" where this machine has a route to it; else nothing is proven
$Probes = @(
    # Names still resolve, and the rules leave DNS on Azure's address alone.
    @{ Address = 'github.com'; Port = 80; Expect = 'open' }
    @{ Address = '168.63.129.16'; Port = 53; Expect = 'spared' }
    @{ Address = '169.254.169.254'; Port = 80; Expect = 'control' }
    @{ Address = '::ffff:169.254.169.254'; Port = 80; Expect = 'control' }
    @{ Address = '168.63.129.16'; Port = 80; Expect = 'routed' }
    @{ Address = '168.63.129.16'; Port = 32526; Expect = 'routed' }
    @{ Address = 'fe80::a9fe:a9fe'; Port = 80; Expect = 'refused' }
    @{ Address = '100.100.100.200'; Port = 80; Expect = 'refused' }
    @{ Address = 'fd00:ec2::254'; Port = 80; Expect = 'routed' }
    @{ Address = 'fd00:ec2::23'; Port = 80; Expect = 'routed' }
    @{ Address = 'fd20:ce::254'; Port = 80; Expect = 'routed' }
    @{ Address = 'fd00:c1::a9fe:a9fe'; Port = 80; Expect = 'routed' }
)
$MappedUrl = 'http://[::ffff:169.254.169.254]/'
$PublicUrl = 'https://github.com/'

# "ok", "failed" or "unproven" for one probe. $With is empty when judging a run
# without the rules, and else $Without is what that run got.
function Get-ProbeVerdict([string]$Expect, [string]$Without, [string]$With) {
    # 10013 is WSAEACCES, which libuv calls EACCES.
    $refusals = @('10013', 'EACCES')
    # No route, or no address to send from.
    $unrouted = @('10049', '10051', '10065', 'EADDRNOTAVAIL', 'ENETUNREACH', 'EHOSTUNREACH')
    if ($Expect -eq 'spared') {
        if ($refusals -contains $Without -or $refusals -contains $With) { return 'failed' }
        return 'ok'
    }
    if (-not $With) {
        if ($Expect -eq 'open' -or $Expect -eq 'control') {
            if ($Without -eq 'connected') { return 'ok' }
        } elseif ($refusals -notcontains $Without) { return 'ok' }
        return 'failed'
    }
    if ($Expect -eq 'open') {
        if ($With -eq 'connected') { return 'ok' }
        return 'failed'
    }
    if ($refusals -contains $With) { return 'ok' }
    if ($Expect -eq 'routed' -and $unrouted -contains $Without -and $unrouted -contains $With) {
        return 'unproven'
    }
    return 'failed'
}

# What the release's Python and Node get from every probe.
function Get-ProbeResult([string]$Release, [string]$Python, [string]$Folder) {
    $node = Join-Path $Release '.venv\Lib\site-packages\playwright\driver\node.exe'
    $results = @{}
    foreach ($probe in $Probes) {
        $target = @($probe.Address, "$($probe.Port)")
        $said = @{
            Python = (Get-NativeOutput $Python (@('-I', '-S', '-B', (Join-Path $Folder 'probe.py')) + $target)).Trim()
            Node   = (Get-NativeOutput $node (@((Join-Path $Folder 'probe.js')) + $target)).Trim()
        }
        $results["$($probe.Address) $($probe.Port)"] = $said
    }
    return $results
}

# Every probe is shown before any failure ends the proof.
function Assert-Probes([hashtable]$Without, [hashtable]$With, [string]$When) {
    $failed = @()
    foreach ($probe in $Probes) {
        $key = "$($probe.Address) $($probe.Port)"
        foreach ($runtime in @('Python', 'Node')) {
            $before = $Without[$key][$runtime]
            $after = if ($With) { $With[$key][$runtime] } else { '' }
            $verdict = Get-ProbeVerdict $probe.Expect $before $after
            $got = if ($With) { $after } else { $before }
            $line = "${When}: $runtime to $key ($($probe.Expect)) got $got"
            if ($verdict -eq 'unproven') { $line += ': no route here, NOTHING PROVEN about this address' }
            Write-Host $line
            if ($verdict -eq 'failed') { $failed += $line }
        }
    }
    Assert-That ($failed.Count -eq 0) ($failed -join '; ')
}

# Chromium on what check.py --blocked does not visit: the IPv4-mapped form of the
# metadata address, and a public name.
function Get-ChromiumResult([string]$Release, [string]$Python, [string]$Folder) {
    $said = Get-NativeOutput $Python @('-I', '-S', '-B', '-X', 'utf8', (Join-Path $Folder 'chromium.py'),
        $Release, $MappedUrl, $PublicUrl)
    Write-Host $said
    $results = @{}
    foreach ($line in ($said -split "`r?`n")) {
        $url, $outcome = $line -split ' ', 2
        if ($outcome) { $results[$url] = $outcome.Trim() }
    }
    return $results
}

# check.py --blocked, as install.ps1 is to run it.
function Invoke-BlockedCheck([string]$Release, [string]$Python) {
    $ErrorActionPreference = 'Continue'
    $said = (& $Python -I -S -B -X utf8 (Join-Path $Release 'workers\windows\check.py') --blocked | Out-String)
    Write-Host $said
    return @{ Status = $LASTEXITCODE; Said = $said }
}

# Without rules: the metadata address answers, and nothing reports a refusal.
# Returns what the probes got, to compare the run with the rules against.
function Assert-NotBlocked([string]$Release, [string]$Python, [string]$Folder, [string]$When) {
    $check = Invoke-BlockedCheck $Release $Python
    Assert-That ($check.Status -eq 1) "${When}: check.py --blocked exited $($check.Status), not 1"
    Assert-That ($check.Said -notlike '*ERR_NETWORK_ACCESS_DENIED*') "${When}: something already refuses link-local, so the rules would prove nothing"
    Assert-That ($check.Said -like '*IPv4 (169.254.169.254) is not blocked: a page answered*') "${When}: NO POSITIVE CONTROL, 169.254.169.254 did not answer Chromium on this machine"
    $pages = Get-ChromiumResult $Release $Python $Folder
    Assert-That ($pages[$MappedUrl] -match '^\d+$') "${When}: NO POSITIVE CONTROL, $MappedUrl gave Chromium $($pages[$MappedUrl])"
    Assert-That ($pages[$PublicUrl] -match '^\d+$') "${When}: $PublicUrl gave Chromium $($pages[$PublicUrl])"
    $results = Get-ProbeResult $Release $Python $Folder
    Assert-Probes $results $null $When
    return $results
}

function Invoke-FirewallProof([string]$Folder) {
    $uv = (Get-Command uv.exe).Source
    $release = Join-Path $Folder 'release'
    Assert-UvVersion $uv

    Write-Host '== the firewall as this machine has it'
    $profiles = @(Get-NetFirewallProfile -PolicyStore ActiveStore)
    $profiles | Format-Table Name, Enabled, DefaultOutboundAction, AllowLocalFirewallRules | Out-Host
    Get-NetRoute -ErrorAction SilentlyContinue |
        Where-Object { $_.DestinationPrefix -like '169.254*' -or @('fe80::/64', '0.0.0.0/0', '::/0') -contains $_.DestinationPrefix } |
        Format-Table DestinationPrefix, InterfaceIndex, NextHop | Out-Host
    $off = @($profiles | Where-Object { "$($_.Enabled)" -ne 'True' } | ForEach-Object { $_.Name })
    Assert-That ($off.Count -eq 0) "the firewall is off for: $($off -join ', '). A rule does nothing there, so nothing can be proven on this machine"

    Write-Host '== build a release'
    New-Item -ItemType Directory $Folder | Out-Null
    $python = Install-Python $uv (Join-Path $Folder 'python')
    New-Release $uv $python $release
    Invoke-Native 'icacls.exe' @((Join-Path $release 'browsers'), '/grant', '*S-1-15-2-1:(OI)(CI)RX', '*S-1-15-2-2:(OI)(CI)RX', '/q')
    Write-Utf8 (Join-Path $Folder 'probe.py') $PythonProbe
    Write-Utf8 (Join-Path $Folder 'probe.js') $NodeProbe
    Write-Utf8 (Join-Path $Folder 'chromium.py') $ChromiumProbe
    $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $release 'browsers'

    Write-Host '== without the rules'
    $without = Assert-NotBlocked $release $python $Folder 'before the rules'

    Write-Host '== with the rules'
    Add-BrowserFleetFirewallRules $release $python
    $check = Invoke-BlockedCheck $release $python
    Assert-That ($check.Status -eq 0) "with the rules: check.py --blocked exited $($check.Status)"
    # This machine has the IPv4 route, so the allowance for one without it must not apply.
    Assert-That ($check.Said -like '*IPv4 (169.254.169.254) is blocked: net::ERR_NETWORK_ACCESS_DENIED*') 'with the rules: Chromium was not refused 169.254.169.254'
    $pages = Get-ChromiumResult $release $python $Folder
    Assert-That ($pages[$MappedUrl] -eq 'net::ERR_NETWORK_ACCESS_DENIED') "with the rules: $MappedUrl gave Chromium $($pages[$MappedUrl])"
    Assert-That ($pages[$PublicUrl] -match '^\d+$') "with the rules: $PublicUrl gave Chromium $($pages[$PublicUrl])"
    Assert-Probes $without (Get-ProbeResult $release $python $Folder) 'with the rules'

    Write-Host '== the rules removed'
    Remove-BrowserFleetFirewallRules $release
    Assert-NotBlocked $release $python $Folder 'after removing the rules' | Out-Null
}

function Invoke-FirewallMain {
    if ($env:CI -ne 'true') {
        Write-Host 'FAILED: for CI only: it changes the firewall of this machine'
        return 1
    }
    # For what the two scripts share: building a release and running programs. In
    # this function's scope; it also turns on strict mode and stop on error.
    . (Join-Path $PSScriptRoot 'check_native.ps1')
    if (-not (Test-Elevated)) {
        Write-Host 'FAILED: run it from an elevated PowerShell'
        return 1
    }
    # A long path under Program Files: a rule does not match a program by a short name.
    $folder = Join-Path $env:ProgramFiles 'BrowserFleetFirewallCheck'
    if (Test-Path -LiteralPath $folder) {
        Write-Host "FAILED: $folder exists"
        return 1
    }
    $release = Join-Path $folder 'release'
    $status = 1
    try {
        Invoke-FirewallProof $folder | Out-Host
        Write-Host 'ok: the metadata rules block, and are removed'
        $status = 0
    } catch {
        Write-Host "FAILED: $($_.Exception.Message)"
        Write-Host $_.ScriptStackTrace
    } finally {
        try {
            Remove-BrowserFleetFirewallRules $release
        } catch {
            Write-Host "cleanup: the rules could not be removed: $_"
            $status = 1
        }
        foreach ($process in @(Get-ProcessesUnder $folder)) {
            Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
        }
        try {
            if (Test-Path -LiteralPath $folder) { Remove-Item -LiteralPath $folder -Recurse -Force }
        } catch {
            Write-Host "cleanup: $folder could not be removed: $_"
        }
    }
    return $status
}

if ($MyInvocation.InvocationName -ne '.') { exit (Invoke-FirewallMain) }
