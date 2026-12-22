"""The decisions of ``workers/windows/install.ps1``, tried without administrator rights.

Everything that goes through the service manager is checked by
``workers/windows/check_native.ps1`` on a throwaway machine. These dot-source the
installer, which runs nothing, point it at folders of their own and replace what
needs elevation.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import pytest

ROOT = Path(__file__).resolve().parents[3]
WINDOWS = ROOT / "workers" / "windows"
INSTALLER = WINDOWS / "install.ps1"

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")


def _quoted(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _run(tmp_path: Path, body: str, env: dict[str, str] | None = None) -> str:
    """What ``body`` prints, with the installer's functions defined and its two roots
    under ``tmp_path``. The space and the ampersand are deliberate."""
    script = tmp_path / "probe.ps1"
    script.write_text(
        f". {_quoted(INSTALLER)}\n"
        f"$InstallRoot = {_quoted(tmp_path / 'Program Files & co')}\n"
        f"$DataRoot = {_quoted(tmp_path / 'data')}\n"
        f"{body}\n",
        encoding="utf-8-sig",
    )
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
        timeout=90,
        check=False,
        env=env,
    )
    assert done.returncode == 0, f"{done.stdout}\n{done.stderr}"
    return done.stdout


def _json(tmp_path: Path, body: str) -> Any:
    """The object that ``body`` writes as its last line, "RESULT " and JSON."""
    said = _run(tmp_path, body)
    lines = [line for line in said.splitlines() if line.startswith("RESULT ")]
    assert lines, said
    return json.loads(lines[-1].removeprefix("RESULT "))


def _result(expression: str) -> str:
    return (
        f"'RESULT ' + (ConvertTo-Json -Compress -Depth 6 -InputObject ({expression}))"
    )


def test_dot_sourcing_runs_nothing(tmp_path: Path) -> None:
    assert _run(tmp_path, "").strip() == ""
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "Program Files & co").exists()


# --- the PowerShell it was started from


def _other_edition_modules(folder: Path) -> Path:
    """Modules of PowerShell 7's names that Windows PowerShell cannot load, as its
    own on the path of a process that PowerShell 7 started."""
    for name, guid, cmdlet in (
        ("Security", "a94c8c7e-9810-47c0-b8af-65089c13a35a", "Get-Acl"),
        ("Utility", "1da87e53-152b-403e-98dc-74d7b4d63d59", "Get-FileHash"),
    ):
        module = folder / f"Microsoft.PowerShell.{name}"
        module.mkdir(parents=True)
        (module / f"{module.name}.psd1").write_text(
            f"@{{ GUID='{guid}'; ModuleVersion='7.0.0.0'; "
            "CompatiblePSEditions=@('Core'); PowerShellVersion='3.0'; "
            f"NestedModules='Missing.dll'; CmdletsToExport=@('{cmdlet}') }}\n",
            encoding="utf-8",
        )
    return folder


def test_modules_of_the_powershell_that_started_it_are_not_used(
    tmp_path: Path,
) -> None:
    planted = _other_edition_modules(tmp_path / "modules")
    env = {**os.environ}
    env["PSModulePath"] = f"{planted};{env.get('PSModulePath', '')}"

    said = _run(
        tmp_path,
        f"""
(Get-Acl -LiteralPath $PSHOME).Owner -ne ''
(Get-FileHash -LiteralPath {_quoted(INSTALLER)}).Hash.Length
""",
        env=env,
    )

    assert said.split() == ["True", "64"]


def test_a_restart_in_windows_powershell_keeps_arguments_and_exit_code(
    tmp_path: Path,
) -> None:
    other = tmp_path / "a folder" / "probe.ps1"
    other.parent.mkdir()
    other.write_text(
        "param([switch]$Check, [switch]$Rollback, [string]$UvPath)\n"
        '"edition=$($PSVersionTable.PSEdition) check=$Check rollback=$Rollback"\n'
        '"uv=$UvPath"\n'
        "exit 7\n",
        encoding="utf-8-sig",
    )
    said = _run(
        tmp_path,
        f"""
$bound = @{{ Check = [switch]$true; Rollback = [switch]$false; UvPath = 'C:\\a b\\uv & co.exe' }}
"exit=$(Invoke-InWindowsPowerShell {_quoted(other)} $bound)"
""",
    )

    assert "edition=Desktop check=True rollback=False" in said
    assert "uv=C:\\a b\\uv & co.exe" in said
    assert "exit=7" in said


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="needs PowerShell 7")
def test_started_in_powershell_7_it_runs_in_windows_powershell() -> None:
    # Two actions are refused before anything is looked at: CI's runner is elevated.
    done = subprocess.run(
        [
            "pwsh",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(INSTALLER),
            "-Rollback",
            "-Uninstall",
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )

    assert done.returncode == 1, f"{done.stdout}\n{done.stderr}"
    assert "running it in Windows PowerShell" in done.stdout
    assert "one of -Check, -Rollback and -Uninstall" in done.stdout


# --- what a release is


def _source(tmp_path: Path) -> str:
    """A source tree holding what the installer lists, and more that it must not."""
    return f"""
$SourceRoot = {_quoted(tmp_path / "source")}
foreach ($file in $ReleaseFiles) {{
    $from = Join-Path {_quoted(ROOT)} $file
    $to = Join-Path $SourceRoot $file
    New-Item -ItemType Directory -Force (Split-Path $to) | Out-Null
    Copy-Item -LiteralPath $from -Destination $to -Recurse
}}
Set-Content (Join-Path $SourceRoot '.env') 'SECRET=1'
New-Item -ItemType Directory -Force (Join-Path $SourceRoot 'workers\\agent\\browserfleet_worker\\__pycache__') | Out-Null
Set-Content (Join-Path $SourceRoot 'workers\\agent\\browserfleet_worker\\__pycache__\\a.pyc') 'x'
"""


def test_a_release_holds_the_allow_list_and_its_own_definition(
    tmp_path: Path,
) -> None:
    files = _json(
        tmp_path,
        _source(tmp_path)
        + """
$to = Join-Path $InstallRoot 'copy'
Copy-ReleaseFiles $to
"""
        + _result(
            "@(Get-ChildItem -LiteralPath $to -Recurse -File -Force | "
            "ForEach-Object { $_.FullName.Substring($to.Length + 1) })"
        ),
    )

    assert "workers\\windows\\browserfleet-worker.xml" in files
    assert "workers\\windows\\launch.py" in files
    assert "workers\\windows\\smoke.py" in files
    assert "workers\\agent\\browserfleet_worker\\main.py" in files
    assert not [name for name in files if ".env" in name or "__pycache__" in name]
    assert not [name for name in files if name.startswith("workers\\windows\\check_")]


def test_the_release_id_follows_the_content_and_the_python(tmp_path: Path) -> None:
    ids = _json(
        tmp_path,
        _source(tmp_path)
        + """
Copy-ReleaseFiles (Join-Path $InstallRoot 'a')
Copy-ReleaseFiles (Join-Path $InstallRoot 'b')
$a = Get-ReleaseId (Join-Path $InstallRoot 'a')
$b = Get-ReleaseId (Join-Path $InstallRoot 'b')
Add-Content (Join-Path $InstallRoot 'b\\workers\\windows\\launch.py') '# changed'
$changed = Get-ReleaseId (Join-Path $InstallRoot 'b')
$PythonVersion = '3.12.15'
$python = Get-ReleaseId (Join-Path $InstallRoot 'a')
"""
        + _result("@($a, $b, $changed, $python)"),
    )

    first, same, changed, python = ids
    assert first == same
    assert first.startswith("3.12.16-") and len(first) == len("3.12.16-") + 12
    assert changed != first
    assert python.startswith("3.12.15-") and python[-12:] != first[-12:]


def test_the_definition_is_the_releases_own_filled_and_escaped(tmp_path: Path) -> None:
    xml = _run(
        tmp_path,
        """
$release = Join-Path $InstallRoot 'releases\\r1'
New-Item -ItemType Directory -Force (Join-Path $release 'workers\\windows') | Out-Null
$template = [IO.File]::ReadAllText((Join-Path $SourceRoot 'workers\\windows\\browserfleet-worker.xml'))
$template = $template.Replace('<id>', '<!-- of the release --><id>')
Write-Utf8 (Join-Path $release 'workers\\windows\\browserfleet-worker.xml') $template
(New-Definition 'C:\\Py\\python.exe' $release $DataRoot @{ SSL_CERT_FILE = 'C:\\a & b\\c.pem' }).OuterXml
""",
    )

    assert "of the release" in xml
    assert "@PYTHON@" not in xml and "@RELEASE@" not in xml and "@DATA@" not in xml
    service = ElementTree.fromstring(xml)
    release = tmp_path / "Program Files & co" / "releases" / "r1"
    arguments = [element.text for element in service.iter("argument")]
    assert f"{release}\\workers\\windows\\launch.py" in arguments
    environment = {e.attrib["name"]: e.attrib["value"] for e in service.iter("env")}
    assert environment["SSL_CERT_FILE"] == "C:\\a & b\\c.pem"
    assert environment["TEMP"] == f"{tmp_path / 'data'}\\temp"


def test_the_check_service_has_no_config_no_restart_and_its_own_folders(
    tmp_path: Path,
) -> None:
    xml = _run(
        tmp_path,
        """
$definition = New-Definition 'C:\\py.exe' $SourceRoot $DataRoot @{}
(ConvertTo-CheckDefinition $definition 'C:\\rel' 'C:\\chk').OuterXml
""",
    )

    service = ElementTree.fromstring(xml)
    assert service.findtext("id") == "browserfleet-check"
    assert service.findtext("serviceaccount/user") == "browserfleet-check"
    assert service.findtext("startmode") == "Manual"
    assert service.findtext("logpath") == "C:\\chk"
    assert not list(service.iter("onfailure"))
    assert "worker.json" not in xml and "BROWSERFLEET_" not in xml
    assert [e.text for e in service.iter("argument")][-1] == (
        "C:\\rel\\workers\\windows\\check.py"
    )


def test_registration_settings_come_from_the_definition(tmp_path: Path) -> None:
    commands = _json(
        tmp_path,
        "$definition = New-Definition 'C:\\py.exe' $SourceRoot $DataRoot @{}\n"
        + _result("@(Get-RegistrationCommands $definition)"),
    )

    restarts = "restart/10000/" * 5
    assert commands == [
        [
            "config",
            "browserfleet-worker",
            "depend=",
            "Tcpip/Dnscache",
            "obj=",
            "NT SERVICE\\browserfleet-worker",
        ],
        ["privs", "browserfleet-worker", "SeChangeNotifyPrivilege"],
        [
            "failure",
            "browserfleet-worker",
            "reset=",
            "300",
            "actions=",
            f"{restarts}/0",
        ],
    ]
    # No command may change what the operator chose.
    assert "start=" not in [word for command in commands for word in command]


def test_the_ci_scripts_newer_release_changes_a_registered_setting(
    tmp_path: Path,
) -> None:
    # Or CI's look at the registration after an update and a rollback shows nothing.
    found = _json(
        tmp_path,
        f"""
. {_quoted(WINDOWS / "check_native.ps1")}
$DataRoot = {_quoted(tmp_path / "data")}
$newer = Join-Path {_quoted(tmp_path)} 'newer'
New-NewerSource $newer
function Commands($Source) {{
    @(Get-RegistrationCommands (New-Definition 'C:\\py.exe' $Source $DataRoot @{{}})) |
        ForEach-Object {{ $_ -join ' ' }}
}}
$sample = "        RESET_PERIOD (in seconds)    : 300`r`nRESTART"
"""
        + _result(
            "@{ usual = @(Commands $SourceRoot); newer = @(Commands $newer); "
            "expected = (Get-NewerRegistration $sample) }"
        ),
    )

    usual, newer = found["usual"], found["newer"]
    assert [a for a, b in zip(usual, newer, strict=True) if a != b] == [usual[2]]
    assert " reset= 360 " in newer[2]
    assert "(in seconds)    : 360" in found["expected"]


# --- which release is run, and which one a failure goes back to

# new, old, previous, proven, first, start mode, running
#   -> refuse, run, back, previous afterwards
_Switch = tuple[
    tuple[str, str, str, list[str], bool, str, bool], tuple[bool, bool, str, str]
]
_SWITCHES: dict[str, _Switch] = {
    "first": (("b", "", "", [], True, "Absent", False), (False, True, "", "")),
    "update": (("b", "a", "", ["a"], False, "Auto", True), (False, True, "a", "a")),
    "enabled but stopped is started": (
        ("b", "a", "", ["a"], False, "Auto", False),
        (False, True, "a", "a"),
    ),
    "manual and stopped stays stopped": (
        ("b", "a", "", ["a"], False, "Manual", False),
        (False, False, "a", "a"),
    ),
    "manual and running is restarted": (
        ("b", "a", "", ["a"], False, "Manual", True),
        (False, True, "a", "a"),
    ),
    "disabled stays disabled": (
        ("b", "a", "", ["a"], False, "Disabled", False),
        (False, False, "a", "a"),
    ),
    "disabled and never started is not enabled": (
        ("b", "a", "", [], True, "Disabled", False),
        (False, False, "a", "a"),
    ),
    "disabled but running is refused": (
        ("b", "a", "", ["a"], False, "Disabled", True),
        (True, False, "", ""),
    ),
    "never back to an unproven release if the one before stayed up": (
        ("c", "b", "a", ["a"], False, "Auto", True),
        (False, True, "a", "a"),
    ),
    "the same release again": (
        ("b", "b", "a", ["a", "b"], False, "Auto", True),
        (False, True, "", "a"),
    ),
    "an interrupted switch goes back": (
        ("b", "b", "a", ["a"], False, "Auto", False),
        (False, True, "a", "a"),
    ),
    "rollback": (
        ("a", "b", "a", ["a", "b"], False, "Auto", True),
        (False, True, "b", "b"),
    ),
}


@pytest.mark.parametrize("name", list(_SWITCHES))
def test_switch_plan(tmp_path: Path, name: str) -> None:
    (new, old, previous, proven, first, mode, running), expected = _SWITCHES[name]
    listed = "@(" + ", ".join(_quoted(item) for item in proven) + ")"
    plan = _json(
        tmp_path,
        f"$plan = Get-SwitchPlan -New '{new}' -Old '{old}' -Previous '{previous}' "
        f"-Proven {listed} -First ${str(first).lower()} -StartMode '{mode}' "
        f"-Running ${str(running).lower()}\n" + _result("$plan"),
    )

    found = (plan["Refuse"], plan["Run"], plan["Back"], plan["Previous"])
    assert found == expected


def test_prune_keeps_two_releases_and_their_pythons(tmp_path: Path) -> None:
    found = _json(
        tmp_path,
        """
foreach ($pair in @(@('a', '3.12.14'), @('b', '3.12.15'), @('c', '3.12.16'), @('.staging', ''))) {
    $folder = Join-Path $InstallRoot "releases\\$($pair[0])"
    New-Item -ItemType Directory -Force $folder | Out-Null
    if ($pair[1]) { Write-Utf8 (Join-Path $folder '.complete') $pair[1] }
}
foreach ($version in @('3.12.14', '3.12.15', '3.12.16')) {
    New-Item -ItemType Directory -Force (Join-Path $InstallRoot "python\\cpython-$version-windows-x86_64-none") | Out-Null
}
Remove-OldReleases 'c' 'b'
"""
        + _result(
            "@{ releases = @(Get-ChildItem -Force (Join-Path $InstallRoot 'releases') | ForEach-Object { $_.Name }); "
            "pythons = @(Get-ChildItem -Force (Join-Path $InstallRoot 'python') | ForEach-Object { $_.Name }) }"
        ),
    )

    assert sorted(found["releases"]) == ["b", "c"]
    assert sorted(found["pythons"]) == [
        "cpython-3.12.15-windows-x86_64-none",
        "cpython-3.12.16-windows-x86_64-none",
    ]


# --- what the service can do to the folders it may write in


def test_removing_a_tree_never_follows_a_junction(tmp_path: Path) -> None:
    found = _json(
        tmp_path,
        """
$target = Join-Path $DataRoot 'target'
$tree = Join-Path $DataRoot 'tree'
New-Item -ItemType Directory -Force "$target\\inner", "$tree\\sub" | Out-Null
Set-Content "$target\\inner\\keep.txt" 'keep'
Set-Content "$tree\\sub\\gone.txt" 'gone'
(Get-Item "$tree\\sub\\gone.txt").IsReadOnly = $true
New-Item -ItemType Junction -Path "$tree\\sub\\link" -Target $target | Out-Null
Remove-Tree $tree
New-Item -ItemType Junction -Path $tree -Target $target | Out-Null
Remove-Tree $tree
"""
        + _result(
            '@{ kept = (Test-Path "$target\\inner\\keep.txt"); tree = (Test-Path $tree) }'
        ),
    )

    assert found == {"kept": True, "tree": False}


@pytest.mark.parametrize("planted", ["config", "logs", "temp", "check-temp", ""])
def test_a_junction_where_a_folder_belongs_is_refused(
    tmp_path: Path, planted: str
) -> None:
    said = _run(
        tmp_path,
        f"""
function Get-FolderOwner($Path) {{ 'S-1-5-32-544' }}
$planted = '{planted}'
New-Item -ItemType Directory -Force (Join-Path $InstallRoot 'x'), (Join-Path $env:TEMP 'bf-none') | Out-Null
$target = {_quoted(tmp_path / "elsewhere")}
New-Item -ItemType Directory -Force $target | Out-Null
$link = $DataRoot
if ($planted) {{ $link = Join-Path $DataRoot $planted; New-Item -ItemType Directory -Force $DataRoot | Out-Null }}
New-Item -ItemType Junction -Path $link -Target $target | Out-Null
try {{ Assert-SafeFolders; 'passed' }} catch {{ $_.Exception.Message }}
""",
    )

    assert "is a link or junction" in said
    assert "passed" not in said


def test_a_data_folder_that_someone_else_owns_is_refused(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        """
function Get-FolderOwner($Path) { 'S-1-5-21-1-2-3-1001' }
New-Item -ItemType Directory -Force $DataRoot | Out-Null
try { Assert-SafeFolders; 'passed' } catch { $_.Exception.Message }
""",
    )

    assert "is owned by S-1-5-21-1-2-3-1001" in said


def test_the_owner_is_read_from_the_folder(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        """
New-Item -ItemType Directory -Force $DataRoot | Out-Null
(Get-FolderOwner $DataRoot) -eq (Get-Acl -LiteralPath $DataRoot).GetOwner([Security.Principal.SecurityIdentifier]).Value
(Get-FolderOwner $DataRoot) -like 'S-1-*'
""",
    )

    assert said.split() == ["True", "True"]


# --- the service accounts' profiles


_PROFILE_STUBS = """
$script:removed = 0
$script:failures = FAILURES
$script:loaded = $false
$script:mounted = @()
$script:refuse = $false
function Get-ServiceState($Name) { 'Absent' }
function Get-MountedHives { $script:mounted }
function Dismount-Hive($Key) {
    Write-Host "unload $Key"
    if ($script:refuse) { throw "reg unload HKU\\$Key exited 1: Access is denied." }
    $script:mounted = @($script:mounted | Where-Object { $_ -ne $Key })
}
function Show-ProfileHolders($Sid) { Write-Host "holders of $Sid" }
function Get-ServiceSid($Name) { if ($Name -eq 'browserfleet-check') { 'S-1-5-80-2' } else { 'S-1-5-80-1' } }
$ProfileListKey = 'TestRegistryMissing:'
$ServiceProfiles = Join-Path $DataRoot 'ServiceProfiles'
New-Item -ItemType Directory -Force "$ServiceProfiles\\browserfleet-worker\\AppData", "$ServiceProfiles\\other" | Out-Null
function Get-ProfileImagePath($Sid) { IMAGEPATH }
function Remove-ProfileKey($Sid) {}
function Test-ProfileKey($Sid) { $false }
function Get-CimInstance {
    if ($script:removed) { return }
    New-Object PSObject -Property @{ Loaded = $script:loaded }
}
function Remove-CimInstance {
    process {
        if ($script:failures -gt 0) {
            $script:failures--
            throw (New-Object Runtime.InteropServices.COMException('the hive is in use', -2147023016))
        }
        $script:removed = 1
    }
}
"""


def _profile(tmp_path: Path, failures: int, image: str, then: str) -> str:
    stubs = _PROFILE_STUBS.replace("FAILURES", str(failures)).replace(
        "IMAGEPATH", image
    )
    return _run(tmp_path, stubs + then)


def test_a_profile_removal_is_retried_and_each_error_is_shown(tmp_path: Path) -> None:
    said = _profile(
        tmp_path,
        2,
        "$null",
        """
$left = @(Remove-ServiceProfile 'browserfleet-worker' -DelaySeconds 0)
"left=$($left.Count)"
"folder=$(Test-Path "$ServiceProfiles\\browserfleet-worker")"
"other=$(Test-Path "$ServiceProfiles\\other")"
""",
    )

    assert said.count("the hive is in use") == 2
    assert said.count("COMException") == 2 and said.count("0x80070") == 2
    assert said.split()[-3:] == ["left=0", "folder=False", "other=True"]


def test_a_profile_that_stays_loaded_is_a_warning(tmp_path: Path) -> None:
    said = _profile(
        tmp_path,
        99,
        "$null",
        """
$script:loaded = $true
$script:mounted = @('S-1-5-80-1', 'S-1-5-80-1_Classes')
$script:refuse = $true
$left = @(Remove-ServiceProfile 'browserfleet-worker' -Tries 3 -DelaySeconds 0)
"left=$($left.Count) warnings=$($Warnings.Count)"
"$Warnings"
"folder=$(Test-Path "$ServiceProfiles\\browserfleet-worker")"
""",
    )

    assert "left=0 warnings=1" in said
    assert "browserfleet-worker is still loaded (S-1-5-80-1)" in said
    assert "after a restart of Windows" in said
    assert "folder=True" in said  # not pulled from under a loaded profile
    assert "Access is denied" in said
    assert "holders of S-1-5-80-1" in said


def test_a_loaded_profile_does_not_hide_a_record_of_another_folder(
    tmp_path: Path,
) -> None:
    said = _profile(
        tmp_path,
        99,
        '"$ServiceProfiles\\other"',
        """
$script:mounted = @('S-1-5-80-1')
$script:refuse = $true
$left = @(Remove-ServiceProfile 'browserfleet-worker' -Tries 1 -DelaySeconds 0)
"left=$($left -join ';')"
"warnings=$($Warnings.Count)"
""",
    )

    assert "left=the profile record of browserfleet-worker named" in said
    assert "warnings=1" in said


@pytest.mark.parametrize(
    ("body", "code", "warned", "error"),
    [
        ("[void]$Warnings.Add('still loaded')", 0, True, ""),
        (
            "[void]$Warnings.Add('still loaded'); [void]$Leftovers.Add('a folder')",
            1,
            True,
            "ERROR: left behind: a folder.",
        ),
        ("[void]$Leftovers.Add('a folder')", 1, False, "ERROR: left behind: a folder."),
        (
            "[void]$Warnings.Add('still loaded'); throw 'it went wrong'",
            1,
            True,
            "ERROR: it went wrong",
        ),
        ("", 0, False, ""),
    ],
)
def test_only_a_warning_leaves_the_exit_code_at_0(
    tmp_path: Path, body: str, code: int, warned: bool, error: str
) -> None:
    said = _run(
        tmp_path,
        f"""
function Test-Elevated {{ $true }}
function Lock-Installer {{ 'a lock' }}
function Unlock-Installer($Mutex) {{}}
function Uninstall-Worker {{ {body} }}
function Test-Worker {{}}
$said = @(Invoke-Installer 'Uninstall' 6>&1)
"code=$($said[-1])"
$said | Select-Object -SkipLast 1 | ForEach-Object {{ "$_" }}
# The next action in the same process does not report them again.
"next=$(@(Invoke-Installer 'Check' 6>&1) -join '|')"
""",
    )

    lines = said.splitlines()
    assert lines[0] == f"code={code}"
    assert ("WARNING: still loaded" in lines) == warned
    assert [line for line in lines if line.startswith("ERROR")] == [
        line for line in lines if error and line.startswith(error)
    ]
    assert (error in said) and lines[-1] == "next=0"


def test_a_profile_windows_left_loaded_is_unloaded_first(tmp_path: Path) -> None:
    said = _profile(
        tmp_path,
        0,
        "$null",
        """
$script:mounted = @('S-1-5-18', 'S-1-5-80-1', 'S-1-5-80-1_Classes', 'S-1-5-80-2')
function Remove-CimInstance {
    process {
        if (@($script:mounted) -contains 'S-1-5-80-1') { throw 'the hive is in use' }
        $script:removed = 1
    }
}
$left = @(Remove-ServiceProfile 'browserfleet-worker' -DelaySeconds 0)
"left=$($left.Count) mounted=$($script:mounted -join ',')"
""",
    )

    unloaded = [line for line in said.splitlines() if line.startswith("unload ")]
    assert unloaded == ["unload S-1-5-80-1_Classes", "unload S-1-5-80-1"]
    assert "the hive is in use" not in said
    assert "left=0 mounted=S-1-5-18,S-1-5-80-2" in said


def test_a_stale_loaded_flag_does_not_keep_an_unloaded_profile(
    tmp_path: Path,
) -> None:
    said = _profile(
        tmp_path,
        99,
        "$null",
        """
$script:loaded = $true
$left = @(Remove-ServiceProfile 'browserfleet-worker' -Tries 2 -DelaySeconds 0)
"left=$($left.Count)"
"folder=$(Test-Path "$ServiceProfiles\\browserfleet-worker")"
""",
    )

    assert said.split()[-2:] == ["left=0", "folder=False"]


def test_the_profile_of_a_registered_service_is_not_touched(tmp_path: Path) -> None:
    said = _profile(
        tmp_path,
        0,
        "$null",
        """
$script:mounted = @('S-1-5-80-1')
function Get-ServiceState($Name) { 'Stopped' }
@(Remove-ServiceProfile 'browserfleet-worker' -DelaySeconds 0)
"folder=$(Test-Path "$ServiceProfiles\\browserfleet-worker")"
""",
    )

    assert "unload " not in said
    assert "still registered" in said
    assert "folder=True" in said


def test_loaded_hives_are_read_from_the_registry(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        """
$me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
@(Get-LoadedHives $me) -contains $me
@(Get-LoadedHives 'S-1-5-80-1-2-3').Count
# A key that is not there: reg.exe's refusal is an error that can be read.
try { Dismount-Hive 'S-1-5-80-1-2-3' } catch { $_.Exception.Message }
Show-ProfileHolders 'S-1-5-80-1-2-3'
'done'
""",
    )

    lines = said.split("\n")
    assert lines[0].strip() == "True" and lines[1].strip() == "0"
    assert "reg unload HKU\\S-1-5-80-1-2-3 exited 1: ERROR" in said
    assert "RemoteException" not in said  # what a blank line of its stderr reads as
    assert "mounted hives: none" in said and said.strip().endswith("done")


def test_the_holders_of_a_profile_are_shown_whatever_cannot_be_read(
    tmp_path: Path,
) -> None:
    said = _run(
        tmp_path,
        r"""
function Get-MountedHives { 'S-1-5-80-1' }
# A record with no State, which strict mode refuses to read.
$ProfileListKey = 'HKLM:\SOFTWARE\BrowserFleetMissing'
function Get-ItemProperty { New-Object PSObject -Property @{ ProfileImagePath = 'C:\somewhere' } }
function New-Process($Id, $Name, $Path, $Session = 0) {
    New-Object PSObject -Property @{
        ProcessId = $Id; Name = $Name; ExecutablePath = $Path; CommandLine = $Path; SessionId = $Session
    }
}
function Get-CimInstance {
    New-Process 11 'python.exe' "$InstallRoot\python\python.exe"
    New-Process 12 'other.exe' 'C:\other.exe'
    New-Process 13 'Registry' $null
    New-Process 14 'conhost.exe' 'C:\Windows\System32\conhost.exe'
    New-Process 15 'conhost.exe' 'C:\Windows\System32\conhost.exe' 1
    New-Process 16 'gone.exe' "$InstallRoot\gone.exe"
}
function Invoke-CimMethod {
    [CmdletBinding()] param($InputObject, $MethodName)
    Write-Host "asked $($InputObject.ProcessId)"
    if ($InputObject.ProcessId -eq 16) { throw 'it has ended' }
    New-Object PSObject -Property @{ Sid = 'S-1-5-80-1' }
}
function Get-WinEvent {
    [CmdletBinding()] param($FilterHashtable, $MaxEvents)
    if ($FilterHashtable.LogName -ne 'Application') { throw 'No events were found' }
    New-Object PSObject -Property @{ TimeCreated = Get-Date; Id = 1530; Message = "handles`r`nleft open" }
}
"returned=$(@(Show-ProfileHolders 'S-1-5-80-1').Count)"
""",
    )

    assert "mounted hives: S-1-5-80-1" in said
    asked = [line for line in said.splitlines() if line.startswith("asked ")]
    assert asked == ["asked 11", "asked 14", "asked 16"]
    assert "running as the account: 11 python.exe" in said
    assert "running as the account: 14 conhost.exe" in said
    # Nothing in the first log does not keep the second from being read.
    assert "1530 handles left open" in said
    assert "returned=0" in said  # what it returned would be reported as left behind


def test_only_the_two_services_profiles_can_be_removed(tmp_path: Path) -> None:
    said = _profile(
        tmp_path,
        0,
        '"$ServiceProfiles\\other"',
        """
try { Remove-ServiceProfile 'LocalService' } catch { $_.Exception.Message }
Remove-ServiceProfile 'browserfleet-worker' -DelaySeconds 0
"other=$(Test-Path "$ServiceProfiles\\other")"
function Get-ServiceSid($Name) { 'S-1-5-18' }
try { Remove-ServiceProfile 'browserfleet-worker' } catch { $_.Exception.Message }
""",
    )

    assert "LocalService" in said and "not one of" in said
    assert "other=True" in said
    assert "not a service's SID" in said
    # Not ignored either: what the record named is reported.
    assert "named" in said and "was left" in said


# --- one installer at a time, and refusals


def test_a_second_installer_is_refused(tmp_path: Path) -> None:
    other = tmp_path / "second.ps1"
    other.write_text(
        f". {_quoted(INSTALLER)}\n"
        "$InstallerLock = $args[0]\n"
        "if (Lock-Installer) { 'locked' } else { 'refused' }\n",
        encoding="utf-8-sig",
    )
    said = _run(
        tmp_path,
        f"""
$InstallerLock = 'Local\\BrowserFleetTest-' + [guid]::NewGuid()
$held = Lock-Installer
$run = {{ & powershell.exe -NoProfile -ExecutionPolicy Bypass -File {_quoted(other)} $InstallerLock }}
& $run
Unlock-Installer $held
& $run
""",
    )

    assert said.split() == ["refused", "locked"]


def test_the_installer_refuses_a_user_who_is_not_elevated(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        """
function Test-Elevated { $false }
"exit=$(Invoke-Installer 'Install')"
""",
    )

    assert "elevated" in said and "exit=1" in said
    assert not (tmp_path / "data").exists()


def test_more_than_one_action_is_refused() -> None:
    done = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(INSTALLER),
            "-Rollback",
            "-Uninstall",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 1
    assert "one of -Check, -Rollback and -Uninstall" in done.stdout


# --- the switch itself, with the service manager replaced


def _switch(
    tmp_path: Path,
    *,
    new: str,
    old: str = "",
    previous: str = "",
    proven: tuple[str, ...] = (),
    failing: tuple[str, ...] = (),
    mode: str = "Auto",
    state: str = "Running",
    config: bool = True,
    throws: dict[str, int] | None = None,
    stop_does: str = "",
    unsettled: bool = False,
) -> Any:
    """``throws`` is how many times the stand-in for "stop", "register", "grant" or
    "start" throws before it works. ``stop_does`` is run by the stand-in for the stop,
    as something the service does before it goes. With ``unsettled`` a service that does
    not stay up is still Running when that is said."""

    def array(values: tuple[str, ...]) -> str:
        return "@(" + ", ".join(_quoted(value) for value in values) + ")"

    return _json(
        tmp_path,
        f"""
$new = '{new}'; $old = '{old}'; $previous = '{previous}'
$proven = {array(proven)}; $failing = {array(failing)}
$mode = '{mode}'; $script:state = '{state}'; $script:registered = $mode -ne 'Absent'
$script:throws = @{{ {"; ".join(f"{k} = {v}" for k, v in (throws or {}).items())} }}
function Fail($Step) {{
    if ($script:throws[$Step] -gt 0) {{ $script:throws[$Step]--; throw "$Step refused" }}
}}
foreach ($id in @($new, $old, $previous) | Where-Object {{ $_ }} | Sort-Object -Unique) {{
    $release = Join-Path $InstallRoot "releases\\$id"
    New-Item -ItemType Directory -Force (Join-Path $release 'workers\\windows') | Out-Null
    Copy-Item (Join-Path $SourceRoot 'workers\\windows\\browserfleet-worker.xml') (Join-Path $release 'workers\\windows')
    Write-Utf8 (Join-Path $release '.complete') '3.12.16'
    if ($proven -contains $id) {{ Write-Utf8 (Join-Path $release '.proven') '' }}
}}
New-Item -ItemType Directory -Force (Join-Path $InstallRoot 'service'), (Join-Path $DataRoot 'config'), (Join-Path $DataRoot 'logs'), (Join-Path $DataRoot 'temp') | Out-Null
if (${str(config).lower()}) {{ Write-Utf8 (Join-Path $DataRoot 'config\\worker.json') '{{}}' }}
if ($old) {{ Write-Definition (New-Definition (Get-ReleasePython $old) (Get-ReleasePath $old) $DataRoot @{{}}) }}
if ($previous) {{ Set-PreviousRelease $previous }}
Write-Utf8 (Join-Path $DataRoot 'logs\\browserfleet-worker.wrapper.log') 'old'
Write-Utf8 (Join-Path $DataRoot 'temp\\worker.ready') '1'

$script:calls = New-Object Collections.ArrayList
function Note($What) {{ [void]$script:calls.Add($What) }}
function Get-FolderOwner($Path) {{ 'S-1-5-32-544' }}
function Get-ServiceMode($Name) {{ $mode }}
function Get-ServiceState($Name) {{ if ($script:registered) {{ $script:state }} else {{ 'Absent' }} }}
function Set-RunningReleaseProven {{}}
function Stop-WorkerService {{ Note 'stop'; Fail 'stop'; $script:state = 'Stopped'; {stop_does} }}
function Register-WorkerService($Definition) {{
    Note "register wrapperlog=$(Test-Path (Join-Path $DataRoot 'logs\\browserfleet-worker.wrapper.log'))"
    Fail 'register'
    $script:registered = $true
}}
function Grant-WorkerAccess {{ Note 'grant'; Fail 'grant' }}
function Set-StartMode($Name, $Mode) {{ Note "mode $Mode" }}
function Test-StaysRunning {{
    $current = Get-CurrentRelease
    Note "start $current ready=$(Test-Path (Join-Path $DataRoot 'temp\\worker.ready'))"
    Fail 'start'
    $script:state = if (${str(unsettled).lower()} -or $failing -notcontains $current) {{ 'Running' }} else {{ 'Stopped' }}
    return $failing -notcontains $current
}}
function Show-WorkerLog {{}}
$message = ''
try {{ Set-Release $new }} catch {{ $message = $_.Exception.Message }}
"""
        + _result(
            "@{ calls = @($script:calls); error = $message; current = (Get-CurrentRelease); "
            "previous = (Get-PreviousRelease); "
            "releases = @(Get-ChildItem (Join-Path $InstallRoot 'releases') | ForEach-Object { $_.Name }); "
            "proven = @(Get-ProvenReleases); "
            "leftovers = ($Leftovers -join ';'); "
            "marker = (Test-Path (Join-Path $InstallRoot 'not-started.txt')); "
            "owed = (Test-Path (Join-Path $InstallRoot 'restart-owed.txt')) }"
        ),
    )


def test_an_update_stops_clears_registers_grants_then_starts(tmp_path: Path) -> None:
    found = _switch(tmp_path, new="b", old="a", proven=("a",))

    assert found["error"] == ""
    assert found["calls"] == [
        "stop",
        "register wrapperlog=False",
        "grant",
        "start b ready=False",  # what the old worker left is gone
    ]
    assert (found["current"], found["previous"]) == ("b", "a")
    assert sorted(found["proven"]) == ["a", "b"]


def test_a_release_that_does_not_stay_up_is_switched_back(tmp_path: Path) -> None:
    found = _switch(tmp_path, new="b", old="a", proven=("a",), failing=("b",))

    assert "Went back" in found["error"]
    assert found["current"] == "a"
    assert found["previous"] == ""
    assert [c for c in found["calls"] if c.startswith("start")] == [
        "start b ready=False",
        "start a ready=False",
    ]
    # The failed one is stopped, registered anew and granted before the old starts.
    assert found["calls"].count("stop") == 2 and found["calls"].count("grant") == 2


def test_a_first_install_without_a_config_is_not_started(tmp_path: Path) -> None:
    found = _switch(tmp_path, new="a", mode="Absent", config=False)

    assert found["error"] == ""
    assert "mode Manual" in found["calls"]
    assert not [c for c in found["calls"] if c.startswith("start")]
    assert found["marker"] is True


def test_a_first_start_after_the_config_arrives_enables_it(tmp_path: Path) -> None:
    _switch(tmp_path, new="a", mode="Absent", config=False)

    found = _switch(tmp_path, new="a", old="a", mode="Manual", state="Stopped")

    assert found["calls"][-2:] == ["mode Auto", "start a ready=False"]
    assert found["marker"] is False


def test_a_disabled_service_is_updated_and_left_alone(tmp_path: Path) -> None:
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        mode="Disabled",
        state="Stopped",
    )

    assert found["current"] == "b"
    assert not [c for c in found["calls"] if c.startswith(("start", "mode"))]


def test_a_disabled_service_that_still_runs_is_refused_untouched(
    tmp_path: Path,
) -> None:
    found = _switch(tmp_path, new="b", old="a", proven=("a",), mode="Disabled")

    assert "disabled" in found["error"]
    assert found["calls"] == []
    assert found["current"] == "a"


def test_old_releases_go_only_after_the_new_one_stays_up(tmp_path: Path) -> None:
    failed = _switch(
        tmp_path, new="c", old="b", previous="a", proven=("a", "b"), failing=("c",)
    )
    assert sorted(failed["releases"]) == ["a", "b", "c"]
    assert (failed["current"], failed["previous"]) == ("b", "a")

    passed = _switch(tmp_path, new="c", old="b", previous="a", proven=("a", "b"))
    assert sorted(passed["releases"]) == ["b", "c"]


# --- a switch that throws


@pytest.mark.parametrize("step", ["register", "grant", "start"])
def test_a_switch_that_throws_goes_back(tmp_path: Path, step: str) -> None:
    found = _switch(tmp_path, new="b", old="a", proven=("a",), throws={step: 1})

    assert f"{step} refused" in found["error"]
    assert "Went back: release a is running again" in found["error"]
    assert found["current"] == "a"
    assert found["calls"][-1] == "start a ready=False"
    assert found["proven"] == ["a"]


@pytest.mark.parametrize("step", ["stop", "register", "grant", "start"])
def test_a_go_back_that_throws_too_says_what_is_running(
    tmp_path: Path, step: str
) -> None:
    found = _switch(tmp_path, new="b", old="a", proven=("a",), throws={step: 2})

    assert found["error"].count(f"{step} refused") == 2
    assert "Going back to release a failed too" in found["error"]
    # A service that could not be stopped is still the old worker.
    running = "A worker is running" if step == "stop" else "No worker is running"
    assert running in found["error"]


def test_a_service_left_stopped_by_choice_is_set_back_and_not_started(
    tmp_path: Path,
) -> None:
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        mode="Manual",
        state="Stopped",
        throws={"grant": 1},
    )

    assert "grant refused" in found["error"]
    assert "left stopped" in found["error"]
    assert found["current"] == "a"
    assert not [c for c in found["calls"] if c.startswith(("start", "mode"))]


def test_the_same_release_again_that_throws_is_set_up_again(tmp_path: Path) -> None:
    found = _switch(tmp_path, new="a", old="a", proven=("a",), throws={"register": 1})

    assert "register refused" in found["error"]
    assert "release a is running" in found["error"]
    assert found["calls"][-1] == "start a ready=False"


def test_a_first_install_that_throws_says_no_worker_runs(tmp_path: Path) -> None:
    found = _switch(tmp_path, new="a", mode="Absent", throws={"register": 1})

    assert "register refused" in found["error"]
    assert "no earlier release" in found["error"]
    assert "No worker is running" in found["error"]
    assert found["marker"] is True


def test_a_junction_planted_while_the_service_ran_is_not_followed(
    tmp_path: Path,
) -> None:
    canary = tmp_path / "canary"
    canary.mkdir()
    (canary / "worker.ready").write_text("keep")

    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        stop_does=f"""
$temp = Join-Path $DataRoot 'temp'
if (-not (Test-Link $temp)) {{
    Remove-Tree $temp
    New-Item -ItemType Junction -Path $temp -Target {_quoted(canary)} | Out-Null
}}""",
    )

    assert (canary / "worker.ready").read_text() == "keep"
    assert "is a link or junction" in found["error"]
    assert "No worker is running" in found["error"]
    assert not [c for c in found["calls"] if c.startswith(("register", "start"))]


def test_old_releases_that_cannot_be_removed_are_a_leftover(tmp_path: Path) -> None:
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        stop_does="function global:Remove-OldReleases { throw 'a file is in use' }",
    )

    assert found["error"] == ""
    assert found["current"] == "b"
    assert "b" in found["proven"]
    assert "a file is in use" in found["leftovers"]


# --- what a failed switch leaves for the next run


def test_a_worker_that_a_switch_stopped_is_started_by_the_next_run(
    tmp_path: Path,
) -> None:
    failed = _switch(
        tmp_path, new="b", old="a", proven=("a",), mode="Manual", throws={"grant": 2}
    )
    assert failed["owed"] is True

    again = _switch(
        tmp_path, new="b", old="a", proven=("a",), mode="Manual", state="Stopped"
    )
    assert again["error"] == ""
    assert "start b ready=False" in again["calls"]
    assert again["owed"] is False

    # Nothing is owed now: a service that was stopped by choice stays stopped.
    later = _switch(
        tmp_path, new="b", old="b", proven=("b",), mode="Manual", state="Stopped"
    )
    assert not [c for c in later["calls"] if c.startswith("start")]


def test_an_owed_restart_does_not_refuse_a_disabled_service(tmp_path: Path) -> None:
    _switch(tmp_path, new="b", old="a", proven=("a",), throws={"grant": 2})

    again = _switch(
        tmp_path, new="b", old="a", proven=("a",), mode="Disabled", state="Stopped"
    )

    assert again["error"] == ""
    assert not [c for c in again["calls"] if c.startswith(("start", "mode"))]


def test_a_worker_seen_to_stay_up_is_owed_no_restart(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        """
New-Item -ItemType Directory -Force (Join-Path $InstallRoot 'releases\\a') | Out-Null
$owed = Join-Path $InstallRoot 'restart-owed.txt'
Write-Utf8 $owed ''
function Get-ProcessesUnder($Folder) {
    New-Object PSObject -Property @{
        CommandLine = "python.exe $InstallRoot\\releases\\a\\workers\\windows\\launch.py"
        CreationDate = (Get-Date).AddMinutes(-5)
    }
}
Set-RunningReleaseProven
"owed=$(Test-Path $owed)"
""",
    )

    assert "owed=False" in said


def test_a_go_back_that_does_not_settle_does_not_deny_a_running_worker(
    tmp_path: Path,
) -> None:
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        failing=("a", "b"),
        unsettled=True,
    )

    assert "did not stay running either" in found["error"]
    assert "A worker is running" in found["error"]
    assert "no worker is running" not in found["error"].lower()


_DISK_FULL = "function global:Set-Proven($Id) { throw 'disk full' }"


def test_a_switch_that_cannot_be_recorded_says_what_runs(tmp_path: Path) -> None:
    found = _switch(tmp_path, new="b", old="a", proven=("a",), stop_does=_DISK_FULL)

    assert "release b" in found["error"] and "disk full" in found["error"]
    assert "A worker is running" in found["error"]


def test_a_go_back_that_cannot_be_recorded_keeps_why_it_went_back(
    tmp_path: Path,
) -> None:
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        failing=("b",),
        stop_does=_DISK_FULL,
    )

    assert "release b did not stay running" in found["error"]
    assert "disk full" in found["error"]
    assert "A worker is running" in found["error"]


@pytest.mark.parametrize("how", ["throws", "does not stay up"])
def test_a_first_install_that_fails_does_not_start_at_boot(
    tmp_path: Path, how: str
) -> None:
    found = _switch(
        tmp_path,
        new="a",
        mode="Absent",
        throws={"grant": 1} if how == "throws" else None,
        failing=() if how == "throws" else ("a",),
    )

    assert found["error"]
    assert found["calls"][-1] == "mode Manual"
    assert found["marker"] is True


@pytest.mark.parametrize("throws", [{"start": 1}, {"start": 2}])
def test_a_first_start_that_fails_with_a_release_before_does_not_start_at_boot(
    tmp_path: Path, throws: dict[str, int]
) -> None:
    # Installed without a config, then run again with one.
    _switch(tmp_path, new="a", mode="Absent", config=False)

    found = _switch(
        tmp_path, new="a", old="a", mode="Manual", state="Stopped", throws=throws
    )

    stayed = throws["start"] == 1  # set up once more, and it started
    assert found["calls"][-1] == ("start a ready=False" if stayed else "mode Manual")


def test_a_disabled_first_install_that_fails_keeps_its_start_type(
    tmp_path: Path,
) -> None:
    found = _switch(
        tmp_path, new="a", mode="Disabled", state="Stopped", throws={"grant": 1}
    )

    assert not [c for c in found["calls"] if c.startswith("mode")]


# --- access that the installer did not give


def test_access_added_by_hand_is_removed_and_the_workers_is_kept(
    tmp_path: Path,
) -> None:
    said = _run(
        tmp_path,
        """
function Get-FolderOwner($Path) { 'S-1-5-32-544' }
function Invoke-Native($Program, $Arguments) {}  # would lock this user out
$users = 'S-1-5-32-545'
$worker = Get-ServiceSid $ServiceName
$checker = Get-ServiceSid $CheckName
function Add-Entry($Path, $Sid) {
    $acl = [IO.Directory]::GetAccessControl($Path, 'Access')
    $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule(
        (New-Object Security.Principal.SecurityIdentifier($Sid)), 'ReadAndExecute',
        'ContainerInherit, ObjectInherit', 'None', 'Allow')))
    [IO.Directory]::SetAccessControl($Path, $acl)
}
function Held($Path, $Sid) {
    @((Get-Acl -LiteralPath $Path).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) |
        Where-Object { $_.IdentityReference.Value -eq $Sid }).Count
}
$folders = @($DataRoot) + @('config', 'logs', 'temp' | ForEach-Object { Join-Path $DataRoot $_ })
New-Item -ItemType Directory -Force $folders | Out-Null
$config = Join-Path $DataRoot 'config\\worker.json'
Write-Utf8 $config '{}'
foreach ($folder in $folders) {
    foreach ($sid in @($users, $worker, $checker, 'S-1-5-32-544', 'S-1-5-18')) { Add-Entry $folder $sid }
}
"before=$(Held $config $users)"
# As "icacls /inheritance:d" leaves one: its own copy of what it had inherited.
$logs = Join-Path $DataRoot 'logs'
$acl = [IO.Directory]::GetAccessControl($logs, 'Access')
$acl.SetAccessRuleProtection($true, $true)
[IO.Directory]::SetAccessControl($logs, $acl)
Initialize-DataFolders
"protected=$((Get-Acl -LiteralPath $logs).AreAccessRulesProtected)"
foreach ($folder in $folders + $config) { "users=$(Held $folder $users)" }
foreach ($folder in $folders) { "kept=$((Held $folder $worker) -gt 0 -and (Held $folder $checker) -gt 0)" }
""",
    )

    lines = said.split("\n")
    assert "before=0" not in lines
    assert "protected=False" in lines
    assert [x for x in lines if x.startswith("users=")] == ["users=0"] * 5
    assert [x for x in lines if x.startswith("kept=")] == ["kept=True"] * 4
    assert said.count("removed access") == 4 and "S-1-5-32-545" in said


# --- after a service is gone


def test_access_is_removed_for_a_service_that_is_not_registered(
    tmp_path: Path,
) -> None:
    # icacls refuses such a SID, and the check service is deleted before its grant.
    said = _run(
        tmp_path,
        """
New-Item -ItemType Directory -Force $DataRoot | Out-Null
$sid = New-Object Security.Principal.SecurityIdentifier((Get-ServiceSid 'bf-not-registered'))
$acl = [IO.Directory]::GetAccessControl($DataRoot, 'Access')
$acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid, 'ReadAndExecute', 'Allow')))
[IO.Directory]::SetAccessControl($DataRoot, $acl)
function Held { @((Get-Acl $DataRoot).GetAccessRules($true, $false, [Security.Principal.SecurityIdentifier]) | Where-Object { $_.IdentityReference -eq $sid }).Count }
"before=$(Held)"
Remove-Access $DataRoot $sid.Value
"after=$(Held)"
Remove-Access $DataRoot $sid.Value
"again=$(Held)"
""",
    )

    assert said.split() == ["before=1", "after=0", "again=0"]


def test_a_failed_clean_up_step_skips_none_and_hides_no_error(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        """
try {
    try { throw 'the check failed' }
    finally { Invoke-Cleanup @({ throw 'still held' }, { 'next step ran' }) }
} catch { "error: $($_.Exception.Message)" }
"left: $($Leftovers -join ';')"
""",
    )

    assert "next step ran" in said
    assert "error: the check failed" in said
    assert "left: still held" in said


def test_rollback_to_the_release_that_is_running_is_refused(tmp_path: Path) -> None:
    # An install killed between recording "previous" and naming the new release.
    said = _run(
        tmp_path,
        """
function Get-PreviousRelease { 'a' }
function Get-CurrentRelease { 'a' }
function Initialize-DataFolders { 'went on' }
try { Restore-Worker } catch { $_.Exception.Message }
""",
    )

    assert "no earlier release" in said
    assert "went on" not in said


def test_the_ci_script_run_directly_refuses_outside_ci() -> None:
    # Its guard on how it was run must hold after it dot-sources the installer. CI is
    # overridden: on a CI runner it would otherwise go ahead.
    done = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(WINDOWS / "check_native.ps1"),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={**os.environ, "CI": "false"},
    )

    assert done.returncode == 1
    assert "FAILED: for CI only" in done.stdout


# --- the check service, with the service manager replaced


@pytest.mark.parametrize("passes", [True, False])
def test_the_check_service_is_judged_and_always_removed(
    tmp_path: Path, passes: bool
) -> None:
    line = "ok: headless Chromium opens, sandboxed (renderer 0x0)"
    said = _run(
        tmp_path,
        f"""
$line = '{line if passes else "FAILED: headless Chromium: no sandbox"}'
function Get-FolderOwner($Path) {{ 'S-1-5-32-544' }}
function Get-ServiceSid($Name) {{ 'S-1-5-80-9-9-9' }}
function Remove-CheckService {{ 'removed the service' }}
function Invoke-Native($Program, $Arguments) {{
    if ($Arguments -contains 'start') {{
        Write-Utf8 (Join-Path $DataRoot 'check-temp\\browserfleet-check.out.log') $line
        Write-Utf8 (Join-Path $DataRoot 'check-temp\\browserfleet-check.wrapper.log') 'the wrapper said why'
    }}
}}
function Get-Wrapper {{ Join-Path $SourceRoot 'uv.lock' }}
function Register-Wrapper($Executable) {{}}
function Grant-Listing {{}}
function Grant-Folder {{}}
function Wait-Until {{}}
function Add-ProfileLeftovers($Name) {{ "profile of $Name" }}
function Remove-EventSource($Name) {{ "event source of $Name" }}
New-Item -ItemType Directory -Force $InstallRoot, $DataRoot | Out-Null
$release = Get-ReleasePath 'a'
New-Item -ItemType Directory -Force (Join-Path $release 'workers\\windows') | Out-Null
Copy-Item (Join-Path $SourceRoot 'workers\\windows\\browserfleet-worker.xml') (Join-Path $release 'workers\\windows')
try {{ Invoke-CheckService 'a'; 'passed' }} catch {{ "error: $($_.Exception.Message)" }}
"temp=$(Test-Path (Join-Path $DataRoot 'check-temp'))"
"folder=$(Test-Path (Join-Path $InstallRoot 'check-service'))"
""",
    )

    assert "temp=False" in said and "folder=False" in said
    assert "profile of browserfleet-check" in said
    assert "event source of browserfleet-check" in said
    assert ("passed" in said.split()) == passes
    assert ("the browser check failed" in said) != passes
    # What the wrapper logged is shown before it goes, on a failure only.
    assert ("the wrapper said why" in said) != passes
