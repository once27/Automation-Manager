# CI only: put the headed Windows worker on a throwaway machine with install_headed.ps1,
# run a headed job, update it, roll it back and remove it. It registers scheduled tasks,
# writes under Program Files and ProgramData and ends processes, so it refuses to run on
# a machine that already has a headed install.
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File workers\windows\check_headed.ps1
#
# It needs what check_native.ps1 needs, and a desktop: the session it runs in must be
# signed in, shown and unlocked. Without one it fails, and says what it found.
#
# The runner's one account is an administrator, which the installer refuses. That is
# checked, and then switched off with a variable that no option can reach. So a standard
# account is not shown here, nor a sign-in, sign-out, lock or restart, nor Windows 11.
#
# Dot-sourcing it defines the functions and runs nothing.

# The helpers, the stand-in server and proxy, and then the installer, which comes last:
# its functions take the place of install.ps1's.
. (Join-Path $PSScriptRoot 'check_native.ps1')
. (Join-Path $PSScriptRoot 'install_headed.ps1')

$HeadedConfigModes = @('headless', 'headed')

function Get-SessionProcesses { Get-ProcessesUnder $InstallRoot | Where-Object { $_.CommandLine -like '*\session.py*' } }

# One worker of this release, in this session, as this user, with its task as recorded.
function Assert-HeadedWorker([string]$Release) {
    Assert-That ((Get-CurrentRelease) -eq $Release) "the recorded release is $(Get-CurrentRelease), not $Release"
    $record = Read-Record
    Assert-That $record.Settled 'the record still says that the release is unproven'
    Assert-That (Test-StateRegistered $record.State) 'the task does not start what is recorded'
    $workers = @(Get-WorkerProcesses (Get-ReleasePython $Release))
    Assert-That ($workers.Count -eq 1) "there are $($workers.Count) workers, not one"
    Assert-That ($workers[0].CommandLine -like "*releases\$Release\workers\windows\launch.py*") "the worker runs from another release: $($workers[0].CommandLine)"
    Assert-That (@(Get-SessionProcesses).Count -eq 1) 'there is not exactly one session.py'
    $process = Get-Process -Id $workers[0].ProcessId
    Assert-That ($process.SessionId -eq (Get-Process -Id $PID).SessionId) 'the worker is in another session'
    Assert-That ("$($process.PriorityClass)" -eq 'Normal') "the worker runs at the priority $($process.PriorityClass)"
    $token = Get-ProcessToken $workers[0].ProcessId
    Assert-That ($token.User -eq $HeadedSid) "the worker runs as $($token.User)"
}

# The user reads the config and writes only in "logs" and "temp"; no one else has access.
function Assert-HeadedAccess {
    $write = [Security.AccessControl.FileSystemRights]'WriteData, AppendData, Delete, ChangePermissions, TakeOwnership'
    foreach ($relative in @('', 'config', 'config\worker.json', 'logs', 'temp', 'secrets', 'secrets\secrets.json')) {
        $path = if ($relative) { Join-Path $DataRoot $relative } else { $DataRoot }
        $rules = @(Get-AccessRules $path)
        $others = @($rules | Where-Object { @($ServiceSids + $HeadedSid) -notcontains $_.IdentityReference.Value })
        Assert-That ($others.Count -eq 0) "$path is open to $(@($others | ForEach-Object { $_.IdentityReference.Value }) -join ', ')"
        $writes = @($rules | Where-Object { $_.IdentityReference.Value -eq $HeadedSid -and ($_.FileSystemRights -band $write) }).Count -gt 0
        Assert-That ($writes -eq (@('logs', 'temp') -contains $relative)) "whether the worker can write in '$relative' is $writes"
    }
}

function Assert-NothingRuns([string]$When) {
    Wait-Until 30 "$When, every process of the install ending" { @(Get-ProcessesUnder $InstallRoot).Count -eq 0 }
}

function Invoke-HeadedChecks([string]$Work, [hashtable]$Api) {
    $config = Join-Path $DataRoot 'config\worker.json'
    $ready = Join-Path $DataRoot 'temp\worker.ready'
    $offering = 'registered * modes=*headed*'
    $script:HeadedOptions = @{ User = "$env:USERDOMAIN\$env:USERNAME" }
    $script:ExtraEnvironment = @{ SSL_CERT_FILE = (Join-Path $DataRoot 'config\cert.pem') }
    # Each start is watched for this long. A worker that cannot start says so at once.
    $script:SettleSeconds = 5

    Write-Host '== an administrator is refused, and nothing is touched'
    Step-Installer 'Install' 1 'is an administrator', 'There is no option'
    Assert-That (-not (Test-Path -LiteralPath $InstallRoot) -and -not (Test-Path -LiteralPath $DataRoot)) 'a refused install left a folder'
    $script:AllowAdministrator = $true

    Write-Host '== install without a worker.json: built and checked, no task'
    Step-Installer 'Install' 0 'there is no worker.json', 'ok: desktop:', 'ok: headed Chromium opens, sandboxed (renderer 0x0)', 'ok: link-local IPv4 (169.254.169.254) is blocked', $AllChecksPassed
    foreach ($name in @($ServiceName, $CheckName)) { Assert-That (-not (Get-WorkerTask $name)) "the task $name is there" }

    Write-Host '== with the config: a worker on this desktop that offers headed jobs'
    Copy-Item -LiteralPath (Join-Path $Work 'cert.pem') -Destination (Join-Path $DataRoot 'config\cert.pem')
    $made = Join-Path $Work 'worker.json'
    Write-WorkerConfig $made "wss://127.0.0.1:$($Api.Port)/api/v1/workers/connect" $Credential
    $settings = ConvertFrom-Json (Read-Shared $made)
    $settings.capabilities.execution_modes = $HeadedConfigModes
    Write-Utf8 $made (ConvertTo-Json $settings -Depth 4)
    Copy-Item -LiteralPath $made -Destination $config
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Step-Installer 'Install'
    Wait-FakeApiEvent $Api $from $offering 60
    $first = Get-CurrentRelease
    Assert-HeadedWorker $first
    Assert-HeadedAccess
    Assert-Rules

    Write-Host '== -Check, beside the running worker, puts a firewall rule back'
    $worker = Get-ReadyPid $ready
    Remove-NetFirewallRule -Name @(Get-RulesOfGroup (Get-RuleGroup $first))[0].Name -ErrorAction Stop
    Step-Installer 'Check' 0 "firewall rule of release $first made:"
    Assert-That ((Get-ReadyPid $ready) -eq $worker) '-Check restarted the worker'
    Assert-That (-not (Get-WorkerTask $CheckName)) 'the check task was left'
    Assert-Rules

    Write-Host '== a killed worker is started again'
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Stop-Process -Id $worker -Force
    Wait-Until 90 'a new worker after the kill' { @(0, $worker) -notcontains (Get-ReadyPid $ready) }
    Wait-FakeApiEvent $Api $from $offering 60
    Assert-HeadedWorker $first

    # The same release, so that nothing is built while the job waits for its page.
    Write-Host '== another setting, during a headed job: the job is reported, and the proxy is used'
    $proxy = Start-StandInProxy $Work '--tunnel'
    $Api.Proxies += $proxy
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Send-Command $Api 'headed'
    Wait-FakeApiEvent $Api $from 'holding' 60
    $heardFrom = @(Get-FakeApiEvents $proxy.Log).Count
    Step-Installer 'Install' 0 @('must itself block cloud metadata') @{ Proxy = "http://127.0.0.1:$($proxy.Port)" }
    Wait-FakeApiEvent $Api $from 'failed error_code=WORKER_SHUTDOWN' 10
    Wait-FakeApiEvent $Api $from $offering 60
    Assert-HeadedWorker $first
    Assert-ProxyUsed $Api $proxy $heardFrom 'http://installed.invalid/'

    Write-Host '== a worker told to shut down exits 0 and stays stopped'
    Send-Command $Api 'shutdown'
    # session.py leaves only when it will not start another.
    Assert-NothingRuns 'after the shutdown'
    # Windows records the result a moment after the process has ended.
    Wait-Until 30 'the task ending' { $TaskNotEnded -notcontains (Get-TaskResult $ServiceName) }
    Assert-That ((Get-TaskResult $ServiceName) -eq 0) "the task ended with $(Get-TaskResult $ServiceName)"

    Write-Host '== update, which starts it again'
    New-Source (Join-Path $Work 'newer') 'workers\windows\launch.py' '' "`n# newer`n"
    $script:SourceRoot = Join-Path $Work 'newer'
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Step-Installer 'Install'
    $script:SourceRoot = Join-Path $Work 'no-such-checkout'  # nothing after this builds
    Wait-FakeApiEvent $Api $from $offering 60
    $newer = Get-CurrentRelease
    Assert-That ($newer -ne $first -and (Get-PreviousRelease) -eq $first) 'the update did not keep the release before'
    Assert-HeadedWorker $newer
    Assert-HeadedAccess
    Assert-Rules

    Write-Host '== a release that does not stay up is switched back, with its rules'
    $launcher = Join-Path (Get-ReleasePath $first) 'workers\windows\launch.py'
    $text = [IO.File]::ReadAllText($launcher)
    Write-Utf8 $launcher $text.Replace('raise SystemExit(main(sys.argv[1:]))', 'raise SystemExit(1)')
    # The release to go back to loses its rules just before that, as in check_native.ps1.
    $showLogAsBefore = ${function:Show-WorkerLog}
    $releaseToStrip = $newer
    function Show-WorkerLog {
        & $showLogAsBefore
        Remove-BrowserFleetFirewallRules $releaseToStrip
        Assert-That (@(Get-RulesOfGroup (Get-RuleGroup $releaseToStrip)).Count -eq 0) "the rules of $releaseToStrip are still there"
        Write-Host "took away the rules of $releaseToStrip"
    }
    $from = @(Get-FakeApiEvents $Api.Events).Count
    Step-Installer 'Rollback' 1 "release $first did not stay running", "took away the rules of $newer", "firewall rule of release $newer made:", 'Went back'
    Remove-Item -LiteralPath function:Show-WorkerLog
    Wait-FakeApiEvent $Api $from $offering 60
    Assert-HeadedWorker $newer
    Assert-Rules
    Write-Utf8 $launcher $text

    Write-Host '== rollback, which keeps the proxy'
    $from = @(Get-FakeApiEvents $Api.Events).Count
    $heardFrom = @(Get-FakeApiEvents $proxy.Log).Count
    Step-Installer 'Rollback'
    Wait-FakeApiEvent $Api $from $offering 60
    Assert-HeadedWorker $first
    Assert-That ((Get-PreviousRelease) -eq $newer) 'the release rolled away from was not kept'
    Assert-ProxyUsed $Api $proxy $heardFrom 'http://rolled-back.invalid/'

    Write-Host '== no log or record holds a credential, and no log the proxy'
    foreach ($file in @(Get-ChildItem -Path (Join-Path $DataRoot 'logs') -File) + @(Get-Item (Get-RecordPath))) {
        $text = Read-Shared $file.FullName
        Assert-That (-not $text.Contains($Credential)) "a credential is in $($file.FullName)"
        if ($file.FullName -eq (Get-RecordPath)) { continue }
        foreach ($value in $ProxyValues) { Assert-That (-not $text.Contains($value)) "a proxy setting is in $($file.FullName)" }
    }

    Write-Host '== uninstall keeps the config, the proxy setting and the logs'
    $kept = (Get-FileHash -LiteralPath $config).Hash
    Step-Installer 'Uninstall' 0 'which the next install uses'
    foreach ($name in @($ServiceName, $CheckName)) { Assert-That (-not (Get-WorkerTask $name)) "the task $name is left" }
    Assert-NothingRuns 'after the uninstall'
    Assert-That (-not (Test-Path -LiteralPath $InstallRoot)) 'the install folder is left'
    Assert-That (-not (Test-Path -LiteralPath (Join-Path $DataRoot 'temp'))) 'the temp folder is left'
    Assert-That ((Get-FileHash -LiteralPath $config).Hash -eq $kept) 'the config changed'
    Assert-That (Test-Path -LiteralPath (Join-Path $DataRoot "logs\$ServiceName.log")) 'the log is gone'
    Assert-That (@(Get-AccessRules $config | Where-Object { $ServiceSids -notcontains $_.IdentityReference.Value }).Count -eq 0) 'the user can still read the config'
    Assert-That (@(Get-InstallRules).Count -eq 0) 'firewall rules are left'
    Step-Installer 'Uninstall'  # nothing left to do, and no error
}

function Show-HeadedDiagnostics([hashtable]$Api) {
    $ErrorActionPreference = 'Continue'
    $files = @(Get-ChildItem -Path "$DataRoot\logs", "$DataRoot\check-temp" -File -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
    if ($Api) { $files += @($Api.Events) + @($Api.Proxies | ForEach-Object { $_.Log }) }
    foreach ($file in @($files) + (Get-RecordPath)) {
        Write-Host "---- $file"
        (Read-Shared $file) -split "`n" | Select-Object -Last 80 | Out-Host
    }
    foreach ($name in @($ServiceName, $CheckName)) {
        Write-Host "---- the task $name"
        Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue | ForEach-Object {
            Export-ScheduledTask -TaskName $name | Out-Host
            Get-ScheduledTaskInfo -TaskName $name | Out-Host
        }
    }
    Write-Host '---- processes'
    Get-ProcessesUnder $InstallRoot | ForEach-Object { "$($_.ProcessId) session $($_.SessionId) $($_.CommandLine)" } | Out-Host
}

function Invoke-HeadedMain {
    if ($env:CI -ne 'true') {
        Write-Host 'FAILED: for CI only: it installs and removes the headed worker on this machine'
        return 1
    }
    $found = @(Get-InstallFound $InstallRoot $DataRoot @())
    foreach ($name in @($ServiceName, $CheckName)) { if (Get-WorkerTask $name) { $found += "the task $name exists" } }
    if ($found.Count -gt 0) {
        Write-Host "FAILED: something is already installed here: $($found -join '; ')"
        return 1
    }
    if (-not (Test-Elevated)) {
        Write-Host 'FAILED: run it from an elevated PowerShell'
        return 1
    }
    Read-Sessions | ForEach-Object { Write-Host "session (id|state, 0 is shown|lock, 1 is unlocked|user): $_" }
    $problem = Get-SessionProblem ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value)
    if ($problem) {
        Write-Host "FAILED: this machine has no desktop for a headed worker: $env:USERNAME, but $problem"
        return 1
    }

    # From here on, everything removed at the end is something this run made.
    $work = Join-Path $env:TEMP "browserfleet-headed-$([guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory $work | Out-Null
    $api = $null
    $status = 1
    try {
        $tls = New-Certificate $work
        $api = Start-FakeApi $work $tls
        Invoke-HeadedChecks $work $api | Out-Host
        Write-Host 'ok: the headed Windows installer passed'
        $status = 0
    } catch {
        Write-Host "FAILED: $($_.Exception.Message)"
        Write-Host $_.ScriptStackTrace
        try { Show-HeadedDiagnostics $api | Out-Host } catch { Write-Host "no diagnostics: $_" }
    } finally {
        try { [void](Invoke-Installer 'Uninstall') } catch { Write-Host "cleanup: $_" }
        foreach ($name in @($CheckName, $ServiceName)) {
            try { Remove-Task $name } catch { Write-Host "cleanup: the task ${name}: $_" }
        }
        if ($api) {
            foreach ($helper in @($api) + $api.Proxies) { Stop-Tree $helper.Process.Id }
        }
        foreach ($process in @(Get-ProcessesUnder $InstallRoot)) {
            Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
        }
        foreach ($folder in @($InstallRoot, $DataRoot, $work)) {
            try { Remove-Tree $folder } catch { Write-Host "cleanup: $folder could not be removed: $_" }
        }
        try { Remove-OrphanFirewallRules } catch { Write-Host "cleanup: firewall rules could not be removed: $_" }
    }
    return $status
}

if ($MyInvocation.InvocationName -ne '.') { exit (Invoke-HeadedMain) }
