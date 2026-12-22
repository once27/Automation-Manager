# CI only: put the Windows worker on a throwaway machine as a service, check it and
# remove it. It registers services, writes under Program Files and ProgramData and
# kills processes, so it refuses to run on a machine that already has an install.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File workers\windows\check_native.ps1
#
# It needs CI=true, an elevated PowerShell 5.1, uv 0.13.7 on PATH, Git's openssl and
# the workspace (uv sync --locked --all-packages), which runs fake_api.py.
#
# There is no installer yet: the script lays the files out itself. It does not check
# updates, rollback, uninstall, the folders' permissions against other users, the
# removal of service profiles, window close, sign-out, shutdown or reboot.
#
# Dot-sourcing it defines the functions and runs nothing.

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$Checkout = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$UvVersion = '0.13.7'
$PythonVersion = '3.12.16'
$WrapperUrl = 'https://github.com/winsw/winsw/releases/download/v2.15.0/WinSW.NET462.exe'
$WrapperSha256 = 'ebe20e08107b2bb0b27125d22aee432018b1a55f33fb2f4d9acc678328d0515b'
$ServiceName = 'browserfleet-worker'
$CheckName = 'browserfleet-check'
$Install = Join-Path $env:ProgramFiles 'BrowserFleet'
$Data = Join-Path $env:ProgramData 'BrowserFleet'
$Credential = 'not-a-real-windows-check-credential'
$WrongCredential = 'not-the-credential-the-server-knows'
# All that a release holds. Never the whole checkout, which can hold .env.
$ReleaseFiles = @(
    'pyproject.toml',
    'uv.lock',
    'apps\api\pyproject.toml',
    'workers\agent\pyproject.toml',
    'packages\sdk-python\pyproject.toml',
    'workers\agent\browserfleet_worker',
    'workers\windows\launch.py',
    'workers\windows\check.py',
    'workers\windows\smoke.py'
)

# ---- general

function Assert-That([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}

# A native command's stderr must not end the script; its exit code does.
function Invoke-Native([string]$Program, [string[]]$Arguments) {
    $ErrorActionPreference = 'Continue'
    & $Program @Arguments | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "$Program $($Arguments -join ' ') exited $LASTEXITCODE" }
}

function Get-NativeOutput([string]$Program, [string[]]$Arguments) {
    $ErrorActionPreference = 'Continue'
    $output = & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program $($Arguments -join ' ') exited $LASTEXITCODE" }
    return ($output | Out-String)
}

function Wait-Until([int]$Seconds, [string]$What, [scriptblock]$Condition) {
    $watch = [Diagnostics.Stopwatch]::StartNew()
    while (-not (& $Condition)) {
        if ($watch.Elapsed.TotalSeconds -ge $Seconds) {
            throw "$What did not happen in $Seconds seconds"
        }
        Start-Sleep -Milliseconds 250
    }
}

# Without a byte order mark, which check.py and the worker refuse in worker.json.
function Write-Utf8([string]$Path, [string]$Text) {
    [IO.File]::WriteAllText($Path, $Text, (New-Object Text.UTF8Encoding($false)))
}

# A file that another process is still writing.
function Read-Shared([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return '' }
    $stream = New-Object IO.FileStream($Path, 'Open', 'Read', 'ReadWrite, Delete')
    try {
        return (New-Object IO.StreamReader($stream)).ReadToEnd()
    } finally {
        $stream.Dispose()
    }
}

# ---- what must be true before anything is touched

# Why this machine must not be used, or nothing.
function Get-InstallFound([string]$InstallRoot, [string]$DataRoot, [string[]]$Services) {
    foreach ($name in $Services) {
        if (Get-Service -Name $name -ErrorAction SilentlyContinue) { "the service $name exists" }
    }
    foreach ($folder in @($InstallRoot, $DataRoot)) {
        if (Test-Path -LiteralPath $folder) { "$folder exists" }
    }
}

function Test-Elevated {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# ---- building what is installed

function Assert-UvVersion([string]$Uv) {
    $found = (Get-NativeOutput $Uv @('--version')).Trim()
    Assert-That ($found -match "^uv $([regex]::Escape($UvVersion))( |$)") "uv $UvVersion is needed, found: $found"
}

# The pinned interpreter, in a folder of the install's own. Returns its python.exe,
# by the folder of the exact patch and not uv's 3.12 alias.
function Install-Python([string]$Uv, [string]$PythonRoot) {
    Invoke-Native $Uv @('python', 'install', $PythonVersion, '--install-dir', $PythonRoot, '--no-bin', '--no-registry')
    $python = Join-Path $PythonRoot "cpython-$PythonVersion-windows-x86_64-none\python.exe"
    Assert-That (Test-Path -LiteralPath $python) "uv did not install $python"
    return $python
}

function New-Release([string]$Uv, [string]$Python, [string]$Release) {
    foreach ($file in $ReleaseFiles) {
        $target = Join-Path $Release $file
        New-Item -ItemType Directory -Force (Split-Path $target) | Out-Null
        Copy-Item -LiteralPath (Join-Path $Checkout $file) -Destination $target -Recurse
    }
    Get-ChildItem -LiteralPath $Release -Recurse -Directory -Filter '__pycache__' |
        Remove-Item -Recurse -Force
    $saved = @{}
    foreach ($name in @('UV_PROJECT_ENVIRONMENT', 'UV_LINK_MODE', 'PLAYWRIGHT_BROWSERS_PATH')) {
        $saved[$name] = [Environment]::GetEnvironmentVariable($name)
    }
    try {
        $env:UV_PROJECT_ENVIRONMENT = Join-Path $Release '.venv'
        # Copies: a hard link keeps the permissions of the cache in the builder's
        # profile, which the service account may not read.
        $env:UV_LINK_MODE = 'copy'
        Invoke-Native $Uv @('sync', '--directory', $Release, '--locked', '--no-dev',
            '--package', 'browserfleet-worker', '--no-install-project',
            '--python', $Python, '--no-python-downloads')
        $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $Release 'browsers'
        Invoke-Native (Join-Path $Release '.venv\Scripts\python.exe') @('-m', 'playwright', 'install', 'chromium')
    } finally {
        foreach ($name in $saved.Keys) {
            [Environment]::SetEnvironmentVariable($name, $saved[$name])
        }
    }
}

# The worker's definition, from the template that install.ps1 is to use. $Extra adds
# environment variables that only this check needs.
function New-Definition([string]$Python, [string]$Release, [string]$DataRoot, [hashtable]$Extra) {
    $text = [IO.File]::ReadAllText((Join-Path $Checkout 'workers\windows\browserfleet-worker.xml'))
    $values = @{ '@PYTHON@' = $Python; '@RELEASE@' = $Release; '@DATA@' = $DataRoot }
    foreach ($placeholder in $values.Keys) {
        $text = $text.Replace($placeholder, [Security.SecurityElement]::Escape($values[$placeholder]))
    }
    $definition = New-Object Xml.XmlDocument
    $definition.PreserveWhitespace = $true
    $definition.LoadXml($text)
    foreach ($name in $Extra.Keys) {
        $element = $definition.CreateElement('env')
        $element.SetAttribute('name', $name)
        $element.SetAttribute('value', $Extra[$name])
        [void]$definition.DocumentElement.AppendChild($element)
    }
    return $definition
}

# The temporary service that runs check.py: the worker's definition under another
# account, with no restart, no access to worker.json and folders of its own.
function ConvertTo-CheckDefinition([Xml.XmlDocument]$Definition, [string]$Release, [string]$Temp) {
    $check = $Definition.Clone()
    $root = $check.DocumentElement
    $root.SelectSingleNode('id').InnerText = $CheckName
    $root.SelectSingleNode('name').InnerText = 'BrowserFleet check'
    $root.SelectSingleNode('serviceaccount/user').InnerText = $CheckName
    $root.SelectSingleNode('startmode').InnerText = 'Manual'
    $root.SelectSingleNode('logpath').InnerText = $Temp
    foreach ($node in @($root.SelectNodes('argument|onfailure|resetfailure|env'))) {
        [void]$root.RemoveChild($node)
    }
    foreach ($value in @('-I', '-S', '-B', '-X', 'utf8', (Join-Path $Release 'workers\windows\check.py'))) {
        $element = $check.CreateElement('argument')
        $element.InnerText = $value
        [void]$root.AppendChild($element)
    }
    $environment = @{
        PLAYWRIGHT_BROWSERS_PATH = (Join-Path $Release 'browsers')
        TEMP                     = $Temp
        TMP                      = $Temp
    }
    foreach ($name in $environment.Keys) {
        $element = $check.CreateElement('env')
        $element.SetAttribute('name', $name)
        $element.SetAttribute('value', $environment[$name])
        [void]$root.AppendChild($element)
    }
    return $check
}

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
    $api = @{ Process = $process; Events = $events; Commands = $commands; Port = 0 }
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

function Stop-Tree([int]$Id) {
    $ErrorActionPreference = 'Continue'
    & taskkill.exe /T /F /PID $Id | Out-Null
}

function Send-Command([hashtable]$Api, [string]$Command) {
    [IO.File]::AppendAllText($Api.Commands, "$Command`n", (New-Object Text.UTF8Encoding($false)))
}

function Wait-FakeApiEvent([hashtable]$Api, [int]$From, [string]$Pattern, [int]$Seconds) {
    Wait-Until $Seconds "the server hearing '$Pattern'" {
        @(Find-FakeApiEvent $Api.Events $From $Pattern).Count -gt 0
    }
}

# ---- services

function Get-ServiceSid([string]$Name) {
    $text = Get-NativeOutput 'sc.exe' @('showsid', $Name)
    Assert-That ($text -match 'S-1-5-80-[\d-]+') "no SID for the service $Name"
    return $Matches[0]
}

function Grant-Folder([string]$Folder, [string]$Sid, [string]$Rights) {
    Invoke-Native 'icacls.exe' @($Folder, '/grant', "*${Sid}:(OI)(CI)$Rights", '/q')
}

# To list one folder and nothing in it: unlike Grant-Folder, nothing inherits this.
function Grant-Listing([string]$Folder, [string]$Sid) {
    Invoke-Native 'icacls.exe' @($Folder, '/grant', "*${Sid}:(RX)", '/q')
}

# The wrapper beside its definition; "install" registers the service.
function Install-Wrapper([string]$Wrapper, [string]$Folder, [string]$Name, [Xml.XmlDocument]$Definition) {
    New-Item -ItemType Directory -Force $Folder | Out-Null
    Copy-Item -LiteralPath $Wrapper -Destination (Join-Path $Folder "$Name.exe")
    Write-Utf8 (Join-Path $Folder "$Name.xml") $Definition.OuterXml
    Invoke-Native (Join-Path $Folder "$Name.exe") @('install')
}

function Get-ServiceState([string]$Name) {
    $service = Get-Service -Name $Name -ErrorAction SilentlyContinue
    if ($service) { return [string]$service.Status }
    return 'Absent'
}

function Uninstall-Wrapper([string]$Folder, [string]$Name) {
    if ((Get-ServiceState $Name) -eq 'Absent') { return }
    if ((Get-ServiceState $Name) -ne 'Stopped') {
        Invoke-Native 'sc.exe' @('stop', $Name)
        Wait-Until 40 "$Name stopping" { (Get-ServiceState $Name) -eq 'Stopped' }
    }
    Invoke-Native (Join-Path $Folder "$Name.exe") @('uninstall')
    Wait-Until 30 "$Name being removed" { (Get-ServiceState $Name) -eq 'Absent' }
}

function Get-ProcessesUnder([string]$Folder) {
    Get-CimInstance Win32_Process |
        Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith("$Folder\", 'OrdinalIgnoreCase') }
}

function Get-WorkerProcesses([string]$Python) {
    Get-CimInstance Win32_Process |
        Where-Object { $_.ExecutablePath -eq $Python -and $_.CommandLine -like '*launch.py*' }
}

# The process id in the ready file, if that process is running; else 0.
function Get-ReadyPid([string]$ReadyFile) {
    $text = (Read-Shared $ReadyFile).Trim()
    if ($text -notmatch '^\d+$') { return 0 }
    if (-not (Get-Process -Id ([int]$text) -ErrorAction SilentlyContinue)) { return 0 }
    return [int]$text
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
        @(Get-ProcessesUnder $Install).Count -eq 0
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

function Show-Diagnostics([string]$DataRoot, [hashtable]$Api) {
    $ErrorActionPreference = 'Continue'
    $files = @(Get-ChildItem -Path "$DataRoot\logs", "$DataRoot\check-temp", "$Install\service",
            "$Install\check-service" -Filter '*.log' -ErrorAction SilentlyContinue |
            ForEach-Object { $_.FullName })
    if ($Api) { $files += $Api.Events }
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

# ---- the check

function Invoke-Checks([string]$Work, [hashtable]$Tls, [hashtable]$Api) {
    $uv = (Get-Command uv.exe).Source
    $release = Join-Path $Install 'releases\check'
    $serviceFolder = Join-Path $Install 'service'
    $checkFolder = Join-Path $Install 'check-service'
    $config = Join-Path $Data 'config\worker.json'
    $certificate = Join-Path $Data 'config\cert.pem'
    $logs = Join-Path $Data 'logs'
    $temp = Join-Path $Data 'temp'
    $checkTemp = Join-Path $Data 'check-temp'
    $ready = Join-Path $temp 'worker.ready'
    $endpoint = "wss://127.0.0.1:$($Api.Port)/api/v1/workers/connect"
    $sid = Get-ServiceSid $ServiceName
    $checkSid = Get-ServiceSid $CheckName

    Write-Host '== get the wrapper and check its hash'
    $wrapper = Join-Path $Work 'winsw.exe'
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -Uri $WrapperUrl -OutFile $wrapper -UseBasicParsing
    Assert-That ((Get-FileHash -LiteralPath $wrapper -Algorithm SHA256).Hash -eq $WrapperSha256) 'the wrapper is not the pinned one'

    Write-Host '== build a release'
    New-Item -ItemType Directory -Force $Install, $Data | Out-Null
    # Closed to other users before anything is put in it; Program Files stays as is.
    Invoke-Native 'icacls.exe' @($Data, '/inheritance:r', '/grant:r', '*S-1-5-32-544:(OI)(CI)F', '*S-1-5-18:(OI)(CI)F', '/q')
    New-Item -ItemType Directory -Force (Split-Path $config), $logs, $temp, $checkTemp | Out-Null
    $python = Install-Python $uv (Join-Path $Install 'python')
    New-Release $uv $python $release
    # As the sandbox probe does: Chromium's sandboxed processes read the browser.
    Invoke-Native 'icacls.exe' @((Join-Path $release 'browsers'), '/grant', '*S-1-15-2-1:(OI)(CI)RX', '*S-1-15-2-2:(OI)(CI)RX', '/q')
    Copy-Item -LiteralPath $Tls.Certificate -Destination $certificate
    Write-WorkerConfig $config $endpoint $Credential
    Invoke-Native $python @('-I', '-S', '-B', '-X', 'utf8', (Join-Path $release 'workers\windows\check.py'), '--config', $config)
    $definition = New-Definition $python $release $Data @{ SSL_CERT_FILE = $certificate }

    Write-Host '== check.py under a service account: the sandbox'
    Install-Wrapper $wrapper $checkFolder $CheckName (ConvertTo-CheckDefinition $definition $release $checkTemp)
    # After registering: icacls cannot grant to a service that does not exist.
    # On the data folder itself, as the sandbox probe granted its own root.
    Grant-Listing $Data $checkSid
    Grant-Folder $checkTemp $checkSid 'M'
    Invoke-Native 'sc.exe' @('start', $CheckName)
    Wait-Until 150 'the check ending' { (Get-ServiceState $CheckName) -eq 'Stopped' }
    $said = Read-Shared (Join-Path $checkTemp "$CheckName.out.log")
    Write-Host $said
    Assert-That ($said -like '*ok: headless Chromium opens, sandboxed (renderer 0x0)*') 'the check service did not show a sandboxed renderer'
    Uninstall-Wrapper $checkFolder $CheckName

    Write-Host '== register, start, ready'
    Install-Wrapper $wrapper $serviceFolder $ServiceName $definition
    Grant-Listing $Data $sid
    Grant-Folder (Split-Path $config) $sid 'RX'
    Grant-Folder $logs $sid 'M'
    Grant-Folder $temp $sid 'M'
    $worker = Start-Worker $Api $ready
    $service = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'"
    Assert-That ($service.StartName -eq "NT SERVICE\$ServiceName") "the service's account is $($service.StartName)"
    Assert-That ($service.StartMode -eq 'Auto') "the service's start type is $($service.StartMode)"
    Assert-WorkerToken $worker $sid
    Assert-That (@(Get-WorkerProcesses $python).Count -eq 1) 'there is not exactly one worker'

    Write-Host '== stopping the service during a job'
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Send-Command $Api 'job'
    Wait-FakeApiEvent $Api $from 'holding' 60
    $handle = Get-ProcessHandle $worker
    Invoke-Native 'sc.exe' @('stop', $ServiceName)
    Wait-Until 40 'the service stopping' { (Get-ServiceState $ServiceName) -eq 'Stopped' }
    Wait-FakeApiEvent $Api $from 'failed error_code=WORKER_SHUTDOWN' 10
    Assert-ExitedCleanly $handle 'stop during a job'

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

    Write-Host '== exit 1 is restarted five times, then given up'
    # Registered anew, so that the restarts above are not counted.
    Uninstall-Wrapper $serviceFolder $ServiceName
    Write-WorkerConfig $config $endpoint $WrongCredential
    Invoke-Native (Join-Path $serviceFolder "$ServiceName.exe") @('install')
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Invoke-Native 'sc.exe' @('start', $ServiceName)
    Wait-Until 300 'six refused connections' { @(Find-FakeApiEvent $Api.Events $from 'rejected').Count -ge 6 }
    Start-Sleep -Seconds 30
    Assert-That ((Get-ServiceState $ServiceName) -eq 'Stopped') 'the service did not stay stopped'
    $starts = @(Find-FakeApiEvent $Api.Events $from 'rejected').Count
    Assert-That ($starts -eq 6) "the worker was started $starts times, not 6"

    Write-Host '== logs have times, and no log or definition holds a credential'
    $written = @(Get-ChildItem -Path $logs, $checkTemp, $serviceFolder, $checkFolder -File |
            Where-Object { $_.Extension -eq '.log' -or $_.Extension -eq '.xml' })
    $errors = Read-Shared (Join-Path $logs "$ServiceName.err.log")
    Assert-That ($errors -match '(?m)^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d') 'the log has no times'
    foreach ($file in $written) {
        $text = Read-Shared $file.FullName
        foreach ($secret in @($Credential, $WrongCredential)) {
            Assert-That (-not $text.Contains($secret)) "a credential is in $($file.FullName)"
        }
    }
}

function Invoke-Main {
    if ($env:CI -ne 'true') {
        Write-Host 'FAILED: for CI only: it installs and removes the service on this machine'
        return 1
    }
    $found = @(Get-InstallFound $Install $Data @($ServiceName, $CheckName))
    if ($found.Count -gt 0) {
        Write-Host "FAILED: something is already installed here: $($found -join '; ')"
        return 1
    }
    if (-not (Test-Elevated)) {
        Write-Host 'FAILED: run it from an elevated PowerShell'
        return 1
    }
    Assert-UvVersion (Get-Command uv.exe).Source

    # From here on, everything removed at the end is something this run made.
    $work = Join-Path $env:TEMP "browserfleet-check-$([guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory $work | Out-Null
    $api = $null
    $status = 1
    try {
        $tls = New-Certificate $work
        $api = Start-FakeApi $work $tls
        Invoke-Checks $work $tls $api | Out-Host
        Write-Host 'ok: the Windows service passed'
        $status = 0
    } catch {
        Write-Host "FAILED: $($_.Exception.Message)"
        Write-Host $_.ScriptStackTrace
        try { Show-Diagnostics $Data $api | Out-Host } catch { Write-Host "no diagnostics: $_" }
    } finally {
        foreach ($pair in @(@('check-service', $CheckName), @('service', $ServiceName))) {
            try {
                Uninstall-Wrapper (Join-Path $Install $pair[0]) $pair[1]
            } catch {
                Write-Host "cleanup: $_"
                & sc.exe delete $pair[1] | Out-Host
            }
        }
        if ($api) { Stop-Tree $api.Process.Id }
        foreach ($process in @(Get-ProcessesUnder $Install)) {
            Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
        }
        foreach ($folder in @($Install, $Data, $work)) {
            try {
                if (Test-Path -LiteralPath $folder) { Remove-Item -LiteralPath $folder -Recurse -Force }
            } catch {
                Write-Host "cleanup: $folder could not be removed: $_"
            }
        }
    }
    return $status
}

if ($MyInvocation.InvocationName -ne '.') { exit (Invoke-Main) }
