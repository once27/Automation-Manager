# Install, update, check, roll back or remove the BrowserFleet worker as a Windows
# service (64-bit Windows). Run in an elevated Windows PowerShell 5.1, from a
# checkout of the wanted commit:
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File workers\windows\install.ps1              install or update
#   ...\install.ps1 -Check       check the current release
#   ...\install.ps1 -Rollback    back to the release before
#   ...\install.ps1 -Uninstall   remove; keeps the config, the proxy setting and the logs
#
# With an install or update:
#   -Proxy http://host:port      the worker and its job pages go through this proxy
#   -NoProxy a.example,b.example except to these; replaced together with -Proxy
#   -ClearProxy                  connect directly again
# Without them the stored setting stays, also at a rollback.
#
# Started in PowerShell 7, it runs itself in Windows PowerShell 5.1.
#
# -UvPath names uv 0.13.7 if the one on PATH is another. -WrapperPath names a local
# copy of WinSW 2.15.0 (WinSW.NET462.exe) instead of downloading it.
#
# A new release is built beside the running one, gets its firewall rules, and is
# checked under a temporary service account. Only then does the service's definition
# name it. If it then does
# not stay running, the release before is put back. A service the operator has
# disabled stays disabled. Drain the worker first: an update stops it.
#
# The service can write in "logs" and "temp", so before anything is written or
# removed there by this elevated script, the service is stopped and the folders are
# checked for links.
#
# Dot-sourcing it defines the functions and runs nothing (check_native.ps1,
# check_firewall.ps1 and install_headed.ps1 do).

[CmdletBinding(PositionalBinding = $false)]
param(
    [switch]$Check,
    [switch]$Rollback,
    [switch]$Uninstall,
    [string]$UvPath,
    [string]$WrapperPath,
    [string]$Proxy,
    [string[]]$NoProxy,
    [switch]$ClearProxy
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
# What Playwright downloads: a service is headless only. install_headed.ps1 has another.
$BrowserArguments = @('--only-shell', 'chromium')
# What the messages tell the operator to run.
$InstallerName = 'install.ps1'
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
# What check.py --all prints last if every check passed. Any installer may judge any
# release by it, so it must not change; the other lines can.
$AllChecksPassed = 'ok: every check passed'
# What launch.py removes from the worker's environment, removed from the build's too:
# some would have another Node run, or fetch another system's browser.
$RemovedVariables = @(
    'DEBUG', 'PWDEBUG', 'npm_config_pwdebug', 'npm_package_config_pwdebug', 'NODE_OPTIONS',
    'PLAYWRIGHT_NODEJS_PATH', 'PLAYWRIGHT_HOST_PLATFORM_OVERRIDE', 'SELENIUM_REMOTE_URL'
)
# What could not be removed; reported at the end, with exit code 1.
$Leftovers = New-Object Collections.ArrayList
# Reported too, and no failure of the action: profiles that Windows still has loaded,
# which only a restart is sure to end, and a release from before the firewall check.
$Warnings = New-Object Collections.ArrayList
# The hosts of every proxy setting that this run has seen, for Hide-ProxyValue.
$ProxyNames = New-Object Collections.ArrayList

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

# Without a byte order mark, which older workers refuse in worker.json.
function Write-Utf8([string]$Path, [string]$Text) {
    [IO.File]::WriteAllText($Path, $Text, (New-Object Text.UTF8Encoding($false)))
}

# In one step: the path has the old file or the whole new one.
function Move-IntoPlace([string]$New, [string]$Path) {
    if (Test-Path -LiteralPath $Path) {
        [IO.File]::Replace($New, $Path, [NullString]::Value)
    } else {
        [IO.File]::Move($New, $Path)
    }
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
    foreach ($name in @('', 'config', 'logs', 'temp', 'check-temp', 'secrets')) {
        $folder = if ($name) { Join-Path $DataRoot $name } else { $DataRoot }
        Assert-NoLink $folder
        if (Test-Path -LiteralPath $folder) {
            $owner = Get-FolderOwner $folder
            Assert-That ($ServiceSids -contains $owner) "$folder is owned by $owner, not by Administrators or SYSTEM. It was not made by this installer: look at what is in it, move it away and run this again."
        }
    }
    Assert-NoLink (Join-Path $DataRoot 'config\worker.json')
    $proxyFile = Get-ProxyFile
    Assert-NoLink $proxyFile
    if (Test-Path -LiteralPath $proxyFile) {
        $owner = Get-FolderOwner $proxyFile
        Assert-That ($ServiceSids -contains $owner) "$proxyFile is owned by $owner, not by Administrators or SYSTEM. It was not made by this installer: look at what is in it, move it away and run this again."
    }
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
    foreach ($name in @('config', 'logs', 'temp', 'secrets')) {
        $folder = Join-Path $DataRoot $name
        if (-not (Test-Path -LiteralPath $folder)) {
            New-Item -ItemType Directory $folder | Out-Null
            Invoke-Native 'icacls.exe' @($folder, '/setowner', '*S-1-5-32-544', '/q')
        }
    }
    Assert-SafeFolders
    # The check service's too: a killed installer can leave its entry.
    $allowed = @($ServiceSids) + (Get-ServiceSid $ServiceName) + (Get-ServiceSid $CheckName)
    foreach ($name in @('', 'config', 'logs', 'temp', 'secrets')) {
        $folder = if ($name) { Join-Path $DataRoot $name } else { $DataRoot }
        Reset-FolderAccess $folder $allowed
    }
}

# Owned by Administrators, with the access that its folder gives and no other.
function Protect-File([string]$Path) {
    Invoke-Native 'icacls.exe' @($Path, '/setowner', '*S-1-5-32-544', '/q')
    Invoke-Native 'icacls.exe' @($Path, '/reset', '/q')
}

# A file that was moved in keeps its old owner and permissions; a copied one does not.
function Protect-ConfigFile {
    $config = Join-Path $DataRoot 'config\worker.json'
    if (Test-Path -LiteralPath $config) { Protect-File $config }
}

# The secrets that jobs name and only this machine holds (job_secrets.py). The worker
# reads them, and only administrators write them.
function Get-SecretsFolder { return Join-Path $DataRoot 'secrets' }

# The worker reads secrets.json when it starts, so there is one, with no secrets. A file
# that was moved in keeps its old permissions, so each one gets the folder's.
function Initialize-SecretsFolder {
    $folder = Get-SecretsFolder
    if (-not (Test-Path -LiteralPath $folder)) { return }
    $rules = Join-Path $folder 'secrets.json'
    Assert-NoLink $rules
    if (-not (Test-Path -LiteralPath $rules)) { Write-Utf8 $rules '{"version": 1, "secrets": {}}' }
    foreach ($file in @(Get-ChildItem -LiteralPath $folder -File -Force)) {
        if (-not (Test-Link $file.FullName)) { Protect-File $file.FullName }
    }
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

# The Python that a release was built with, from its .complete file, which is written
# last. Nothing if the file is not there, is empty or cannot be read: such a release is
# unfinished.
function Get-ReleaseVersion([string]$Id) {
    try { $version = (Read-Shared (Join-Path (Get-ReleasePath $Id) '.complete')).Trim() } catch { return '' }
    if ($version -notmatch '^\d+\.\d+\.\d+$') { return '' }
    return $version
}

function Get-ReleasePython([string]$Id) {
    $version = Get-ReleaseVersion $Id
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

# The release that Windows can start at any time, or is running: the one that the
# definition of a registered service names; else nothing.
function Get-RegisteredRelease {
    if ((Get-ServiceState $ServiceName) -eq 'Absent') { return '' }
    return Get-CurrentRelease
}

# Added to an error about that release: an uninstall takes the service away first.
$WayOut = ". The service $ServiceName can still start that release. Remove it and install again: install.ps1 -Uninstall (it keeps the config and the logs), then install.ps1"

function Get-PreviousRelease {
    $id = (Read-Shared (Join-Path $InstallRoot 'previous.txt')).Trim()
    if ($id -notmatch '^[0-9A-Za-z.-]+$') { return '' }
    if (-not (Get-ReleaseVersion $id)) { return '' }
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

function Get-TextHash([string]$Text) {
    $bytes = [Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($Text))
    return ([BitConverter]::ToString($bytes) -replace '-', '').ToLower()
}

# Named for what is in it, and for the Python patch: the same give the same release.
function Get-ReleaseId([string]$Folder) {
    $root = (Get-Item -LiteralPath $Folder).FullName
    $lines = @(Get-ChildItem -LiteralPath $root -Recurse -File -Force | ForEach-Object {
            '{0} {1}' -f $_.FullName.Substring($root.Length + 1), (Get-FileHash -LiteralPath $_.FullName).Hash
        } | Sort-Object)
    $hash = Get-TextHash (($lines + "python $PythonVersion") -join "`n")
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
    foreach ($name in @('UV_PROJECT_ENVIRONMENT', 'UV_LINK_MODE', 'PLAYWRIGHT_BROWSERS_PATH') + $RemovedVariables) {
        $saved[$name] = [Environment]::GetEnvironmentVariable($name)
    }
    try {
        foreach ($name in $RemovedVariables) { [Environment]::SetEnvironmentVariable($name, $null) }
        $env:UV_PROJECT_ENVIRONMENT = Join-Path $Release '.venv'
        # Copies: a hard link keeps the permissions of the cache in the builder's
        # profile, which the service account may not read.
        $env:UV_LINK_MODE = 'copy'
        Invoke-Native $Uv @('sync', '--directory', $Release, '--locked', '--no-dev',
            '--package', 'browserfleet-worker', '--no-install-project',
            '--python', $Python, '--no-python-downloads')
        $env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $Release 'browsers'
        Invoke-Native (Join-Path $Release '.venv\Scripts\python.exe') (@('-m', 'playwright', 'install') + $BrowserArguments)
    } finally {
        foreach ($name in $saved.Keys) {
            [Environment]::SetEnvironmentVariable($name, $saved[$name])
        }
    }
}

# Built where it stays, beside the running one. Returns its id.
# Never in the place of the release that the service names, damaged or gone: a worker may
# have its files open, and Windows could start it half built, or before it has its rules.
function New-Release([string]$Uv) {
    $releases = Join-Path $InstallRoot 'releases'
    $staging = Join-Path $releases '.staging'
    New-Item -ItemType Directory -Force $releases | Out-Null
    Remove-Tree $staging
    Copy-ReleaseFiles $staging
    $id = Get-ReleaseId $staging
    $release = Get-ReleasePath $id
    $complete = [bool](Get-ReleaseVersion $id)
    if (-not $complete -and (Get-RegisteredRelease) -eq $id) {
        Remove-Tree $staging
        throw "incomplete release: $release is gone or has no .complete file that names its Python. Nothing was built or switched$WayOut"
    }
    $python = Install-Python $Uv
    if ($complete) {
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
        $version = Get-ReleaseVersion $id
        # Or its Python would be removed with the others.
        Assert-That ([bool]$version) "release $id does not say its Python, so no old release was removed"
        $versions += $version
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

# ---- firewall rules

# They keep a release's job pages off cloud metadata services: all of link-local, and
# the single addresses that are elsewhere. They name programs, not accounts, so they
# hold for the worker's service and the check service alike. Loopback is not blocked.
# check_firewall.ps1 proves in CI that they work.
#
# Single addresses only, each as its vendor documents it: the ranges around them
# hold other services, DNS and time among them.
$BlockedAddresses = @(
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
$RuleGroup = 'BrowserFleet metadata block'

# A rule does nothing while the firewall is off, and where a company policy has local
# rules ignored. For every network type, not only the one in use: that can change.
function Assert-FirewallUsable {
    try {
        $profiles = @(Get-NetFirewallProfile -PolicyStore ActiveStore -ErrorAction Stop)
    } catch {
        throw "Windows Firewall does not answer, so nothing would keep job pages off cloud metadata services: $($_.Exception.Message)"
    }
    $wrong = @(foreach ($name in @('Domain', 'Private', 'Public')) {
            $found = @($profiles | Where-Object { $_.Name -eq $name })
            if ($found.Count -ne 1) { "its settings for $name networks cannot be read" }
            elseif ("$($found[0].Enabled)" -ne 'True') { "it is off for $name networks" }
            elseif ("$($found[0].AllowLocalFirewallRules)" -eq 'False') { "a policy ignores local rules for $name networks" }
        })
    Assert-That ($wrong.Count -eq 0) "Windows Firewall cannot keep job pages off cloud metadata services: $($wrong -join '; '). Turn it on, and let local rules apply, for every network type. There is no option to go on without it."
}

# The name of a release's group of rules. It holds the path, so one release must not be
# known by two: a short (8.3) path would name a group that is never found again.
function Get-RuleGroup([string]$Id) {
    Assert-That ($Id -match '^[0-9A-Za-z][0-9A-Za-z.-]*$') "'$Id' is not a release"
    $release = Get-ReleasePath $Id
    Assert-That ([IO.Path]::GetFullPath($release) -eq $release) "$release is not the full path of a release"
    return "$RuleGroup $release"
}

# Everything in a release that can open a connection for a job: the worker's Python,
# the browsers, and Playwright's Node, which makes a page's API requests. With
# -Present, only what is there.
function Get-ReleaseProgram([string]$Id, [switch]$Present) {
    $release = Get-ReleasePath $Id
    Assert-That ([bool](Get-ReleaseVersion $Id)) "incomplete release, no rules made: $release has no .complete file that names its Python"
    $single = @((Get-ReleasePython $Id), (Join-Path $release '.venv\Lib\site-packages\playwright\driver\node.exe'))
    $folder = Join-Path $release 'browsers'
    $browsers = @(if (Test-Path -LiteralPath $folder) {
            Get-ChildItem -LiteralPath $folder -Recurse -File -Force -Filter '*.exe' -ErrorAction Stop | ForEach-Object { $_.FullName }
        })
    # A rule for a path that is not there protects nothing, and nothing says so.
    $missing = @($single | Where-Object { -not (Test-Path -LiteralPath $_) })
    if (-not @($browsers -like '*\chrome*.exe').Count) { $missing += 'a chrome*.exe under browsers' }
    Assert-That ($Present -or $missing.Count -eq 0) "incomplete release, no rules made: $($missing -join ', ')"
    return @($single | Where-Object { $missing -notcontains $_ }) + $browsers
}

# Two for each program, each named for all that it says: another list of addresses
# gives other names.
function Get-ExpectedRule([string]$Id, [switch]$Present) {
    $release = Get-ReleasePath $Id
    foreach ($program in @(Get-ReleaseProgram $Id -Present:$Present)) {
        foreach ($what in @(
                @{ RemoteAddress = $BlockedAddresses; Protocol = 'Any' }
                @{ RemoteAddress = @($AzureAddress); Protocol = 'TCP'; RemotePort = $AzurePorts })) {
            $text = @($release, $program, ($what['RemoteAddress'] -join ','), $what['Protocol'], ($what['RemotePort'] -join ',')) -join '|'
            @{
                Name    = "browserfleet-metadata-$((Get-TextHash $text.ToLowerInvariant()).Substring(0, 32))"
                Program = $program
                What    = $what
            }
        }
    }
}

function Get-RulesOfGroup([string]$Group) {
    Get-NetFirewallRule -PolicyStore PersistentStore -ErrorAction Stop | Where-Object { $_.Group -eq $Group }
}

# Whether a rule of ours still does what it was made for. What it applies to is in its
# name, so an administrator who edits that and keeps the name is not noticed here.
function Test-BlockingRule($Rule) {
    return "$($Rule.Enabled)" -eq 'True' -and "$($Rule.Action)" -eq 'Block' -and
        "$($Rule.Direction)" -eq 'Outbound' -and "$($Rule.Profile)" -eq 'Any'
}

# By name, one at a time: with nothing to remove, the removing cmdlet is not run at
# all. Without a selection it would not be limited to these rules.
function Remove-RulesByName([string[]]$Names) {
    foreach ($name in $Names) { Remove-NetFirewallRule -Name $name -ErrorAction Stop }
}

# See that a release has all its rules, and return what had to be changed for it. A
# rule that is there is never taken away first, so a running release is never without
# one; if this fails, the release has no fewer than before.
# With -Present, for the release that is being replaced: what is missing from it cannot
# run, and must not keep a damaged release from being replaced.
function Add-BrowserFleetFirewallRules([string]$Id, [switch]$Present) {
    $group = Get-RuleGroup $Id
    $expected = @(Get-ExpectedRule $Id -Present:$Present)
    $found = @(Get-RulesOfGroup $group)
    $made = @()
    $changes = @()
    try {
        foreach ($rule in $expected) {
            $what = $rule.What
            $label = "$($rule.Program) ($($what['RemoteAddress'][0])...)"
            $there = @($found | Where-Object { $_.Name -eq $rule.Name })
            if ($there.Count -eq 0) {
                New-NetFirewallRule -Name $rule.Name `
                    -DisplayName "BrowserFleet: no metadata access ($(Split-Path $rule.Program -Leaf))" `
                    -Group $group -Direction Outbound -Action Block -Program $rule.Program `
                    -Profile Any -Enabled True -ErrorAction Stop @what | Out-Null
                $made += $rule.Name
                $changes += "made: $label"
            } elseif (-not (Test-BlockingRule $there[0])) {
                Set-NetFirewallRule -Name $rule.Name -Enabled True -Action Block `
                    -Direction Outbound -Profile Any -ErrorAction Stop | Out-Null
                $changes += "repaired: $label"
            }
        }
        if ($changes.Count) {
            $good = @(Get-RulesOfGroup $group | Where-Object { Test-BlockingRule $_ } | ForEach-Object { $_.Name })
            $missing = @($expected | Where-Object { $good -notcontains $_.Name } | ForEach-Object { $_.Program })
            Assert-That ($missing.Count -eq 0) "Windows did not keep the firewall rules for: $($missing -join ', ')"
        }
    } catch {
        $failure = $_
        foreach ($name in $made) {
            try { Remove-RulesByName $name } catch { Write-Host "the firewall rule $name was left: $($_.Exception.Message)" }
        }
        throw $failure
    }
    if (-not $Present) {
        $names = @($expected | ForEach-Object { $_.Name })
        foreach ($rule in @($found | Where-Object { $names -notcontains $_.Name })) {
            Remove-RulesByName $rule.Name
            $changes += "removed, replaced by the ones above: $($rule.Name)"
        }
    }
    return $changes
}

function Protect-Release([string]$Id, [switch]$Present) {
    foreach ($change in @(Add-BrowserFleetFirewallRules $Id -Present:$Present)) {
        Write-Host "firewall rule of release $Id $change"
    }
}

function Remove-BrowserFleetFirewallRules([string]$Id) {
    Remove-RulesByName @(Get-RulesOfGroup (Get-RuleGroup $Id) | ForEach-Object { $_.Name })
}

# The rules of this install's releases that are gone, also when the whole install is.
function Remove-OrphanFirewallRules {
    $prefix = "$RuleGroup $(Join-Path $InstallRoot 'releases')\"
    $orphans = @(Get-NetFirewallRule -PolicyStore PersistentStore -ErrorAction Stop | Where-Object {
            "$($_.Group)".StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) -and
            -not (Test-Path -LiteralPath $_.Group.Substring($RuleGroup.Length + 1)) })
    Remove-RulesByName @($orphans | ForEach-Object { $_.Name })
    if ($orphans.Count) { Write-Host "removed $($orphans.Count) firewall rules of releases that are gone" }
}

# ---- the proxy

# One setting for the worker's own connection, its uploads and job pages: @{ Url; Bypass },
# where no Url is no proxy and Bypass is a list for "localhost" to go before.
#
# proxy.json is the only record of it. It says "before", too, from when the service gets
# another setting until a worker has stayed up with it: whatever ends a run in between,
# the next one still knows what to go back to.
#
# No message has a value in it, nor one that was refused: it can hold a password.
function New-ProxySetting([string]$Url = '', [string]$Bypass = '') {
    return @{ Url = $Url; Bypass = $Bypass }
}

function Test-SameProxy([hashtable]$One, [hashtable]$Other) {
    return $One.Url -ceq $Other.Url -and $One.Bypass -ceq $Other.Bypass
}

# A name, or an IPv4 address as a.b.c.d. A last part that is a number makes a browser read
# an address in any of its forms (10.5, 0x0a000005) and write it in another way than it
# was given, so that it is not recognized in what a job's error must not tell.
function Test-HostName([string]$Name) {
    $label = '[A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?'
    if ($Name.Length -gt 253 -or $Name -cnotmatch "\A$label(\.$label)*\z") { return $false }
    if ($Name.Split('.')[-1] -cnotmatch '\A([0-9]+|0[xX][0-9A-Fa-f]*)\z') { return $true }
    $byte = '(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])'
    return $Name -cmatch "\A$byte(\.$byte){3}\z"
}

# The setting as it is stored, or an error. The worker refuses nothing of what this
# accepts (workers/agent/tests/proxy_cases.py holds the cases for both).
function ConvertTo-ProxySetting([string]$Url, [string]$Bypass) {
    $server = $null
    if ($Url -cmatch '\A[Hh][Tt][Tt][Pp]://(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+):([0-9]{1,5})/?\z') {
        $name = $Matches[1]
        $port = [int]$Matches[2]
        $address = $null
        if ($name.StartsWith('[')) {
            $valid = [Net.IPAddress]::TryParse($name.Trim('[', ']'), [ref]$address) -and
                $address.AddressFamily -eq 'InterNetworkV6'  # it reads [10] as IPv4
            $name = if ($valid) { "[$address]" } else { '' }
        } elseif (-not (Test-HostName $name)) { $name = '' }
        if ($name -and $port -gt 0 -and $port -lt 65536) { $server = "http://${name}:$port" }
    }
    Assert-That ([bool]$server) '-Proxy must be http://host:port, with no user name or password. The host is a name, an IPv4 address written as a.b.c.d, or an IPv6 address in brackets'
    $names = @($name.Trim('[', ']'))
    $entries = @(foreach ($entry in $Bypass.Split(',')) {
            $entry = $entry.Trim()
            if (-not $entry -or $entry -eq 'localhost') { continue }
            $good = $entry -cmatch '\A(\.?)([A-Za-z0-9._-]+)(:([0-9]{1,5}))?\z'
            if ($good) {
                $dot, $name, $hasPort, $port = $Matches[1], $Matches[2], $Matches[3], $Matches[4]
                $good = (Test-HostName $name) -and (-not $hasPort -or ([int]$port -gt 0 -and [int]$port -lt 65536)) -and
                    -not ($dot -and $name -cmatch '\A[0-9.]+\z')
            }
            Assert-That $good "-NoProxy must be a comma-separated list of host names (each covers its subdomains) and IPv4 addresses written as a.b.c.d, each with a port if wanted (a.example,b.example:8443). Networks (10.0.0.0/8), patterns (*.a.example) and IPv6 addresses do not work for the worker's own connection"
            $names += $name
            $entry
        })
    foreach ($name in $names) {
        if ($ProxyNames -notcontains $name) { [void]$ProxyNames.Add($name) }
    }
    return New-ProxySetting $server (@($entries | Select-Object -Unique) -join ',')
}

# What the options ask for, or nothing: then the stored setting stays.
function Get-AskedProxy([string]$Action, [Collections.IDictionary]$Options) {
    $given = @('Proxy', 'NoProxy', 'ClearProxy' | Where-Object { $Options.Keys -contains $_ })
    if ($given -contains 'ClearProxy' -and -not $Options['ClearProxy']) {
        $given = @($given | Where-Object { $_ -ne 'ClearProxy' })
    }
    if ($given.Count -eq 0) { return $null }
    Assert-That ($Action -eq 'Install') "-Proxy, -NoProxy and -ClearProxy go with an install or update, not with -${Action}: another setting needs a check and a restart"
    if ($given -contains 'ClearProxy') {
        Assert-That ($given.Count -eq 1) '-ClearProxy goes with neither -Proxy nor -NoProxy'
        return New-ProxySetting
    }
    Assert-That ($given -contains 'Proxy') '-NoProxy goes with -Proxy: the two are stored together'
    $list = @($Options['NoProxy']) -join ','
    Assert-That ($given -notcontains 'NoProxy' -or $list.Trim(',', ' ')) '-NoProxy names no host. Leave it out if every host goes through the proxy'
    return ConvertTo-ProxySetting $Options['Proxy'] $list
}

function Get-ProxyFile { return Join-Path $DataRoot 'proxy.json' }

function ConvertFrom-StoredProxy($Data) {
    Assert-That ($Data.url -is [string] -and $Data.bypass -is [string]) 'not text'
    if ($Data.url) { return ConvertTo-ProxySetting $Data.url $Data.bypass }
    Assert-That (-not $Data.bypass) 'a list and no proxy'
    return New-ProxySetting
}

# @{ Now; Before }, the same if no change is under way, or nothing if there is no file.
function Read-ProxyFile {
    $path = Get-ProxyFile
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    try {
        $data = ConvertFrom-Json ([IO.File]::ReadAllText($path))
        $now = ConvertFrom-StoredProxy $data
        $before = if ($data.PSObject.Properties['before']) { ConvertFrom-StoredProxy $data.before } else { $now }
        return @{ Now = $now; Before = $before }
    } catch {
        # Not the error's own text, which quotes the file.
        throw "$path cannot be used: it is damaged or was edited. Replace the setting with -Proxy http://host:port, or remove it with -ClearProxy"
    }
}

# In one step, like the definition. Without a text the file goes.
function Write-ProxyFile([string]$Text) {
    $path = Get-ProxyFile
    if (-not $Text) { Remove-Tree $path; return }
    $new = "$path.new"
    Remove-Tree $new
    Write-Utf8 $new $Text
    Protect-File $new
    Move-IntoPlace $new $path
    # A file that is replaced leaves its access to the new one.
    Protect-File $path
}

function Save-ProxyFile([hashtable]$Now, [hashtable]$Before = $Now) {
    $data = [ordered]@{ url = $Now.Url; bypass = $Now.Bypass }
    $settled = Test-SameProxy $Now $Before
    if (-not $settled) { $data['before'] = [ordered]@{ url = $Before.Url; bypass = $Before.Bypass } }
    $text = if ($settled -and -not $Now.Url) { '' } else { ConvertTo-Json $data }
    if ((Read-Shared (Get-ProxyFile)) -cne $text) { Write-ProxyFile $text }
}

# What the service's definition gives the worker. One that cannot be read is no setting
# to go back to, and is not the stored one either.
function Get-AppliedProxy {
    $path = Get-DefinitionPath
    if (-not (Test-Path -LiteralPath $path)) { return New-ProxySetting }
    $values = @{}
    foreach ($element in ([Xml]([IO.File]::ReadAllText($path))).service.SelectNodes('env')) {
        $values[$element.GetAttribute('name')] = $element.GetAttribute('value')
    }
    try {
        return ConvertTo-ProxySetting $values['BROWSERFLEET_BROWSER_PROXY_URL'] $values['BROWSERFLEET_BROWSER_PROXY_BYPASS']
    } catch { return New-ProxySetting }
}

# Whether a change that the file still has as under way has in fact worked: it was cut off,
# or made while the service was off, and the worker that now runs has stayed up with it.
function Test-ProxyProven([hashtable]$Stored, [hashtable]$Applied) {
    return -not (Test-SameProxy $Stored.Now $Stored.Before) -and (Test-SameProxy $Stored.Now $Applied) -and
        @(Get-SettledRelease) -contains (Get-CurrentRelease)
}

# The setting to install with, Now, and the one to go back to, Before. That is the one
# that a worker last stayed up with, as far as is known.
function Get-ProxyPlan([hashtable]$Asked) {
    $stored = $null
    try { $stored = Read-ProxyFile } catch { if (-not $Asked) { throw } }
    $applied = Get-AppliedProxy
    $before = $applied
    if ($stored) {
        $before = $stored.Before
        if (Test-ProxyProven $stored $applied) { $before = $stored.Now }
    }
    $now = if ($Asked) { $Asked } elseif ($stored) { $stored.Now } else { New-ProxySetting }
    return @{ Now = $now; Before = $before }
}

# The variables of the setting. The lists are always there: a machine-wide one would add
# exceptions that nobody gave here.
function Get-ProxyEnvironment([hashtable]$Setting, [switch]$BrowserOnly) {
    if (-not $Setting.Url) { return @{} }
    $list = @(@('localhost') + $Setting.Bypass.Split(',') | Where-Object { $_ }) -join ','
    $environment = @{
        BROWSERFLEET_BROWSER_PROXY_URL    = $Setting.Url
        BROWSERFLEET_BROWSER_PROXY_BYPASS = $list
    }
    if (-not $BrowserOnly) {
        $environment['HTTPS_PROXY'] = $Setting.Url
        $environment['HTTP_PROXY'] = $Setting.Url
        $environment['NO_PROXY'] = $list
    }
    return $environment
}

function Get-WorkerEnvironment([hashtable]$Setting) {
    $environment = $ExtraEnvironment.Clone()
    $environment['BROWSERFLEET_SECRETS_DIR'] = Get-SecretsFolder
    foreach ($pair in (Get-ProxyEnvironment $Setting).GetEnumerator()) { $environment[$pair.Key] = $pair.Value }
    return $environment
}

# Set for the machine, it counts for job pages if the service has no proxy of its own. The
# list of exceptions beside it is read only together with it.
$PagesVariable = 'BROWSERFLEET_BROWSER_PROXY_URL'

function Get-MachineVariable([string]$Name) { return [Environment]::GetEnvironmentVariable($Name, 'Machine') }

# The machine's variables that a service gets too. The first two come before HTTPS_PROXY
# for the worker's connection, whatever the service is given. The others only count where
# the service has none of its own.
function Assert-NoOtherProxy([hashtable]$Setting, [switch]$WarnOnly) {
    foreach ($name in @('WSS_PROXY', 'SOCKS_PROXY')) {
        if (-not (Get-MachineVariable $name)) { continue }
        $what = "the machine-wide variable $name is set, and the worker's own connection uses it before any other proxy (a SOCKS proxy stops the worker)"
        Assert-That ($WarnOnly -or -not $Setting.Url) "$what. Remove it, then run this again."
        [void]$Warnings.Add("$what.")
    }
    if (-not $Setting.Url -and (Get-MachineVariable $PagesVariable)) {
        [void]$Warnings.Add("the machine-wide variable $PagesVariable is set, and job pages follow it although the installer has no proxy stored. Use -Proxy instead, and remove it.")
    }
}

function Show-ProxyUse([hashtable]$Setting, [string]$From) {
    if (-not $Setting.Url) {
        $pages = if (Get-MachineVariable $PagesVariable) { "Job pages follow the machine-wide variable $PagesVariable" } else { 'Job pages connect directly' }
        Write-Host "proxy: none. $pages."
        return
    }
    Write-Host "proxy: the one $From, for the worker's connection, its uploads and job pages. It must itself block cloud metadata services: the firewall rules cannot see what a proxy fetches, and the check does not try it."
}

# An escaped line break or other character in the worker's log, JSON or text. Its last
# letter or digit is not part of the word after it, unless its backslash is escaped too.
$EscapeBefore = '(?<=(?<!\\)(?:\\\\)*\\(?-i:[bfnrt]|x[0-9a-f]{2}|u[0-9a-f]{4}|U[0-9a-f]{8}))'

# Before a log or a process is shown: Chromium's command line has the proxy in it, and
# Playwright's errors quote that.
function Hide-ProxyValue([string]$Text) {
    $Text = $Text -replace '(--proxy-(?:server|bypass-list)=)\S*', '$1[redacted]'
    foreach ($name in @($ProxyNames | Sort-Object Length -Descending)) {
        $Text = $Text -replace "(?:(?<![\w-])|$EscapeBefore)$([regex]::Escape($name))(?![\w-])", '[redacted]'
    }
    return $Text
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
# account, with no restart, no access to worker.json and folders of its own. Of the proxy
# it gets what the browser gets.
function ConvertTo-CheckDefinition([Xml.XmlDocument]$Definition, [string]$Release, [string]$Temp, [hashtable]$Setting = (New-ProxySetting)) {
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
    foreach ($value in @('-I', '-S', '-B', '-X', 'utf8', (Join-Path $Release 'workers\windows\check.py'), '--all')) {
        $element = $checkDefinition.CreateElement('argument')
        $element.InnerText = $value
        [void]$root.AppendChild($element)
    }
    $environment = @{
        PLAYWRIGHT_BROWSERS_PATH = (Join-Path $Release 'browsers')
        TEMP                     = $Temp
        TMP                      = $Temp
    } + (Get-ProxyEnvironment $Setting -BrowserOnly)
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
    Move-IntoPlace $new $path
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
    Grant-Folder (Get-SecretsFolder) $sid 'RX'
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

# Not forced: Windows refuses while anything has a key of the hive open. That refusal
# alone is an UnauthorizedAccessException.
function Dismount-Hive([string]$Key) {
    $ErrorActionPreference = 'Continue'
    # The text of a stderr line is its TargetObject; a blank line has none.
    $said = @(& reg.exe unload "HKU\$Key" 2>&1 |
            ForEach-Object { if ($_ -is [Management.Automation.ErrorRecord]) { "$($_.TargetObject)" } else { "$_" } } |
            Where-Object { $_.Trim() }) -join ' '
    if ($LASTEXITCODE -ne 0) {
        throw (New-Object UnauthorizedAccessException "reg unload HKU\$Key exited ${LASTEXITCODE}: $said")
    }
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
                Write-Host "  running as the account: $($process.ProcessId) $($process.Name) $(Hide-ProxyValue $process.CommandLine)"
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
# refuse the unload too (180 of 180 tries in CI): that alone is a warning, and not
# tried again. Any other error is.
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
    $refused = $false
    for ($try = 1; $try -le $Tries; $try++) {
        try {
            foreach ($hive in @(Get-LoadedHives $sid)) {
                Write-Host "unloading HKU\$hive, left mounted after $Name"
                try {
                    Dismount-Hive $hive
                } catch [UnauthorizedAccessException] {
                    Write-Host "  refused: $($_.Exception.Message)"
                    # Unless Windows let go of it meanwhile.
                    if (@(Get-LoadedHives $sid) -contains $hive) { $refused = $true; break }
                }
            }
            if ($refused) { break }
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

# Whether a release's check.py has --all, which tries the firewall rules too.
function Test-BlockCheck([string]$Id) {
    return (Read-Shared (Join-Path (Get-ReleasePath $Id) 'workers\windows\check.py')).Contains('"--all"')
}

# Whether a release's check.py can look at the secrets folder.
function Test-SecretsCheck([string]$Id) {
    return (Read-Shared (Join-Path (Get-ReleasePath $Id) 'workers\windows\check.py')).Contains('"--secrets"')
}

# Whether check.py --all printed that all passed, last, and no failure anywhere. Output
# that was cut off did not pass.
function Test-CheckOutput([string]$Said) {
    $lines = @($Said -split '\r?\n' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    return $lines.Count -gt 0 -and $lines[-1] -ceq $AllChecksPassed -and @($lines -like 'FAILED:*').Count -eq 0
}

# check.py --all under a service account of its own, as the worker will run: the
# sandbox, and the firewall rules.
function Invoke-CheckService([string]$Id, [hashtable]$Setting) {
    $release = Get-ReleasePath $Id
    $folder = Join-Path $InstallRoot 'check-service'
    $temp = Join-Path $DataRoot 'check-temp'
    $executable = Join-Path $folder "$CheckName.exe"
    Remove-CheckService
    Assert-SafeFolders
    $definition = New-Definition (Get-ReleasePython $Id) $release $DataRoot @{}
    $checkDefinition = ConvertTo-CheckDefinition $definition $release $temp $Setting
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
        # Two checks, each at most 60 s and 20 s more to close its browser.
        Wait-Until 240 'the check ending' { (Get-ServiceState $CheckName) -eq 'Stopped' }
        $said = Read-Shared (Join-Path $temp "$CheckName.out.log")
        Write-Host (Hide-ProxyValue $said)
    } finally {
        $passed = Test-CheckOutput $said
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
            (Hide-ProxyValue (Read-Shared $log)) -split "`n" | Select-Object -Last 40 | Out-Host
        }
    }
    $ErrorActionPreference = 'Continue'
    & sc.exe queryex $CheckName | Out-Host
}

# The rules first: the check needs them. The current release's too, before anything
# stops it: if this run is killed after that, Windows starts that one at the next boot,
# and a release of an installer that made no rules has none. Without a service (an
# uninstall that stopped half way) nothing starts it, except this run going back to it,
# which makes its rules first or does not start it.
# Then the config as administrator (the check service cannot read it), and the service.
function Test-Release([string]$Id, [hashtable]$Setting) {
    $config = Join-Path $DataRoot 'config\worker.json'
    try {
        $registered = Get-RegisteredRelease
        $release = $Id
        try {
            Protect-Release $Id
            # Without its folder nothing can start from it, and this run may be the repair.
            if ($registered -and $registered -ne $Id -and (Test-Path -LiteralPath (Get-ReleasePath $registered))) {
                $release = $registered
                Protect-Release $registered -Present
            }
        } catch {
            $way = if ($release -eq $registered -and $_.Exception.Message -like 'incomplete release*') { $WayOut }
            throw "$($_.Exception.Message)$way"
        }
        Assert-That (Test-BlockCheck $Id) 'it is from before the check of the firewall rules. Update: run install.ps1 from the newest checkout'
        if (Test-Path -LiteralPath $config) {
            Invoke-Native (Get-ReleasePython $Id) @('-I', '-S', '-B', '-X', 'utf8',
                (Join-Path (Get-ReleasePath $Id) 'workers\windows\check.py'), '--config', $config)
        }
        $secrets = Get-SecretsFolder
        if ((Test-Path -LiteralPath (Join-Path $secrets 'secrets.json')) -and (Test-SecretsCheck $Id)) {
            Invoke-Native (Get-ReleasePython $Id) @('-I', '-S', '-B', '-X', 'utf8',
                (Join-Path (Get-ReleasePath $Id) 'workers\windows\check.py'), '--secrets', $secrets)
        }
        Invoke-CheckService $Id $Setting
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

# The release that a worker runs from now, if it has run long enough.
function Get-SettledRelease {
    $releases = [regex]::Escape((Join-Path $InstallRoot 'releases'))
    foreach ($process in @(Get-ProcessesUnder (Join-Path $InstallRoot 'python'))) {
        if ($process.CommandLine -match "$releases\\([^\\`"]+)\\workers\\windows\\launch\.py" -and
            ((Get-Date) - $process.CreationDate).TotalSeconds -ge $SettleSeconds) { $Matches[1] }
    }
}

# It counts as proven: it may have been installed while the service was off, and
# started by hand later.
function Set-RunningReleaseProven {
    foreach ($id in @(Get-SettledRelease)) {
        Set-Proven $id
        Remove-Marker 'restart-owed.txt'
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
# The only place that names a release for the service to run, so its rules come first:
# a release that is gone back to was not checked in this run.
# With $Replaced, the proxy setting is a new one that takes the place of that: it is
# stored here, and nowhere earlier.
function Set-Definition([string]$Id, [string]$PreviousId, [hashtable]$Setting, [hashtable]$Replaced) {
    Protect-Release $Id
    Stop-WorkerService
    Clear-ServiceFiles
    New-Item -ItemType Directory -Force (Join-Path $InstallRoot 'service') | Out-Null
    $definition = New-Definition (Get-ReleasePython $Id) (Get-ReleasePath $Id) $DataRoot (Get-WorkerEnvironment $Setting)
    Set-PreviousRelease $PreviousId
    if ($Replaced) { Save-ProxyFile $Setting $Replaced }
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
    (Hide-ProxyValue (Read-Shared $log)) -split "`n" | Select-Object -Last 30 | Out-Host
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
# if it does not, or the switch fails part way, put the last good one back, and with it
# the proxy setting from before.
function Set-Release([string]$Id, [hashtable]$Settings = (Get-ProxyPlan)) {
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

    # Before anything is touched: a failure must not end in a go-back, which would stop
    # a worker that runs. What an earlier run left owed stays so.
    try { Protect-Release $Id } catch {
        throw "the firewall rules of release $Id could not be made, and nothing was switched: $($_.Exception.Message). $(Get-Standing) Run this again."
    }

    if ($first) { Write-Utf8 $marker '' }
    if ($running) { Write-Utf8 $owed '' }
    $configured = Test-Path -LiteralPath (Join-Path $DataRoot 'config\worker.json')
    $changed = -not (Test-SameProxy $Settings.Now $Settings.Before)
    $threw = $false
    $what = ''
    try {
        Set-Definition $Id $plan.Previous $Settings.Now $Settings.Before
        if (-not $configured) {
            # No worker has run with the setting from before: nothing to go back to later.
            if ($first) { Save-ProxyFile $Settings.Now }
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
        try { Complete-Switch $Id; Save-ProxyFile $Settings.Now } catch {
            throw "release $Id started, but that could not be recorded: $($_.Exception.Message). $(Get-Standing) Run install.ps1 again."
        }
        # The update is done: what cannot be removed is left over, not a failure of it.
        # The rules last: a release whose folder could not be removed keeps them.
        Invoke-Cleanup @({ Remove-OldReleases $Id (Get-PreviousRelease) }, { Remove-OrphanFirewallRules })
        return
    }

    $stayed = $false
    try {
        if (-not $threw) { Invoke-Cleanup @({ Show-WorkerLog }) }
        # First of all, and whatever fails after it: the next run must not take the setting
        # that failed for the good one. If this fails, the file still names both.
        if ($changed) { Invoke-Cleanup @({ Save-ProxyFile $Settings.Before }) }
        $back = $plan.Back
        # The same release again, with the proxy setting from before, or stopped by a
        # switch that threw: set it up once more.
        if (-not $back -and ($changed -or ($threw -and $Id -eq $old))) { $back = $Id }
        if (-not $back) {
            if ($Id -eq $old) { throw "$what. It was the current release already, so nothing was switched. $(Get-Standing) To go back to the one before: install.ps1 -Rollback" }
            $retries = if ($threw) { '' } else { ' Windows tries this one again a few times.' }
            throw "$what. There is no earlier release to go back to. $(Get-Standing)$retries"
        }

        $with = if ($changed) { ', with the proxy setting from before' } else { '' }
        Write-Host "$what. Going back to release $back$with."
        $keep = if ($previous -ne $back) { $previous } else { '' }
        # Where no worker has run yet, nobody asked for one with the setting from before. One
        # that ran, or is owed a restart, comes back, also if the first install is still
        # marked as not started: it may have been started by hand.
        $start = $plan.Run -and $configured -and -not ($first -and $changed -and -not $wanted)
        try {
            Set-Definition $back $keep $(if ($changed) { $Settings.Before } else { $Settings.Now })
            if (-not (Test-BlockCheck $back)) {
                [void]$Warnings.Add("release $back is from before the check of the firewall rules. It has its rules, but they were not tried; its job pages may follow Windows' own proxy settings and ignore the browser proxy, and machine-wide variables (PLAYWRIGHT_NODEJS_PATH) can have it start a program that no rule names. Install a newer release.")
            }
            if ($start) {
                if ($first) { Set-StartMode $ServiceName 'Auto' }
                $stayed = Test-StaysRunning
            }
        } catch {
            throw "$what. Going back to release $back failed too: $($_.Exception.Message). $(Get-Standing)"
        }
        if (-not $start) { throw "$what. Went back: release $back is set up again$with, and left stopped. $(Get-Standing)" }
        if (-not $stayed) { throw "$what. Went back to release $back$with, but it did not stay running either. $(Get-Standing)" }
        try {
            Complete-Switch $back
            if ($changed) { Save-ProxyFile $Settings.Before }  # if that failed above
        } catch {
            throw "$what. Went back to release $back, but that could not be recorded: $($_.Exception.Message). $(Get-Standing)"
        }
        throw "$what. Went back: release $back is running again$with."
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

function Install-Worker([hashtable]$Asked) {
    $uv = Get-Uv
    Initialize-DataFolders
    New-Item -ItemType Directory -Force $InstallRoot | Out-Null
    Protect-ConfigFile
    Initialize-SecretsFolder
    # Before the long build.
    $settings = Get-ProxyPlan $Asked
    Assert-NoOtherProxy $settings.Now
    Show-ProxyUse $settings.Now $(if ($Asked) { 'given with -Proxy' } else { "stored in $(Get-ProxyFile)" })
    Assert-FirewallUsable
    $id = New-Release $uv
    Test-Release $id $settings.Now
    Set-Release $id $settings
    Write-Host "installed: release $id"
}

function Test-Worker {
    $current = Get-CurrentRelease
    Assert-That ([bool]$current) 'nothing is installed'
    Assert-FirewallUsable
    Initialize-DataFolders
    Protect-ConfigFile
    Initialize-SecretsFolder
    # With what the worker has, which is not the stored one after a run that was cut off.
    $applied = Get-AppliedProxy
    Assert-NoOtherProxy $applied -WarnOnly
    Show-ProxyUse $applied 'of the service'
    Test-Release $current $applied
    $stored = Read-ProxyFile
    if (-not $stored) { $stored = @{ Now = New-ProxySetting; Before = New-ProxySetting } }
    Assert-That (Test-SameProxy $applied $stored.Now) "release $current passes its check, but the service has not the proxy setting in $(Get-ProxyFile): a run was cut off, or one of the two was edited. Run install.ps1 again: it gives the service the stored one"
    # All that -Check writes of the setting, which stays the same: that it has worked, so
    # that a later update that fails does not put back an older one.
    if (Test-ProxyProven $stored $applied) { Save-ProxyFile $stored.Now }
    Write-Host "ok: release $current passes its check"
}

function Restore-Worker {
    $previous = Get-PreviousRelease
    # The same as the current one after a switch that was cut off before it named
    # the new release.
    Assert-That ([bool]$previous -and $previous -ne (Get-CurrentRelease)) 'there is no earlier release to go back to'
    Assert-FirewallUsable
    Assert-That (Test-BlockCheck $previous) "release $previous is from before the check of the firewall rules, so it cannot be shown to keep job pages off cloud metadata services. Nothing was changed. Install a newer release instead."
    Initialize-DataFolders
    Protect-ConfigFile
    Initialize-SecretsFolder
    $settings = Get-ProxyPlan
    Assert-NoOtherProxy $settings.Now
    Show-ProxyUse $settings.Now "stored in $(Get-ProxyFile)"
    Test-Release $previous $settings.Now
    Set-Release $previous $settings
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
        foreach ($folder in @('', 'config', 'logs', 'secrets')) {
            $path = Join-Path $DataRoot $folder
            if (Test-Path -LiteralPath $path) { Remove-Access $path $sid }
        }
    }
    Remove-Tree (Join-Path $DataRoot 'check-temp')
    Remove-Tree (Join-Path $DataRoot 'temp')
    Remove-Tree $InstallRoot
    # Last, and found by name: also after a run that removed the folders and not these.
    Invoke-Cleanup @({ Remove-OrphanFirewallRules })
    $proxyKept = if (Test-Path -LiteralPath (Get-ProxyFile)) { ", the proxy setting in $(Get-ProxyFile), which the next install uses" }
    Write-Host "removed. Kept: $DataRoot\config (it holds the credential), $(Get-SecretsFolder) (the secrets of jobs) and $DataRoot\logs$proxyKept"
}

# Returns the exit code. $Options holds the proxy options, as they were given.
function Invoke-Installer([string]$Action, [Collections.IDictionary]$Options = @{}) {
    try {
        $asked = Get-AskedProxy $Action $Options
        Assert-That ($env:PROCESSOR_ARCHITECTURE -eq 'AMD64') 'only 64-bit Windows (x86_64) is supported, from a 64-bit PowerShell'
        Assert-That (Test-Elevated) 'run it from an elevated PowerShell'
        $lock = Lock-Installer
        Assert-That ([bool]$lock) "another $InstallerName is running"
        try {
            $Leftovers.Clear()
            $Warnings.Clear()
            try {
                switch ($Action) {
                    'Install' { Install-Worker $asked | Out-Host }
                    'Check' { Test-Worker | Out-Host }
                    'Rollback' { Restore-Worker | Out-Host }
                    'Uninstall' { Uninstall-Worker | Out-Host }
                    default { throw "unknown action: $Action" }
                }
            } finally {
                foreach ($warning in $Warnings) { Write-Host "WARNING: $warning" }
            }
            if ($Leftovers.Count -gt 0) {
                Write-Host "ERROR: left behind: $($Leftovers -join '; '). Run $InstallerName again (-Uninstall for an uninstall), after a restart of Windows if it happens again."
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
        } elseif ($value -is [array]) {
            $arguments += @("-$name", ($value -join ','))  # "-File" gives no arrays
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
    exit (Invoke-Installer $action $PSBoundParameters)
}
