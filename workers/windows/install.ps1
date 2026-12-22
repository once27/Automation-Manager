# Install, update, check, roll back or remove the BrowserFleet worker as a Windows
# service (64-bit Windows). Run in an elevated Windows PowerShell 5.1, from a
# checkout of the wanted commit:
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File workers\windows\install.ps1              install or update
#   ...\install.ps1 -Check       check the current release
#   ...\install.ps1 -Rollback    back to the release before
#   ...\install.ps1 -Uninstall   remove; keeps the config and the logs
#
# Started in PowerShell 7, it runs itself in Windows PowerShell 5.1.
#
# -UvPath names uv 0.13.7 if the one on PATH is another. -WrapperPath names a local
# copy of WinSW 2.15.0 (WinSW.NET462.exe) instead of downloading it.
#
# A new release is built beside the running one and checked under a temporary
# service account. Only then does the service's definition name it. If it then does
# not stay running, the release before is put back. A service the operator has
# disabled stays disabled. Drain the worker first: an update stops it.
#
# The service can write in "logs" and "temp", so before anything is written or
# removed there by this elevated script, the service is stopped and the folders are
# checked for links.
#
# Dot-sourcing it defines the functions and runs nothing (check_native.ps1 does).

[CmdletBinding()]
param(
    [switch]$Check,
    [switch]$Rollback,
    [switch]$Uninstall,
    [string]$UvPath,
    [string]$WrapperPath
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

# A PowerShell 7 that started this process, however indirectly, leaves its modules on
# the path, which Windows PowerShell cannot load (Get-Acl, Get-FileHash). Only the
# ones that come with it are used: none from a folder that a user can write to.
if ($PSVersionTable.PSEdition -ne 'Core') { $env:PSModulePath = "$PSHOME\Modules" }

$UvVersion = '0.13.7'
$PythonVersion = '3.12.16'
$WrapperUrl = 'https://github.com/winsw/winsw/releases/download/v2.15.0/WinSW.NET462.exe'
$WrapperSha256 = 'ebe20e08107b2bb0b27125d22aee432018b1a55f33fb2f4d9acc678328d0515b'
$ServiceName = 'browserfleet-worker'
$CheckName = 'browserfleet-check'
$InstallRoot = Join-Path $env:ProgramFiles 'BrowserFleet'
$DataRoot = Join-Path $env:ProgramData 'BrowserFleet'
$SourceRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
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
    'workers\windows\smoke.py',
    'workers\windows\browserfleet-worker.xml'
)
# More environment variables for the worker's service. Empty outside tests.
$ExtraEnvironment = @{}
$InstallerLock = 'Global\BrowserFleetInstall'
$ServiceSids = @('S-1-5-32-544', 'S-1-5-18')  # Administrators, SYSTEM: may own data
# The delay before a restart is 10 s: a service that stays stopped longer than that,
# with no process left, is not about to be started again by Windows.
$RestartQuietSeconds = 15
$ReadySeconds = 90
$SettleSeconds = 20
$ProfileListKey = 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList'
$ServiceProfiles = Join-Path $env:SystemRoot 'ServiceProfiles'
# What could not be removed; reported at the end, with exit code 1.
$Leftovers = New-Object Collections.ArrayList
# Profiles that Windows still has loaded, which only a restart is sure to end; reported
# too, and no failure of the action.
$Warnings = New-Object Collections.ArrayList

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

function Test-Elevated {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# The mutex, or nothing if another installer has it. A mutex that a killed installer
# left is taken over.
function Lock-Installer {
    $mutex = New-Object Threading.Mutex($false, $InstallerLock)
    try {
        if (-not $mutex.WaitOne(0)) { $mutex.Dispose(); return $null }
    } catch [Threading.AbandonedMutexException] {
        Write-Verbose 'an earlier installer was killed'
    }
    return $mutex
}

function Unlock-Installer([Threading.Mutex]$Mutex) {
    $Mutex.ReleaseMutex()
    $Mutex.Dispose()
}

# Each step runs whatever the ones before did, and a failure does not take the
# place of an error that is already on its way. Reported at the end.
function Invoke-Cleanup([scriptblock[]]$Steps) {
    foreach ($step in $Steps) {
        try {
            & $step
        } catch {
            Write-Host "cleaning up failed: $($_.Exception.Message)"
            [void]$Leftovers.Add($_.Exception.Message)
        }
    }
}

# ---- links and owners

function Test-Link([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    return [bool]($item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint))
}

function Assert-NoLink([string]$Path) {
    Assert-That (-not (Test-Link $Path)) "$Path is a link or junction. Look at where it points, remove the link itself (cmd /c rmdir), and run this again."
}

# Delete a file or folder. A link or junction is removed, and never followed: what
# a service planted must not lead this elevated script elsewhere.
function Remove-Tree([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if (-not $item) { return }
    if (-not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        if ($item.PSIsContainer) {
            foreach ($child in $item.GetFileSystemInfos()) { Remove-Tree $child.FullName }
        }
        $item.Attributes = if ($item.PSIsContainer) { 'Directory' } else { 'Normal' }
    }
    if ($item.PSIsContainer) {
        [IO.Directory]::Delete($item.FullName, $false)
    } else {
        [IO.File]::Delete($item.FullName)
    }
}

function Get-FolderOwner([string]$Path) {
    $acl = [IO.Directory]::GetAccessControl($Path, 'Owner')
    return $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
}

# Before anything elevated is written, removed or run that goes through them.
# A folder that was there already must be one that an administrator made: any user
# can create folders in ProgramData.
function Assert-SafeFolders {
    foreach ($path in @($InstallRoot, (Join-Path $InstallRoot 'releases'), (Join-Path $InstallRoot 'service'),
            (Join-Path $InstallRoot 'python'))) {
        Assert-NoLink $path
    }
    foreach ($name in @('', 'config', 'logs', 'temp', 'check-temp')) {
        $folder = if ($name) { Join-Path $DataRoot $name } else { $DataRoot }
        Assert-NoLink $folder
        if (Test-Path -LiteralPath $folder) {
            $owner = Get-FolderOwner $folder
            Assert-That ($ServiceSids -contains $owner) "$folder is owned by $owner, not by Administrators or SYSTEM. It was not made by this installer: look at what is in it, move it away and run this again."
        }
    }
    Assert-NoLink (Join-Path $DataRoot 'config\worker.json')
}

# Explicit entries for anyone else, which "icacls /inheritance:r /grant:r" leaves.
# Only those go: the worker's own grants stay, so it can go on running meanwhile.
function Reset-FolderAccess([string]$Folder, [string[]]$Allowed) {
    $acl = [IO.Directory]::GetAccessControl($Folder, 'Access')
    $others = @($acl.GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier]) |
            ForEach-Object { $_.IdentityReference.Value } |
            Where-Object { $Allowed -notcontains $_ } | Select-Object -Unique)
    if ($others.Count -eq 0) { return }
    foreach ($sid in $others) {
        $acl.PurgeAccessRules((New-Object Security.Principal.SecurityIdentifier($sid)))
    }
    # A folder below the data folder takes its entries for administrators from it.
    if ($Folder -ne $DataRoot) { $acl.SetAccessRuleProtection($false, $false) }
    [IO.Directory]::SetAccessControl($Folder, $acl)
    Write-Host "removed access to $Folder that the installer does not give: $($others -join ', ')"
}

# Closed to other users before anything is put in it.
function Initialize-DataFolders {
    Assert-SafeFolders
    if (-not (Test-Path -LiteralPath $DataRoot)) {
        $security = New-Object Security.AccessControl.DirectorySecurity
        $security.SetSecurityDescriptorSddlForm('O:BAG:BAD:P(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)')
        [void][IO.Directory]::CreateDirectory($DataRoot, $security)
    }
    Invoke-Native 'icacls.exe' @($DataRoot, '/inheritance:r', '/grant:r', '*S-1-5-32-544:(OI)(CI)F', '*S-1-5-18:(OI)(CI)F', '/q')
    foreach ($name in @('config', 'logs', 'temp')) {
        $folder = Join-Path $DataRoot $name
        if (-not (Test-Path -LiteralPath $folder)) {
            New-Item -ItemType Directory $folder | Out-Null
            Invoke-Native 'icacls.exe' @($folder, '/setowner', '*S-1-5-32-544', '/q')
        }
    }
    Assert-SafeFolders
    # The check service's too: a killed installer can leave its entry.
    $allowed = @($ServiceSids) + (Get-ServiceSid $ServiceName) + (Get-ServiceSid $CheckName)
    foreach ($name in @('', 'config', 'logs', 'temp')) {
        $folder = if ($name) { Join-Path $DataRoot $name } else { $DataRoot }
        Reset-FolderAccess $folder $allowed
    }
}

# A file that was moved in keeps its old owner and permissions; a copied one does not.
function Protect-ConfigFile {
    $config = Join-Path $DataRoot 'config\worker.json'
    if (-not (Test-Path -LiteralPath $config)) { return }
    Invoke-Native 'icacls.exe' @($config, '/setowner', '*S-1-5-32-544', '/q')
    Invoke-Native 'icacls.exe' @($config, '/reset', '/q')
}

# Not icacls /remove: it refuses the SID of a service that is not registered.
function Remove-Access([string]$Folder, [string]$Sid) {
    $identity = New-Object Security.Principal.SecurityIdentifier($Sid)
    $acl = [IO.Directory]::GetAccessControl($Folder, 'Access')
    $held = @($acl.GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier]) |
            Where-Object { $_.IdentityReference -eq $identity })
    if ($held.Count -eq 0) { return }
    $acl.PurgeAccessRules($identity)
    [IO.Directory]::SetAccessControl($Folder, $acl)
}

# ---- releases

function Get-ReleasePath([string]$Id) { return Join-Path $InstallRoot "releases\$Id" }

# The interpreter a release was built with: its .complete file names the version.
function Get-ReleasePython([string]$Id) {
    $version = (Read-Shared (Join-Path (Get-ReleasePath $Id) '.complete')).Trim()
    return Join-Path $InstallRoot "python\cpython-$version-windows-x86_64-none\python.exe"
}

function Get-DefinitionPath { return Join-Path $InstallRoot "service\$ServiceName.xml" }

# The release the definition names, which is the only record of it; else nothing.
function Get-CurrentRelease {
    $path = Get-DefinitionPath
    if (-not (Test-Path -LiteralPath $path)) { return '' }
    $definition = [Xml]([IO.File]::ReadAllText($path))
    foreach ($argument in $definition.service.SelectNodes('argument')) {
        if ($argument.InnerText -like '*\workers\windows\launch.py') {
            $release = Split-Path (Split-Path (Split-Path $argument.InnerText))
            return Split-Path -Leaf $release
        }
    }
    return ''
}

function Get-PreviousRelease {
    $id = (Read-Shared (Join-Path $InstallRoot 'previous.txt')).Trim()
    if ($id -notmatch '^[0-9A-Za-z.-]+$') { return '' }
    if (-not (Test-Path -LiteralPath (Join-Path (Get-ReleasePath $id) '.complete'))) { return '' }
    return $id
}

function Set-PreviousRelease([string]$Id) {
    $path = Join-Path $InstallRoot 'previous.txt'
    if ($Id) { Write-Utf8 $path $Id } elseif (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path }
}

# A release that has once stayed running holds the file .proven.
function Get-ProvenReleases {
    $releases = Join-Path $InstallRoot 'releases'
    Get-ChildItem -LiteralPath $releases -Directory -ErrorAction SilentlyContinue |
        Where-Object { Test-Path -LiteralPath (Join-Path $_.FullName '.proven') } |
        ForEach-Object { $_.Name }
}

function Set-Proven([string]$Id) { Write-Utf8 (Join-Path (Get-ReleasePath $Id) '.proven') '' }

function Copy-ReleaseFiles([string]$Release) {
    foreach ($file in $ReleaseFiles) {
        $target = Join-Path $Release $file
        New-Item -ItemType Directory -Force (Split-Path $target) | Out-Null
        Copy-Item -LiteralPath (Join-Path $SourceRoot $file) -Destination $target -Recurse
    }
    Get-ChildItem -LiteralPath $Release -Recurse -Directory -Force -Filter '__pycache__' |
        ForEach-Object { Remove-Tree $_.FullName }
}

# Named for what is in it, and for the Python patch: the same give the same release.
function Get-ReleaseId([string]$Folder) {
    $sha = [Security.Cryptography.SHA256]::Create()
    $root = (Get-Item -LiteralPath $Folder).FullName
    $lines = @(Get-ChildItem -LiteralPath $root -Recurse -File -Force | ForEach-Object {
            '{0} {1}' -f $_.FullName.Substring($root.Length + 1), (Get-FileHash -LiteralPath $_.FullName).Hash
        } | Sort-Object)
    $bytes = [Text.Encoding]::UTF8.GetBytes(($lines + "python $PythonVersion") -join "`n")
    $hash = ([BitConverter]::ToString($sha.ComputeHash($bytes)) -replace '-', '').ToLower()
    return "$PythonVersion-$($hash.Substring(0, 12))"
}

function Get-Uv {
    $uv = if ($UvPath) { $UvPath } else {
        $found = Get-Command uv.exe -ErrorAction SilentlyContinue
        Assert-That ([bool]$found) "uv $UvVersion is needed: it is not on PATH; name it with -UvPath"
        $found.Source
    }
    $uv = (Resolve-Path -LiteralPath $uv).Path
    $version = (Get-NativeOutput $uv @('--version')).Trim()
    Assert-That ($version -match "^uv $([regex]::Escape($UvVersion))( |$)") "uv $UvVersion is needed, found: $version"
    return $uv
}

# The pinned interpreter, in a folder of the install's own. Returns its python.exe,
# by the folder of the exact patch and not uv's 3.12 alias.
function Install-Python([string]$Uv) {
    $root = Join-Path $InstallRoot 'python'
    Invoke-Native $Uv @('python', 'install', $PythonVersion, '--install-dir', $root, '--no-bin', '--no-registry')
    $python = Join-Path $root "cpython-$PythonVersion-windows-x86_64-none\python.exe"
    Assert-That (Test-Path -LiteralPath $python) "uv did not install $python"
    return $python
}

function Install-Dependencies([string]$Uv, [string]$Python, [string]$Release) {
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
        # The worker is headless only.
        Invoke-Native (Join-Path $Release '.venv\Scripts\python.exe') @('-m', 'playwright', 'install', '--only-shell', 'chromium')
    } finally {
        foreach ($name in $saved.Keys) {
            [Environment]::SetEnvironmentVariable($name, $saved[$name])
        }
    }
}

# Built where it stays, beside the running one. Returns its id.
function New-Release([string]$Uv) {
    $releases = Join-Path $InstallRoot 'releases'
    $staging = Join-Path $releases '.staging'
    New-Item -ItemType Directory -Force $releases | Out-Null
    Remove-Tree $staging
    Copy-ReleaseFiles $staging
    $id = Get-ReleaseId $staging
    $release = Get-ReleasePath $id
    $python = Install-Python $Uv
    if (Test-Path -LiteralPath (Join-Path $release '.complete')) {
        Remove-Tree $staging
        return $id
    }
    Remove-Tree $release
    Rename-Item -LiteralPath $staging -NewName $id
    Install-Dependencies $Uv $python $release
    # As the sandbox probe does: Chromium's sandboxed processes read the browser.
    Invoke-Native 'icacls.exe' @((Join-Path $release 'browsers'), '/grant', '*S-1-15-2-1:(OI)(CI)RX', '*S-1-15-2-2:(OI)(CI)RX', '/q')
    Write-Utf8 (Join-Path $release '.complete') $PythonVersion
    return $id
}

# Every release but the current one and the one before it, and the Pythons that
# neither of those names. uv's "3.12" alias folder matches no pattern and stays.
function Remove-OldReleases([string]$Current, [string]$Previous) {
    $releases = Join-Path $InstallRoot 'releases'
    $versions = @()
    foreach ($id in @($Current, $Previous) | Where-Object { $_ }) {
        $versions += (Read-Shared (Join-Path (Get-ReleasePath $id) '.complete')).Trim()
    }
    foreach ($folder in @(Get-ChildItem -LiteralPath $releases -Directory -Force -ErrorAction SilentlyContinue)) {
        if (@($Current, $Previous) -notcontains $folder.Name) { Remove-Tree $folder.FullName }
    }
    foreach ($folder in @(Get-ChildItem -LiteralPath (Join-Path $InstallRoot 'python') -Directory -Force -ErrorAction SilentlyContinue)) {
        if ($folder.Name -match '^cpython-(\d+\.\d+\.\d+)-windows-x86_64-none$' -and $versions -notcontains $Matches[1]) {
            Remove-Tree $folder.FullName
        }
    }
}

# ---- definitions

# A release's own template, filled, so that a rollback gets the old release's.
function New-Definition([string]$Python, [string]$Release, [string]$Data, [hashtable]$Extra) {
    $text = [IO.File]::ReadAllText((Join-Path $Release 'workers\windows\browserfleet-worker.xml'))
    $values = @{ '@PYTHON@' = $Python; '@RELEASE@' = $Release; '@DATA@' = $Data }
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
    $checkDefinition = $Definition.Clone()
    $root = $checkDefinition.DocumentElement
    $root.SelectSingleNode('id').InnerText = $CheckName
    $root.SelectSingleNode('name').InnerText = 'BrowserFleet check'
    $root.SelectSingleNode('serviceaccount/user').InnerText = $CheckName
    $root.SelectSingleNode('startmode').InnerText = 'Manual'
    $root.SelectSingleNode('logpath').InnerText = $Temp
    foreach ($node in @($root.SelectNodes('argument|onfailure|resetfailure|env'))) {
        [void]$root.RemoveChild($node)
    }
    foreach ($value in @('-I', '-S', '-B', '-X', 'utf8', (Join-Path $Release 'workers\windows\check.py'))) {
        $element = $checkDefinition.CreateElement('argument')
        $element.InnerText = $value
        [void]$root.AppendChild($element)
    }
    $environment = @{
        PLAYWRIGHT_BROWSERS_PATH = (Join-Path $Release 'browsers')
        TEMP                     = $Temp
        TMP                      = $Temp
    }
    foreach ($name in $environment.Keys) {
        $element = $checkDefinition.CreateElement('env')
        $element.SetAttribute('name', $name)
        $element.SetAttribute('value', $environment[$name])
        [void]$root.AppendChild($element)
    }
    return $checkDefinition
}

# In one step, so that the definition names the old release or the new one.
function Write-Definition([Xml.XmlDocument]$Definition) {
    $path = Get-DefinitionPath
    $new = "$path.new"
    Write-Utf8 $new $Definition.OuterXml
    if (Test-Path -LiteralPath $path) {
        [IO.File]::Replace($new, $path, [NullString]::Value)
    } else {
        [IO.File]::Move($new, $path)
    }
}

function ConvertTo-Seconds([string]$Duration) {
    Assert-That ($Duration -match '^\s*(\d+)\s*(sec|min|hour|day)') "unknown duration: $Duration"
    return [int]$Matches[1] * @{ sec = 1; min = 60; hour = 3600; day = 86400 }[$Matches[2]]
}

# The sc.exe commands that apply what WinSW applies only when it registers a service.
# None of them touches the start type, which is the operator's.
function Get-RegistrationCommands([Xml.XmlDocument]$Definition) {
    $service = $Definition.DocumentElement
    $name = $service.SelectSingleNode('id').InnerText
    $account = $service.SelectSingleNode('serviceaccount/domain').InnerText + '\' +
        $service.SelectSingleNode('serviceaccount/user').InnerText
    $depends = @($service.SelectNodes('depend') | ForEach-Object { $_.InnerText }) -join '/'
    $privileges = @($service.SelectNodes('requiredPrivileges/privilege') | ForEach-Object { $_.InnerText }) -join '/'
    # An empty action with no delay is "none": sc writes it as "/0" after a "/".
    $actions = @($service.SelectNodes('onfailure') | ForEach-Object {
            if ($_.GetAttribute('action') -eq 'none') { '/0' }
            else { '{0}/{1}' -f $_.GetAttribute('action'), ((ConvertTo-Seconds $_.GetAttribute('delay')) * 1000) }
        }) -join '/'
    $reset = ConvertTo-Seconds $service.SelectSingleNode('resetfailure').InnerText
    , @('config', $name, 'depend=', $depends, 'obj=', $account)
    , @('privs', $name, $privileges)
    , @('failure', $name, 'reset=', "$reset", 'actions=', $actions)
}

# ---- services

function Get-ServiceSid([string]$Name) {
    $text = Get-NativeOutput 'sc.exe' @('showsid', $Name)
    Assert-That ($text -match 'S-1-5-80-[\d-]+') "no SID for the service $Name"
    return $Matches[0]
}

function Get-ServiceState([string]$Name) {
    $service = Get-Service -Name $Name -ErrorAction SilentlyContinue
    if (-not $service) { return 'Absent' }
    # Disposed, or the handle keeps a deleted service from going away.
    try { return [string]$service.Status } finally { $service.Dispose() }
}

# Absent, Auto, Manual or Disabled.
function Get-ServiceMode([string]$Name) {
    $service = Get-CimInstance Win32_Service -Filter "Name='$Name'"
    if (-not $service) { return 'Absent' }
    return $service.StartMode
}

function Set-StartMode([string]$Name, [string]$Mode) {
    $start = @{ Auto = 'auto'; Manual = 'demand' }[$Mode]
    Invoke-Native 'sc.exe' @('config', $Name, 'start=', $start)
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

# Stopped, and not about to be started again: after a crash the service shows
# "Stopped" while Windows still waits to restart it.
function Stop-WorkerService {
    if ((Get-ServiceState $ServiceName) -eq 'Absent') { return }
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $quiet = $null
    while ($true) {
        $state = Get-ServiceState $ServiceName
        if ($state -ne 'Stopped') {
            $quiet = $null
            if ($state -eq 'Running') {
                $ErrorActionPreference = 'Continue'
                & sc.exe stop $ServiceName | Out-Null
                $ErrorActionPreference = 'Stop'
            }
        } elseif (@(Get-ProcessesUnder $InstallRoot).Count -gt 0) {
            $quiet = $null
        } else {
            if (-not $quiet) { $quiet = [Diagnostics.Stopwatch]::StartNew() }
            if ($quiet.Elapsed.TotalSeconds -ge $RestartQuietSeconds) { return }
        }
        if ($watch.Elapsed.TotalSeconds -ge 120) {
            $left = @(Get-ProcessesUnder $InstallRoot | ForEach-Object { "$($_.ProcessId) $($_.Name)" }) -join ', '
            throw "$ServiceName did not stop, or processes of the install are left: $left"
        }
        Start-Sleep -Milliseconds 500
    }
}

function Remove-ServiceByName([string]$Name) {
    if ((Get-ServiceState $Name) -eq 'Absent') { return }
    if ((Get-ServiceState $Name) -ne 'Stopped') {
        $ErrorActionPreference = 'Continue'
        & sc.exe stop $Name | Out-Null
        $ErrorActionPreference = 'Stop'
        Wait-Until 40 "$Name stopping" { (Get-ServiceState $Name) -eq 'Stopped' }
    }
    Invoke-Native 'sc.exe' @('delete', $Name)
    Wait-Until 30 "$Name being removed" { (Get-ServiceState $Name) -eq 'Absent' }
}

# WinSW registers an event log source for each service and never removes it.
function Remove-EventSource([string]$Name) {
    if ([Diagnostics.EventLog]::SourceExists($Name)) {
        Write-Host "removing the event log source $Name"
        [Diagnostics.EventLog]::DeleteEventSource($Name)
    }
}

# The pinned wrapper, in a folder only administrators can write: a copy that was
# checked cannot be changed before it is used.
function Get-Wrapper {
    $wrapper = Join-Path $InstallRoot 'wrapper.exe'
    if ((Test-Path -LiteralPath $wrapper) -and (Get-FileHash -LiteralPath $wrapper).Hash -eq $WrapperSha256) {
        return $wrapper
    }
    if ($WrapperPath) {
        Copy-Item -LiteralPath $WrapperPath -Destination $wrapper -Force
    } else {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $WrapperUrl -OutFile $wrapper -UseBasicParsing
    }
    if ((Get-FileHash -LiteralPath $wrapper).Hash -ne $WrapperSha256) {
        Remove-Item -LiteralPath $wrapper -Force
        throw "the service wrapper is not WinSW 2.15.0: its SHA-256 is not $WrapperSha256"
    }
    return $wrapper
}

# "install" fails for a while after a delete if something holds the old service open.
function Register-Wrapper([string]$Executable) {
    $watch = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        try {
            Invoke-Native $Executable @('install')
            return
        } catch {
            if ($watch.Elapsed.TotalSeconds -ge 30) { throw }
            Write-Host "registering failed, trying again: $($_.Exception.Message)"
            Start-Sleep -Seconds 2
        }
    }
}

# The wrapper beside its definition, the service registered, and its settings
# applied: also for a release whose settings differ from the registered ones.
function Register-WorkerService([Xml.XmlDocument]$Definition) {
    $executable = Join-Path $InstallRoot "service\$ServiceName.exe"
    $wrapper = Get-Wrapper
    if (-not (Test-Path -LiteralPath $executable) -or
        (Get-FileHash -LiteralPath $executable).Hash -ne $WrapperSha256) {
        Copy-Item -LiteralPath $wrapper -Destination $executable -Force
    }
    if ((Get-ServiceState $ServiceName) -eq 'Absent') { Register-Wrapper $executable }
    foreach ($command in @(Get-RegistrationCommands $Definition)) {
        Invoke-Native 'sc.exe' $command
    }
}

function Grant-Folder([string]$Folder, [string]$Sid, [string]$Rights) {
    Invoke-Native 'icacls.exe' @($Folder, '/grant', "*${Sid}:(OI)(CI)$Rights", '/q')
}

# To list one folder and nothing in it: unlike Grant-Folder, nothing inherits this.
function Grant-Listing([string]$Folder, [string]$Sid) {
    Invoke-Native 'icacls.exe' @($Folder, '/grant', "*${Sid}:(RX)", '/q')
}

# Only after registration: icacls cannot grant to a service that does not exist.
function Grant-WorkerAccess {
    $sid = Get-ServiceSid $ServiceName
    Grant-Listing $DataRoot $sid
    Grant-Folder (Join-Path $DataRoot 'config') $sid 'RX'
    Grant-Folder (Join-Path $DataRoot 'logs') $sid 'M'
    Grant-Folder (Join-Path $DataRoot 'temp') $sid 'M'
}

# ---- profiles of the virtual accounts

function Get-ProfileImagePath([string]$Sid) {
    $key = Get-ItemProperty -LiteralPath "$ProfileListKey\$Sid" -ErrorAction SilentlyContinue
    if (-not $key) { return $null }
    return [Environment]::ExpandEnvironmentVariables($key.ProfileImagePath)
}

function Test-ProfileKey([string]$Sid) { return Test-Path -LiteralPath "$ProfileListKey\$Sid" }

function Remove-ProfileKey([string]$Sid) {
    Remove-Item -LiteralPath "$ProfileListKey\$Sid" -Recurse -Force
}

function Get-MountedHives { [Microsoft.Win32.Registry]::Users.GetSubKeyNames() }

# The account's registry hives that are mounted, the classes first: the order to
# unload them in. Only the names are read; an open key would keep a hive mounted.
function Get-LoadedHives([string]$Sid) {
    $names = @(Get-MountedHives)
    foreach ($name in @("${Sid}_Classes", $Sid)) {
        if ($names -contains $name) { $name }
    }
}

# Not forced: Windows refuses while anything has a key of the hive open.
function Dismount-Hive([string]$Key) {
    $ErrorActionPreference = 'Continue'
    # The text of a stderr line is its TargetObject; a blank line has none.
    $said = @(& reg.exe unload "HKU\$Key" 2>&1 |
            ForEach-Object { if ($_ -is [Management.Automation.ErrorRecord]) { "$($_.TargetObject)" } else { "$_" } } |
            Where-Object { $_.Trim() }) -join ' '
    if ($LASTEXITCODE -ne 0) { throw "reg unload HKU\$Key exited ${LASTEXITCODE}: $said" }
}

# What can be seen of why a profile stays loaded. Nothing here may end the script, and
# nothing is returned: Remove-ServiceProfile's output is what was left behind.
function Show-ProfileHolders([string]$Sid) {
    try {
        $mounted = @(Get-LoadedHives $Sid)
        Write-Host "  mounted hives: $(if ($mounted.Count) { $mounted -join ', ' } else { 'none' })"
    } catch { Write-Host "  mounted hives: $($_.Exception.Message)" }
    try {
        $record = Get-ItemProperty -LiteralPath "$ProfileListKey\$Sid" -ErrorAction SilentlyContinue
        if ($record) {
            $values = @('ProfileImagePath', 'State') | ForEach-Object { $record.PSObject.Properties[$_] } |
                Where-Object { $_ } | ForEach-Object { "$($_.Name) $($_.Value)" }
            Write-Host "  ProfileList: $($values -join ', ')"
        }
    } catch { Write-Host "  ProfileList: $($_.Exception.Message)" }
    try {
        # Asking for an owner takes up to 0.3 s, too long for every process: only ours,
        # and the two that Windows starts from its own folder for a service's process.
        $candidates = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
                "$($_.ExecutablePath) $($_.CommandLine)".IndexOf("$InstallRoot\", [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
                ($_.SessionId -eq 0 -and @('conhost.exe', 'WerFault.exe') -contains $_.Name) })
        foreach ($process in $candidates) {
            $owner = try { (Invoke-CimMethod -InputObject $process -MethodName GetOwnerSid -ErrorAction Stop).Sid } catch { '' }
            if ($owner -eq $Sid) {
                Write-Host "  running as the account: $($process.ProcessId) $($process.Name) $($process.CommandLine)"
            }
        }
    } catch { Write-Host "  processes: $($_.Exception.Message)" }
    # Each log on its own: one with no match throws. Event 1530, in the second, names
    # the process that kept a hive open.
    $since = (Get-Date).AddMinutes(-10)
    foreach ($source in @(
            @{ Most = 15; Filter = @{ LogName = 'Microsoft-Windows-User Profile Service/Operational'; StartTime = $since } },
            @{ Most = 5; Filter = @{ LogName = 'Application'; ProviderName = 'Microsoft-Windows-User Profiles Service'; StartTime = $since } })) {
        try {
            Get-WinEvent -FilterHashtable $source.Filter -MaxEvents $source.Most -ErrorAction Stop |
                ForEach-Object { Write-Host "  profile event $($_.TimeCreated.ToString('HH:mm:ss')) $($_.Id) $($_.Message -replace '\s+', ' ')" }
        } catch {
            Write-Host "  events in $($source.Filter.LogName): $($_.Exception.Message)"
        }
    }
}

function Get-LoadedProfileWarning([string]$Name, [string]$Sid) {
    return "the profile of $Name is still loaded ($Sid), so it was left. The next install or uninstall after a restart of Windows tries again to remove it."
}

# Windows makes a profile for a service account and keeps it when the service goes,
# and can leave its hives mounted, which only an unload or a restart ends. It can
# refuse the unload too (seen in CI): that alone is a warning.
# Returns what else could not be removed.
function Remove-ServiceProfile([string]$Name, [int]$Tries = 10, [int]$DelaySeconds = 3) {
    Assert-That (@($ServiceName, $CheckName) -contains $Name) "$Name is not one of BrowserFleet's services"
    $sid = Get-ServiceSid $Name
    Assert-That ($sid -like 'S-1-5-80-*') "$sid is not a service's SID"
    # Its hives are in use for as long as there is a service that can run as it.
    if ((Get-ServiceState $Name) -ne 'Absent') {
        return "the profile of ${Name}: the service is still registered ($sid)"
    }
    $image = Get-ProfileImagePath $sid
    for ($try = 1; $try -le $Tries; $try++) {
        try {
            foreach ($hive in @(Get-LoadedHives $sid)) {
                Write-Host "unloading HKU\$hive, left mounted after $Name"
                Dismount-Hive $hive
            }
            $found = @(Get-CimInstance Win32_UserProfile -Filter "SID='$sid'" -ErrorAction Stop)
            if ($found.Count -eq 0) { break }
            Write-Host "removing the profile of $Name, try $try (Loaded=$([bool]$found[0].Loaded), $image)"
            $found | Remove-CimInstance -ErrorAction Stop
            break
        } catch {
            $failure = $_.Exception
            Write-Host ('  failed: {0} HResult 0x{1:X8}: {2}' -f $failure.GetType().FullName, $failure.HResult, $failure.Message)
            if ($try -lt $Tries) { Start-Sleep -Seconds $DelaySeconds }
        }
    }
    $folders = @(Join-Path $ServiceProfiles $Name)
    # Windows adds a suffix to the name if the folder was taken. Nothing outside the
    # folder of service profiles, and no other account's, whatever the record says.
    if ($image -and (Split-Path $image) -eq $ServiceProfiles) {
        $leaf = Split-Path -Leaf $image
        if ($leaf -eq $Name -or $leaf -like "$Name.*") { $folders += $image }
    }
    if ($image -and $folders -notcontains $image -and (Test-Path -LiteralPath $image)) {
        "the profile record of $Name named $image, which is not its folder and was left"
    }
    # The mounted hives say whether it is loaded: Win32_UserProfile's flag can be out
    # of date after an unload, and what it would not delete is removed below.
    if (@(Get-LoadedHives $sid).Count -gt 0) {
        Show-ProfileHolders $sid
        [void]$Warnings.Add((Get-LoadedProfileWarning $Name $sid))
        return
    }

    # What Windows left: its record, and the folder.
    if (Test-ProfileKey $sid) {
        try { Remove-ProfileKey $sid } catch { "the ProfileList entry of $Name ($sid): $($_.Exception.Message)" }
    }
    foreach ($folder in $folders | Select-Object -Unique) {
        try { Remove-Tree $folder } catch { "the profile folder $folder : $($_.Exception.Message)" }
    }
}

function Add-ProfileLeftovers([string]$Name) {
    foreach ($item in @(Remove-ServiceProfile $Name)) { [void]$Leftovers.Add($item) }
}

# ---- checking a release

function Remove-CheckService {
    Remove-ServiceByName $CheckName
    # A check service that hung can leave its processes.
    foreach ($process in @(Get-CimInstance Win32_Process |
                Where-Object { $_.CommandLine -like '*\workers\windows\check.py*' -and
                    $_.ExecutablePath -like "$InstallRoot\*" })) {
        Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

# check.py under a service account of its own, as the worker will run: the sandbox.
function Invoke-CheckService([string]$Id) {
    $release = Get-ReleasePath $Id
    $folder = Join-Path $InstallRoot 'check-service'
    $temp = Join-Path $DataRoot 'check-temp'
    $executable = Join-Path $folder "$CheckName.exe"
    Remove-CheckService
    Assert-SafeFolders
    $definition = New-Definition (Get-ReleasePython $Id) $release $DataRoot @{}
    $checkDefinition = ConvertTo-CheckDefinition $definition $release $temp
    $said = ''
    try {
        Remove-Tree $folder
        Remove-Tree $temp
        New-Item -ItemType Directory $folder, $temp | Out-Null
        Invoke-Native 'icacls.exe' @($temp, '/setowner', '*S-1-5-32-544', '/q')
        Copy-Item -LiteralPath (Get-Wrapper) -Destination $executable
        Write-Utf8 (Join-Path $folder "$CheckName.xml") $checkDefinition.OuterXml
        Register-Wrapper $executable
        $sid = Get-ServiceSid $CheckName
        # On the data folder itself, as the sandbox probe granted its own root.
        Grant-Listing $DataRoot $sid
        Grant-Folder $temp $sid 'M'
        Invoke-Native 'sc.exe' @('start', $CheckName)
        Wait-Until 150 'the check ending' { (Get-ServiceState $CheckName) -eq 'Stopped' }
        $said = Read-Shared (Join-Path $temp "$CheckName.out.log")
        Write-Host $said
    } finally {
        $passed = $said -like '*ok: headless Chromium opens, sandboxed (renderer 0x0)*'
        # Shown before it is removed: nothing else keeps it.
        if (-not $passed) { Invoke-Cleanup @({ Show-CheckFailure $temp }) }
        Invoke-Cleanup @(
            { Remove-CheckService },
            { Remove-Access $DataRoot (Get-ServiceSid $CheckName) },
            { Remove-Tree $temp },
            { Remove-Tree $folder },
            { Add-ProfileLeftovers $CheckName },
            { Remove-EventSource $CheckName }
        )
    }
    Assert-That $passed 'the browser check failed under a service account'
}

function Show-CheckFailure([string]$Temp) {
    foreach ($stream in @('out', 'err', 'wrapper')) {
        $log = Join-Path $Temp "$CheckName.$stream.log"
        if ((Test-Path -LiteralPath $log) -and -not (Test-Link $log)) {
            Write-Host "---- $log"
            (Read-Shared $log) -split "`n" | Select-Object -Last 40 | Out-Host
        }
    }
    $ErrorActionPreference = 'Continue'
    & sc.exe queryex $CheckName | Out-Host
}

# The config as administrator (the check service cannot read it), then the sandbox.
function Test-Release([string]$Id) {
    $config = Join-Path $DataRoot 'config\worker.json'
    try {
        if (Test-Path -LiteralPath $config) {
            Invoke-Native (Get-ReleasePython $Id) @('-I', '-S', '-B', '-X', 'utf8',
                (Join-Path (Get-ReleasePath $Id) 'workers\windows\check.py'), '--config', $config)
        }
        Invoke-CheckService $Id
    } catch {
        throw "release $Id did not pass its check, and nothing was switched: $($_.Exception.Message)"
    }
}

# ---- the switch

# Which release to go back to if the new one does not stay up, what "previous" is
# then, and whether to start it at all. Pure, so that it can be tried.
function Get-SwitchPlan {
    param(
        [string]$New, [string]$Old, [string]$Previous, [string[]]$Proven,
        [bool]$First, [string]$StartMode, [bool]$Running
    )
    $plan = @{ Refuse = $false; Run = $false; Back = ''; Previous = '' }
    # Windows cannot start a disabled service again once it has stopped.
    if ($StartMode -eq 'Disabled' -and $Running) { $plan.Refuse = $true; return $plan }
    $plan.Run = $StartMode -ne 'Disabled' -and ($First -or $StartMode -eq 'Auto' -or $Running)
    $before = $Previous
    if ($New -ne $Old) {
        $plan.Back = $Old
        # Not back to a release that never stayed up, if the one before it did.
        if ($Old -and $Proven -notcontains $Old -and $Proven -contains $Previous -and $Previous -ne $New) {
            $plan.Back = $Previous
        }
        # "previous" likewise stays on the good one, which pruning then keeps.
        if ($Old -and ($Proven -contains $Old -or $Previous -eq $New -or $Proven -notcontains $Previous)) {
            $before = $Old
        }
    } elseif ($Proven -notcontains $New -and $Proven -contains $Previous) {
        $plan.Back = $Previous  # an earlier run was interrupted
    }
    $plan.Previous = $before
    return $plan
}

# Two markers that a later run reads: "not-started.txt", a first install that has not
# yet run, and "restart-owed.txt", a running worker that a switch stopped.
function Remove-Marker([string]$Name) {
    $path = Join-Path $InstallRoot $Name
    if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path }
}

# The release the worker runs from counts as proven if it has run long enough: it
# may have been installed while the service was off, and started by hand later.
function Set-RunningReleaseProven {
    $releases = [regex]::Escape((Join-Path $InstallRoot 'releases'))
    foreach ($process in @(Get-ProcessesUnder (Join-Path $InstallRoot 'python'))) {
        if ($process.CommandLine -match "$releases\\([^\\`"]+)\\workers\\windows\\launch\.py" -and
            ((Get-Date) - $process.CreationDate).TotalSeconds -ge $SettleSeconds) {
            Set-Proven $Matches[1]
            Remove-Marker 'restart-owed.txt'
        }
    }
}

# With the service stopped: nothing the service left may be written to or through.
function Clear-ServiceFiles {
    Assert-SafeFolders
    # The wrapper appends to this one, elevated, each time it is run, and never rolls
    # it. Deleted, not emptied: a link is removed and not written through.
    Remove-Tree (Join-Path $DataRoot "logs\$ServiceName.wrapper.log")
    Remove-Tree (Join-Path $DataRoot 'temp\worker.ready')
    Remove-Tree (Join-Path $DataRoot 'temp\worker.ready.tmp')
}

# The service stopped, its definition naming the release, registered and granted.
# 2c adds the firewall rules for the release here, before anything can start it.
function Set-Definition([string]$Id, [string]$PreviousId) {
    Stop-WorkerService
    Clear-ServiceFiles
    New-Item -ItemType Directory -Force (Join-Path $InstallRoot 'service') | Out-Null
    $definition = New-Definition (Get-ReleasePython $Id) (Get-ReleasePath $Id) $DataRoot $ExtraEnvironment
    Set-PreviousRelease $PreviousId
    Write-Definition $definition
    Register-WorkerService $definition
    Grant-WorkerAccess
}

# True if the service starts and goes on running as the same process.
function Test-StaysRunning {
    $ready = Join-Path $DataRoot 'temp\worker.ready'
    Remove-Tree $ready
    try { Invoke-Native 'sc.exe' @('start', $ServiceName) } catch { Write-Host $_.Exception.Message; return $false }
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $worker = 0
    while (-not $worker) {
        if ($watch.Elapsed.TotalSeconds -ge $ReadySeconds -or
            (Get-ServiceState $ServiceName) -eq 'Stopped') { return $false }
        Start-Sleep -Milliseconds 500
        $worker = Get-ReadyPid $ready
    }
    for ($second = 0; $second -lt $SettleSeconds; $second++) {
        Start-Sleep -Seconds 1
        if ((Get-ServiceState $ServiceName) -ne 'Running') { return $false }
        if ((Get-ReadyPid $ready) -ne $worker) { return $false }
    }
    return $true
}

function Show-WorkerLog {
    $log = Join-Path $DataRoot "logs\$ServiceName.err.log"
    if (Test-Link $log) { return }
    (Read-Shared $log) -split "`n" | Select-Object -Last 30 | Out-Host
}

# Whether a worker runs now, for the message of a switch that failed.
function Get-Standing {
    try { $state = Get-ServiceState $ServiceName } catch { $state = 'unknown' }
    if ($state -eq 'Running') { return "A worker is running (sc.exe query $ServiceName)." }
    if (@('Stopped', 'Absent') -contains $state) { return 'No worker is running.' }
    return "Whether a worker runs is not clear, the service is $state (sc.exe query $ServiceName)."
}

# What a release that stayed up is now.
function Complete-Switch([string]$Id) {
    Set-Proven $Id
    Remove-Marker 'not-started.txt'
    Remove-Marker 'restart-owed.txt'
}

# Make a built and checked release the current one and see that it stays running;
# if it does not, or the switch fails part way, put the last good one back.
function Set-Release([string]$Id) {
    $marker = Join-Path $InstallRoot 'not-started.txt'
    $mode = Get-ServiceMode $ServiceName
    $running = @('Absent', 'Stopped') -notcontains (Get-ServiceState $ServiceName)
    Set-RunningReleaseProven
    $old = Get-CurrentRelease
    $previous = Get-PreviousRelease
    $first = $mode -eq 'Absent' -or -not $old -or (Test-Path -LiteralPath $marker)
    # A worker that an earlier run stopped and did not bring back is still wanted, so
    # it does not count as stopped by choice. Disabling the service is a choice.
    $owed = Join-Path $InstallRoot 'restart-owed.txt'
    $wanted = $running -or ($mode -ne 'Disabled' -and (Test-Path -LiteralPath $owed))
    $plan = Get-SwitchPlan -New $Id -Old $old -Previous $previous -Proven @(Get-ProvenReleases) `
        -First $first -StartMode $mode -Running $wanted
    Assert-That (-not $plan.Refuse) "$ServiceName is disabled but still running, and Windows cannot start a disabled service again. Nothing was switched. Stop it (sc.exe stop $ServiceName) or enable it (sc.exe config $ServiceName start= auto), then run this again."

    if ($first) { Write-Utf8 $marker '' }
    if ($running) { Write-Utf8 $owed '' }
    $configured = Test-Path -LiteralPath (Join-Path $DataRoot 'config\worker.json')
    $threw = $false
    $what = ''
    try {
        Set-Definition $Id $plan.Previous
        if (-not $configured) {
            # Manual, or it would fail at every boot. The marker makes the next run enable it.
            if ($first -and $mode -ne 'Disabled') { Set-StartMode $ServiceName 'Manual' }
            Write-Host "Installed, not started: there is no worker.json. Copy (do not move) the provisioned file to $DataRoot\config\worker.json, then run install.ps1 again."
            return
        }
        if (-not $plan.Run) {
            Write-Host "The service is disabled or stopped by choice, so it is left stopped and release $Id has not been run. To start it: sc.exe config $ServiceName start= auto; sc.exe start $ServiceName"
            return
        }
        if ($first) { Set-StartMode $ServiceName 'Auto' }
        if (-not (Test-StaysRunning)) {
            $what = "release $Id did not stay running (see $DataRoot\logs\$ServiceName.err.log)"
        }
    } catch {
        $threw = $true
        $what = "release $Id could not be switched to: $($_.Exception.Message)"
    }
    if (-not $what) {
        try { Complete-Switch $Id } catch {
            throw "release $Id started, but that could not be recorded: $($_.Exception.Message). $(Get-Standing) Run install.ps1 again."
        }
        # The update is done: what cannot be removed is left over, not a failure of it.
        Invoke-Cleanup @({ Remove-OldReleases $Id (Get-PreviousRelease) })
        return
    }

    $stayed = $false
    try {
        if (-not $threw) { Invoke-Cleanup @({ Show-WorkerLog }) }
        $back = $plan.Back
        # The same release again, stopped by a switch that threw: set it up once more.
        if (-not $back -and $threw -and $Id -eq $old) { $back = $old }
        if (-not $back) {
            if ($Id -eq $old) { throw "$what. It was the current release already, so nothing was switched. $(Get-Standing) To go back to the one before: install.ps1 -Rollback" }
            $retries = if ($threw) { '' } else { ' Windows tries this one again a few times.' }
            throw "$what. There is no earlier release to go back to. $(Get-Standing)$retries"
        }

        Write-Host "$what. Going back to release $back."
        $keep = if ($previous -ne $back) { $previous } else { '' }
        $start = $plan.Run -and $configured
        try {
            Set-Definition $back $keep
            if ($start) {
                if ($first) { Set-StartMode $ServiceName 'Auto' }
                $stayed = Test-StaysRunning
            }
        } catch {
            throw "$what. Going back to release $back failed too: $($_.Exception.Message). $(Get-Standing)"
        }
        if (-not $start) { throw "$what. Went back: release $back is set up again and left stopped. $(Get-Standing)" }
        if (-not $stayed) { throw "$what. Went back to release $back, but it did not stay running either. $(Get-Standing)" }
        try { Complete-Switch $back } catch {
            throw "$what. Went back to release $back, but that could not be recorded: $($_.Exception.Message). $(Get-Standing)"
        }
        throw "$what. Went back: release $back is running again."
    } finally {
        # A first install that did not get a worker to stay up must not start at boot.
        if (-not $stayed -and $first -and $mode -ne 'Disabled') {
            Invoke-Cleanup @({
                    if ((Get-ServiceState $ServiceName) -ne 'Absent') { Set-StartMode $ServiceName 'Manual' }
                })
        }
    }
}

# ---- the four actions

function Install-Worker {
    $uv = Get-Uv
    Initialize-DataFolders
    New-Item -ItemType Directory -Force $InstallRoot | Out-Null
    Protect-ConfigFile
    $id = New-Release $uv
    Test-Release $id
    Set-Release $id
    Write-Host "installed: release $id"
}

function Test-Worker {
    $current = Get-CurrentRelease
    Assert-That ([bool]$current) 'nothing is installed'
    Initialize-DataFolders
    Protect-ConfigFile
    Test-Release $current
    Write-Host "ok: release $current passes its check"
}

function Restore-Worker {
    $previous = Get-PreviousRelease
    # The same as the current one after a switch that was cut off before it named
    # the new release.
    Assert-That ([bool]$previous -and $previous -ne (Get-CurrentRelease)) 'there is no earlier release to go back to'
    Initialize-DataFolders
    Protect-ConfigFile
    Test-Release $previous
    Set-Release $previous
    Write-Host "rolled back to $previous"
}

# Also finishes an uninstall that stopped half way.
function Uninstall-Worker {
    Remove-CheckService
    Stop-WorkerService
    Remove-ServiceByName $ServiceName
    foreach ($process in @(Get-ProcessesUnder $InstallRoot)) {
        Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
    }
    Assert-SafeFolders
    foreach ($name in @($ServiceName, $CheckName)) {
        Add-ProfileLeftovers $name
        Remove-EventSource $name
        $sid = Get-ServiceSid $name
        foreach ($folder in @('', 'config', 'logs')) {
            $path = Join-Path $DataRoot $folder
            if (Test-Path -LiteralPath $path) { Remove-Access $path $sid }
        }
    }
    Remove-Tree (Join-Path $DataRoot 'check-temp')
    Remove-Tree (Join-Path $DataRoot 'temp')
    Remove-Tree $InstallRoot
    Write-Host "removed. Kept: $DataRoot\config (it holds the credential) and $DataRoot\logs"
}

# Returns the exit code.
function Invoke-Installer([string]$Action) {
    try {
        Assert-That ($env:PROCESSOR_ARCHITECTURE -eq 'AMD64') 'only 64-bit Windows (x86_64) is supported, from a 64-bit PowerShell'
        Assert-That (Test-Elevated) 'run it from an elevated PowerShell'
        $lock = Lock-Installer
        Assert-That ([bool]$lock) 'another install.ps1 is running'
        try {
            $Leftovers.Clear()
            $Warnings.Clear()
            try {
                switch ($Action) {
                    'Install' { Install-Worker | Out-Host }
                    'Check' { Test-Worker | Out-Host }
                    'Rollback' { Restore-Worker | Out-Host }
                    'Uninstall' { Uninstall-Worker | Out-Host }
                    default { throw "unknown action: $Action" }
                }
            } finally {
                foreach ($warning in $Warnings) { Write-Host "WARNING: $warning" }
            }
            if ($Leftovers.Count -gt 0) {
                Write-Host "ERROR: left behind: $($Leftovers -join '; '). Run install.ps1 again (-Uninstall for an uninstall), after a restart of Windows if it happens again."
                return 1
            }
            return 0
        } finally {
            Unlock-Installer $lock
        }
    } catch {
        Write-Host "ERROR: $($_.Exception.Message)"
        return 1
    }
}

# The script again, under Windows PowerShell 5.1, with the arguments it was given.
# Returns its exit code.
function Invoke-InWindowsPowerShell([string]$Script, [Collections.IDictionary]$Bound) {
    $arguments = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $Script)
    foreach ($name in $Bound.Keys) {
        $value = $Bound[$name]
        if ($value -is [Management.Automation.SwitchParameter]) {
            if ($value.IsPresent) { $arguments += "-$name" }
        } else {
            $arguments += @("-$name", "$value")
        }
    }
    $ErrorActionPreference = 'Continue'
    & (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') @arguments | Out-Host
    return $LASTEXITCODE
}

if ($MyInvocation.InvocationName -ne '.') {
    # The installer uses what only .NET Framework has (folders with their access).
    if ($PSVersionTable.PSEdition -eq 'Core') {
        Write-Host 'PowerShell 7 started the installer: running it in Windows PowerShell 5.1'
        exit (Invoke-InWindowsPowerShell $PSCommandPath $PSBoundParameters)
    }
    $actions = @(@('Check', $Check), @('Rollback', $Rollback), @('Uninstall', $Uninstall) |
            Where-Object { $_[1] } | ForEach-Object { $_[0] })
    if ($actions.Count -gt 1) {
        Write-Host 'ERROR: one of -Check, -Rollback and -Uninstall at most'
        exit 1
    }
    $action = if ($actions.Count) { $actions[0] } else { 'Install' }
    exit (Invoke-Installer $action)
}
