# Install, update, check, roll back or remove the BrowserFleet worker for headed jobs:
# browser windows on the desktop of a signed-in Windows user (64-bit Windows). It runs as
# that user, from a scheduled task at sign-in, beside the headless service of install.ps1
# or without it. Run in an elevated Windows PowerShell 5.1, from a checkout of the wanted
# commit, while that user is signed in, with the desktop shown and unlocked:
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File workers\windows\install_headed.ps1 -User <account>
#   ...\install_headed.ps1              update; the account stays
#   ...\install_headed.ps1 -Check       check the installed release; opens a browser window
#   ...\install_headed.ps1 -Rollback    back to the release before
#   ...\install_headed.ps1 -Uninstall   remove; keeps the config, the proxy setting and the logs
#
# -Proxy, -NoProxy, -ClearProxy and -UvPath are those of install.ps1, and so is what
# happens in PowerShell 7.
#
# The account must not be an administrator, and there is no option to go on with one: the
# browsers have its rights. No password is asked for, and automatic sign-in is not set up.
#
# A new release is built beside the running one, gets its firewall rules, and is checked
# by the user, in that session. Only then does the task name it. If it does not stay
# running, the release and the proxy setting from before are put back. A task that the
# operator has disabled stays disabled. Drain the worker first: an update stops it.
#
# The user can write in "logs", "temp" and "check-temp", and unlike the service's account
# has programs running while this script works there. So nothing in those folders is
# deleted, read or given other permissions by its path alone: see $DataFileOperations. All
# that this script writes is outside them. Dot-sourcing this defines the functions and runs
# nothing.

[CmdletBinding(PositionalBinding = $false)]
param(
    [switch]$Check,
    [switch]$Rollback,
    [switch]$Uninstall,
    [string]$User,
    [string]$UvPath,
    [string]$Proxy,
    [string[]]$NoProxy,
    [switch]$ClearProxy
)

# First: install.ps1 has parameters of the same names, which empties these variables, and
# automatic ones of its own.
$HeadedOptions = @{}
foreach ($name in @($PSBoundParameters.Keys)) { $HeadedOptions[$name] = $PSBoundParameters[$name] }
$HeadedScript = $PSCommandPath
$HeadedRunsNow = $MyInvocation.InvocationName -ne '.'

. (Join-Path $PSScriptRoot 'install.ps1')

$UvPath = $HeadedOptions['UvPath']
$InstallerName = 'install_headed.ps1'
$InstallerLock = 'Global\BrowserFleetHeadedInstall'
$InstallRoot = Join-Path $env:ProgramFiles 'BrowserFleetHeaded'
$DataRoot = Join-Path $env:ProgramData 'BrowserFleetHeaded'
# Two scheduled tasks, where install.ps1 has two services.
$ServiceName = 'browserfleet-headed-worker'
$CheckName = 'browserfleet-headed-check'
# The whole browser: the headless shell cannot open a window.
$BrowserArguments = @('chromium')
$ReleaseFiles = @($ReleaseFiles | Where-Object { $_ -notlike '*.xml' }) + 'workers\windows\session.py'
$WayOut = ". The scheduled task $ServiceName can still start that release. Remove it and install again: $InstallerName -Uninstall (it keeps the config and the logs), then $InstallerName -User <account>"
# Only a script that dot-sources this one can change it: CI's one account is an administrator.
$AllowAdministrator = $false
# The SID of the account that the worker runs as. Set at the start of each action.
$HeadedSid = ''
# The worker's two checks before it is ready, headless and headed, may take 60 s each, and
# 20 s more to close a browser.
$ReadySeconds = 180
# Get-ScheduledTaskInfo's LastTaskResult while a task has no exit code yet: running, not
# yet run, queued.
$TaskNotStarted = 267011
$TaskNotEnded = @(267009, 267011, 267045)

# ---- what is in the data folder

# The worker's user can write in "logs", "temp" and "check-temp", and programs of that user
# run meanwhile. One of them can put a junction in the place of a folder between a look at
# a path and its use, so a path there says nothing about what it leads to. Here a file is
# opened first, never through a link at its end; then Windows is asked where the opened
# file is, and what is deleted, read or given permissions is that opened file. C# 5.
$DataFileOperations = @'
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Text;
using Microsoft.Win32.SafeHandles;

public static class BrowserFleetDataFiles
{
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern SafeFileHandle CreateFileW(string path, uint access, uint share, IntPtr security, uint how, uint flags, IntPtr template);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern uint GetFinalPathNameByHandleW(SafeFileHandle file, StringBuilder path, uint size, uint flags);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetFileInformationByHandle(SafeFileHandle file, out Information information);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetFileInformationByHandleEx(SafeFileHandle file, int kind, IntPtr data, uint size);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetFileInformationByHandle(SafeFileHandle file, int kind, byte[] data, uint size);
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool SetKernelObjectSecurity(SafeFileHandle file, uint what, byte[] descriptor);
    [DllImport("kernel32.dll")]
    static extern IntPtr GetCurrentProcess();
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool OpenProcessToken(IntPtr process, uint access, out SafeFileHandle token);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool LookupPrivilegeValueW(string system, string name, out long id);
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool AdjustTokenPrivileges(SafeFileHandle token, bool none, ref Privilege wanted, int size, IntPtr before, IntPtr beforeSize);

    // Windows aligns its times to 4 bytes. Without the pack every field after them is wrong.
    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    struct Information
    {
        public uint Attributes; public long Created, Accessed, Written;
        public uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }
    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    struct Privilege { public int Count; public long Id; public int Attributes; }

    const uint ReadData = 1, ReadAttributes = 0x80, WriteAttributes = 0x100, DeleteAccess = 0x10000, ChangeAccess = 0x40000;
    const uint Folder = 0x10, Link = 0x400;
    const uint OpenLink = 0x00200000, BackupSemantics = 0x02000000;

    static string Raw(string path) { return path.StartsWith(@"\\") ? path : @"\\?\" + path; }

    static string RealPath(SafeFileHandle file)
    {
        StringBuilder path = new StringBuilder(32768);
        if (GetFinalPathNameByHandleW(file, path, (uint)path.Capacity, 0) == 0) throw new Win32Exception(Marshal.GetLastWin32Error());
        return path.ToString();
    }

    // Where the path must lead. The folder that "data" is in is trusted: no user can
    // replace what others made there.
    static string Expected(string data, string path)
    {
        string parent = Path.GetDirectoryName(data).TrimEnd('\\');
        using (SafeFileHandle folder = CreateFileW(Raw(parent + "\\"), ReadAttributes, 7, IntPtr.Zero, 3, BackupSemantics, IntPtr.Zero))
        {
            if (folder.IsInvalid) throw new Win32Exception(Marshal.GetLastWin32Error());
            return RealPath(folder).TrimEnd('\\') + path.Substring(parent.Length);
        }
    }

    // The file itself, or the link that is there. Nothing if there is none.
    static SafeFileHandle Open(string data, string path, uint access)
    {
        string expected = Expected(data, path);
        for (int again = 2; ; again--)
        {
            SafeFileHandle file = CreateFileW(Raw(path), access | ReadAttributes, 7, IntPtr.Zero, 3, OpenLink | BackupSemantics, IntPtr.Zero);
            if (file.IsInvalid)
            {
                int error = Marshal.GetLastWin32Error();
                if (error == 2 || error == 3) return null;
                throw new Win32Exception(error);
            }
            bool right = false;
            try { right = string.Equals(RealPath(file), expected, StringComparison.OrdinalIgnoreCase); }
            finally { if (!right) file.Dispose(); }
            if (right) return file;
            // Or it was renamed just then, as a full log is.
            if (again == 0) throw new IOException("the path leads elsewhere, through a link or junction");
        }
    }

    static Information About(SafeFileHandle file)
    {
        Information information;
        if (!GetFileInformationByHandle(file, out information)) throw new Win32Exception(Marshal.GetLastWin32Error());
        return information;
    }

    static void AddChildren(string data, string path, List<string> found)
    {
        using (SafeFileHandle file = Open(data, path, 0))
        {
            if (file == null || (About(file).Attributes & (Folder | Link)) != Folder) return;
        }
        using (SafeFileHandle folder = Open(data, path, ReadData))
        {
            if (folder == null) return;
            const int size = 65536;
            IntPtr buffer = Marshal.AllocHGlobal(size);
            try
            {
                while (GetFileInformationByHandleEx(folder, 14, buffer, size))  // FileFullDirectoryInfo
                {
                    int at = 0, next;
                    do
                    {
                        next = Marshal.ReadInt32(buffer, at);
                        string name = Marshal.PtrToStringUni(IntPtr.Add(buffer, at + 68), Marshal.ReadInt32(buffer, at + 60) / 2);
                        if (name != "." && name != "..") found.Add(path + "\\" + name);
                        at += next;
                    } while (next != 0);
                }
                int error = Marshal.GetLastWin32Error();
                if (error != 18) throw new Win32Exception(error);  // no more files
            }
            finally { Marshal.FreeHGlobal(buffer); }
        }
    }

    static void DeleteOne(string data, string path)
    {
        using (SafeFileHandle file = Open(data, path, DeleteAccess | WriteAttributes))
        {
            if (file == null) return;
            // At once, also if someone has it open, and if it is read-only.
            if (SetFileInformationByHandle(file, 21, BitConverter.GetBytes(0x13), 4)) return;
            // Windows before 1809, or another file system.
            byte[] plain = new byte[40];
            plain[32] = 0x80;
            SetFileInformationByHandle(file, 0, plain, 40);
            if (!SetFileInformationByHandle(file, 4, new byte[] { 1 }, 1)) throw new Win32Exception(Marshal.GetLastWin32Error());
        }
    }

    // An administrator's rights to restore files: a folder of that user's can refuse
    // everyone else. Does nothing in a process that does not have them.
    static void UseRestoreRights(bool on)
    {
        SafeFileHandle token;
        if (!OpenProcessToken(GetCurrentProcess(), 0x28, out token)) return;
        using (token)
        {
            foreach (string name in new string[] { "SeBackupPrivilege", "SeRestorePrivilege" })
            {
                Privilege wanted = new Privilege();
                wanted.Count = 1;
                wanted.Attributes = on ? 2 : 0;
                if (LookupPrivilegeValueW(null, name, out wanted.Id)) AdjustTokenPrivileges(token, false, ref wanted, 0, IntPtr.Zero, IntPtr.Zero);
            }
        }
    }

    // Delete a file, a link or a folder with what is in it. Returns what is left, and why.
    public static string[] Remove(string data, string path)
    {
        List<string> found = new List<string>(), left = new List<string>();
        UseRestoreRights(true);
        try
        {
            found.Add(path);
            for (int i = 0; i < found.Count; i++)
            {
                try { AddChildren(data, found[i], found); } catch (Exception error) { left.Add(found[i] + ": " + error.Message); }
            }
            for (int i = found.Count - 1; i >= 0; i--)
            {
                try { DeleteOne(data, found[i]); } catch (Exception error) { left.Add(found[i] + ": " + error.Message); }
            }
        }
        finally { UseRestoreRights(false); }
        return left.ToArray();
    }

    static void Apply(SafeFileHandle opened, string access)
    {
        RawSecurityDescriptor wanted = new RawSecurityDescriptor(access);
        byte[] descriptor = new byte[wanted.BinaryLength];
        wanted.GetBinaryForm(descriptor, 0);
        if (!SetKernelObjectSecurity(opened, 4, descriptor)) throw new Win32Exception(Marshal.GetLastWin32Error());
    }

    // The whole access list of a folder and, if given, that of the files directly in it.
    // Not icacls, which has Windows pass a folder's entries on to all that is in it: also
    // to a file elsewhere of which there is a hard link. A file that is one is left alone.
    public static void SetAccess(string data, string path, string folderAccess, string fileAccess)
    {
        UseRestoreRights(true);
        try
        {
            using (SafeFileHandle folder = Open(data, path, ChangeAccess))
            {
                if (folder == null) throw new IOException("it is not there");
                if ((About(folder).Attributes & (Folder | Link)) != Folder) throw new IOException("it is a link, a junction or a file");
                List<string> found = new List<string>();
                if (!string.IsNullOrEmpty(fileAccess)) AddChildren(data, path, found);
                foreach (string name in found)
                {
                    try
                    {
                        using (SafeFileHandle child = Open(data, name, ChangeAccess))
                        {
                            if (child == null) continue;
                            Information information = About(child);
                            if ((information.Attributes & (Folder | Link)) == 0 && information.Links == 1) Apply(child, fileAccess);
                        }
                    }
                    catch (Exception) { }  // the worker cannot write in that one file, and no more
                }
                Apply(folder, folderAccess);
            }
        }
        finally { UseRestoreRights(false); }
    }

    // Nothing if there is no such file.
    public static string Read(string data, string path)
    {
        using (SafeFileHandle file = Open(data, path, ReadData))
        {
            if (file == null) return null;
            Information information = About(file);
            if ((information.Attributes & (Folder | Link)) != 0) throw new IOException("it is a link, a junction or a folder");
            if (information.Links > 1) throw new IOException("it is a file that has another name too");
            using (FileStream stream = new FileStream(file, FileAccess.Read)) return new StreamReader(stream).ReadToEnd();
        }
    }
}
'@

function Test-InData([string]$Path) {
    return $Path -eq $DataRoot -or $Path.StartsWith("$DataRoot\", [StringComparison]::OrdinalIgnoreCase)
}

function Add-DataFileOperations {
    if (-not ('BrowserFleetDataFiles' -as [type])) { Add-Type -TypeDefinition $DataFileOperations }
}

# Every removal below the data folder, also those in functions of install.ps1. What cannot
# be removed is named and left, and what is around it is removed.
$RemoveOtherTree = ${function:Remove-Tree}
function Remove-Tree([string]$Path) {
    if (-not (Test-InData $Path)) { & $RemoveOtherTree $Path; return }
    Add-DataFileOperations
    $left = @([BrowserFleetDataFiles]::Remove($DataRoot, $Path))
    Assert-That ($left.Count -eq 0) "$Path could not be removed whole: $(@($left | Select-Object -First 3) -join '; '). If a program of the worker's user holds it, sign that user out"
}

# And every reading: what is read may be shown, or decide something.
$ReadOtherFile = ${function:Read-Shared}
function Read-Shared([string]$Path) {
    if (-not (Test-InData $Path)) { return & $ReadOtherFile $Path }
    Add-DataFileOperations
    try { return "$([BrowserFleetDataFiles]::Read($DataRoot, $Path))" } catch {
        throw "$Path was not read: $($_.Exception.GetBaseException().Message)"
    }
}

# Who has access to the data folder itself, or to one that the user may write in. $Rights
# is the user's: 'RX' to list the folder and nothing in it, 'M' to change what is in it,
# or nothing. Only "config" and "secrets", where the user writes nothing, are left to icacls.
function Set-UserAccess([string]$Folder, [string]$Rights) {
    Add-DataFileOperations
    $user = @{ RX = "(A;;0x1200a9;;;$HeadedSid)"; M = "(A;OICI;0x1301bf;;;$HeadedSid)" }[$Rights]
    $files = if ($Folder -ne $DataRoot) {
        "D:(A;ID;FA;;;BA)(A;ID;FA;;;SY)$(if ($Rights) { "(A;ID;0x1301bf;;;$HeadedSid)" })"
    }
    try {
        [BrowserFleetDataFiles]::SetAccess($DataRoot, $Folder, "D:P(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)$user", $files)
    } catch {
        throw "the access to $Folder was not changed: $($_.Exception.GetBaseException().Message)"
    }
}

function Test-ConfigFolder([string]$Folder) {
    return $Folder -eq (Join-Path $DataRoot 'config') -or $Folder -eq (Join-Path $DataRoot 'secrets')
}

$GrantOtherFolder = ${function:Grant-Folder}
function Grant-Folder([string]$Folder, [string]$Sid, [string]$Rights) {
    if (Test-ConfigFolder $Folder) { & $GrantOtherFolder $Folder $Sid $Rights } else { Set-UserAccess $Folder $Rights }
}

function Grant-Listing([string]$Folder, [string]$Sid) { Set-UserAccess $Folder 'RX' }

function Remove-Access([string]$Folder, [string]$Sid) { Set-UserAccess $Folder '' }

# The user keeps what it has, if it is one of $Allowed, so a worker can go on meanwhile.
$ResetOtherFolder = ${function:Reset-FolderAccess}
function Reset-FolderAccess([string]$Folder, [string[]]$Allowed) {
    if (Test-ConfigFolder $Folder) { & $ResetOtherFolder $Folder $Allowed; return }
    # Read by its path: it decides only what the user keeps in its own folders.
    $held = @([IO.Directory]::GetAccessControl($Folder, 'Access').GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) |
            ForEach-Object { $_.IdentityReference.Value } | Select-Object -Unique)
    $keeps = $HeadedSid -and $Allowed -contains $HeadedSid -and $held -contains $HeadedSid
    Set-UserAccess $Folder $(if (-not $keeps) { '' } elseif ($Folder -eq $DataRoot) { 'RX' } else { 'M' })
    $others = @($held | Where-Object { $Allowed -notcontains $_ })
    if ($others.Count) { Write-Host "removed access to $Folder that the installer does not give: $($others -join ', ')" }
}

# Closed to other users before anything is put in it. A new folder is made closed.
function Initialize-DataFolders {
    Assert-SafeFolders
    $allowed = @($ServiceSids) + $HeadedSid
    $closed = New-Object Security.AccessControl.DirectorySecurity
    $closed.SetSecurityDescriptorSddlForm('O:BAG:BAD:P(A;OICI;FA;;;BA)(A;OICI;FA;;;SY)')
    foreach ($name in @('', 'config', 'logs', 'temp', 'secrets')) {
        $folder = if ($name) { Join-Path $DataRoot $name } else { $DataRoot }
        if (-not (Test-Path -LiteralPath $folder)) { [void][IO.Directory]::CreateDirectory($folder, $closed) }
        Assert-SafeFolders
        if (Test-ConfigFolder $folder) {
            Invoke-Native 'icacls.exe' @($folder, '/inheritance:r', '/grant:r', '*S-1-5-32-544:(OI)(CI)F', '*S-1-5-18:(OI)(CI)F', '/q')
        }
        Reset-FolderAccess $folder $allowed
        # In a folder made by hand, another user may have put one that it can still write.
        if (-not $name) { Remove-Tree (Join-Path $DataRoot 'stop-request.txt') }
    }
}

# ---- in the place of functions of install.ps1, for what is shared with it

# The account that gets access to the data folder.
function Get-ServiceSid([string]$Name) {
    Assert-That ([bool]$HeadedSid) 'the account of the worker is not known yet'
    return $HeadedSid
}

# session.py takes the variables away that install.ps1 has to warn of.
function Get-MachineVariable([string]$Name) { return $null }

function Get-CurrentRelease {
    $record = Read-Record
    if ($record) { return $record.State.Release }
    return ''
}

function Get-PreviousRelease {
    $record = Read-Record
    if ($record -and (Get-ReleaseVersion $record.State.Previous)) { return $record.State.Previous }
    return ''
}

# The release that the next sign-in starts, or that runs now.
function Get-RegisteredRelease {
    $task = Get-WorkerTask $ServiceName
    if ($task -and @($task.Actions)[0].Arguments -match '\\releases\\([^\\"]+)\\workers\\windows\\session\.py') { return $Matches[1] }
    return ''
}

function Get-Standing {
    if (@(Get-ProcessesUnder $InstallRoot | Where-Object { $_.CommandLine -like '*launch.py*' }).Count) { return 'A worker is running.' }
    return 'No worker is running.'
}

function Show-WorkerLog {
    $log = Join-Path $DataRoot "logs\$ServiceName.log"
    (Hide-ProxyValue (Read-Shared $log)) -split "`n" | Select-Object -Last 30 | Out-Host
}

# ---- the account and its session

function ConvertTo-UserSid([string]$Name) {
    try {
        $account = New-Object Security.Principal.NTAccount($Name -replace '^\.\\', "$env:COMPUTERNAME\")
        $sid = $account.Translate([Security.Principal.SecurityIdentifier]).Value
    } catch {
        throw "there is no Windows account '$Name' here. Give it as name, .\name or DOMAIN\name"
    }
    # A local or domain account, or one of Entra ID; not a group or service of Windows' own.
    Assert-That ($sid -match '^S-1-(5-21|12-1)-') "'$Name' is not the account of a user"
    return $sid
}

function Get-AccountName([string]$Sid) {
    try {
        return (New-Object Security.Principal.SecurityIdentifier($Sid)).Translate([Security.Principal.NTAccount]).Value
    } catch { return $Sid }
}

# The members of Administrators that are named there themselves.
function Get-AdministratorSids {
    $administrators = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')
    $name = $administrators.Translate([Security.Principal.NTAccount]).Value.Split('\')[-1]
    $group = [ADSI]"WinNT://$env:COMPUTERNAME/$name,group"
    foreach ($member in @($group.psbase.Invoke('Members'))) {
        $bytes = $member.GetType().InvokeMember('objectSid', 'GetProperty', $null, $member, $null)
        (New-Object Security.Principal.SecurityIdentifier($bytes, 0)).Value
    }
}

# Before the long build. One that is an administrator through another group is found by
# check.py, which reads the groups that the account has when it runs.
function Assert-AccountAllowed {
    if ($AllowAdministrator) { return }
    $administrators = @()
    try { $administrators = @(Get-AdministratorSids) } catch {
        Write-Host "the members of Administrators cannot be read, so only the check will tell: $($_.Exception.Message)"
    }
    Assert-That ($administrators -notcontains $HeadedSid) "$(Get-AccountName $HeadedSid) is an administrator, and the browsers would have its rights. Use a standard Windows account. There is no option to go on with this one"
}

# Compiled when first used, so that dot-sourcing the script runs nothing. C# 5.
$SessionReader = @'
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Runtime.InteropServices;

public static class BrowserFleetSessions
{
    [DllImport("wtsapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool WTSEnumerateSessions(IntPtr server, int reserved, int version, out IntPtr sessions, out int count);
    [DllImport("wtsapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool WTSQuerySessionInformation(IntPtr server, int session, int kind, out IntPtr data, out int size);
    [DllImport("wtsapi32.dll")]
    static extern void WTSFreeMemory(IntPtr memory);

    [StructLayout(LayoutKind.Sequential)]
    struct Session { public int Id; public IntPtr Station; public int State; }

    static string Text(int session, int kind)
    {
        IntPtr data; int size;
        if (!WTSQuerySessionInformation(IntPtr.Zero, session, kind, out data, out size)) return "";
        try { return Marshal.PtrToStringUni(data) ?? ""; } finally { WTSFreeMemory(data); }
    }

    // WTSINFOEX: a level, 4 bytes of padding, the session, its state and its lock flag.
    static int LockFlag(int session)
    {
        IntPtr data; int size;
        if (!WTSQuerySessionInformation(IntPtr.Zero, session, 25, out data, out size)) return -1;
        try { return size >= 20 && Marshal.ReadInt32(data) == 1 ? Marshal.ReadInt32(data, 16) : -1; }
        finally { WTSFreeMemory(data); }
    }

    // One "id|state|lock flag|domain\user" for each session that has a user.
    public static string[] Read()
    {
        IntPtr sessions; int count;
        if (!WTSEnumerateSessions(IntPtr.Zero, 0, 1, out sessions, out count)) throw new Win32Exception(Marshal.GetLastWin32Error());
        List<string> found = new List<string>();
        try
        {
            for (int i = 0; i < count; i++)
            {
                IntPtr at = IntPtr.Add(sessions, i * Marshal.SizeOf(typeof(Session)));
                Session one = (Session)Marshal.PtrToStructure(at, typeof(Session));
                string user = Text(one.Id, 5);
                if (user != "") found.Add(one.Id + "|" + one.State + "|" + LockFlag(one.Id) + "|" + Text(one.Id, 7) + "\\" + user);
            }
        }
        finally { WTSFreeMemory(sessions); }
        return found.ToArray();
    }
}
'@

function Read-Sessions {
    if (-not ('BrowserFleetSessions' -as [type])) { Add-Type -TypeDefinition $SessionReader }
    return [BrowserFleetSessions]::Read()
}

# What is in the way of a window on the user's desktop, or nothing.
function Get-SessionProblem([string]$Sid) {
    $found = @(foreach ($line in @(Read-Sessions)) {
            $id, $state, $lock, $name = $line.Split('|', 4)
            try { $owner = ConvertTo-UserSid $name } catch { continue }
            if ($owner -eq $Sid) { @{ State = [int]$state; Lock = [int]$lock } }
        })
    if ($found.Count -eq 0) { return 'it is not signed in' }
    $shown = @($found | Where-Object { $_.State -eq 0 })  # WTSActive
    if ($shown.Count -eq 0) { return 'it is signed in, but its desktop is not shown: another user is, or its Remote Desktop window is closed' }
    if (@($shown | Where-Object { $_.Lock -eq 1 }).Count -eq 0) { return 'its session is locked' }  # 1 is unlocked
}

function Assert-UserPresent {
    $problem = Get-SessionProblem $HeadedSid
    Assert-That (-not $problem) "$(Get-AccountName $HeadedSid) must be signed in, with its desktop shown and unlocked, but $problem. Nothing was changed. Run this in that user's session, from a PowerShell started with 'Run as administrator'"
}

# The recorded account, or for a first install the one given. Then all that must be so
# before anything is touched.
function Initialize-HeadedUser([hashtable]$Record) {
    $sid = if ($Record) { $Record.User } else { '' }
    if ($HeadedOptions['User']) {
        $given = ConvertTo-UserSid $HeadedOptions['User']
        Assert-That (-not $sid -or $sid -eq $given) "the headed worker is installed for $(Get-AccountName $sid). For another account, remove it first: $InstallerName -Uninstall"
        $sid = $given
    }
    Assert-That ([bool]$sid) 'name the Windows account that the worker is to run as: -User <account>'
    $script:HeadedSid = $sid
    Assert-AccountAllowed
    Assert-UserPresent
}

# ---- the record

# What is installed: a state is @{ Release; Previous; Proxy }, where Previous is the
# release that -Rollback goes to. While a state has not yet been seen to work, the record
# also has the last one that did, Back: whatever ends a run, the next one knows what to go
# back to. Written before the task is changed.
function Get-RecordPath { return Join-Path $InstallRoot 'installed.json' }

function New-State([string]$Release, [string]$Previous, [hashtable]$Setting) {
    return @{ Release = $Release; Previous = $Previous; Proxy = $Setting }
}

function ConvertTo-StoredState([hashtable]$State) {
    return [ordered]@{
        release = $State.Release; previous = $State.Previous
        url = $State.Proxy.Url; bypass = $State.Proxy.Bypass
    }
}

function ConvertFrom-StoredState($Data) {
    foreach ($id in @($Data.release, $Data.previous)) {
        Assert-That ($id -is [string] -and $id -match '^[0-9A-Za-z.-]*$') 'not a release'
    }
    Assert-That ([bool]$Data.release) 'no release'
    return New-State $Data.release $Data.previous (ConvertFrom-StoredProxy $Data)
}

# @{ User; State; Settled; Back }, or nothing.
function Read-Record {
    $path = Get-RecordPath
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    try {
        $data = ConvertFrom-Json ([IO.File]::ReadAllText($path))
        Assert-That ($data.user -match '^S-1-[0-9-]+$') 'no account'
        return @{
            User    = $data.user
            State   = ConvertFrom-StoredState $data.state
            Settled = [bool]$data.settled
            Back    = if ($data.back) { ConvertFrom-StoredState $data.back } else { $null }
        }
    } catch {
        throw "$path cannot be used: it is damaged or was edited. Remove the worker and install it again: $InstallerName -Uninstall (it keeps the config and the logs), then $InstallerName -User <account>"
    }
}

function Write-Record([hashtable]$State, [hashtable]$Back, [switch]$Settled) {
    $data = [ordered]@{
        user    = $HeadedSid
        settled = [bool]$Settled
        state   = ConvertTo-StoredState $State
        back    = if ($Back) { ConvertTo-StoredState $Back } else { $null }  # not "{}"
    }
    $path = Get-RecordPath
    Write-Utf8 "$path.new" (ConvertTo-Json $data)
    Move-IntoPlace "$path.new" $path
}

# The last state that a worker is known to have stayed up with, or nothing. Also one that
# was not yet seen to: after a run that was cut off, or while the task was disabled.
function Get-GoodState([hashtable]$Record) {
    if (-not $Record) { return $null }
    if ($Record.Settled -or (Test-StateProven $Record.State)) { return $Record.State }
    return $Record.Back
}

function Test-StateProven([hashtable]$State) {
    return (Test-StateRegistered $State) -and @(Get-SettledRelease) -contains $State.Release
}

# ---- the scheduled tasks

# The task, or nothing. Not "nothing" if Windows does not answer.
function Get-WorkerTask([string]$Name) {
    try {
        return Get-ScheduledTask -TaskPath '\' -TaskName $Name -ErrorAction Stop
    } catch {
        if ("$($_.CategoryInfo.Category)" -ne 'ObjectNotFound') { throw }
        return $null
    }
}

# One command line. Nothing here has a quote in it, or a backslash at its end.
function Join-Arguments([string[]]$Arguments) {
    return @(foreach ($argument in $Arguments) {
            Assert-That ($argument -notmatch '"|\\$') 'an argument of the task cannot be quoted'
            "`"$argument`""
        }) -join ' '
}

# session.py, with a release's own interpreter. The variables go on the command line,
# because a task has no place for them. No secret is among them.
function Get-SessionArguments([string]$Id, [hashtable]$Environment, [string[]]$More = @()) {
    $arguments = @('-I', '-S', '-B', '-X', 'utf8', (Join-Path (Get-ReleasePath $Id) 'workers\windows\session.py'), '--data', $DataRoot) + $More
    foreach ($name in @($Environment.Keys | Sort-Object)) { $arguments += @('--env', "$name=$($Environment[$name])") }
    return Join-Arguments $arguments
}

function Get-SessionProgram([string]$Id) { return Join-Path (Split-Path (Get-ReleasePython $Id)) 'pythonw.exe' }

function Get-WorkerArguments([hashtable]$State) {
    return Get-SessionArguments $State.Release (Get-WorkerEnvironment $State.Proxy)
}

# As Get-WorkerArguments gave it before the secrets folder: a task that an earlier
# installer made has this, until an install, update or rollback writes it again.
function Get-ArgumentsBeforeSecrets([hashtable]$State) {
    $environment = Get-WorkerEnvironment $State.Proxy
    $environment.Remove('BROWSERFLEET_SECRETS_DIR')
    return Get-SessionArguments $State.Release $environment
}

# Whether the task starts just this, with or without the secrets folder.
function Test-StateRegistered([hashtable]$State) {
    $task = Get-WorkerTask $ServiceName
    if (-not $task) { return $false }
    $action = @($task.Actions)[0]
    return $action.Execute -eq (Get-SessionProgram $State.Release) -and
        ($action.Arguments -ceq (Get-WorkerArguments $State) -or $action.Arguments -ceq (Get-ArgumentsBeforeSecrets $State))
}

# In the user's own session and with the rights that it has there, never elevated.
# Priority 5 is the normal one; without it a task and its browsers run below that.
function New-TaskXml([string]$Description, [string]$Program, [string]$Arguments, [bool]$AtSignIn, [bool]$Enabled) {
    $sid, $description, $program, $arguments = @($HeadedSid, $Description, $Program, $Arguments | ForEach-Object { [Security.SecurityElement]::Escape($_) })
    $trigger = if ($AtSignIn) { "<LogonTrigger><Enabled>true</Enabled><UserId>$sid</UserId></LogonTrigger>" } else { '' }
    return @"
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>BrowserFleet</Author>
    <Description>$description</Description>
  </RegistrationInfo>
  <Triggers>$trigger</Triggers>
  <Principals>
    <Principal id="user">
      <UserId>$sid</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <Enabled>$("$Enabled".ToLower())</Enabled>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
  </Settings>
  <Actions Context="user">
    <Exec>
      <Command>$program</Command>
      <Arguments>$arguments</Arguments>
    </Exec>
  </Actions>
</Task>
"@
}

function Register-Task([string]$Name, [string]$Xml) {
    Register-ScheduledTask -TaskPath '\' -TaskName $Name -Xml $Xml -Force -ErrorAction Stop | Out-Null
}

function Remove-Task([string]$Name) {
    if (Get-WorkerTask $Name) { Unregister-ScheduledTask -TaskPath '\' -TaskName $Name -Confirm:$false -ErrorAction Stop }
}

# ---- checking a release

function Remove-CheckTask {
    Remove-Task $CheckName
    foreach ($process in @(Get-ProcessesUnder $InstallRoot | Where-Object {
                $_.CommandLine -like '*\workers\windows\check.py*' -or $_.CommandLine -like '*\workers\windows\session.py*"--check"*' })) {
        Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
    }
}

# check.py --all --headed as the worker will run: by the user, in that session, from a
# task. In the place of install.ps1's check service; Test-Release calls it once the rules
# are there.
function Invoke-CheckService([string]$Id, [hashtable]$Setting) {
    $temp = Join-Path $DataRoot 'check-temp'
    $more = @('--check')
    if ($AllowAdministrator) { $more += '--any-account' }
    $arguments = Get-SessionArguments $Id (Get-ProxyEnvironment $Setting -BrowserOnly) $more
    Remove-CheckTask
    Assert-SafeFolders
    $said = $script:CheckSaid = ''
    $code = ''
    try {
        Remove-Tree $temp
        New-Item -ItemType Directory $temp | Out-Null
        Invoke-Native 'icacls.exe' @($temp, '/setowner', '*S-1-5-32-544', '/q')
        Grant-Listing $DataRoot $HeadedSid
        Grant-Folder $temp $HeadedSid 'M'
        Register-Task $CheckName (New-TaskXml 'Checks a BrowserFleet release, once.' (Get-SessionProgram $Id) $arguments $false $true)
        Start-ScheduledTask -TaskPath '\' -TaskName $CheckName -ErrorAction Stop
        Wait-Until 30 "the check starting in the session of $(Get-AccountName $HeadedSid)" { (Get-TaskResult $CheckName) -ne $TaskNotStarted }
        # Four checks, each at most 60 s and 20 s more to close its browser.
        Wait-Until 400 'the check ending' { $TaskNotEnded -notcontains (Get-TaskResult $CheckName) }
        $code = " (exit code $(Get-TaskResult $CheckName))"
    } finally {
        Invoke-Cleanup @({ $script:CheckSaid = Read-Shared (Join-Path $temp 'check.log') })
        $said = $script:CheckSaid
        Write-Host (Hide-ProxyValue $said)
        Invoke-Cleanup @(
            { Remove-CheckTask },
            { Remove-Tree $temp },
            # Unless a worker is installed, which needs it.
            { if (-not (Get-WorkerTask $ServiceName)) { Remove-Access $DataRoot $HeadedSid } }
        )
    }
    Assert-That (Test-CheckOutput $said) "the check failed in the session of $(Get-AccountName $HeadedSid)$code"
}

$CheckSaid = ''

function Get-TaskResult([string]$Name) {
    return [long](Get-ScheduledTaskInfo -TaskPath '\' -TaskName $Name -ErrorAction Stop).LastTaskResult
}

# ---- the switch

# session.py stops its worker when this file is written anew. Only administrators can
# write it. What does not leave is ended.
function Stop-SessionWorker {
    $request = Join-Path $DataRoot 'stop-request.txt'
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $asked = -5
    while (@(Get-ProcessesUnder $InstallRoot).Count -gt 0) {
        $seconds = $watch.Elapsed.TotalSeconds
        if ($seconds -ge 30) {
            foreach ($process in @(Get-ProcessesUnder $InstallRoot)) {
                Write-Host "ending $($process.ProcessId) $($process.Name), which did not stop"
                Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
            }
            Wait-Until 20 'every process of the headed install ending' { @(Get-ProcessesUnder $InstallRoot).Count -eq 0 }
            return
        }
        # Again now and then: one that is starting up does not count what was there before.
        if ($seconds - $asked -ge 5 -and (Test-Path -LiteralPath $DataRoot)) {
            Write-Utf8 $request ([guid]::NewGuid().ToString())
            $asked = $seconds
        }
        Start-Sleep -Milliseconds 500
    }
}

# The worker stopped, and the task naming the state. The only place that names a release
# for the task to run, so its rules come first.
function Set-WorkerTask([hashtable]$State, [bool]$Enabled) {
    Protect-Release $State.Release
    Stop-SessionWorker
    Assert-SafeFolders
    Grant-WorkerAccess
    Register-Task $ServiceName (New-TaskXml 'Runs approved BrowserFleet browser workflows on the desktop of this user.' (Get-SessionProgram $State.Release) (Get-WorkerArguments $State) $true $Enabled)
    # Again: until here the user, or a sign-in, could start the task as it was before. That
    # worker would be taken for the new one, also with the proxy setting from before.
    Stop-SessionWorker
    Clear-ServiceFiles
    Remove-Tree (Join-Path $DataRoot 'temp\worker.failed')
}

# Nothing if the process has ended.
function Get-CommandLine([int]$Id) { return "$(Get-CimInstance Win32_Process -Filter "ProcessId = $Id" | ForEach-Object { $_.CommandLine })" }

# True if the worker starts and goes on running as the same process. Set-WorkerTask ended
# what the task started before it named this release; this looks once more.
function Test-StaysRunning([string]$Release) {
    $ready = Join-Path $DataRoot 'temp\worker.ready'
    $failed = Join-Path $DataRoot 'temp\worker.failed'
    Start-ScheduledTask -TaskPath '\' -TaskName $ServiceName -ErrorAction Stop
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $worker = 0
    while (-not $worker) {
        if ($watch.Elapsed.TotalSeconds -ge $ReadySeconds -or (Test-Path -LiteralPath $failed)) { return $false }
        Start-Sleep -Milliseconds 500
        $worker = Get-ReadyPid $ready
    }
    $runs = Get-CommandLine $worker
    if (-not $runs) { return $false }  # it has ended
    Assert-That $runs.Contains("$(Get-ReleasePath $Release)\workers\windows\launch.py") 'the worker that started is of another release: its task was started by hand meanwhile'
    for ($second = 0; $second -lt $SettleSeconds; $second++) {
        Start-Sleep -Seconds 1
        if ((Test-Path -LiteralPath $failed) -or (Get-ReadyPid $ready) -ne $worker) { return $false }
    }
    return $true
}

# Make a built and checked state the installed one and see that it stays running. If it
# does not, or the switch fails part way, put back the last good one, whole.
function Switch-Worker([hashtable]$Target, [hashtable]$Good) {
    $id = $Target.Release
    # Any user can register a task, and keeps its rights to it when it is replaced.
    if (-not (Test-Path -LiteralPath (Get-RecordPath)) -and (Get-WorkerTask $ServiceName)) {
        Write-Host "A task $ServiceName was there, though no worker is installed. Removing it."
        Remove-Task $ServiceName
    }
    $task = Get-WorkerTask $ServiceName
    $enabled = -not $task -or [bool]$task.Settings.Enabled
    Assert-That ($enabled -or @(Get-ProcessesUnder $InstallRoot).Count -eq 0) "the task $ServiceName is disabled but still running, and a disabled task cannot be started again. Nothing was switched. End it or enable it in Task Scheduler, then run this again."
    # Before anything is touched: a failure must not end in a go-back, which would stop a
    # worker that runs.
    try { Protect-Release $id } catch {
        throw "the firewall rules of release $id could not be made, and nothing was switched: $($_.Exception.Message). $(Get-Standing) Run this again."
    }
    $what = ''
    try {
        Write-Record $Target $Good
        Set-WorkerTask $Target $enabled
        if (-not $enabled) {
            Write-Host "The task $ServiceName is disabled by choice and stays so, and release $id has not been run. Enable it in Task Scheduler to have it start at the next sign-in."
            return
        }
        if (-not (Test-StaysRunning $id)) { $what = "release $id did not stay running (see $DataRoot\logs\$ServiceName.log)" }
    } catch {
        $what = "release $id could not be switched to: $($_.Exception.Message)"
    }
    if (-not $what) {
        try {
            Write-Record $Target -Settled
            Save-ProxyFile (New-ProxySetting)  # an uninstall's, which the record replaces
        } catch {
            throw "release $id started, but that could not be recorded: $($_.Exception.Message). $(Get-Standing) Run $InstallerName again."
        }
        # The update is done: what cannot be removed is left over, not a failure of it.
        # The rules last: a release whose folder could not be removed keeps them.
        Invoke-Cleanup @({ Remove-OldReleases $id $Target.Previous }, { Remove-OrphanFirewallRules })
        return
    }

    Invoke-Cleanup @({ Show-WorkerLog })
    if (-not $Good) {
        # Or it would fail again at every sign-in.
        Invoke-Cleanup @(
            { Stop-SessionWorker },
            { Remove-Task $ServiceName },
            { Remove-Tree (Get-RecordPath) }
        )
        throw "$what. There is no earlier release to go back to, so nothing starts at sign-in. $(Get-Standing) Run $InstallerName -User <account> again once the cause is gone."
    }
    $back = $Good.Release
    Write-Host "$what. Going back to release $back and its proxy setting."
    # First, and whatever fails after it: the next run must not take what failed for good.
    # If this fails, the record still names both.
    Invoke-Cleanup @({ Write-Record $Good -Settled })
    try {
        Set-WorkerTask $Good $enabled
        $stayed = -not $enabled -or (Test-StaysRunning $back)
    } catch {
        throw "$what. Going back to release $back failed too: $($_.Exception.Message). $(Get-Standing)"
    }
    Assert-That $stayed "$what. Went back to release $back, but it did not stay running either. $(Get-Standing)"
    Assert-That $enabled "$what. Went back to release $back and left it stopped: the task $ServiceName is disabled by choice and stays so."
    throw "$what. Went back: release $back is running again."
}

# ---- the four actions, which install.ps1's Invoke-Installer calls

function Install-Worker([hashtable]$Asked) {
    $record = Read-Record
    Initialize-HeadedUser $record
    $uv = Get-Uv
    Initialize-DataFolders
    New-Item -ItemType Directory -Force $InstallRoot | Out-Null
    Protect-ConfigFile
    Initialize-SecretsFolder
    $setting = $Asked
    $from = 'given with -Proxy'
    if (-not $setting) {
        $from = 'stored'
        $kept = if (-not $record) { Read-ProxyFile }  # by an uninstall
        $setting = if ($record) { $record.State.Proxy } elseif ($kept) { $kept.Now } else { New-ProxySetting }
    }
    Show-ProxyUse $setting $from
    Assert-FirewallUsable
    $id = New-Release $uv
    Test-Release $id $setting
    if (-not (Test-Path -LiteralPath (Join-Path $DataRoot 'config\worker.json'))) {
        Write-Host "Built and checked release $id, and switched nothing: there is no worker.json. Copy (do not move) the provisioned file to $DataRoot\config\worker.json, then run the same command again."
        return
    }
    # Only now: the build takes minutes, in which an unproven one can have stayed up.
    $good = Get-GoodState $record
    $previous = if (-not $good) { '' } elseif ($good.Release -ne $id) { $good.Release } else { $good.Previous }
    Switch-Worker (New-State $id $previous $setting) $good
    Write-Host "installed: release $id, for $(Get-AccountName $HeadedSid)"
}

function Test-Worker {
    $record = Read-Record
    Assert-That ([bool]$record) 'nothing is installed'
    Initialize-HeadedUser $record
    Assert-FirewallUsable
    Initialize-DataFolders
    Protect-ConfigFile
    Initialize-SecretsFolder
    $id = $record.State.Release
    Show-ProxyUse $record.State.Proxy 'recorded'
    Test-Release $id $record.State.Proxy
    Assert-That (Test-StateRegistered $record.State) "release $id passes its check, but the scheduled task $ServiceName does not start it as recorded: a run was cut off, or the task was edited or removed. Run $InstallerName again"
    if (-not $record.Settled -and (Test-StateProven $record.State)) { Write-Record $record.State -Settled }
    if (@((Get-WorkerTask $ServiceName).Actions)[0].Arguments -ceq (Get-ArgumentsBeforeSecrets $record.State)) {
        Write-Host "note: the scheduled task does not give the worker the secrets folder yet. Run $InstallerName (with no options) to add it."
    }
    Write-Host "ok: release $id passes its check"
}

function Restore-Worker {
    $record = Read-Record
    $previous = if ($record) { $record.State.Previous }
    Assert-That ([bool]$previous -and [bool](Get-ReleaseVersion $previous)) 'there is no earlier release to go back to'
    Initialize-HeadedUser $record
    Assert-FirewallUsable
    Initialize-DataFolders
    Protect-ConfigFile
    Initialize-SecretsFolder
    # The proxy stays, unless it has not been seen to work.
    $good = Get-GoodState $record
    $setting = if ($good) { $good.Proxy } else { $record.State.Proxy }
    Show-ProxyUse $setting 'recorded'
    Test-Release $previous $setting
    Switch-Worker (New-State $previous $record.State.Release $setting) $good
    Write-Host "rolled back to $previous"
}

# Also finishes an uninstall that stopped half way. The user need not be signed in.
function Uninstall-Worker {
    Assert-SafeFolders
    $record = $null
    try { $record = Read-Record } catch { Write-Host "$(Get-RecordPath) is damaged, so its proxy setting is not kept" }
    Remove-CheckTask
    Stop-SessionWorker
    Remove-Task $ServiceName
    Stop-SessionWorker  # one that a sign-in started meanwhile
    if ($record) { Save-ProxyFile $record.State.Proxy }
    foreach ($name in @('', 'config', 'logs', 'secrets')) {
        $folder = if ($name) { Join-Path $DataRoot $name } else { $DataRoot }
        if (Test-Path -LiteralPath $folder) { Reset-FolderAccess $folder $ServiceSids }
    }
    # What the user holds there is left over, and does not keep the rest installed.
    Invoke-Cleanup @(
        { Remove-Tree (Join-Path $DataRoot 'check-temp') },
        { Remove-Tree (Join-Path $DataRoot 'temp') },
        { Remove-Tree (Join-Path $DataRoot 'stop-request.txt') }
    )
    Remove-Tree $InstallRoot
    # Last, and found by name: also after a run that removed the folders and not these.
    Invoke-Cleanup @({ Remove-OrphanFirewallRules })
    $proxyKept = if (Test-Path -LiteralPath (Get-ProxyFile)) { ", the proxy setting in $(Get-ProxyFile), which the next install uses" }
    Write-Host "removed. Kept: $DataRoot\config (it holds the credential), $(Get-SecretsFolder) (the secrets of jobs) and $DataRoot\logs$proxyKept"
}

if ($HeadedRunsNow) {
    if ($PSVersionTable.PSEdition -eq 'Core') {
        Write-Host 'PowerShell 7 started the installer: running it in Windows PowerShell 5.1'
        exit (Invoke-InWindowsPowerShell $HeadedScript $HeadedOptions)
    }
    $actions = @('Check', 'Rollback', 'Uninstall' | Where-Object { $HeadedOptions[$_] })
    if ($actions.Count -gt 1) {
        Write-Host 'ERROR: one of -Check, -Rollback and -Uninstall at most'
        exit 1
    }
    if ($actions.Count -and $HeadedOptions['User']) {
        Write-Host 'ERROR: -User goes with an install only: the account is recorded'
        exit 1
    }
    $action = if ($actions.Count) { $actions[0] } else { 'Install' }
    exit (Invoke-Installer $action $HeadedOptions)
}
