# For CI only: the proof of what keeps job pages off cloud metadata services, on the
# parts of install.ps1 that do it. It builds a release and shows that
#   - Chromium as the worker starts it connects directly, whatever proxy Windows names;
#   - the firewall rules block, are read back, repaired in place and removed;
#   - check.py --blocked accepts a machine with IPv6 switched off.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File workers\windows\check_firewall.ps1
#
# It needs CI=true, an elevated PowerShell 5.1, uv 0.13.7 on PATH, the internet and a
# machine that answers at 169.254.169.254, as a cloud VM does. It changes the
# machine's firewall, the IPv6 setting of its adapters and its account's proxy
# settings, and puts them back.
#
# Dot-sourcing it defines the functions and runs nothing.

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

# What the release's Chromium gets for each address given to it: one
# "<url> <HTTP status or error>" line each. "worker" starts it as the worker does,
# "plain" without our adapter.
$ChromiumProbe = @'
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "workers" / "windows"))
import check
from playwright.async_api import async_playwright


async def plain() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        context = await browser.new_context()
        for url in sys.argv[3:]:
            print(url, await check._visit(context, url), flush=True)
        await browser.close()


async def worker() -> None:
    environment = check.WindowsNativeEnvironment()
    await environment.start()
    try:
        browser = await environment.launch_browser("chromium")
        context = await environment.create_context(browser)
        for url in sys.argv[3:]:
            print(url, await check._visit(context, url), flush=True)
        await check.close_checked_browser(environment, browser)
    finally:
        await environment.stop()


asyncio.run({"plain": plain, "worker": worker}[sys.argv[2]]())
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

# By default on what check.py --blocked does not visit: the IPv4-mapped form of the
# metadata address, and a public name.
function Get-ChromiumResult([string]$Release, [string]$Python, [string]$Folder, [string]$How = 'worker', [string[]]$Urls = @($MappedUrl, $PublicUrl)) {
    $said = Get-NativeOutput $Python (@('-I', '-S', '-B', '-X', 'utf8', (Join-Path $Folder 'chromium.py'),
            $Release, $How) + $Urls)
    Write-Host $said
    $results = @{}
    foreach ($line in ($said -split "`r?`n")) {
        $url, $outcome = $line -split ' ', 2
        if ($outcome) { $results[$url] = $outcome.Trim() }
    }
    return $results
}

# The half of check.py --all, which install.ps1 runs, that tries the rules.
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

# ---- what is changed on the machine, and put back

function Assert-ThrowawayMachine {
    Assert-That ($env:CI -eq 'true' -and (Test-Elevated)) 'for CI only, elevated: it changes the settings of this machine'
}

# What Windows keeps the proxy settings of the account in, saved to put it back. The last
# two are its own records: what it reports, and what Chromium asks for, comes from there
# and not from the plain values, so a proxy is set with Set-WindowsProxy.
$ProxyKey = 'Software\Microsoft\Windows\CurrentVersion\Internet Settings'
$ProxySettings = @('ProxyEnable', 'ProxyServer', 'ProxyOverride', 'AutoConfigURL', 'AutoDetect')
$ProxyRecords = @('Connections\DefaultConnectionSettings', 'Connections\SavedLegacySettings')

# The value and its kind, or nothing: one that is not there is not an empty one.
function Read-ProxyValue([string]$Name) {
    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey((Split-Path (Join-Path $ProxyKey $Name)))
    if (-not $key) { return }
    try {
        $leaf = Split-Path -Leaf $Name
        if ($key.GetValueNames() -notcontains $leaf) { return }
        return @{ Value = $key.GetValue($leaf); Kind = $key.GetValueKind($leaf) }
    } finally { $key.Dispose() }
}

# With nothing to write, the value is removed.
function Write-ProxyValue([string]$Name, $Entry) {
    Assert-ThrowawayMachine
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey((Split-Path (Join-Path $ProxyKey $Name)))
    try {
        $leaf = Split-Path -Leaf $Name
        if ($Entry) { $key.SetValue($leaf, $Entry.Value, $Entry.Kind) } else { $key.DeleteValue($leaf, $false) }
    } finally { $key.Dispose() }
}

# With 0, a policy makes the proxy settings the machine's. $null if it is not set.
function Read-ProxyPolicy {
    $key = [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey('SOFTWARE\Policies\Microsoft\Windows\CurrentVersion\Internet Settings')
    if (-not $key) { return }
    try { return $key.GetValue('ProxySettingsPerUser') } finally { $key.Dispose() }
}

# The memory that sets a proxy, and the question that Chromium asks. Nothing in these
# types can change a setting.
function Import-ProxyTypes {
    if ('BrowserFleetProxyState' -as [type]) { return }
    Add-Type -TypeDefinition @"
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;

// An INTERNET_PER_CONN_OPTION_LISTW for the LAN connection. It names every setting, so
// that none of the account's stays: an empty one is given as null.
public sealed class BrowserFleetProxyOptions : IDisposable
{
    [StructLayout(LayoutKind.Explicit)]
    struct Value
    {
        [FieldOffset(0)] public int Number;
        [FieldOffset(0)] public IntPtr Text;
        [FieldOffset(0)] public System.Runtime.InteropServices.ComTypes.FILETIME Time;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct Option { public int Kind; public Value Value; }
    [StructLayout(LayoutKind.Sequential)]
    struct OptionList { public int Size; public IntPtr Connection; public int Count; public int Error; public IntPtr Options; }

    public readonly IntPtr Buffer;
    public readonly int Length = Marshal.SizeOf(typeof(OptionList));
    readonly List<IntPtr> memory = new List<IntPtr>();

    public BrowserFleetProxyOptions(string proxy, string script)
    {
        // PROXY_TYPE_DIRECT, _PROXY, _AUTO_PROXY_URL; without _AUTO_DETECT (8).
        int flags = 1 | (string.IsNullOrEmpty(proxy) ? 0 : 2) | (string.IsNullOrEmpty(script) ? 0 : 4);
        // INTERNET_PER_CONN_FLAGS, _PROXY_SERVER, _PROXY_BYPASS, _AUTOCONFIG_URL.
        Option[] options = { new Option { Kind = 1 }, Text(2, proxy), Text(3, null), Text(4, script) };
        options[0].Value.Number = flags;
        int size = Marshal.SizeOf(typeof(Option));
        IntPtr array = Allocate(size * options.Length);
        for (int i = 0; i < options.Length; i++)
            Marshal.StructureToPtr(options[i], new IntPtr(array.ToInt64() + i * size), false);
        Buffer = Allocate(Length);
        Marshal.StructureToPtr(new OptionList { Size = Length, Count = options.Length, Options = array }, Buffer, false);
    }

    // The option that Windows did not accept, counted from 0.
    public int Refused { get { return ((OptionList)Marshal.PtrToStructure(Buffer, typeof(OptionList))).Error; } }

    Option Text(int kind, string text)
    {
        Option option = new Option { Kind = kind };
        if (!string.IsNullOrEmpty(text))
        {
            option.Value.Text = Marshal.StringToHGlobalUni(text);
            memory.Add(option.Value.Text);
        }
        return option;
    }

    IntPtr Allocate(int size)
    {
        IntPtr block = Marshal.AllocHGlobal(size);
        memory.Add(block);
        return block;
    }

    public void Dispose()
    {
        foreach (IntPtr block in memory) Marshal.FreeHGlobal(block);
        memory.Clear();
    }
}

public static class BrowserFleetProxyState
{
    [StructLayout(LayoutKind.Sequential)]
    struct Config { public int Detect; public IntPtr Script; public IntPtr Proxy; public IntPtr Bypass; }

    [DllImport("winhttp.dll", ExactSpelling = true, SetLastError = true)]
    static extern bool WinHttpGetIEProxyConfigForCurrentUser(out Config config);

    [DllImport("kernel32.dll", ExactSpelling = true)]
    static extern IntPtr GlobalFree(IntPtr memory);

    static string Take(IntPtr text)
    {
        if (text == IntPtr.Zero) return "";
        string taken = Marshal.PtrToStringUni(text);
        GlobalFree(text);
        return taken;
    }

    // A failure is an answer too: 2 where the account has no settings yet.
    public static string Read()
    {
        Config config;
        if (!WinHttpGetIEProxyConfigForCurrentUser(out config)) return "nothing (error " + Marshal.GetLastWin32Error() + ")";
        return "detect=" + (config.Detect != 0 ? "yes" : "no") + " script='" + Take(config.Script)
            + "' proxy='" + Take(config.Proxy) + "' bypass='" + Take(config.Bypass) + "'";
    }
}
"@
}

# The proxy settings that Windows reports for this account, by the call that Chromium
# makes for them.
function Read-WindowsProxy {
    Import-ProxyTypes
    return [BrowserFleetProxyState]::Read()
}

# The only function that can set an option of Windows' internet settings.
function Invoke-InternetSetOption([int]$Option, [IntPtr]$Buffer, [int]$Length) {
    Assert-ThrowawayMachine
    if (-not ('BrowserFleetInternet' -as [type])) {
        Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class BrowserFleetInternet
{
    [DllImport("wininet.dll", EntryPoint = "InternetSetOptionW", ExactSpelling = true, SetLastError = true)]
    static extern bool InternetSetOption(IntPtr session, int option, IntPtr buffer, int length);

    // 0, or the system's error. No session: the settings of the account.
    public static int Set(int option, IntPtr buffer, int length)
    {
        if (InternetSetOption(IntPtr.Zero, option, buffer, length)) return 0;
        int error = Marshal.GetLastWin32Error();
        return error == 0 ? -1 : error;
    }
}
"@
    }
    return [BrowserFleetInternet]::Set($Option, $Buffer, $Length)
}

# Tells Windows that the settings were changed.
function Send-ProxyChange {
    Assert-ThrowawayMachine
    foreach ($option in @(39, 37)) {  # INTERNET_OPTION_SETTINGS_CHANGED, _REFRESH
        $status = Invoke-InternetSetOption $option ([IntPtr]::Zero) 0
        Assert-That ($status -eq 0) "InternetSetOption $option failed: error $status"
    }
}

# A proxy, or the address of a configuration script, and no other proxy setting.
function Set-WindowsProxy([string]$Proxy, [string]$Script) {
    Assert-ThrowawayMachine
    Import-ProxyTypes
    $options = New-Object BrowserFleetProxyOptions $Proxy, $Script
    try {
        $status = Invoke-InternetSetOption 75 $options.Buffer $options.Length  # INTERNET_OPTION_PER_CONNECTION_OPTION
        Assert-That ($status -eq 0) "InternetSetOption 75 failed: error $status, at option $($options.Refused)"
    } finally { $options.Dispose() }
    Send-ProxyChange
}

# What the proof found wrong. It goes on after a failure, so that one run shows all.
$Failures = New-Object Collections.ArrayList

# Run something while Windows names this Proxy or Script and no other. Windows must
# report it before and afterwards: else what ran shows nothing about Chromium.
function Use-WindowsProxy([hashtable]$Settings, [scriptblock]$Body) {
    Assert-ThrowawayMachine
    $policy = Read-ProxyPolicy
    if ($null -ne $policy) { Write-Host "policy ProxySettingsPerUser: $policy" }
    Assert-That ("$policy" -ne '0') 'the policy ProxySettingsPerUser makes the proxy settings the machine''s, which this could not put back: nothing was set'
    $wanted = "detect=no script='$($Settings['Script'])' proxy='$($Settings['Proxy'])' bypass=''"
    $before = Read-WindowsProxy
    Write-Host "Windows reported before: $before"
    $saved = @{}
    foreach ($name in $ProxySettings + $ProxyRecords) { $saved[$name] = Read-ProxyValue $name }
    try {
        Set-WindowsProxy $Settings['Proxy'] $Settings['Script']
        $now = Read-WindowsProxy
        Write-Host "Windows reports: $now"
        Assert-That ($now -ceq $wanted) "THE PROXY SETTING IS NOT IN FORCE, so no browser was tried: it was set to $wanted, and Windows reports $now"
        & $Body
        $now = Read-WindowsProxy
        Assert-That ($now -ceq $wanted) "THE PROXY SETTING IS NOT IN FORCE any more after the browsers, so they show nothing: it was set to $wanted, and Windows reports $now"
    } finally {
        foreach ($name in $ProxySettings + $ProxyRecords) {
            try { Write-ProxyValue $name $saved[$name] } catch { [void]$Failures.Add("the proxy setting $name was not put back: $_") }
        }
        try { Send-ProxyChange } catch { [void]$Failures.Add("$_") }
        foreach ($name in $ProxySettings) {
            $now = Read-ProxyValue $name
            $was = $saved[$name]
            $same = if ($was) { $now -and "$($now.Value)" -ceq "$($was.Value)" } else { -not $now }
            if (-not $same) { [void]$Failures.Add("the proxy setting $name is not as it was") }
        }
        try {
            $now = Read-WindowsProxy
            if ($now -cne $before) { [void]$Failures.Add("Windows reports other proxy settings than before: $now, not $before") }
        } catch { [void]$Failures.Add("the proxy settings could not be read back: $_") }
    }
}

function Start-FakeProxy([string]$Python, [string]$Folder) {
    $log = Join-Path $Folder 'proxy.log'
    $process = Start-Process -FilePath $Python -PassThru -WindowStyle Hidden `
        -ArgumentList @('-I', '-S', '-B', "`"$(Join-Path $PSScriptRoot 'fake_proxy.py')`"") `
        -RedirectStandardOutput $log -RedirectStandardError (Join-Path $Folder 'proxy-errors.log')
    try {
        Wait-Until 30 'the stand-in proxy listening' {
            Assert-That (-not $process.HasExited) "fake_proxy.py ended: $(Read-Shared (Join-Path $Folder 'proxy-errors.log'))"
            (Read-Shared $log) -match '(?m)^listening port=(\d+)\r?$'
        }
    } catch {
        Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
        throw
    }
    [void]((Read-Shared $log) -match '(?m)^listening port=(\d+)\r?$')
    return @{ Process = $process; Log = $log; Port = [int]$Matches[1] }
}

# "ok", or what is wrong. $Heard is what the stand-in proxy printed, and $Kind the way
# Windows named it. Judged by the pages: other programs of the account can fetch the
# script too.
function Get-ProxyVerdict([string]$Kind, [string[]]$Heard) {
    if (@($Heard | Where-Object { "$_ ".StartsWith("page http://$Kind-plain.invalid/ ") }).Count -eq 0) {
        return 'NO POSITIVE CONTROL: Windows did report the proxy, but Chromium without our adapter did not use it, so this shows nothing'
    }
    if (@($Heard | Where-Object { "$_ ".StartsWith("page http://$Kind-worker.invalid/ ") }).Count -gt 0) {
        return "a job page went through the proxy that Windows names, past the firewall rules"
    }
    return 'ok'
}

# One way of naming a proxy, tried by a plain Chromium and by the worker's.
function Assert-DirectConnections([string]$Release, [string]$Python, [string]$Folder, [string]$Kind, [hashtable]$Settings, [hashtable]$Proxy) {
    $pages = @{}
    $from = (Read-Shared $Proxy.Log).Length
    try {
        Use-WindowsProxy $Settings {
            foreach ($how in @('plain', 'worker')) {
                $pages[$how] = (Get-ChromiumResult $Release $Python $Folder $how @("http://$Kind-$how.invalid/"))["http://$Kind-$how.invalid/"]
            }
        }
    } finally {
        $heard = @((Read-Shared $Proxy.Log).Substring($from) -split "`r?`n" | Where-Object { $_ })
        Write-Host "the stand-in proxy heard $($heard.Count) requests"
        $heard | ForEach-Object { Write-Host "the stand-in proxy heard: $_" }
    }
    $verdict = Get-ProxyVerdict $Kind $heard
    Assert-That ($verdict -eq 'ok') "a proxy named by a $Kind setting: $verdict"
    # It did try, and by itself: the name does not exist.
    Assert-That ($pages['worker'] -eq 'net::ERR_NAME_NOT_RESOLVED') "a proxy named by a $Kind setting: the worker's Chromium got $($pages['worker'])"
}

# ---- the proof

function Invoke-Proof([string]$What, [scriptblock]$Body) {
    Write-Host "== $What"
    try {
        & $Body
    } catch {
        Write-Host "FAILED: ${What}: $($_.Exception.Message)"
        Write-Host $_.ScriptStackTrace
        [void]$Failures.Add("${What}: $($_.Exception.Message)")
    }
}

# With the rules: check.py says of both addresses that the firewall refused them.
# This machine has a route to each, so its allowance for one without must not apply.
function Assert-Blocked([string]$Release, [string]$Python, [string]$When) {
    $check = Invoke-BlockedCheck $Release $Python
    foreach ($address in @('IPv4 (169.254.169.254)', 'IPv6 (fe80::a9fe:a9fe)')) {
        Assert-That ($check.Said -like "*ok: link-local $address is blocked: net::ERR_NETWORK_ACCESS_DENIED*") "${When}: Chromium was not refused $address"
    }
    Assert-That ($check.Status -eq 0) "${When}: check.py --blocked exited $($check.Status)"
}

# Rules set wrong one after another, as an administrator or another product might, and
# each time the same rules afterwards, all right again.
function Assert-Repair([string]$Id, [string]$Release, [string]$Python) {
    $names = @(Get-RulesOfGroup (Get-RuleGroup $Id) | ForEach-Object { $_.Name } | Sort-Object)
    $browser = @(Get-ExpectedRule $Id | Where-Object { $_.Program -like '*\chrome*.exe' -and $_.What['Protocol'] -eq 'Any' } |
            ForEach-Object { $_.Name })
    foreach ($name in $browser) { Set-NetFirewallRule -Name $name -Enabled False -ErrorAction Stop }
    $check = Invoke-BlockedCheck $Release $Python
    Assert-That ($check.Said -like '*IPv4 (169.254.169.254) is not blocked: a page answered*') 'NO POSITIVE CONTROL: disabling the rule of the browser did not open the address'
    $changes = @(Add-BrowserFleetFirewallRules $Id)
    $changes | Write-Host
    Assert-That ($changes.Count -eq $browser.Count -and @($changes -like 'repaired: *').Count -eq $browser.Count) 'the disabled rules were not repaired, or more was changed'
    Assert-Blocked $Release $Python 'after the repair'

    foreach ($wrong in @(@{ Action = 'Allow' }, @{ Profile = 'Private' }, @{ Direction = 'Inbound' })) {
        $setting = "$($wrong.Keys) $($wrong.Values)"
        try {
            Set-NetFirewallRule -Name $browser[0] -ErrorAction Stop @wrong
        } catch {
            Write-Host "Windows does not let a rule be set to ${setting}, so there is nothing to repair: $($_.Exception.Message)"
            continue
        }
        $changes = @(Add-BrowserFleetFirewallRules $Id)
        Assert-That ($changes.Count -eq 1 -and $changes[0] -like 'repaired: *') "a rule set to $setting was not repaired: $($changes -join '; ')"
    }
    Remove-NetFirewallRule -Name $browser[0] -ErrorAction Stop
    $changes = @(Add-BrowserFleetFirewallRules $Id)
    Assert-That ($changes.Count -eq 1 -and $changes[0] -like 'made: *') "a removed rule was not made again: $($changes -join '; ')"
    $now = @(Get-RulesOfGroup (Get-RuleGroup $Id) | ForEach-Object { $_.Name } | Sort-Object)
    Assert-That (($now -join ' ') -eq ($names -join ' ')) 'the rules are not the same ones as before'
    Assert-Blocked $Release $Python 'after every repair'
}

# An adapter whose settings change can be away for a moment. This process is not one of
# the blocked programs.
function Wait-MetadataAnswer {
    Wait-Until 60 '169.254.169.254 answering this script' {
        $client = New-Object Net.Sockets.TcpClient
        try { $client.ConnectAsync('169.254.169.254', 80).Wait(3000) } catch { $false } finally { $client.Dispose() }
    }
}

# With IPv6 switched off, IPv4 alone proves the rule, but only beside the one error that
# says there is no route. If Chromium gives another, that is what must be looked at: do
# not add it to what check.py accepts to make this pass.
function Assert-WithoutIPv6([string]$Release, [string]$Python) {
    Assert-ThrowawayMachine
    $bound = @(Get-NetAdapterBinding -ComponentID ms_tcpip6 -ErrorAction Stop | Where-Object { $_.Enabled })
    Assert-That ($bound.Count -gt 0) 'no adapter has IPv6, so switching it off shows nothing'
    try {
        $bound | Disable-NetAdapterBinding -ErrorAction Stop
        Wait-MetadataAnswer
        $check = Invoke-BlockedCheck $Release $Python
    } finally {
        foreach ($adapter in $bound) {
            try { $adapter | Enable-NetAdapterBinding -ErrorAction Stop } catch { [void]$Failures.Add("IPv6 of $($adapter.Name) was not switched on again: $_") }
        }
        # Read back, for a while: an adapter can be away for a moment, and with none to
        # list the cmdlet fails.
        $still = @{ Off = $bound; Error = '' }
        try {
            Wait-Until 60 'IPv6 being on again' {
                $still.Error = ''
                try {
                    $on = @(Get-NetAdapterBinding -ComponentID ms_tcpip6 -ErrorAction Stop | Where-Object { $_.Enabled } | ForEach-Object { $_.Name })
                } catch { $still.Error = " ($_)"; return $false }
                $still.Off = @($bound | Where-Object { $on -notcontains $_.Name })
                $still.Off.Count -eq 0
            }
        } catch { [void]$Failures.Add("IPv6 of $(@($still.Off | ForEach-Object { $_.Name }) -join ', '): $_$($still.Error)") }
    }
    Wait-MetadataAnswer
    $measured = @($check.Said -split "`r?`n" -like '*link-local IPv6*') -join ' '
    Write-Host "MEASURED with IPv6 switched off: $measured"
    Assert-That ($check.Said -like '*ok: link-local IPv4 (169.254.169.254) is blocked: net::ERR_NETWORK_ACCESS_DENIED*') 'Chromium was not refused 169.254.169.254'
    Assert-That ($measured -like '*ok: link-local IPv6 (fe80::a9fe:a9fe) has no route from this machine (net::ERR_ADDRESS_UNREACHABLE): only IPv4 proved the rule*') "IPv6 did not give the one error that is accepted: $measured"
    Assert-That ($check.Status -eq 0) "check.py --blocked exited $($check.Status)"
}

# Rules of a release that is gone are found without it, and no others are touched.
function Assert-Orphans([string]$Id) {
    $mine = @(Get-RulesOfGroup (Get-RuleGroup $Id)).Count
    $gone = "browserfleet-proof-$([guid]::NewGuid())"
    $other = "browserfleet-proof-$([guid]::NewGuid())"
    try {
        foreach ($pair in @(@($gone, (Get-RuleGroup 'gone')), @($other, 'BrowserFleet proof'))) {
            New-NetFirewallRule -Name $pair[0] -DisplayName 'BrowserFleet: CI proof' -Group $pair[1] -Direction Outbound `
                -Action Block -Program 'C:\no-such-program.exe' -RemoteAddress '192.0.2.1' -ErrorAction Stop | Out-Null
        }
        Remove-OrphanFirewallRules
        $left = @(Get-NetFirewallRule -PolicyStore PersistentStore -ErrorAction Stop | ForEach-Object { $_.Name })
        Assert-That ($left -notcontains $gone) 'the rule of a release that is gone was left'
        Assert-That ($left -contains $other) 'a rule that is not of a release was removed'
        Assert-That (@(Get-RulesOfGroup (Get-RuleGroup $Id)).Count -eq $mine) 'rules of a release that is there were removed'
    } finally {
        foreach ($name in @($gone, $other)) { Remove-NetFirewallRule -Name $name -ErrorAction SilentlyContinue }
    }
}

function Invoke-FirewallProof {
    $uv = Get-Uv
    $folder = $InstallRoot

    Write-Host '== the firewall as this machine has it'
    Get-NetFirewallProfile -PolicyStore ActiveStore | Format-Table Name, Enabled, DefaultOutboundAction, AllowLocalFirewallRules | Out-Host
    Get-NetRoute -ErrorAction SilentlyContinue |
        Where-Object { $_.DestinationPrefix -like '169.254*' -or @('fe80::/64', '0.0.0.0/0', '::/0') -contains $_.DestinationPrefix } |
        Format-Table DestinationPrefix, InterfaceIndex, NextHop | Out-Host
    Assert-FirewallUsable

    Write-Host '== build a release'
    $id = New-Release $uv
    $release = Get-ReleasePath $id
    $python = Get-ReleasePython $id
    Write-Utf8 (Join-Path $folder 'probe.py') $PythonProbe
    Write-Utf8 (Join-Path $folder 'probe.js') $NodeProbe
    Write-Utf8 (Join-Path $folder 'chromium.py') $ChromiumProbe
    $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $release 'browsers'

    $proxy = Start-FakeProxy $python $folder
    try {
        # Only http, and only .invalid in the script: the runner's own traffic is https.
        Invoke-Proof 'job pages connect directly: a proxy set in Windows' {
            Assert-DirectConnections $release $python $folder 'static' @{ Proxy = "http=127.0.0.1:$($proxy.Port)" } $proxy
        }
        Invoke-Proof 'job pages connect directly: a configuration script set in Windows' {
            Assert-DirectConnections $release $python $folder 'script' @{ Script = "http://127.0.0.1:$($proxy.Port)/proxy.pac" } $proxy
        }
    } finally {
        Stop-Process -Id $proxy.Process.Id -Force -ErrorAction SilentlyContinue
    }

    $found = @{ Without = $null }
    Invoke-Proof 'without the rules' {
        $found.Without = Assert-NotBlocked $release $python $folder 'before the rules'
    }
    Invoke-Proof 'a firewall that is off is refused' {
        Set-NetFirewallProfile -Name Public -Enabled False -ErrorAction Stop
        try {
            $said = try { Assert-FirewallUsable; 'accepted' } catch { $_.Exception.Message }
        } finally {
            Set-NetFirewallProfile -Name Public -Enabled True -ErrorAction Stop
        }
        Write-Host $said
        Assert-That ($said -like '*it is off for Public networks*') "the firewall was off for public networks: $said"
        Assert-FirewallUsable
    }
    Invoke-Proof 'with the rules' {
        Add-BrowserFleetFirewallRules $id | Write-Host
        $again = @(Add-BrowserFleetFirewallRules $id)
        Assert-That ($again.Count -eq 0) "making the rules again changed something, so they do not read back as they were made: $($again -join '; ')"
        Assert-Blocked $release $python 'with the rules'
        $pages = Get-ChromiumResult $release $python $folder
        Assert-That ($pages[$MappedUrl] -eq 'net::ERR_NETWORK_ACCESS_DENIED') "with the rules: $MappedUrl gave Chromium $($pages[$MappedUrl])"
        Assert-That ($pages[$PublicUrl] -match '^\d+$') "with the rules: $PublicUrl gave Chromium $($pages[$PublicUrl])"
        Assert-That ([bool]$found.Without) 'there is no run without the rules to compare with'
        Assert-Probes $found.Without (Get-ProbeResult $release $python $folder) 'with the rules'
    }
    Invoke-Proof 'rules that were changed are repaired' { Assert-Repair $id $release $python }
    Invoke-Proof 'rules of a release that is gone' { Assert-Orphans $id }
    Invoke-Proof 'with IPv6 switched off' { Assert-WithoutIPv6 $release $python }
    Invoke-Proof 'the rules removed' {
        Remove-BrowserFleetFirewallRules $id
        Assert-NotBlocked $release $python $folder 'after removing the rules' | Out-Null
    }
    Assert-That ($Failures.Count -eq 0) "$($Failures.Count) of the proofs: $($Failures -join ' | ')"
}

function Invoke-FirewallMain {
    if ($env:CI -ne 'true') {
        Write-Host 'FAILED: for CI only: it changes the firewall of this machine'
        return 1
    }
    # The installer's functions, which build a release and make its rules. In this
    # function's scope; it also turns on strict mode and stop on error.
    . (Join-Path $PSScriptRoot 'install.ps1')
    if (-not (Test-Elevated)) {
        Write-Host 'FAILED: run it from an elevated PowerShell'
        return 1
    }
    # A long path under Program Files: a rule does not match a program by a short name.
    # The installer's functions build under it instead of the real folder.
    $InstallRoot = Join-Path $env:ProgramFiles 'BrowserFleetFirewallCheck'
    if (Test-Path -LiteralPath $InstallRoot) {
        Write-Host "FAILED: $InstallRoot exists"
        return 1
    }
    $status = 1
    try {
        Invoke-FirewallProof | Out-Host
        Write-Host 'ok: job pages connect directly; the metadata rules block, are repaired, and are removed'
        $status = 0
    } catch {
        Write-Host "FAILED: $($_.Exception.Message)"
        Write-Host $_.ScriptStackTrace
    } finally {
        foreach ($process in @(Get-ProcessesUnder $InstallRoot)) {
            Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
        }
        try {
            if (Test-Path -LiteralPath $InstallRoot) { Remove-Item -LiteralPath $InstallRoot -Recurse -Force }
        } catch {
            Write-Host "cleanup: $InstallRoot could not be removed: $_"
        }
        # Whatever is left of the folder: by the start of their group's name.
        try {
            Remove-RulesByName @(Get-NetFirewallRule -PolicyStore PersistentStore -ErrorAction Stop |
                    Where-Object { "$($_.Group)".StartsWith("$RuleGroup $InstallRoot\", 'OrdinalIgnoreCase') } |
                    ForEach-Object { $_.Name })
        } catch {
            Write-Host "cleanup: the rules could not be removed: $_"
            $status = 1
        }
    }
    return $status
}

if ($MyInvocation.InvocationName -ne '.') { exit (Invoke-FirewallMain) }
