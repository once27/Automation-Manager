# CI only: put the Windows worker on a throwaway machine with install.ps1, check it,
# update it, roll it back, crash it and remove it. It registers services, writes
# under Program Files and ProgramData and kills processes, so it refuses to run on a
# machine that already has an install.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File workers\windows\check_native.ps1
#
# It needs CI=true, an elevated PowerShell 5.1, uv 0.13.7 on PATH, Git's openssl and
# the workspace (uv sync --locked --all-packages), which runs fake_api.py.
#
# Whether the firewall rules block is check_firewall.ps1's to show; this one shows that
# they are there whenever the worker can start.
#
# The proxy is fake_proxy.py on this machine: what a real one does with the worker's
# traffic is not shown, nor what it can reach itself.
#
# It does not check window close, sign-out, shutdown, reboot, log rotation, or Windows 11
# (the runner is Windows Server).
#
# Dot-sourcing it defines the functions and runs nothing.

# The installer's functions, constants and pins; dot-sourced, it installs nothing.
. (Join-Path $PSScriptRoot 'install.ps1')

$Checkout = $SourceRoot
$Credential = 'not-a-real-windows-check-credential'
$WrongCredential = 'not-the-credential-the-server-knows'
$OtherPythonVersion = '3.12.15'  # another patch, to see that a rollback goes back to it

$OtherRuleGroup = 'BrowserFleet CI'

# ---- what must be true before anything is touched

# Why this machine must not be used, or nothing.
function Get-InstallFound([string]$InstallFolder, [string]$DataFolder, [string[]]$Services) {
    foreach ($name in $Services) {
        if (Get-Service -Name $name -ErrorAction SilentlyContinue) { "the service $name exists" }
    }
    foreach ($folder in @($InstallFolder, $DataFolder)) {
        if (Test-Path -LiteralPath $folder) { "$folder exists" }
    }
}

# ---- the config and the certificate

function Write-WorkerConfig([string]$Path, [string]$Endpoint, [string]$Secret) {
    $config = [ordered]@{
        endpoint       = $Endpoint
        credential     = $Secret
        worker_id      = [guid]::NewGuid().ToString()
        worker_name    = 'windows-check'
        platform       = 'windows'
        environment    = 'windows_native'
        worker_version = '0.1.0'
        capabilities   = [ordered]@{
            browsers        = @('chromium')
            execution_modes = @('headless')
            session_modes   = @('ephemeral')
            max_concurrency = 1
        }
        resources      = [ordered]@{ cpu_cores = 2; memory_mb = 2048 }
    }
    Write-Utf8 $Path ($config | ConvertTo-Json -Depth 4)
}

# A certificate for 127.0.0.1. The service is pointed at it with SSL_CERT_FILE, so
# the machine's trusted roots are not changed.
function New-Certificate([string]$Folder) {
    $openssl = Join-Path $env:ProgramFiles 'Git\usr\bin\openssl.exe'
    Assert-That (Test-Path -LiteralPath $openssl) "no openssl at $openssl"
    $certificate = Join-Path $Folder 'cert.pem'
    $key = Join-Path $Folder 'key.pem'
    # openssl reports its progress on stderr.
    Invoke-Native $openssl @('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
        '-keyout', $key, '-out', $certificate, '-subj', '/CN=127.0.0.1',
        '-addext', 'subjectAltName=IP:127.0.0.1')
    return @{ Certificate = $certificate; Key = $key }
}

# ---- the stand-in server

function Get-FakeApiEvents([string]$Path) {
    $lines = (Read-Shared $Path) -split "`n"
    # The last piece is empty, or a line that is still being written.
    for ($i = 0; $i -lt $lines.Count - 1; $i++) { $lines[$i].TrimEnd("`r") }
}

# The events after the first $From that are, or match, $Pattern.
function Find-FakeApiEvent([string]$Path, [int]$From, [string]$Pattern) {
    @(Get-FakeApiEvents $Path) | Select-Object -Skip $From | Where-Object { $_ -like $Pattern }
}

function Start-FakeApi([string]$Folder, [hashtable]$Tls) {
    $python = Join-Path $Checkout '.venv\Scripts\python.exe'
    Assert-That (Test-Path -LiteralPath $python) 'run "uv sync --locked --all-packages" first'
    $events = Join-Path $Folder 'events.log'
    $commands = Join-Path $Folder 'commands.txt'
    Write-Utf8 $commands ''
    $quoted = @((Join-Path $Checkout 'workers\windows\fake_api.py'), '--credential', $Credential,
        '--commands', $commands, '--port', '0', '--cert', $Tls.Certificate, '--key', $Tls.Key) |
        ForEach-Object { '"' + $_ + '"' }
    $process = Start-Process -FilePath $python -ArgumentList $quoted -PassThru -WindowStyle Hidden `
        -RedirectStandardOutput $events -RedirectStandardError (Join-Path $Folder 'api-errors.log')
    $api = @{ Process = $process; Events = $events; Commands = $commands; Port = 0; Proxies = @() }
    try {
        Wait-Until 30 'the stand-in server listening' {
            Assert-That (-not $process.HasExited) "fake_api.py ended: $(Read-Shared (Join-Path $Folder 'api-errors.log'))"
            @(Find-FakeApiEvent $events 0 'listening port=*').Count -gt 0
        }
        $api.Port = [int](@(Find-FakeApiEvent $events 0 'listening port=*')[0] -replace '^listening port=', '')
    } catch {
        Stop-Tree $process.Id
        throw
    }
    return $api
}

function Send-Command([hashtable]$Api, [string]$Command) {
    [IO.File]::AppendAllText($Api.Commands, "$Command`n", (New-Object Text.UTF8Encoding($false)))
}

function Wait-FakeApiEvent([hashtable]$Api, [int]$From, [string]$Pattern, [int]$Seconds) {
    Wait-Until $Seconds "the server hearing '$Pattern'" {
        @(Find-FakeApiEvent $Api.Events $From $Pattern).Count -gt 0
    }
}

# ---- the stand-in proxy

# host:port of each one, which no output of the installer and no log may hold.
$ProxyValues = @()

# $Mode is '--tunnel', or '--login' for one that wants a user name.
function Start-StandInProxy([string]$Folder, [string]$Mode) {
    $python = Join-Path $Checkout '.venv\Scripts\python.exe'
    $log = Join-Path $Folder "proxy$Mode.log"
    $errors = Join-Path $Folder "proxy$Mode-errors.log"
    $process = Start-Process -FilePath $python -PassThru -WindowStyle Hidden `
        -ArgumentList @('-I', '-S', '-B', "`"$(Join-Path $Checkout 'workers\windows\fake_proxy.py')`"", $Mode) `
        -RedirectStandardOutput $log -RedirectStandardError $errors
    $stand = @{ Process = $process; Log = $log; Port = 0 }
    try {
        Wait-Until 30 'the stand-in proxy listening' {
            Assert-That (-not $process.HasExited) "fake_proxy.py ended: $(Read-Shared $errors)"
            @(Find-FakeApiEvent $log 0 'listening port=*').Count -gt 0
        }
        $stand.Port = [int](@(Find-FakeApiEvent $log 0 'listening port=*')[0] -replace '^listening port=', '')
    } catch {
        Stop-Tree $process.Id
        throw
    }
    $script:ProxyValues += "127.0.0.1:$($stand.Port)"
    return $stand
}

# Have the worker open $Url in a job. Returns how the job ended.
function Open-Page([hashtable]$Api, [string]$Url) {
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Send-Command $Api "page $Url"
    $ends = '^(completed|failed .*|refused|cancelled)$'
    Wait-Until 90 "the job that opens $Url ending" {
        @(Find-FakeApiEvent $Api.Events $from '*' | Where-Object { $_ -match $ends }).Count -gt 0
    }
    return @(Find-FakeApiEvent $Api.Events $from '*' | Where-Object { $_ -match $ends })[0]
}

# What the proxy heard after its first $From lines: the worker's own connection to the
# server, and the page of a job, which nothing else than the proxy can answer. $Url must
# be of a name that no other step uses.
function Assert-ProxyUsed([hashtable]$Api, [hashtable]$Stand, [int]$From, [string]$Url) {
    $ended = Open-Page $Api $Url
    $heard = @(Get-FakeApiEvents $Stand.Log | Select-Object -Skip $From)
    $heard | ForEach-Object { Write-Host "the proxy heard: $_" }
    Assert-That (@($heard | Where-Object { $_.StartsWith("connect 127.0.0.1:$($Api.Port) ") }).Count -gt 0) "the worker's connection did not go through the proxy"
    Assert-That (@($heard | Where-Object { $_.StartsWith("page $Url ") }).Count -gt 0) 'the job page did not go through the proxy'
    Assert-That ($ended -eq 'completed') "the job that opened a page through the proxy ended with $ended"
    Assert-That (@($heard | Where-Object { $_ -like '*169.254.*' -or $_ -like '*fe80:*' }).Count -eq 0) 'the proxy was asked for a link-local address'
}

# The same worker without the proxy: the page's name does not exist, so the job fails.
function Assert-ProxyUnused([hashtable]$Api, [hashtable]$Stand, [int]$From, [string]$Url) {
    $ended = Open-Page $Api $Url
    $heard = @(Get-FakeApiEvents $Stand.Log | Select-Object -Skip $From)
    Assert-That ($heard.Count -eq 0) "something went through the proxy: $($heard -join '; ')"
    Assert-That ($ended -like 'failed *') "the job that opened a page with no proxy ended with $ended"
    # One that is down would have heard nothing either.
    $control = "http://control-$([guid]::NewGuid().ToString('N')).invalid/"
    Invoke-WebRequest -Uri $control -Proxy "http://127.0.0.1:$($Stand.Port)" -UseBasicParsing -TimeoutSec 30 | Out-Null
    $heard = @(Get-FakeApiEvents $Stand.Log | Select-Object -Skip $From)
    Assert-That (@($heard | Where-Object { $_.StartsWith("page $control ") }).Count -gt 0) 'NO POSITIVE CONTROL: the proxy hears nothing at all, so this shows nothing'
}

function Assert-ProxyFile([string]$Expected) {
    $path = Get-ProxyFile
    Assert-That ((Read-Shared $path) -ceq $Expected) "$path changed"
    $others = @(Get-AccessRules $path | Where-Object { $ServiceSids -notcontains $_.IdentityReference.Value })
    Assert-That ($others.Count -eq 0) "$path is open to $(@($others | ForEach-Object { $_.IdentityReference.Value }) -join ', ')"
    Assert-That ($ServiceSids -contains (Get-FolderOwner $path)) "$path has another owner"
}

# ---- the services

function Stop-Tree([int]$Id) {
    $ErrorActionPreference = 'Continue'
    & taskkill.exe /T /F /PID $Id | Out-Null
}

# Start the worker's service and wait until it has registered. Returns its worker's id.
function Start-Worker([hashtable]$Api, [string]$ReadyFile) {
    Remove-Item -LiteralPath $ReadyFile -ErrorAction SilentlyContinue
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Invoke-Native 'sc.exe' @('start', $ServiceName)
    Wait-Until 90 'the worker being ready' { (Get-ReadyPid $ReadyFile) -ne 0 }
    Wait-FakeApiEvent $Api $from 'registered *' 60
    return Get-ReadyPid $ReadyFile
}

# Taken while the process runs, so that its exit code can be read after it ends.
function Get-ProcessHandle([int]$Id) {
    $process = [Diagnostics.Process]::GetProcessById($Id)
    [void]$process.Handle
    return $process
}

function Assert-ExitedCleanly([Diagnostics.Process]$Process, [string]$What) {
    Assert-That ($Process.WaitForExit(30000)) "${What}: the worker did not exit"
    Assert-That ($Process.ExitCode -eq 0) "${What}: the worker exited $($Process.ExitCode), not 0"
    Wait-Until 20 "${What}: every process of the install ending" {
        @(Get-ProcessesUnder $InstallRoot).Count -eq 0
    }
}

# ---- the running worker's token
# What the process has, not what the service is configured to get.

# Compiled when first used, so that dot-sourcing the script runs nothing. C# 5.
$TokenReader = @'
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text;

public static class BrowserFleetToken
{
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern IntPtr OpenProcess(uint access, bool inherit, int id);
    [DllImport("kernel32.dll")]
    static extern bool CloseHandle(IntPtr handle);
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr token);
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool GetTokenInformation(IntPtr token, int kind, IntPtr data, int size, out int needed);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool LookupPrivilegeName(string system, IntPtr luid, StringBuilder name, ref int length);

    static Exception Failed(string call)
    {
        int error = Marshal.GetLastWin32Error();
        return new InvalidOperationException(
            call + " failed: " + error + " " + new Win32Exception(error).Message);
    }

    static IntPtr Information(IntPtr token, int kind)
    {
        int size;
        GetTokenInformation(token, kind, IntPtr.Zero, 0, out size);
        if (size == 0) throw Failed("GetTokenInformation");
        IntPtr data = Marshal.AllocHGlobal(size);
        if (!GetTokenInformation(token, kind, data, size, out size)) throw Failed("GetTokenInformation");
        return data;
    }

    static string Sid(IntPtr entry)
    {
        return new SecurityIdentifier(Marshal.ReadIntPtr(entry)).Value;
    }

    // One "kind|value" for the user, each group (also disabled and deny-only ones)
    // and each privilege (also disabled ones).
    public static string[] Read(int id)
    {
        IntPtr process = OpenProcess(0x1000, false, id);  // QUERY_LIMITED_INFORMATION
        if (process == IntPtr.Zero) throw Failed("OpenProcess");
        IntPtr token = IntPtr.Zero;
        try
        {
            if (!OpenProcessToken(process, 0x8, out token)) throw Failed("OpenProcessToken");
            List<string> found = new List<string>();

            IntPtr data = Information(token, 1);  // TokenUser
            found.Add("user|" + Sid(data));
            Marshal.FreeHGlobal(data);

            data = Information(token, 2);  // TokenGroups: a count, then SID and attributes
            int count = Marshal.ReadInt32(data);
            for (int i = 0; i < count; i++)
                found.Add("group|" + Sid(IntPtr.Add(data, IntPtr.Size + i * 2 * IntPtr.Size)));
            Marshal.FreeHGlobal(data);

            data = Information(token, 3);  // TokenPrivileges: a count, then 12 bytes each
            count = Marshal.ReadInt32(data);
            for (int i = 0; i < count; i++)
            {
                StringBuilder name = new StringBuilder(128);
                int length = name.Capacity;
                if (!LookupPrivilegeName(null, IntPtr.Add(data, 4 + i * 12), name, ref length))
                    throw Failed("LookupPrivilegeName");
                found.Add("privilege|" + name);
            }
            Marshal.FreeHGlobal(data);
            return found.ToArray();
        }
        finally
        {
            if (token != IntPtr.Zero) CloseHandle(token);
            CloseHandle(process);
        }
    }
}
'@

function Get-ProcessToken([int]$Id) {
    if (-not ('BrowserFleetToken' -as [type])) { Add-Type -TypeDefinition $TokenReader }
    # An administrator needs the debug privilege on for another account's process.
    # Only one has the right to it: for anyone else this throws.
    if (Test-Elevated) { [Diagnostics.Process]::EnterDebugMode() }
    $lines = @([BrowserFleetToken]::Read($Id))
    return @{
        User       = @($lines -like 'user|*')[0].Split('|')[1]
        Groups     = @($lines -like 'group|*' | ForEach-Object { $_.Split('|')[1] })
        Privileges = @($lines -like 'privilege|*' | ForEach-Object { $_.Split('|')[1] })
    }
}

function Assert-WorkerToken([int]$Id, [string]$Sid) {
    $token = Get-ProcessToken $Id
    Assert-That ($token.User -eq $Sid) "the worker runs as $($token.User), not $Sid"
    Assert-That ($token.Groups -notcontains 'S-1-5-32-544') "the worker's token holds Administrators"
    $privileges = @($token.Privileges) -join ', '
    Assert-That ($privileges -eq 'SeChangeNotifyPrivilege') "the worker's privileges are: $privileges"
}

# ---- what a failure shows

function Show-Diagnostics([hashtable]$Api) {
    $ErrorActionPreference = 'Continue'
    $files = @(Get-ChildItem -Path "$DataRoot\logs", "$DataRoot\check-temp", "$InstallRoot\service",
            "$InstallRoot\check-service" -Filter '*.log' -ErrorAction SilentlyContinue |
            ForEach-Object { $_.FullName })
    if ($Api) { $files += @($Api.Events) + @($Api.Proxies | ForEach-Object { $_.Log }) }
    foreach ($file in $files) {
        Write-Host "---- $file"
        (Read-Shared $file) -split "`n" | Select-Object -Last 80 | Out-Host
    }
    foreach ($name in @($ServiceName, $CheckName)) {
        foreach ($query in @('queryex', 'qc', 'qfailure', 'qprivs')) {
            Write-Host "---- sc.exe $query $name"
            & sc.exe $query $name | Out-Host
        }
    }
    Write-Host '---- Service Control Manager events'
    Get-WinEvent -FilterHashtable @{ LogName = 'System'; ProviderName = 'Service Control Manager' } -MaxEvents 25 -ErrorAction SilentlyContinue |
        ForEach-Object { "$($_.TimeCreated) $($_.Id) $($_.Message)" } | Out-Host
}

# ---- what must hold

# What the last action printed, line by line.
$StepSaid = @()

# Run install.ps1's action, as its command line does, and judge how it ended.
function Step-Installer([string]$Action, [int]$Expected = 0, [string[]]$Saying = @(), [hashtable]$Options = @{}) {
    Write-Host "-- install.ps1 $Action $(@($Options.Keys | Sort-Object) -join ' ')"
    $said = @(Invoke-Installer $Action $Options 6>&1)
    $code = $said[-1]
    $text = ($said | Select-Object -SkipLast 1 | ForEach-Object { "$_" }) -join "`n"
    $script:StepSaid = $text -split "`n"
    Write-Host $text
    foreach ($value in $ProxyValues) {
        Assert-That (-not $text.Contains($value)) "$Action told a proxy setting"
    }
    Assert-That ($code -eq $Expected) "$Action exited $code, not $Expected"
    foreach ($part in $Saying) {
        Assert-That ($text -like "*$part*") "$Action did not say '$part'"
    }
}

# A copy of what a release is made of, to change without changing the checkout.
function New-Source([string]$Folder, [string]$File, [string]$Find, [string]$Replace) {
    $SourceRoot = $Checkout  # for Copy-ReleaseFiles: an earlier step may have changed it
    Copy-ReleaseFiles $Folder
    $path = Join-Path $Folder $File
    $text = [IO.File]::ReadAllText($path)
    if ($Find) {
        Assert-That $text.Contains($Find) "'$Find' is not in $File"
        $text = $text.Replace($Find, $Replace)
    } else {
        $text += $Replace
    }
    Write-Utf8 $path $text
}

# A release that differs from the checkout's in a setting of its registration, so that
# an update and a rollback show whether the settings are applied again.
function New-NewerSource([string]$Folder) {
    New-Source $Folder 'workers\windows\browserfleet-worker.xml' '<resetfailure>5 min</resetfailure>' '<resetfailure>6 min</resetfailure>'
}

# What Get-Registration says for that release, from what it says for the checkout's.
function Get-NewerRegistration([string]$Usual) {
    $newer = $Usual -replace '(RESET_PERIOD \(in seconds\)\s*:\s*)300\b', '${1}360'
    Assert-That ($newer -ne $Usual) 'the reset period of 300 s was not found in the settings'
    return $newer
}

function Get-Registration {
    $failure = Get-NativeOutput 'sc.exe' @('qfailure', $ServiceName, '5000')
    $privileges = Get-NativeOutput 'sc.exe' @('qprivs', $ServiceName, '5000')
    $service = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'"
    # Read from the registry: a handle from Get-Service would keep a deleted service.
    $depends = @((Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Services\$ServiceName").DependOnService | Sort-Object)
    return "$failure`n$privileges`n$($service.StartName) $($service.PathName) $($depends -join ',')"
}

function Assert-Registration([string]$Expected) {
    $found = Get-Registration
    Assert-That ($found -eq $Expected) "the service's settings changed:`n$found`nwere:`n$Expected"
}

# The worker runs from this release, with its interpreter, as its account.
function Assert-Worker([string]$Release, [string]$Version) {
    Assert-That ((Get-CurrentRelease) -eq $Release) "the current release is $(Get-CurrentRelease), not $Release"
    Assert-That ((Get-ServiceState $ServiceName) -eq 'Running') 'the service is not running'
    $python = Join-Path $InstallRoot "python\cpython-$Version-windows-x86_64-none\python.exe"
    $processes = @(Get-WorkerProcesses $python)
    Assert-That ($processes.Count -eq 1) "there is not exactly one worker under Python $Version"
    Assert-That ($processes[0].CommandLine -like "*releases\$Release\workers\windows\launch.py*") "the worker runs from another release: $($processes[0].CommandLine)"
    $all = @(Get-ProcessesUnder (Join-Path $InstallRoot 'python') | Where-Object { $_.CommandLine -like '*launch.py*' })
    Assert-That ($all.Count -eq 1) 'there is more than one worker'
    Assert-WorkerToken ([int]$processes[0].ProcessId) (Get-ServiceSid $ServiceName)
}

# Who may do what with a path, by SID.
function Get-AccessRules([string]$Path) {
    (Get-Acl -LiteralPath $Path).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])
}

function Assert-SecretAccess([string]$value, [string]$sid) {
    $others = @(Get-AccessRules $value | Where-Object { @('S-1-5-32-544', 'S-1-5-18', $sid) -notcontains $_.IdentityReference.Value })
    Assert-That ($others.Count -eq 0) 'a secret is open to another account'
    Assert-That (@(Get-AccessRules $value | Where-Object { $_.IdentityReference.Value -eq $sid }).Count -gt 0) 'the worker cannot read a secret'
}
function Assert-Access {
    $sid = Get-ServiceSid $ServiceName
    $write = [Security.AccessControl.FileSystemRights]'WriteData, AppendData, Delete, ChangePermissions, TakeOwnership'
    foreach ($relative in @('', 'config', 'config\worker.json', 'logs', 'temp', 'secrets', 'secrets\secrets.json')) {
        $path = if ($relative) { Join-Path $DataRoot $relative } else { $DataRoot }
        $others = @(Get-AccessRules $path | Where-Object { @('S-1-5-32-544', 'S-1-5-18', $sid) -notcontains $_.IdentityReference.Value })
        Assert-That ($others.Count -eq 0) "$path is open to $(@($others | ForEach-Object { $_.IdentityReference.Value }) -join ', ')"
        Assert-That ($ServiceSids -contains (Get-Acl -LiteralPath $path).GetOwner([Security.Principal.SecurityIdentifier]).Value) "$path has another owner"
    }
    Assert-That (Get-Acl -LiteralPath $DataRoot).AreAccessRulesProtected 'the data folder inherits permissions'
    foreach ($relative in @('config', 'config\worker.json', 'secrets', 'secrets\secrets.json')) {
        $writing = @(Get-AccessRules (Join-Path $DataRoot $relative) |
                Where-Object { $_.IdentityReference.Value -eq $sid -and ($_.FileSystemRights -band $write) })
        Assert-That ($writing.Count -eq 0) "the worker can change $relative"
    }
    # The install: the worker and ordinary users read it and change nothing.
    $release = Get-ReleasePath (Get-CurrentRelease)
    foreach ($path in @($InstallRoot, (Join-Path $InstallRoot 'service'), $release, (Join-Path $release 'browsers'), (Get-ReleasePython (Get-CurrentRelease)))) {
        $writing = @(Get-AccessRules $path |
                Where-Object { $_.AccessControlType -eq 'Allow' -and ($_.FileSystemRights -band $write) -and
                    @($sid, 'S-1-5-32-545', 'S-1-5-11', 'S-1-1-0') -contains $_.IdentityReference.Value })
        Assert-That ($writing.Count -eq 0) "$path can be changed by the worker or a user"
    }
}

# The firewall rules of every release of this install.
function Get-InstallRules {
    Get-NetFirewallRule -PolicyStore PersistentStore -ErrorAction Stop |
        Where-Object { "$($_.Group)".StartsWith("$RuleGroup $InstallRoot\", 'OrdinalIgnoreCase') }
}

# The current release and the one before it have all their rules, in force. No other
# has any, unless one that failed is still there.
function Assert-Rules([switch]$FailedOneLeft) {
    $all = @(Get-InstallRules)
    $groups = @()
    foreach ($id in @((Get-CurrentRelease), (Get-PreviousRelease)) | Where-Object { $_ }) {
        $group = Get-RuleGroup $id
        $groups += $group
        $good = @($all | Where-Object { $_.Group -eq $group -and (Test-BlockingRule $_) } | ForEach-Object { $_.Name })
        $expected = @(Get-ExpectedRule $id | ForEach-Object { $_.Name })
        # Two each for Python, Node and the browser at least.
        Assert-That ($expected.Count -ge 6) "release $id should have more than $($expected.Count) rules"
        $missing = @($expected | Where-Object { $good -notcontains $_ })
        Assert-That ($missing.Count -eq 0) "release $id lacks $($missing.Count) of its $($expected.Count) firewall rules"
    }
    $others = @($all | Where-Object { $groups -notcontains $_.Group } | ForEach-Object { $_.Group } | Select-Object -Unique)
    Assert-That ($FailedOneLeft -or $others.Count -eq 0) "rules are left of: $($others -join ', ')"
}

function Test-ServiceProfile([string]$Name) {
    return (Test-ProfileKey (Get-ServiceSid $Name)) -or
        @(Get-ChildItem -LiteralPath $ServiceProfiles -Directory -Force |
                Where-Object { $_.Name -eq $Name -or $_.Name -like "$Name.*" }).Count -gt 0
}

# The one case in which a profile may be left: Windows has it loaded now, and the last
# action said so of this account.
function Test-ProfileStillLoaded([string]$Name) {
    $sid = Get-ServiceSid $Name
    return $StepSaid -contains "WARNING: $(Get-LoadedProfileWarning $Name $sid)" -and
        @(Get-LoadedHives $sid).Count -gt 0
}

# The last action found a profile to remove, or its absence would show nothing.
function Assert-ProfileWasThere([string]$Name) {
    Assert-That ((Test-ProfileStillLoaded $Name) -or @($StepSaid -like "removing the profile of $Name,*").Count -gt 0) "no profile of $Name was found to remove"
}

function Assert-NoServiceProfile([string]$Name) {
    if (Test-ProfileStillLoaded $Name) {
        Write-Host "the profile of $Name is still loaded, as the installer warned: accepted"
        return
    }
    Assert-That (-not (Test-ServiceProfile $Name)) "the profile of $Name is left: its folder or ProfileList entry"
}

# ---- the resource limits

# Have the worker open a page that asks for 5000 MB, more than the default limit of
# 4096 MB and less than the machine has. It says by requests how far it got. Returns how
# the job ended and what was asked of the page server.
function Open-HogPage([hashtable]$Api, [string]$Work) {
    $site = Join-Path $Work "site-$([guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory $site | Out-Null
    Write-Utf8 (Join-Path $site 'hog.html') @'
<script>
function say(path) { const request = new XMLHttpRequest(); request.open('GET', path, false); request.send(); }
let held = [];
say('/began');
try { while (held.length < 100) held.push(new Uint8Array(50e6).fill(1)); say('/held-all'); }
catch (error) { const mb = held.length * 50; held.forEach(a => a.buffer.transfer(0)); held = []; say('/refused?mb=' + mb + '&error=' + error.name); }
</script>
'@
    $said = "$site.log"
    $asked = "$site-requests.log"
    $server = Start-Process -FilePath (Join-Path $Checkout '.venv\Scripts\python.exe') -PassThru -WindowStyle Hidden `
        -ArgumentList @('-I', '-u', '-m', 'http.server', '0', '--bind', '127.0.0.1', '--directory', "`"$site`"") `
        -RedirectStandardOutput $said -RedirectStandardError $asked
    try {
        Wait-Until 30 'the page server listening' { (Read-Shared $said) -match 'port \d+' }
        [void]((Read-Shared $said) -match 'port (\d+)')
        $port = $Matches[1]
        try {
            $ended = Open-Page $Api "http://127.0.0.1:$port/hog.html"
        } catch {
            Write-Host "the page server was asked: $(Read-Shared $asked)"
            throw
        }
        $requests = Read-Shared $asked
        Assert-That $requests.Contains('GET /began') "the page that takes memory did not run: $ended"
        Write-Host "the job that takes memory ended: $ended"
        $after = Open-Page $Api "http://127.0.0.1:$port/"
        Assert-That ($after -eq 'completed') "the job after it ended with $after"
        return $requests
    } finally {
        Stop-Tree $server.Id
    }
}

# Under the default limit the page is refused memory, and the worker goes on. Then, as a
# control, the same page under no memory limit gets it all: so it was the limit, not the
# machine or the browser. The variable reaches the worker through the service's
# definition, which is read at each start, so no restart of Windows is needed.
function Assert-MemoryLimit([hashtable]$Api, [string]$Work) {
    $ready = Join-Path $DataRoot 'temp\worker.ready'
    $worker = Get-ReadyPid $ready
    $requests = Open-HogPage $Api $Work
    Assert-That (-not $requests.Contains('GET /held-all')) 'a job page held 5000 MB: the memory limit does not hold'
    Assert-That ($requests -match 'GET /refused\?mb=(\d+)&error=RangeError') 'the page was not told that memory is refused, so nothing shows the limit'
    $held = [int]$Matches[1]
    Assert-That ($held -gt 0 -and $held -lt 4096) "the page was refused after $held MB, which the limit does not explain"
    Assert-That ((Get-ReadyPid $ready) -eq $worker) 'the worker did not go on'

    $path = Get-DefinitionPath
    $definition = [IO.File]::ReadAllText($path)
    Assert-That $definition.Contains('</service>') 'the definition has no end to add a variable before'
    Stop-WorkerService
    try {
        Write-Utf8 $path $definition.Replace('</service>', '<env name="BROWSERFLEET_WORKER_MEMORY_MB" value="0"/></service>')
        [void](Start-Worker $Api $ready)
        Assert-That (Read-Shared (Join-Path $DataRoot "logs\$ServiceName.err.log")).Contains('BROWSERFLEET_WORKER_MEMORY_MB=0') 'the worker did not get the variable'
        $requests = Open-HogPage $Api $Work
        Assert-That $requests.Contains('GET /held-all') 'with no memory limit the page did not get 5000 MB either, so the run above shows nothing'
    } finally {
        Stop-WorkerService
        Write-Utf8 $path $definition
    }
    [void](Start-Worker $Api $ready)
}

# ---- the check

function Invoke-Checks([string]$Work, [hashtable]$Api) {
    $config = Join-Path $DataRoot 'config\worker.json'
    $certificate = Join-Path $DataRoot 'config\cert.pem'
    $logs = Join-Path $DataRoot 'logs'
    $ready = Join-Path $DataRoot 'temp\worker.ready'
    $endpoint = "wss://127.0.0.1:$($Api.Port)/api/v1/workers/connect"
    $sid = Get-ServiceSid $ServiceName
    # The service trusts the test certificate through SSL_CERT_FILE, so the
    # machine's trusted roots are not changed.
    $script:ExtraEnvironment = @{ SSL_CERT_FILE = $certificate }
    # Of no release: it must be there to the end.
    New-NetFirewallRule -Name 'browserfleet-ci-other' -DisplayName 'BrowserFleet: CI' -Group $OtherRuleGroup `
        -Direction Outbound -Action Block -Program 'C:\no-such-program.exe' -RemoteAddress '192.0.2.1' -ErrorAction Stop | Out-Null

    Write-Host '== install without a worker.json: installed, not started'
    # The check service's profile and event log source are said when they are there
    # to remove, or their absence afterwards would show nothing.
    Step-Installer 'Install' 0 "removing the event log source $CheckName", 'ok: link-local IPv4 (169.254.169.254) is blocked', 'ok: link-local IPv6 (fe80::a9fe:a9fe) is blocked', $AllChecksPassed
    Assert-Rules
    Assert-ProfileWasThere $CheckName
    Assert-That ((Get-ServiceMode $ServiceName) -eq 'Manual') 'a service with no config starts at boot'
    Assert-That ((Get-ServiceState $ServiceName) -eq 'Stopped') 'a service with no config was started'
    Assert-That ((Get-ServiceState $CheckName) -eq 'Absent') 'the check service was left'
    Assert-NoServiceProfile $CheckName

    Write-Host '== with the config: started at boot, as its own account'
    Copy-Item -LiteralPath (Join-Path $Work 'cert.pem') -Destination $certificate
    Write-WorkerConfig (Join-Path $Work 'worker.json') $endpoint $Credential
    Copy-Item -LiteralPath (Join-Path $Work 'worker.json') -Destination $config
    # Rules that the worker reads at its start, and a value that another user may read:
    # the installer takes that away.
    Write-Utf8 (Join-Path (Get-SecretsFolder) 'secrets.json') '{"version": 1, "secrets": {"check": {"file": "check", "workflows": ["demo_extraction"], "origins": ["https://example.com"]}}}'
    $value = Join-Path (Get-SecretsFolder) 'check'
    Write-Utf8 $value 'not-a-real-secret'
    Invoke-Native 'icacls.exe' @($value, '/grant', '*S-1-5-32-545:R', '/q')
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Step-Installer 'Install'
    Wait-FakeApiEvent $Api $from 'registered *' 60
    Assert-SecretAccess $value $sid
    Assert-That ([IO.File]::ReadAllText((Get-DefinitionPath)).Contains('BROWSERFLEET_SECRETS_DIR')) 'the worker was not given the secrets folder'
    $first = Get-CurrentRelease
    Assert-Worker $first $PythonVersion
    Assert-That ((Get-ServiceMode $ServiceName) -eq 'Auto') 'the service does not start at boot'
    $registration = Get-Registration
    Write-Host $registration
    Assert-That (@([regex]::Matches($registration, 'RESTART')).Count -eq 5) 'there are not five restarts'
    Assert-That (@([regex]::Matches($registration, 'Se\w+Privilege')).Count -eq 1) 'there is not exactly one privilege'
    Assert-That ($registration -like '*Dnscache,Tcpip*') 'the dependencies are missing'
    Assert-Access
    Assert-NoServiceProfile $CheckName
    # Or "removed" at the end would show nothing.
    Assert-That (Test-ServiceProfile $ServiceName) 'the worker service has no profile to remove later'
    Assert-That ([Diagnostics.EventLog]::SourceExists($ServiceName)) 'the worker service has no event log source to remove later'

    Write-Host '== a job page cannot take more memory than the worker may have'
    Assert-MemoryLimit $Api $Work

    # These come first: Windows counts crashes against the service for 5 minutes, so
    # after the broken releases below it would not restart a killed worker.
    Write-Host '== stopping the service during a job'
    $worker = Get-ReadyPid $ready
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Send-Command $Api 'job'
    Wait-FakeApiEvent $Api $from 'holding' 60
    $handle = Get-ProcessHandle $worker
    Invoke-Native 'sc.exe' @('stop', $ServiceName)
    Wait-Until 40 'the service stopping' { (Get-ServiceState $ServiceName) -eq 'Stopped' }
    Wait-FakeApiEvent $Api $from 'failed error_code=WORKER_SHUTDOWN' 10
    Assert-ExitedCleanly $handle 'stop during a job'

    $python = Get-ReleasePython $first
    Write-Host '== a killed worker is restarted'
    $worker = Start-Worker $Api $ready
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Stop-Process -Id $worker -Force
    Wait-Until 90 'a new worker after the kill' { @(0, $worker) -notcontains (Get-ReadyPid $ready) }
    $worker = Get-ReadyPid $ready
    Wait-FakeApiEvent $Api $from 'registered *' 60
    Assert-That (@(Get-WorkerProcesses $python).Count -eq 1) 'there is not exactly one worker'

    Write-Host '== killing the wrapper leaves one worker'
    $wrapperPid = (Get-CimInstance Win32_Service -Filter "Name='$ServiceName'").ProcessId
    Assert-That ($wrapperPid -gt 0 -and $wrapperPid -ne $worker) 'the wrapper was not found'
    $orphan = Get-ProcessHandle $worker
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Stop-Process -Id $wrapperPid -Force
    Assert-That ($orphan.WaitForExit(20000)) 'the orphaned worker did not stop'
    Wait-Until 90 'a new worker after the wrapper was killed' { @(0, $worker) -notcontains (Get-ReadyPid $ready) }
    $worker = Get-ReadyPid $ready
    Assert-That (@(Get-WorkerProcesses $python).Count -eq 1) 'there is not exactly one worker'
    # Before it can be told anything; "ready" comes before it connects.
    Wait-FakeApiEvent $Api $from 'registered *' 60

    Write-Host '== a worker told to shut down exits 0 and stays stopped'
    $handle = Get-ProcessHandle $worker
    Send-Command $Api 'shutdown'
    Assert-ExitedCleanly $handle 'server shutdown'
    Wait-Until 40 'the service stopping' { (Get-ServiceState $ServiceName) -eq 'Stopped' }
    Start-Sleep -Seconds 25 # well past the 10 s restart delay
    Assert-That ((Get-ServiceState $ServiceName) -eq 'Stopped') 'the service was started again after exit 0'

    Start-Worker $Api $ready | Out-Null

    Write-Host '== a second installer is refused'
    $lock = Lock-Installer
    try {
        $ErrorActionPreference = 'Continue'
        $said = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $Checkout 'workers\windows\install.ps1') -Check
        $code = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        Assert-That ($code -eq 1 -and "$said" -like '*another install.ps1 is running*') "a second installer was not refused: $code $said"
    } finally {
        Unlock-Installer $lock
    }

    Write-Host '== -Check, beside the running worker, takes away access added by hand'
    foreach ($relative in @('', 'config', 'logs')) {
        Grant-Folder (Join-Path $DataRoot $relative) 'S-1-5-32-545' 'R'
    }
    $worker = Get-ReadyPid $ready
    Step-Installer 'Check' 0 'removed access to', 'S-1-5-32-545'
    Assert-That ((Get-ReadyPid $ready) -eq $worker) '-Check restarted the worker'
    Assert-Access

    Write-Host '== -Check, beside the running worker, puts firewall rules back'
    $rules = @(Get-RulesOfGroup (Get-RuleGroup $first))
    Remove-NetFirewallRule -Name $rules[0].Name -ErrorAction Stop
    Set-NetFirewallRule -Name $rules[1].Name -Enabled False -ErrorAction Stop
    Step-Installer 'Check' 0 "firewall rule of release $first made:", "firewall rule of release $first repaired:"
    Assert-That ((Get-ReadyPid $ready) -eq $worker) '-Check restarted the worker'
    Assert-Rules

    Write-Host '== a junction where a service folder belongs is refused'
    Stop-WorkerService
    $temp = Join-Path $DataRoot 'temp'
    $canary = Join-Path $Work 'canary'
    New-Item -ItemType Directory $canary | Out-Null
    Write-Utf8 (Join-Path $canary 'worker.ready') 'keep'
    $before = (Get-Acl -LiteralPath $canary).Sddl
    Rename-Item -LiteralPath $temp -NewName 'temp.saved'
    New-Item -ItemType Junction -Path $temp -Target $canary | Out-Null
    Step-Installer 'Install' 1 'is a link or junction'
    Assert-That ((Read-Shared (Join-Path $canary 'worker.ready')) -eq 'keep') 'the installer wrote through the junction'
    Assert-That ((Get-Acl -LiteralPath $canary).Sddl -eq $before) 'the installer changed permissions through the junction'
    Remove-Tree $temp
    Rename-Item -LiteralPath (Join-Path $DataRoot 'temp.saved') -NewName 'temp'
    Invoke-Native 'sc.exe' @('start', $ServiceName)
    Wait-Until 90 'the worker being ready again' { (Get-ReadyPid $ready) -ne 0 }

    Write-Host '== a build that fails leaves the current release'
    $definition = [IO.File]::ReadAllText((Get-DefinitionPath))
    $worker = Get-ReadyPid $ready
    New-Source (Join-Path $Work 'unbuildable') 'workers\agent\pyproject.toml' 'psutil==7.2.2' 'psutil==7.2.1'
    $script:SourceRoot = Join-Path $Work 'unbuildable'

    Write-Host '== a firewall that is off is refused before that build is tried'
    $releases = @(Get-ChildItem -LiteralPath (Join-Path $InstallRoot 'releases') -Force | ForEach-Object { $_.Name }) -join ' '
    Set-NetFirewallProfile -Name Domain -Enabled False -ErrorAction Stop
    try {
        Step-Installer 'Install' 1 'it is off for Domain networks'
        Step-Installer 'Check' 1 'it is off for Domain networks'
    } finally {
        Set-NetFirewallProfile -Name Domain -Enabled True -ErrorAction Stop
    }
    Assert-That ((@(Get-ChildItem -LiteralPath (Join-Path $InstallRoot 'releases') -Force | ForEach-Object { $_.Name }) -join ' ') -eq $releases) 'something was built'
    Assert-That ((Get-ReadyPid $ready) -eq $worker) 'the worker was restarted'

    Write-Host '== the build fails'
    Step-Installer 'Install' 1 'sync --directory'
    Assert-That ([IO.File]::ReadAllText((Get-DefinitionPath)) -eq $definition) 'the definition changed'
    Assert-That ((Get-ReadyPid $ready) -eq $worker) 'the worker was restarted'

    Write-Host '== update, to another release and another Python'
    New-NewerSource (Join-Path $Work 'newer')
    $newerRegistration = Get-NewerRegistration $registration
    $script:SourceRoot = Join-Path $Work 'newer'
    $usual = $PythonVersion
    $script:PythonVersion = $OtherPythonVersion
    Step-Installer 'Install'
    $script:PythonVersion = $usual
    $newer = Get-CurrentRelease
    Assert-That ($newer -ne $first -and (Get-PreviousRelease) -eq $first) 'the update did not keep the release before'
    Assert-Worker $newer $OtherPythonVersion
    Assert-Registration $newerRegistration
    Assert-Access
    Assert-Rules

    Write-Host '== rollback, to the previous Python and browser'
    $script:SourceRoot = Join-Path $Work 'no-such-checkout'  # a rollback builds nothing
    Step-Installer 'Rollback'
    Assert-Worker $first $PythonVersion
    Assert-That ((Get-PreviousRelease) -eq $newer) 'the release rolled away from was not kept'
    $browsers = Join-Path (Get-ReleasePath $first) 'browsers'
    Assert-That ([IO.File]::ReadAllText((Get-DefinitionPath)).Contains($browsers)) 'the browsers are not the old release''s'
    Assert-Registration $registration
    Assert-Rules

    Write-Host '== a release that does not stay up is switched back'
    New-Source (Join-Path $Work 'broken') 'workers\windows\launch.py' 'raise SystemExit(main(sys.argv[1:]))' 'raise SystemExit(1)'
    $script:SourceRoot = Join-Path $Work 'broken'
    # The release to go back to loses its rules after everything before the switch has
    # seen to them, so only the going back itself can put them there again. The log is
    # shown just before that. Defined in this function's scope, and only here; what it
    # reads must have a name that no function between here and there uses ($first is
    # also Set-Release's).
    $showLogAsBefore = ${function:Show-WorkerLog}
    $releaseToStrip = $first
    function Show-WorkerLog {
        & $showLogAsBefore
        Assert-That (@(Get-RulesOfGroup (Get-RuleGroup $releaseToStrip)).Count -gt 0) "release $releaseToStrip had no rules to take away"
        Remove-BrowserFleetFirewallRules $releaseToStrip
        Assert-That (@(Get-RulesOfGroup (Get-RuleGroup $releaseToStrip)).Count -eq 0) "the rules of $releaseToStrip are still there"
        Write-Host "took away the rules of $releaseToStrip"
    }
    Step-Installer 'Install' 1 'Went back', "took away the rules of $first", "firewall rule of release $first made:"
    Remove-Item -LiteralPath function:Show-WorkerLog
    Assert-Worker $first $PythonVersion
    Assert-Rules -FailedOneLeft
    Assert-That ((Get-PreviousRelease) -eq $newer) 'the previous release was lost'
    Assert-Registration $registration

    Write-Host '== a rollback to a release from before the firewall check is refused'
    $checker = Join-Path (Get-ReleasePath $newer) 'workers\windows\check.py'
    $text = [IO.File]::ReadAllText($checker)
    Write-Utf8 $checker $text.Replace('"--all"', '"--no-such-mode"')
    $worker = Get-ReadyPid $ready
    Step-Installer 'Rollback' 1 'from before the check of the firewall rules'
    Assert-That ((Get-ReadyPid $ready) -eq $worker) 'a refused rollback restarted the worker'
    Assert-Worker $first $PythonVersion
    Write-Utf8 $checker $text

    Write-Host '== a rollback to a release that will not start goes back'
    $launcher = Join-Path (Get-ReleasePath $newer) 'workers\windows\launch.py'
    $text = [IO.File]::ReadAllText($launcher)
    Write-Utf8 $launcher $text.Replace('raise SystemExit(main(sys.argv[1:]))', 'raise SystemExit(1)')
    Step-Installer 'Rollback' 1 'Went back'
    Assert-Worker $first $PythonVersion
    Assert-Registration $registration

    # What a cut-off update leaves: the definition names a release that never stayed
    # up, and the same release is installed again. The launcher is still broken.
    Write-Host '== a switch cut off after it named an unproven release goes back'
    Stop-WorkerService
    Remove-Item -LiteralPath (Join-Path (Get-ReleasePath $newer) '.proven')
    Set-PreviousRelease $first
    Write-Definition (New-Definition (Get-ReleasePython $newer) (Get-ReleasePath $newer) $DataRoot $ExtraEnvironment)
    $script:SourceRoot = Join-Path $Work 'newer'
    $script:PythonVersion = $OtherPythonVersion
    Step-Installer 'Install' 1 "release $newer did not stay running", 'Went back'
    $script:PythonVersion = $usual
    Assert-Worker $first $PythonVersion
    Assert-Registration $registration
    Write-Utf8 $launcher $text

    # With the other Python too, or this would be a third release: the rollback behind the
    # proxy, below, goes back to this one and across Python versions.
    Write-Host '== a disabled service is updated and stays disabled'
    Stop-WorkerService
    Invoke-Native 'sc.exe' @('config', $ServiceName, 'start=', 'disabled')
    $script:SourceRoot = Join-Path $Work 'newer'
    $script:PythonVersion = $OtherPythonVersion
    Step-Installer 'Install'
    $script:PythonVersion = $usual
    Assert-That ((Get-ServiceMode $ServiceName) -eq 'Disabled') 'the service is no longer disabled'
    Assert-That ((Get-ServiceState $ServiceName) -eq 'Stopped') 'a disabled service was started'
    Assert-That ((Get-CurrentRelease) -eq $newer) 'the disabled service was not updated'

    Write-Host '== disabled while running is refused'
    Invoke-Native 'sc.exe' @('config', $ServiceName, 'start=', 'auto')
    Invoke-Native 'sc.exe' @('start', $ServiceName)
    Wait-Until 90 'the worker being ready' { (Get-ReadyPid $ready) -ne 0 }
    Invoke-Native 'sc.exe' @('config', $ServiceName, 'start=', 'disabled')
    $script:SourceRoot = $Checkout
    Step-Installer 'Install' 1 'disabled but still running'
    Invoke-Native 'sc.exe' @('config', $ServiceName, 'start=', 'auto')
    Step-Installer 'Install'
    Assert-Worker $first $PythonVersion
    Assert-Rules  # and none of the releases that were pruned

    Write-Host '== an update with a proxy: the connection and the pages go through it'
    $proxy = Start-StandInProxy $Work '--tunnel'
    $Api.Proxies += $proxy
    $options = @{ Proxy = "http://127.0.0.1:$($proxy.Port)"; NoProxy = @('skipped.invalid') }
    $from = @(Get-FakeApiEvents $Api.Events).Count
    $heardFrom = @(Get-FakeApiEvents $proxy.Log).Count
    Step-Installer 'Install' 0 @('must itself block cloud metadata', 'ok: link-local IPv4 (169.254.169.254) is blocked', 'ok: link-local IPv6 (fe80::a9fe:a9fe) is blocked') $options
    Wait-FakeApiEvent $Api $from 'registered *' 60
    Assert-Worker $first $PythonVersion
    Assert-ProxyUsed $Api $proxy $heardFrom 'http://installed.invalid/'
    $ended = Open-Page $Api 'http://skipped.invalid/'
    Assert-That ($ended -like 'failed *') "a page of a -NoProxy host ended with $ended"
    Assert-That (@(Find-FakeApiEvent $proxy.Log 0 '*skipped.invalid*').Count -eq 0) 'a -NoProxy host was asked of the proxy'
    $stored = Read-Shared (Get-ProxyFile)
    Assert-That $stored.Contains($options.Proxy) 'the proxy setting is not stored'
    Assert-That (-not $stored.Contains('before')) 'the proxy setting is still stored as unproven'
    Assert-ProxyFile $stored

    Write-Host '== a rollback keeps the proxy'
    Assert-That ((Get-PreviousRelease) -eq $newer) "the release before is $(Get-PreviousRelease), not $newer"
    $from = @(Get-FakeApiEvents $Api.Events).Count
    $heardFrom = @(Get-FakeApiEvents $proxy.Log).Count
    Step-Installer 'Rollback'
    Wait-FakeApiEvent $Api $from 'registered *' 60
    Assert-Worker $newer $OtherPythonVersion
    Assert-ProxyUsed $Api $proxy $heardFrom 'http://rolled-back.invalid/'

    Write-Host '== a proxy that wants a login is taken back, with the release'
    $login = Start-StandInProxy $Work '--login'
    $Api.Proxies += $login
    $from = @(Get-FakeApiEvents $Api.Events).Count
    $heardFrom = @(Get-FakeApiEvents $proxy.Log).Count
    Step-Installer 'Install' 1 @("release $first did not stay running", "release $newer is running again, with the proxy setting from before") @{ Proxy = "http://127.0.0.1:$($login.Port)" }
    Assert-That (@(Find-FakeApiEvent $login.Log 0 "connect 127.0.0.1:$($Api.Port) *").Count -gt 0) 'the worker never asked the proxy that wants a login'
    Wait-FakeApiEvent $Api $from 'registered *' 60
    Assert-Worker $newer $OtherPythonVersion
    Assert-ProxyUsed $Api $proxy $heardFrom 'http://went-back.invalid/'
    Assert-ProxyFile $stored

    Write-Host '== uninstall keeps the config, and leaves no service or process, and no profile that can be removed'
    $kept = (Get-FileHash -LiteralPath $config).Hash
    Step-Installer 'Uninstall' 0 'which the next install uses'
    Assert-ProxyFile $stored
    foreach ($name in @($ServiceName, $CheckName)) {
        Assert-That ((Get-ServiceState $name) -eq 'Absent') "the service $name is left"
        Assert-That (-not [Diagnostics.EventLog]::SourceExists($name)) "the event log source $name is left"
        Assert-NoServiceProfile $name
    }
    Assert-That (-not (Test-Path -LiteralPath $InstallRoot)) 'the install folder is left'
    Assert-That (-not (Test-Path -LiteralPath (Join-Path $DataRoot 'temp'))) 'the temp folder is left'
    Assert-That ((Get-FileHash -LiteralPath $config).Hash -eq $kept) 'the config changed'
    Assert-That (Test-Path -LiteralPath (Join-Path (Get-SecretsFolder) 'check')) 'the secrets are gone'
    Assert-That (@(Get-AccessRules (Join-Path (Get-SecretsFolder) 'check') | Where-Object { $_.IdentityReference.Value -eq $sid }).Count -eq 0) 'the removed service can still read a secret'
    Assert-That (Test-Path -LiteralPath $logs) 'the logs are gone'
    Assert-That (@(Get-AccessRules $config | Where-Object { $_.IdentityReference.Value -eq $sid }).Count -eq 0) 'the removed service can still read the config'
    Assert-That (@(Get-InstallRules).Count -eq 0) 'firewall rules are left'

    # Again, as after one that was cut off once the folders were gone.
    New-NetFirewallRule -Name 'browserfleet-ci-gone' -DisplayName 'BrowserFleet: CI' -Group (Get-RuleGroup $first) `
        -Direction Outbound -Action Block -Program 'C:\no-such-program.exe' -RemoteAddress '192.0.2.1' -ErrorAction Stop | Out-Null
    Step-Installer 'Uninstall' 0 'removed 1 firewall rules'
    Assert-That (@(Get-InstallRules).Count -eq 0) 'the firewall rule of a release that is gone is left'
    Assert-That (@(Get-RulesOfGroup $OtherRuleGroup).Count -eq 1) 'a firewall rule that is not of the install is gone'
    Step-Installer 'Uninstall'  # and once more: nothing left to do, and no error

    Write-Host '== install again, straight after, with the proxy that was kept'
    $from = @(Get-FakeApiEvents $Api.Events).Count
    $heardFrom = @(Get-FakeApiEvents $proxy.Log).Count
    Step-Installer 'Install'
    Wait-FakeApiEvent $Api $from 'registered *' 60
    Assert-Worker $first $PythonVersion
    Assert-ProxyUsed $Api $proxy $heardFrom 'http://installed-again.invalid/'
    Assert-ProxyFile $stored
    Assert-Access
    Assert-Rules

    Write-Host '== -ClearProxy: the same worker connects directly'
    $from = @(Get-FakeApiEvents $Api.Events).Count
    # The old worker's connection ends with it, and says nothing more to the proxy.
    $heardFrom = @(Get-FakeApiEvents $proxy.Log).Count
    Step-Installer 'Install' 0 'Job pages connect directly' @{ ClearProxy = $true }
    Wait-FakeApiEvent $Api $from 'registered *' 60
    Assert-Worker $first $PythonVersion
    Assert-ProxyUnused $Api $proxy $heardFrom 'http://cleared.invalid/'
    Assert-That (-not (Test-Path -LiteralPath (Get-ProxyFile))) 'the proxy setting is still stored'

    Write-Host '== exit 1 is restarted five times, then given up'
    # The service is new again, so no earlier failure is counted.
    Stop-WorkerService
    Write-WorkerConfig $config $endpoint $WrongCredential
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Invoke-Native 'sc.exe' @('start', $ServiceName)
    Wait-Until 300 'six refused connections' { @(Find-FakeApiEvent $Api.Events $from 'rejected').Count -ge 6 }
    Start-Sleep -Seconds 30
    Assert-That ((Get-ServiceState $ServiceName) -eq 'Stopped') 'the service did not stay stopped'
    $starts = @(Find-FakeApiEvent $Api.Events $from 'rejected').Count
    Assert-That ($starts -eq 6) "the worker was started $starts times, not 6"

    Write-Host '== logs have times, and no log or definition holds a credential'
    $written = @(Get-ChildItem -Path $logs, (Join-Path $InstallRoot 'service') -File |
            Where-Object { $_.Extension -eq '.log' -or $_.Extension -eq '.xml' })
    $errors = Read-Shared (Join-Path $logs "$ServiceName.err.log")
    Assert-That ($errors -match '(?m)^\{"timestamp": ?"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d') 'the log has no times'
    foreach ($file in $written) {
        $text = Read-Shared $file.FullName
        foreach ($secret in @($Credential, $WrongCredential)) {
            Assert-That (-not $text.Contains($secret)) "a credential is in $($file.FullName)"
        }
        foreach ($value in $ProxyValues) {
            Assert-That (-not $text.Contains($value)) "a proxy setting is in $($file.FullName)"
        }
    }
}

function Invoke-Main {
    if ($env:CI -ne 'true') {
        Write-Host 'FAILED: for CI only: it installs and removes the service on this machine'
        return 1
    }
    $found = @(Get-InstallFound $InstallRoot $DataRoot @($ServiceName, $CheckName))
    if ($found.Count -gt 0) {
        Write-Host "FAILED: something is already installed here: $($found -join '; ')"
        return 1
    }
    if (-not (Test-Elevated)) {
        Write-Host 'FAILED: run it from an elevated PowerShell'
        return 1
    }

    # From here on, everything removed at the end is something this run made.
    $work = Join-Path $env:TEMP "browserfleet-check-$([guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory $work | Out-Null
    $api = $null
    $status = 1
    try {
        $tls = New-Certificate $work
        $api = Start-FakeApi $work $tls
        Invoke-Checks $work $api | Out-Host
        Write-Host 'ok: the Windows installer and service passed'
        $status = 0
    } catch {
        Write-Host "FAILED: $($_.Exception.Message)"
        Write-Host $_.ScriptStackTrace
        try { Show-Diagnostics $api | Out-Host } catch { Write-Host "no diagnostics: $_" }
    } finally {
        try { [void](Invoke-Installer 'Uninstall') } catch { Write-Host "cleanup: $_" }
        foreach ($name in @($CheckName, $ServiceName)) {
            if ((Get-ServiceState $name) -ne 'Absent') { & sc.exe delete $name | Out-Host }
        }
        if ($api) {
            foreach ($helper in @($api) + $api.Proxies) { Stop-Tree $helper.Process.Id }
        }
        foreach ($process in @(Get-ProcessesUnder $InstallRoot)) {
            Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
        }
        foreach ($folder in @($InstallRoot, $DataRoot, $work)) {
            try {
                Remove-Tree $folder
            } catch {
                Write-Host "cleanup: $folder could not be removed: $_"
            }
        }
        try {
            Remove-OrphanFirewallRules
            Remove-RulesByName @(Get-RulesOfGroup $OtherRuleGroup | ForEach-Object { $_.Name })
        } catch {
            Write-Host "cleanup: firewall rules could not be removed: $_"
        }
    }
    return $status
}

if ($MyInvocation.InvocationName -ne '.') { exit (Invoke-Main) }
