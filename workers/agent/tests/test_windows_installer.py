# pyright: reportPrivateUsage=false
"""The decisions of ``workers/windows/install.ps1``, tried without administrator rights.

Everything that goes through the service manager is checked by
``workers/windows/check_native.ps1`` on a throwaway machine. These dot-source the
installer, which runs nothing, point it at folders of their own and replace what
needs elevation. The firewall is one in memory (``windows_scripts.py``).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import pytest
from browserfleet_worker.client import _check_proxy_setting
from browserfleet_worker.environments.windows_native import _browser_proxy
from proxy_cases import BYPASSES, PROXIES, SECRET
from windows_scripts import FIREWALL, GUARDED, quoted, run_functions

ROOT = Path(__file__).resolve().parents[3]
WINDOWS = ROOT / "workers" / "windows"
INSTALLER = WINDOWS / "install.ps1"
SCRIPTS = ("install.ps1", "check_native.ps1", "check_firewall.ps1")

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")


_quoted = quoted


def _run(tmp_path: Path, body: str, env: dict[str, str] | None = None) -> str:
    """What ``body`` prints, with the installer's functions defined and its two roots
    under ``tmp_path``. The space and the ampersand are deliberate."""
    return run_functions(
        tmp_path,
        [INSTALLER],
        f"$InstallRoot = {_quoted(tmp_path / 'Program Files & co')}\n"
        f"$DataRoot = {_quoted(tmp_path / 'data')}\n{body}",
        env,
    )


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


def test_no_test_can_reach_the_real_firewall(tmp_path: Path) -> None:
    # Every command of the scripts that could must have a stand-in that ends the run.
    found = _json(
        tmp_path,
        f"""
$scripts = @({", ".join(_quoted(WINDOWS / name) for name in SCRIPTS)})
$names = foreach ($script in $scripts) {{
    $tree = [Management.Automation.Language.Parser]::ParseFile($script, [ref]$null, [ref]$null)
    $tree.FindAll({{ $args[0] -is [Management.Automation.Language.CommandAst] }}, $true) |
        ForEach-Object {{ $_.GetCommandName() }}
}}
"""
        + _result("@($names | Select-Object -Unique)"),
    )
    risky = [
        name
        for name in found
        if "netfirewall" in name.lower()
        or "netadapter" in name.lower()
        or name.lower().startswith("netsh")
    ]
    assert {"New-NetFirewallRule", "Get-NetFirewallProfile"} <= set(risky)
    assert set(risky) <= set(GUARDED)

    # Also through a clean-up that goes on after any error.
    with pytest.raises(AssertionError, match="UNEXPECTED CALL: Get-NetFirewallRule"):
        _run(tmp_path, "Invoke-Cleanup @({ Remove-OrphanFirewallRules }); 'went on'")


# --- the PowerShell it was started from


def test_nothing_of_one_script_reaches_the_next(tmp_path: Path) -> None:
    # They share a process.
    look = r"""
"process=$PID"
"left=$((Test-Path function:Get-Left), (Test-Path alias:left), (Test-Path variable:left), (Test-Path variable:own), [bool]$env:BF_LEFT, [bool]$env:OS, (Test-Path variable:LASTEXITCODE))"
"folder=$((Get-Location).Path)"
"""
    before = _run(tmp_path, look)
    _run(
        tmp_path,
        look
        + """
function global:Get-Left {}
Set-Alias -Scope Global left Get-Item
$global:left = $own = 1
$env:BF_LEFT = 'x'; $env:OS = $null
Set-Location C:\\
cmd.exe /c exit 3
""",
    )
    after = _run(tmp_path, look)

    assert after == before
    assert "left=False False False False False True False" in after

    # One that fails, or ends the process, says so and is not the next one's trouble.
    with pytest.raises(AssertionError, match="on purpose"):
        _run(tmp_path, "'half'; throw 'on purpose'")
    with pytest.raises(AssertionError):
        _run(tmp_path, "[Environment]::Exit(3)")
    # "exit" ends only the script there, whatever its code: the rest did not run.
    for code in (0, 1):
        with pytest.raises(AssertionError, match="ended before its last line"):
            _run(tmp_path, f"'half'; exit {code}")
    assert "left=False False False False False True False" in _run(tmp_path, look)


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
        "param([switch]$Check, [switch]$Rollback, [string]$UvPath, [string]$Proxy, "
        "[string[]]$NoProxy, [switch]$ClearProxy)\n"
        '"edition=$($PSVersionTable.PSEdition) check=$Check rollback=$Rollback"\n'
        '"uv=$UvPath"\n'
        "\"proxy=$Proxy list=$($NoProxy -join '|') clear=$ClearProxy\"\n"
        "exit 7\n",
        encoding="utf-8-sig",
    )
    said = _run(
        tmp_path,
        f"""
$bound = @{{ Check = [switch]$true; Rollback = [switch]$false; UvPath = 'C:\\a b\\uv & co.exe'
    Proxy = 'http://[fd00::5]:3128'; NoProxy = [string[]]@('a.example', 'b.example:8443'); ClearProxy = [switch]$true }}
"exit=$(Invoke-InWindowsPowerShell {_quoted(other)} $bound)"
""",
    )

    assert "edition=Desktop check=True rollback=False" in said
    assert "uv=C:\\a b\\uv & co.exe" in said
    # As one text, which is how "-File" gives a list to the installer.
    assert (
        "proxy=http://[fd00::5]:3128 list=a.example,b.example:8443 clear=True" in said
    )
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


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="needs PowerShell 7")
def test_started_in_powershell_7_it_keeps_the_proxy_options() -> None:
    # -Check does not go with them, so this ends before anything is looked at.
    command = f"& {_quoted(INSTALLER)} -Check -Proxy http://proxy:3128 -NoProxy a.b,c.d"
    done = subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )

    assert "running it in Windows PowerShell" in done.stdout
    assert "-Proxy, -NoProxy" in done.stdout and "not with -Check" in done.stdout
    assert done.returncode == 1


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
    assert [e.text for e in service.iter("argument")][-2:] == [
        "C:\\rel\\workers\\windows\\check.py",
        "--all",
    ]


def test_the_worker_is_given_a_secrets_folder_with_rules(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        """
function Protect-File($Path) { "protected=$(Split-Path -Leaf $Path)" }
$folder = Get-SecretsFolder
Initialize-SecretsFolder  # nothing without the folder
"made=$(Test-Path $folder)"
New-Item -ItemType Directory -Force $folder | Out-Null
Write-Utf8 (Join-Path $folder 'portal') 'made-up-value'
Initialize-SecretsFolder
"rules=$([IO.File]::ReadAllText((Join-Path $folder 'secrets.json')))"
Write-Utf8 (Join-Path $folder 'secrets.json') 'of the operator'
Initialize-SecretsFolder
"kept=$([IO.File]::ReadAllText((Join-Path $folder 'secrets.json')))"
"given=$((Get-WorkerEnvironment (New-ProxySetting))['BROWSERFLEET_SECRETS_DIR'])"
""",
    )

    lines = said.split("\n")
    assert "made=False" in said
    assert 'rules={"version": 1, "secrets": {}}' in lines
    assert "kept=of the operator" in lines
    assert "protected=portal" in lines and "protected=secrets.json" in lines
    assert f"given={tmp_path / 'data' / 'secrets'}" in lines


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
# One that is kept and does not say its Python: which one to keep is not known.
$marker = Join-Path $InstallRoot 'releases\\c\\.complete'
$held = [IO.File]::Open($marker, 'Open', 'Read', 'None')
$refused = try { Remove-OldReleases 'c' 'b' } catch { $_.Exception.Message }
$held.Dispose()
$untouched = @(Get-ChildItem -Force (Join-Path $InstallRoot 'releases'), (Join-Path $InstallRoot 'python')).Count
Remove-OldReleases 'c' 'b'
"""
        + _result(
            "@{ refused = [string]$refused; untouched = $untouched; "
            "releases = @(Get-ChildItem -Force (Join-Path $InstallRoot 'releases') | ForEach-Object { $_.Name }); "
            "pythons = @(Get-ChildItem -Force (Join-Path $InstallRoot 'python') | ForEach-Object { $_.Name }) }"
        ),
    )

    assert "does not say its Python" in found["refused"] and found["untouched"] == 7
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


@pytest.mark.parametrize(
    "planted", ["config", "logs", "temp", "check-temp", "secrets", ""]
)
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
$script:release = $false
function Get-ServiceState($Name) { 'Absent' }
function Get-MountedHives { $script:mounted }
function Dismount-Hive($Key) {
    Write-Host "unload $Key"
    if ($script:refuse) {
        if ($script:release) { $script:mounted = @() }
        throw (New-Object UnauthorizedAccessException "reg unload HKU\\$Key exited 1: Access is denied.")
    }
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


def test_a_refused_unload_is_tried_once_and_warns(tmp_path: Path) -> None:
    said = _profile(
        tmp_path,
        0,
        "$null",
        """
function Start-Sleep { 'slept' }
$script:mounted = @('S-1-5-80-1', 'S-1-5-80-1_Classes')
$script:refuse = $true
$left = @(Remove-ServiceProfile 'browserfleet-worker')
"left=$($left -join ';') warnings=$($Warnings -join ';')"
"same=$($Warnings[0] -ceq (Get-LoadedProfileWarning 'browserfleet-worker' 'S-1-5-80-1'))"
""",
    )

    assert said.count("unload S-1-5-80-1") == 1
    assert "left= warnings=the profile of browserfleet-worker is still loaded" in said
    assert "same=True" in said


def test_a_refused_unload_that_windows_then_does_itself_goes_on(
    tmp_path: Path,
) -> None:
    said = _profile(
        tmp_path,
        0,
        "$null",
        """
$script:mounted = @('S-1-5-80-1')
$script:refuse = $true
$script:release = $true
$left = @(Remove-ServiceProfile 'browserfleet-worker' -DelaySeconds 0)
"left=$($left.Count) warnings=$($Warnings.Count) removed=$($script:removed)"
""",
    )

    assert "left=0 warnings=0 removed=1" in said


def test_another_unload_error_keeps_its_tries(tmp_path: Path) -> None:
    said = _profile(
        tmp_path,
        0,
        "$null",
        """
$script:mounted = @('S-1-5-80-1')
function Dismount-Hive($Key) { Write-Host "unload $Key"; throw 'reg.exe was not found' }
$left = @(Remove-ServiceProfile 'browserfleet-worker' -Tries 4 -DelaySeconds 0)
"left=$($left.Count) warnings=$($Warnings.Count)"
""",
    )

    assert said.count("unload S-1-5-80-1") == 4
    assert "left=0 warnings=1" in said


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
try { Dismount-Hive 'S-1-5-80-1-2-3' } catch [UnauthorizedAccessException] { $_.Exception.Message }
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
    New-Process 11 'python.exe' "$InstallRoot\python\python.exe --proxy-server=http://p:1 --proxy-bypass-list=q asks Egress.Example"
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
[void]$ProxyNames.Add('egress.example')
"returned=$(@(Show-ProfileHolders 'S-1-5-80-1').Count)"
""",
    )

    assert "mounted hives: S-1-5-80-1" in said
    asked = [line for line in said.splitlines() if line.startswith("asked ")]
    assert asked == ["asked 11", "asked 14", "asked 16"]
    assert "running as the account: 11 python.exe" in said
    # A browser's command line has the proxy in it.
    hidden = "--proxy-server=[redacted] --proxy-bypass-list=[redacted] asks [redacted]"
    assert hidden in said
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
    guarded: tuple[str, ...] | None = None,
    old_check: tuple[str, ...] = (),
    stored: str | None = None,
    applied: str = "",
    bad: tuple[str, ...] = (),
    machine: dict[str, str] | None = None,
    again: bool = False,
    then: str = "Set-Release $new",
) -> Any:
    """``throws`` is how many times the stand-in for "rules", "stop", "store",
    "register", "grant" or "start" throws before it works. ``stop_does`` is run by the stand-in for the stop,
    as something the service does before it goes. With ``unsettled`` a service that does
    not stay up is still Running when that is said.

    ``guarded`` are the releases that have their firewall rules before; by default the
    new and the old one, as after a check. ``old_check`` are releases from before
    check.py had --all. ``then`` is the action.

    ``stored`` is the text of proxy.json before and ``applied`` the proxy in the old
    release's definition; a worker does not stay up with a proxy in ``bad``. ``machine``
    are the machine's variables. With ``again`` the folders are as the run before in the
    same ``tmp_path`` left them, and ``old`` and ``previous`` are only built.

    Whatever the test is about: when the service is stopped, the release that its
    definition names has all its rules, and so has each release that is started."""

    def array(values: tuple[str, ...]) -> str:
        return "@(" + ", ".join(_quoted(value) for value in values) + ")"

    if guarded is None:
        guarded = tuple(dict.fromkeys(name for name in (new, old) if name))
    found = _json(
        tmp_path,
        FIREWALL
        + f"""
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
    $source = if ({array(old_check)} -contains $id) {{ '["--blocked"]' }} else {{ '["--all"]' }}
    Write-Utf8 (Join-Path $release 'workers\\windows\\check.py') $source
    foreach ($program in @((Get-ReleasePython $id), (Join-Path $release '.venv\\Lib\\site-packages\\playwright\\driver\\node.exe'),
            (Join-Path $release 'browsers\\shell\\chrome-headless-shell.exe'))) {{
        New-Item -ItemType Directory -Force (Split-Path $program) | Out-Null
        Write-Utf8 $program ''
    }}
    if ($proven -contains $id) {{ Write-Utf8 (Join-Path $release '.proven') '' }}
}}
New-Item -ItemType Directory -Force (Join-Path $InstallRoot 'service'), (Join-Path $DataRoot 'config'), (Join-Path $DataRoot 'logs'), (Join-Path $DataRoot 'temp') | Out-Null
if (${str(config).lower()}) {{ Write-Utf8 (Join-Path $DataRoot 'config\\worker.json') '{{}}' }}
$again = ${str(again).lower()}
$applied = {_quoted(applied)}
$bad = {array(bad)}
$extra = if ($applied) {{ Get-ProxyEnvironment (New-ProxySetting $applied) }} else {{ @{{}} }}
if ($old -and -not $again) {{ Write-Definition (New-Definition (Get-ReleasePython $old) (Get-ReleasePath $old) $DataRoot $extra) }}
if ($previous -and -not $again) {{ Set-PreviousRelease $previous }}
$proxyFile = Join-Path $DataRoot 'proxy.json'
{f"Write-Utf8 $proxyFile {_quoted(stored)}" if stored is not None else ""}
$machine = @{{ {"; ".join(f"{k} = {_quoted(v)}" for k, v in (machine or {}).items())} }}
function Get-MachineVariable($Name) {{ $machine[$Name] }}
function Protect-File($Path) {{}}
Write-Utf8 (Join-Path $DataRoot 'logs\\browserfleet-worker.wrapper.log') 'old'
Write-Utf8 (Join-Path $DataRoot 'temp\\worker.ready') '1'

function Test-Guarded($Id) {{
    $good = @($script:rules | Where-Object {{ Test-BlockingRule $_ }} | ForEach-Object {{ $_.Name }})
    $names = @(Get-ExpectedRule $Id -Present | ForEach-Object {{ $_.Name }})
    $names.Count -gt 0 -and @($names | Where-Object {{ $good -notcontains $_ }}).Count -eq 0
}}
foreach ($id in {array(guarded)}) {{ Add-BrowserFleetFirewallRules $id | Out-Null }}
$script:steps = New-Object Collections.ArrayList
$script:unguarded = New-Object Collections.ArrayList
function Note($What) {{ [void]$script:steps.Add($What) }}
# The proxy in proxy.json, the one it takes the place of, and the definition's.
function Get-Proxies {{
    $text = if (Test-Path $proxyFile) {{ [IO.File]::ReadAllText($proxyFile) }} else {{ '{{"url":""}}' }}
    $data = try {{ ConvertFrom-Json $text }} catch {{ New-Object PSObject -Property @{{ url = 'damaged' }} }}
    $before = if ($data.PSObject.Properties['before']) {{ " before=$($data.before.url)" }}
    "file=$($data.url)$before service=$((Get-AppliedProxy).Url)"
}}
$script:proxies = New-Object Collections.ArrayList
$write = ${{function:Write-ProxyFile}}
function Write-ProxyFile($Text) {{ Note 'store'; Fail 'store'; & $write $Text }}
# The run ends here, as if it was killed.
function Stop-Here {{
    $state = @{{ calls = @($script:steps); proxies = (Get-Proxies); current = (Get-CurrentRelease)
        owed = (Test-Path (Join-Path $InstallRoot 'restart-owed.txt')) }}
    [Console]::Out.WriteLine("RESULT $(ConvertTo-Json -Compress $state)"); [Console]::Out.Flush()
    [Environment]::Exit(0)
}}
$add = ${{function:Add-BrowserFleetFirewallRules}}
function Add-BrowserFleetFirewallRules($Id, [switch]$Present) {{
    Note "rules $Id"
    Fail 'rules'
    & $add $Id -Present:$Present
}}
function Get-FolderOwner($Path) {{ 'S-1-5-32-544' }}
function Get-ServiceMode($Name) {{ $mode }}
function Get-ServiceState($Name) {{ if ($script:registered) {{ $script:state }} else {{ 'Absent' }} }}
function Set-RunningReleaseProven {{}}
function Stop-WorkerService {{
    Note 'stop'
    $current = Get-CurrentRelease
    # Windows cannot start it from here on if there is no service.
    if ($script:registered -and $current -and -not (Test-Guarded $current)) {{ [void]$script:unguarded.Add("stopping $current") }}
    Fail 'stop'
    $script:state = 'Stopped'; {stop_does} }}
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
    if (-not (Test-Guarded $current)) {{ [void]$script:unguarded.Add("starting $current") }}
    [void]$script:proxies.Add("$current $(Get-Proxies)")
    Fail 'start'
    $stays = $failing -notcontains $current -and $bad -notcontains (Get-AppliedProxy).Url
    $script:state = if (${str(unsettled).lower()} -or $stays) {{ 'Running' }} else {{ 'Stopped' }}
    return $stays
}}
function Show-WorkerLog {{}}
$message = ''
try {{ {then} }} catch {{ $message = $_.Exception.Message }}
"""
        + _result(
            "@{ calls = @($script:steps); error = $message; current = (Get-CurrentRelease); "
            "warnings = ($Warnings -join ';'); unguarded = @($script:unguarded); "
            "rules = @($script:rules | ForEach-Object { Split-Path -Leaf $_.Group } | Sort-Object -Unique); "
            "previous = (Get-PreviousRelease); "
            "releases = @(Get-ChildItem (Join-Path $InstallRoot 'releases') | ForEach-Object { $_.Name }); "
            "proven = @(Get-ProvenReleases); "
            "leftovers = ($Leftovers -join ';'); "
            "marker = (Test-Path (Join-Path $InstallRoot 'not-started.txt')); "
            "owed = (Test-Path (Join-Path $InstallRoot 'restart-owed.txt')); "
            "starts = @($script:proxies); proxies = (Get-Proxies) }"
        ),
    )
    assert found.get("unguarded", []) == []
    return found


def test_an_update_stops_clears_registers_grants_then_starts(tmp_path: Path) -> None:
    found = _switch(tmp_path, new="b", old="a", proven=("a",))

    assert found["error"] == ""
    assert found["calls"] == [
        "rules b",  # before anything is touched
        "rules b",  # with the definition, as at every switch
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


# --- the firewall rules at a switch


def _steps(found: Any) -> list[str]:
    return [call.split(" ready=")[0] for call in found["calls"]]


def test_a_release_gone_back_to_has_its_rules_before_the_stop(tmp_path: Path) -> None:
    # As one that an installer with no rules had put there.
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        failing=("b",),
        guarded=("b",),
        # Not what this is about: the release that is replaced had none either.
        stop_does="$script:unguarded.Clear()",
    )

    assert "Went back" in found["error"]
    steps = _steps(found)
    back = steps[steps.index("start b") :]
    assert back[:3] == ["start b", "rules a", "stop"] and back[-1] == "start a"
    assert found["rules"] == ["a", "b"]


def test_a_release_whose_rules_cannot_be_made_is_not_gone_back_to(
    tmp_path: Path,
) -> None:
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        failing=("b",),
        stop_does="$script:throws['rules'] = 1",
    )

    assert "release b did not stay running" in found["error"]
    assert "Going back to release a failed too: rules refused" in found["error"]
    assert "No worker is running" in found["error"]
    assert "start a" not in _steps(found)
    assert found["current"] == "b"


def test_going_back_to_a_release_without_the_block_check_warns(tmp_path: Path) -> None:
    found = _switch(
        tmp_path, new="b", old="a", proven=("a",), failing=("b",), old_check=("a",)
    )

    assert "Went back: release a is running again" in found["error"]
    assert (
        "release a is from before the check of the firewall rules"
        in (found["warnings"])
    )
    assert "PLAYWRIGHT_NODEJS_PATH" in found["warnings"]

    later = _switch(tmp_path, new="b", old="a", proven=("a",), failing=("b",))
    assert later["warnings"] == ""


def test_rules_go_with_their_folder_once_the_new_release_stays_up(
    tmp_path: Path,
) -> None:
    three: dict[str, Any] = {
        "new": "c",
        "old": "b",
        "previous": "a",
        "proven": ("a", "b"),
    }
    failed = _switch(tmp_path, **three, failing=("c",), guarded=("a", "b", "c"))
    assert failed["rules"] == ["a", "b", "c"]

    passed = _switch(tmp_path, **three, guarded=("a", "b", "c"))
    assert passed["rules"] == ["b", "c"]


def test_a_release_that_cannot_be_deleted_keeps_its_rules(tmp_path: Path) -> None:
    found = _switch(
        tmp_path,
        new="c",
        old="b",
        previous="a",
        proven=("a", "b"),
        guarded=("a", "b", "c"),
        stop_does="function script:Remove-OldReleases { throw 'a file is in use' }",
    )

    assert "a file is in use" in found["leftovers"]
    assert found["rules"] == ["a", "b", "c"]


def test_the_ci_scripts_go_back_step_takes_the_rules_away_in_time(
    tmp_path: Path,
) -> None:
    # Its own lines, around the real switch: it runs only in CI, and a name that a
    # function in between also uses would make it take nothing away.
    script = (WINDOWS / "check_native.ps1").read_text(encoding="utf-8")
    start = script.index("    $showLogAsBefore =")
    lines = script[start : script.index("    Assert-Worker", start)]
    assert "Step-Installer 'Install' 1 'Went back'" in lines

    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        failing=("b",),
        then=f"""
function Step-Installer {{ Set-Release $new 6>&1 | ForEach-Object {{ [void]$steps.Add("said $_") }} }}
function Invoke-Step($first) {{
{lines}
}}
Invoke-Step 'a'""",
    )

    assert "Went back: release a is running again" in found["error"]
    said = [call for call in found["calls"] if call.startswith("said ")]
    assert "said took away the rules of a" in said
    assert len(
        [s for s in said if s.startswith("said firewall rule of release a made")]
    )
    assert found["rules"] == ["a", "b"]


@pytest.mark.parametrize(
    ("change", "complaint"),
    [
        ("", ""),
        ("$script:rules[0].Enabled = 'False'", "release r1 lacks 1 of its 8"),
        ("$script:rules = @($script:rules | Select-Object -SkipLast 1)", "r2 lacks 1"),
        (
            "Add-Other 'x' \"$RuleGroup $InstallRoot\\releases\\r3\"",
            "rules are left of",
        ),
        ("Add-Other 'x' 'Another'", ""),
    ],
)
def test_the_ci_script_notices_a_missing_or_a_left_rule(
    tmp_path: Path, change: str, complaint: str
) -> None:
    _built(tmp_path, "r1")
    _built(tmp_path, "r2")

    said = run_functions(
        tmp_path,
        [WINDOWS / "check_native.ps1"],
        f"""{FIREWALL}
$InstallRoot = {_quoted(tmp_path / "Program Files & co")}
function Get-CurrentRelease {{ 'r1' }}
function Get-PreviousRelease {{ 'r2' }}
{_OTHERS}
Add-BrowserFleetFirewallRules 'r1' | Out-Null
Add-BrowserFleetFirewallRules 'r2' | Out-Null
$script:rules = @($script:rules | Where-Object {{ $_.Name -like 'browserfleet-*' }})
{change}
try {{ Assert-Rules; 'accepted' }} catch {{ $_.Exception.Message }}
""",
    )

    assert (complaint in said) if complaint else said.strip() == "accepted"
    assert ("accepted" in said) == (not complaint)


# What is around the switch, with the slow and the elevated parts replaced.
_ACTIONS = """
function Get-Uv { 'uv' }
function Initialize-DataFolders { Note 'folders' }
function Protect-ConfigFile {}
function Invoke-Native($Program, $Arguments) {}
function New-Release($Uv) { Note 'build'; $new }
function Invoke-CheckService($Id) {
    Note "check $Id guarded=$(Test-Guarded $Id)"
    Fail 'check'
}
"""


def test_rules_are_ensured_before_the_check(tmp_path: Path) -> None:
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        guarded=(),
        then=_ACTIONS + "Install-Worker",
    )

    assert found["error"] == ""
    # The current release's too, before anything stops it.
    assert _steps(found)[:8] == [
        "folders",
        "build",
        "rules b",
        "rules a",
        "check b guarded=True",
        "rules b",
        "rules b",
        "stop",
    ]
    assert found["rules"] == ["a", "b"]


def test_a_rollback_ensures_both_releases_rules(tmp_path: Path) -> None:
    found = _switch(
        tmp_path,
        new="",
        old="b",
        previous="a",
        proven=("a", "b"),
        guarded=(),
        then=_ACTIONS + "Restore-Worker",
    )

    assert found["error"] == ""
    assert _steps(found)[:4] == [
        "folders",
        "rules a",
        "rules b",
        "check a guarded=True",
    ]
    assert found["current"] == "a"


def test_an_update_killed_after_the_stop_leaves_the_old_release_its_rules(
    tmp_path: Path,
) -> None:
    # The old one had none, and its definition is what Windows starts at the next boot.
    found = _json_of_a_killed_run(
        tmp_path, then=_ACTIONS + "Install-Worker", new="b", old="a"
    )
    assert found == {"current": "a", "guarded": True, "owed": True}


def test_a_rollback_killed_after_the_stop_leaves_the_current_one_its_rules(
    tmp_path: Path,
) -> None:
    found = _json_of_a_killed_run(
        tmp_path, then=_ACTIONS + "Restore-Worker", new="", old="b", previous="a"
    )
    assert found == {"current": "b", "guarded": True, "owed": True}


def _json_of_a_killed_run(tmp_path: Path, **options: Any) -> Any:
    """What holds when the run ends in the middle, just after the worker stopped."""
    return _switch(
        tmp_path,
        proven=("a", "b"),
        guarded=(),
        stop_does="""
$current = Get-CurrentRelease
$state = @{ current = $current; guarded = (Test-Guarded $current)
    owed = (Test-Path (Join-Path $InstallRoot 'restart-owed.txt')) }
[Console]::Out.WriteLine("RESULT $(ConvertTo-Json -Compress $state)"); [Console]::Out.Flush()
[Environment]::Exit(0)""",
        **options,
    )


@pytest.mark.parametrize(
    ("lost", "rules"),
    [
        # An antivirus took its browser: what is left of it still gets its rules.
        ("\\browsers", ["a", "b"]),
        ("", ["b"]),
    ],
)
def test_a_damaged_current_release_can_be_replaced(
    tmp_path: Path, lost: str, rules: list[str]
) -> None:
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        guarded=(),
        then=_ACTIONS
        + f"""
Remove-Tree "$(Get-ReleasePath 'a'){lost}"
function Test-Guarded($Id) {{ $true }}  # there may be nothing to guard
Install-Worker""",
    )

    assert found["error"] == ""
    assert found["current"] == "b" and found["rules"] == rules


_UNFINISHED = """
Remove-Item (Join-Path (Get-ReleasePath $old) '.complete')
"""


@pytest.mark.parametrize("state", ["Running", "Stopped"])
@pytest.mark.parametrize("action", ["Install-Worker", "Restore-Worker"])
def test_a_registered_release_that_does_not_name_its_python_stops_the_run(
    tmp_path: Path, action: str, state: str
) -> None:
    # Its definition does, so it can still be started, by a program no rule names.
    found = _switch(
        tmp_path,
        new="c" if action == "Install-Worker" else "",
        old="b",
        previous="a",
        proven=("a", "b"),
        state=state,
        guarded=(),
        then=f"{_ACTIONS}{_UNFINISHED}{action}",
    )

    assert "no .complete file" in found["error"]
    assert "nothing was switched" in found["error"]
    assert "install.ps1 -Uninstall" in found["error"]  # the way out
    assert "stop" not in found["calls"]
    assert found["current"] == "b"


# The real New-Release, with only the downloads replaced.
_REAL_BUILD = f"""
$realBuild = ${{function:New-Release}}
{_ACTIONS}
${{function:New-Release}} = $realBuild
function Get-ReleaseId($Folder) {{ $new }}
function Install-Python($Uv) {{ Note 'python'; Get-ReleasePython $new }}
function Install-Dependencies($Uv, $Python, $Release) {{
    Note 'build'
    foreach ($program in @('.venv\\Lib\\site-packages\\playwright\\driver\\node.exe', 'browsers\\shell\\chrome-headless-shell.exe')) {{
        New-Item -ItemType Directory -Force (Split-Path (Join-Path $Release $program)) | Out-Null
        Write-Utf8 (Join-Path $Release $program) 'rebuilt'
    }}
}}
function Get-FileList($Id) {{
    @(Get-ChildItem -LiteralPath (Get-ReleasePath $Id) -Recurse -File -Force -ErrorAction SilentlyContinue |
            ForEach-Object {{ "$($_.FullName) $($_.Length)" }} | Sort-Object) -join ';'
}}
"""


# A disk that was full, or a file that something keeps for itself.
_MARKERS = {
    "gone": "Remove-Item $marker",
    "empty": "Write-Utf8 $marker ''",
    "no version": "Write-Utf8 $marker 'x'",
    "locked": "$held = [IO.File]::Open($marker, 'Open', 'Read', 'None')",
}


@pytest.mark.parametrize("lost", [*_MARKERS, "release"])
@pytest.mark.parametrize("state", ["Running", "Stopped"])
def test_a_release_that_the_service_names_is_never_built_again(
    tmp_path: Path, state: str, lost: str
) -> None:
    # The same checkout again. Windows does not delete a program that runs, so it would
    # go half way; and Windows can start the service while the release is being built.
    found = _switch(
        tmp_path,
        new="a",
        old="a",
        proven=("a",),
        state=state,
        then=_REAL_BUILD
        + f"""
$marker = Join-Path (Get-ReleasePath 'a') '.complete'
{_MARKERS.get(lost, "Remove-Tree (Get-ReleasePath 'a')")}
$before = Get-FileList 'a'
$node = Join-Path (Get-ReleasePath 'a') '.venv\\Lib\\site-packages\\playwright\\driver\\node.exe'
$used = if ($script:state -eq 'Running' -and (Test-Path -LiteralPath $node)) {{ [IO.File]::Open($node, 'Open', 'Read', 'Read') }}
try {{ Install-Worker }} finally {{
    if ($used) {{ $used.Dispose() }}
    Note "untouched=$($before -ceq (Get-FileList 'a'))"
}}""",
    )

    assert found["calls"] == ["folders", "untouched=True"]
    assert "has no .complete file" in found["error"]
    assert "othing was built or switched" in found["error"]
    assert "install.ps1 -Uninstall" in found["error"]  # the way out
    assert found["current"] == "a"
    assert ".staging" not in found["releases"]


def test_what_an_uninstall_left_of_the_same_release_is_built_again(
    tmp_path: Path,
) -> None:
    found = _switch(
        tmp_path,
        new="a",
        old="a",
        mode="Absent",
        guarded=(),
        then=f"{_REAL_BUILD}{_UNFINISHED}Install-Worker",
    )

    assert found["error"] == ""
    assert _steps(found)[:5] == [
        "folders",
        "python",
        "build",
        "rules a",
        "check a guarded=True",
    ]
    assert "start a" in _steps(found)


@pytest.mark.parametrize("marker", ["gone", "empty", "no version"])
def test_a_build_that_was_cut_off_is_built_again(tmp_path: Path, marker: str) -> None:
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        guarded=("a",),
        then=_REAL_BUILD
        + f"""
$marker = Join-Path (Get-ReleasePath 'b') '.complete'
{_MARKERS[marker]}
"""
        + """
Write-Utf8 (Join-Path (Get-ReleasePath 'b') 'half.txt') ''
Install-Worker
Note "half=$(Test-Path (Join-Path (Get-ReleasePath 'b') 'half.txt'))"
""",
    )

    assert found["error"] == ""
    assert "build" in found["calls"] and found["calls"][-1] == "half=False"
    assert (found["current"], found["previous"]) == ("b", "a")


@pytest.mark.parametrize("mode", ["Auto", "Absent"])
def test_checking_a_release_without_its_complete_file_names_the_way_out(
    tmp_path: Path, mode: str
) -> None:
    found = _switch(
        tmp_path,
        new="",
        old="a",
        proven=("a",),
        mode=mode,
        guarded=(),
        then=f"{_ACTIONS}{_UNFINISHED}Test-Worker",
    )

    assert "no .complete file" in found["error"]
    # Without the service nothing can start it, and a plain install is enough.
    assert ("install.ps1 -Uninstall" in found["error"]) == (mode == "Auto")
    assert found["calls"] == ["folders", "rules a"]


def test_rules_that_windows_refuses_are_not_answered_with_an_uninstall(
    tmp_path: Path,
) -> None:
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        guarded=("b",),
        then=_ACTIONS
        + "$script:refuseNew = { param($Program) $Program -like '*\\a\\*' }\n"
        + "Install-Worker",
    )

    assert "refused" in found["error"] and "nothing was switched" in found["error"]
    assert "-Uninstall" not in found["error"]


def test_an_install_after_a_half_finished_uninstall_replaces_what_is_left(
    tmp_path: Path,
) -> None:
    # The service is gone; its definition and a part of its release are not.
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        mode="Absent",
        guarded=(),
        then=f"{_ACTIONS}{_UNFINISHED}Install-Worker",
    )

    assert found["error"] == ""
    assert "start b" in _steps(found) and "start a" not in _steps(found)
    assert (found["current"], found["releases"]) == ("b", ["b"])
    assert found["rules"] == ["b"]


def test_what_an_uninstall_left_is_not_started_without_its_rules(
    tmp_path: Path,
) -> None:
    left: dict[str, Any] = {
        "new": "b",
        "old": "a",
        "proven": ("a",),
        "failing": ("b",),
        "mode": "Absent",
        "guarded": (),
    }
    for run in ("1", "2"):
        (tmp_path / run).mkdir()
    # No rules can be made for it, so it is not gone back to, also if a restart is owed.
    owed = "Write-Utf8 (Join-Path $InstallRoot 'restart-owed.txt') ''\n"
    partly = _switch(
        tmp_path / "1", **left, then=f"{_ACTIONS}{_UNFINISHED}{owed}Install-Worker"
    )
    assert "Going back to release a failed too" in partly["error"]
    assert "start b" in _steps(partly) and "start a" not in _steps(partly)
    assert partly["current"] == "b"
    assert partly["owed"] is True and partly["marker"] is True

    # A whole one gets them first. The harness looks at the rules of each start.
    whole = _switch(tmp_path / "2", **left, then=_ACTIONS + "Install-Worker")
    assert "Went back: release a is running again" in whole["error"]
    steps = _steps(whole)
    assert steps.index("start b") < steps.index("rules a") < steps.index("start a")
    assert whole["rules"] == ["a", "b"]


@pytest.mark.parametrize("failing", ["check", "rules"])
def test_a_failure_before_the_switch_leaves_the_worker_alone(
    tmp_path: Path, failing: str
) -> None:
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        guarded=("a",),
        throws={failing: 1},
        then=_ACTIONS + "Install-Worker",
    )

    assert "nothing was switched" in found["error"]
    assert f"{failing} refused" in found["error"]
    assert "stop" not in found["calls"]
    assert found["current"] == "a" and "a" in found["rules"]


# Refused after the check passed: the switch's own first look at the rules.
_RULES_FAIL_AT_THE_SWITCH = (
    _ACTIONS
    + """
function Invoke-CheckService($Id) { Note "check $Id"; $script:throws['rules'] = 1 }
"""
)


def test_rules_that_fail_at_the_switch_leave_the_worker_alone(tmp_path: Path) -> None:
    found = _switch(
        tmp_path,
        new="b",
        old="a",
        proven=("a",),
        then=_RULES_FAIL_AT_THE_SWITCH
        + """
$env:PROCESSOR_ARCHITECTURE = 'AMD64'
function Test-Elevated { $true }
$InstallerLock = "Local\\browserfleet-test-$([guid]::NewGuid())"
$said = @(Invoke-Installer 'Install' 6>&1 | ForEach-Object { "$_" })
Note "exit $($said[-1])"
throw ($said -like 'ERROR: *' -join ';')""",
    )

    assert found["calls"][-1] == "exit 1"
    assert "rules refused" in found["error"]
    assert "othing was switched" in found["error"]
    assert "A worker is running" in found["error"]
    assert "back" not in found["error"]
    assert not {"stop", "register", "grant", "start"} & {
        call.split()[0] for call in found["calls"]
    }
    assert (found["current"], found["owed"], found["marker"]) == ("a", False, False)


def test_rules_that_fail_at_the_switch_keep_an_owed_restart(tmp_path: Path) -> None:
    cut_off: dict[str, Any] = {
        "new": "b",
        "old": "a",
        "proven": ("a",),
        "mode": "Manual",
        "state": "Stopped",
    }
    found = _switch(
        tmp_path,
        **cut_off,
        then=_RULES_FAIL_AT_THE_SWITCH
        + "Write-Utf8 (Join-Path $InstallRoot 'restart-owed.txt') ''\nInstall-Worker",
    )
    assert "rules refused" in found["error"]
    assert "No worker is running" in found["error"]
    assert "stop" not in found["calls"]
    assert found["owed"] is True

    again = _switch(tmp_path, **cut_off, then=_ACTIONS + "Install-Worker")
    assert again["error"] == ""
    assert "start b" in _steps(again)
    assert again["owed"] is False


def test_rollback_to_a_release_without_the_block_check_is_refused_untouched(
    tmp_path: Path,
) -> None:
    found = _switch(
        tmp_path,
        new="",
        old="b",
        previous="a",
        proven=("a", "b"),
        old_check=("a",),
        then=_ACTIONS + "Restore-Worker",
    )

    assert "Install a newer release" in found["error"]
    assert found["calls"] == []
    assert found["current"] == "b"


def test_checking_a_release_without_the_block_check_gives_it_rules_and_fails(
    tmp_path: Path,
) -> None:
    found = _switch(
        tmp_path,
        new="",
        old="a",
        proven=("a",),
        guarded=(),
        old_check=("a",),
        then=_ACTIONS + "Test-Worker",
    )

    assert "Update: run install.ps1" in found["error"]
    assert found["calls"] == ["folders", "rules a"]
    assert found["rules"] == ["a"]


@pytest.mark.parametrize("action", ["Install-Worker", "Test-Worker", "Restore-Worker"])
def test_an_unusable_firewall_is_refused_before_the_build(
    tmp_path: Path, action: str
) -> None:
    found = _switch(
        tmp_path,
        new="c" if action == "Install-Worker" else "",
        old="b",
        previous="a",
        proven=("a", "b"),
        then=f"{_ACTIONS}\n$script:profiles[2].Enabled = 'False'\n{action}",
    )

    assert "it is off for Public networks" in found["error"]
    assert not {"build", "stop", "check"} & {c.split()[0] for c in found["calls"]}


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("$script:profiles[0].Enabled = 'False'", "it is off for Domain networks"),
        ("$script:profiles[1].Enabled = 'NotConfigured'", "off for Private networks"),
        (
            "$script:profiles[2].AllowLocalFirewallRules = 'False'",
            "a policy ignores local rules for Public networks",
        ),
        ("$script:profiles = @()", "its settings for Domain networks cannot be read"),
        (
            "function Get-NetFirewallProfile { throw 'the service is not running' }",
            (
                "does not answer, so nothing would keep job pages off cloud metadata "
                "services: the service is not running"
            ),
        ),
        ("$script:profiles[0].AllowLocalFirewallRules = 'True'", ""),
    ],
)
def test_what_makes_a_firewall_unusable(
    tmp_path: Path, change: str, reason: str
) -> None:
    said = _run(
        tmp_path,
        f"{FIREWALL}\n{change}\n"
        "try { Assert-FirewallUsable; 'usable' } catch { $_.Exception.Message }",
    )

    assert (reason in said) if reason else said.strip() == "usable"
    assert ("usable" in said.split()) == (not reason)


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
        stop_does="function script:Remove-OldReleases { throw 'a file is in use' }",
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


_DISK_FULL = "function script:Set-Proven($Id) { throw 'disk full' }"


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


@pytest.mark.parametrize("marker", ["gone", "empty"])
def test_an_unfinished_release_is_none_to_go_back_to(
    tmp_path: Path, marker: str
) -> None:
    found = _switch(
        tmp_path,
        new="",
        old="b",
        previous="a",
        proven=("a", "b"),
        then=f"""{_ACTIONS}
$marker = Join-Path (Get-ReleasePath 'a') '.complete'
{_MARKERS[marker]}
Restore-Worker""",
    )

    assert "no earlier release" in found["error"]
    assert found["calls"] == [] and found["current"] == "b"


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


_SANDBOX_OK = "ok: headless Chromium opens, sandboxed (renderer 0x0)"
_BLOCK_OK = "ok: link-local IPv4 (169.254.169.254) is blocked: net::ERR"
_ALL_OK = "ok: every check passed"


@pytest.mark.parametrize(
    ("lines", "passes"),
    [
        ([_SANDBOX_OK, _BLOCK_OK, _ALL_OK, ""], True),
        (["FAILED: headless Chromium: no sandbox", _BLOCK_OK], False),
        ([_SANDBOX_OK, "FAILED: link-local IPv4 is not blocked"], False),
        # What a release from before --all printed, or one that was cut off.
        ([_SANDBOX_OK], False),
        ([_SANDBOX_OK, _BLOCK_OK], False),
        ([], False),
        # Neither may hide a failure.
        (["FAILED: link-local IPv6", _ALL_OK], False),
        ([_ALL_OK, "Traceback"], False),
    ],
)
def test_the_check_service_is_judged_and_always_removed(
    tmp_path: Path, lines: list[str], passes: bool
) -> None:
    said = _run(
        tmp_path,
        f"""
$line = @({", ".join(_quoted(line) for line in lines)}) -join "`r`n"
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
function Register-Wrapper($Executable) {{
    [IO.File]::ReadAllText([IO.Path]::ChangeExtension($Executable, '.xml')) -match 'PROXY_URL" value="([^"]*)' | Out-Null
    "given the proxy $($Matches[1])"
}}
function Grant-Listing {{}}
function Grant-Folder {{}}
function Wait-Until {{}}
function Add-ProfileLeftovers($Name) {{ "profile of $Name" }}
function Remove-EventSource($Name) {{ "event source of $Name" }}
New-Item -ItemType Directory -Force $InstallRoot, $DataRoot | Out-Null
$release = Get-ReleasePath 'a'
New-Item -ItemType Directory -Force (Join-Path $release 'workers\\windows') | Out-Null
Copy-Item (Join-Path $SourceRoot 'workers\\windows\\browserfleet-worker.xml') (Join-Path $release 'workers\\windows')
try {{ Invoke-CheckService 'a' (New-ProxySetting 'http://p:1'); 'accepted' }} catch {{ "error: $($_.Exception.Message)" }}
"temp=$(Test-Path (Join-Path $DataRoot 'check-temp'))"
"folder=$(Test-Path (Join-Path $InstallRoot 'check-service'))"
""",
    )

    assert "given the proxy http://p:1" in said
    assert "temp=False" in said and "folder=False" in said
    assert "profile of browserfleet-check" in said
    assert "event source of browserfleet-check" in said
    assert ("accepted" in said.split()) == passes
    assert ("the browser check failed" in said) != passes
    # What the wrapper logged is shown before it goes, on a failure only.
    assert ("the wrapper said why" in said) != passes


# --- the firewall rules of a release


# Single addresses of metadata services outside link-local, each from its vendor's
# documentation (the sources are beside the list in install.ps1).
BLOCKED = [
    "169.254.0.0/16",
    "fe80::/10",
    "fd00:ec2::254",
    "fd00:ec2::23",
    "fd20:ce::254",
    "fd00:c1::a9fe:a9fe",
    "100.100.100.200",
]


def _built(tmp_path: Path, name: str = "r1") -> list[Path]:
    """The programs of a release that is there, as empty files."""
    root = tmp_path / "Program Files & co"
    release = root / "releases" / name
    programs = [
        root / "python" / "cpython-3.12.16-windows-x86_64-none" / "python.exe",
        release / ".venv/Lib/site-packages/playwright/driver/node.exe",
        release / "browsers" / "chromium-1" / "chrome-win64" / "chrome.exe",
        release / "browsers" / "chromium_headless_shell-1" / "x" / "headless.exe",
    ]
    for program in programs:
        program.parent.mkdir(parents=True, exist_ok=True)
        program.touch()
    (release / ".complete").write_text("3.12.16")
    return programs


def _firewall(tmp_path: Path, body: str) -> Any:
    """The rules, the calls and what ``body`` put in $said, after it."""
    return _json(
        tmp_path,
        f"{FIREWALL}\n$said = @()\n{body}\n"
        + _result(
            "@{ rules = @($script:rules); calls = @($script:calls); said = $said }"
        ),
    )


def test_rules_block_metadata_addresses_for_every_program_of_a_release(
    tmp_path: Path,
) -> None:
    programs = sorted(map(str, _built(tmp_path)))

    found = _firewall(tmp_path, "$said = @(Add-BrowserFleetFirewallRules 'r1')")

    rules = found["rules"]
    for rule in rules:
        assert (rule["Direction"], rule["Action"]) == ("Outbound", "Block")
        assert (rule["Profile"], rule["Enabled"]) == ("Any", "True")
        # By program: the worker's and the check service's accounts alike.
        assert rule["Identity"] == ""
        assert rule["Group"].endswith("Program Files & co\\releases\\r1")
    everything = [rule for rule in rules if not rule["RemotePort"]]
    azure = [rule for rule in rules if rule["RemotePort"]]
    for group in (everything, azure):
        assert sorted(rule["Program"] for rule in group) == programs
    for rule in everything:
        assert rule["Protocol"] == "Any"
        assert rule["RemoteAddress"] == BLOCKED
    # Azure's address also answers DNS and DHCP: only the agent's ports are blocked.
    for rule in azure:
        assert rule["Protocol"] == "TCP"
        assert rule["RemotePort"] == ["80", "32526"]
        assert rule["RemoteAddress"] == ["168.63.129.16"]
    assert len({rule["Name"] for rule in rules}) == len(rules) == len(found["said"])


def test_ensure_adds_only_what_is_missing(tmp_path: Path) -> None:
    _built(tmp_path)

    found = _firewall(
        tmp_path,
        """
Add-BrowserFleetFirewallRules 'r1' | Out-Null
$gone = $script:rules[3].Name
$script:rules = @($script:rules | Where-Object { $_.Name -ne $gone })
$script:calls.Clear()
$said = @($gone) + @(Add-BrowserFleetFirewallRules 'r1') + 'again' + @(Add-BrowserFleetFirewallRules 'r1')
""",
    )

    gone, change, again = found["said"]
    assert found["calls"] == [f"new {gone}"]
    assert change.startswith("made: ") and again == "again"
    assert len(found["rules"]) == 8


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("Enabled", "False"),
        ("Action", "Allow"),
        ("Direction", "Inbound"),
        ("Profile", "Public"),
    ],
)
def test_ensure_repairs_a_disabled_rule_in_place(
    tmp_path: Path, setting: str, value: str
) -> None:
    _built(tmp_path)

    found = _firewall(
        tmp_path,
        f"""
Add-BrowserFleetFirewallRules 'r1' | Out-Null
$script:rules[2].{setting} = '{value}'
$script:calls.Clear()
$said = @($script:rules[2].Name) + @(Add-BrowserFleetFirewallRules 'r1')
""",
    )

    name, change = found["said"]
    assert found["calls"] == [f"set {name}"]  # never taken away for it
    assert change.startswith("repaired: ")
    assert {rule[setting] for rule in found["rules"]} == {
        {"Enabled": "True", "Action": "Block", "Direction": "Outbound"}.get(
            setting, "Any"
        )
    }


def test_ensure_adds_new_rules_before_it_removes_old_ones(tmp_path: Path) -> None:
    _built(tmp_path)

    found = _firewall(
        tmp_path,
        """
Add-BrowserFleetFirewallRules 'r1' | Out-Null
$script:calls.Clear()
$BlockedAddresses = $BlockedAddresses + '192.0.2.1'
Add-BrowserFleetFirewallRules 'r1' | Out-Null
""",
    )

    assert [call.split()[0] for call in found["calls"]] == ["new"] * 4 + ["remove"] * 4
    assert len(found["rules"]) == 8
    wide = [rule for rule in found["rules"] if not rule["RemotePort"]]
    assert all("192.0.2.1" in rule["RemoteAddress"] for rule in wide)


@pytest.mark.parametrize("ports", ["$true", "$RemotePort"])
def test_a_rule_that_cannot_be_made_takes_back_only_this_calls_rules(
    tmp_path: Path, ports: str
) -> None:
    _built(tmp_path)

    found = _firewall(
        tmp_path,
        f"""
$script:refuseNew = {{ param($Program, $RemotePort) $Program -like '*node.exe' -and {ports} }}
try {{ Add-BrowserFleetFirewallRules 'r1' }} catch {{ $said += "$_" }}
$said += $script:rules.Count
$script:refuseNew = {{ $false }}
Add-BrowserFleetFirewallRules 'r1' | Out-Null
# One of the release's rules is gone, and one more is wanted that Windows refuses.
$script:rules = @($script:rules | Select-Object -Skip 1)
$BlockedAddresses = $BlockedAddresses + '192.0.2.1'
$script:refuseNew = {{ param($Program) $Program -like '*headless.exe' }}
$before = @($script:rules | ForEach-Object {{ $_.Name }})
try {{ Add-BrowserFleetFirewallRules 'r1' }} catch {{ $said += "$_" }}
$said += (@($script:rules | ForEach-Object {{ $_.Name }}) -join ',') -eq ($before -join ',')
""",
    )

    assert found["said"] == ["refused", 0, "refused", True]
    assert len(found["rules"]) == 7


def test_a_repair_that_is_refused_ends_the_run_and_takes_nothing_away(
    tmp_path: Path,
) -> None:
    _built(tmp_path)

    found = _firewall(
        tmp_path,
        """
Add-BrowserFleetFirewallRules 'r1' | Out-Null
$script:rules[2].Enabled = 'False'
$script:refuseSet = { $true }
try { Add-BrowserFleetFirewallRules 'r1' } catch { $said += "$_" }
""",
    )

    assert found["said"] == ["refused"]
    assert len(found["rules"]) == 8


def test_ensure_fails_when_a_rule_is_not_there_afterwards(tmp_path: Path) -> None:
    _built(tmp_path)

    found = _firewall(
        tmp_path,
        """
$script:keep = { param($Program) $Program -notlike '*node.exe' }
try { Add-BrowserFleetFirewallRules 'r1' } catch { $said += "$_" }
""",
    )

    assert "Windows did not keep the firewall rules for: " in found["said"][0]
    assert "node.exe" in found["said"][0]
    assert found["rules"] == []


@pytest.mark.parametrize("missing", ["chrome.exe", "node.exe", "python.exe"])
def test_rules_are_refused_for_an_incomplete_release(
    tmp_path: Path, missing: str
) -> None:
    for program in _built(tmp_path):
        if program.name == missing:
            program.unlink()

    found = _firewall(
        tmp_path,
        """
try { Add-BrowserFleetFirewallRules 'r1' } catch { $said += "$_" }
$said += $script:rules.Count
# The release that is being replaced: what is left of it gets its rules.
Add-BrowserFleetFirewallRules 'r1' -Present | Out-Null
""",
    )

    assert "incomplete release, no rules made: " in found["said"][0]
    assert missing.split(".")[0] in found["said"][0]
    assert found["said"][1] == 0
    assert len(found["rules"]) == 6
    assert missing not in {Path(rule["Program"]).name for rule in found["rules"]}


def test_a_damaged_release_that_is_replaced_loses_no_rule(tmp_path: Path) -> None:
    programs = _built(tmp_path)

    found = _firewall(
        tmp_path,
        f"""
Add-BrowserFleetFirewallRules 'r1' | Out-Null
Remove-Item -LiteralPath {_quoted(programs[1])}
$said = @(Add-BrowserFleetFirewallRules 'r1' -Present)
""",
    )

    assert found["said"] == []
    assert len(found["rules"]) == 8


def test_a_short_or_unfinished_release_path_is_refused(tmp_path: Path) -> None:
    _built(tmp_path)
    unfinished = tmp_path / "Program Files & co" / "releases" / "r2"
    unfinished.mkdir()

    found = _firewall(
        tmp_path,
        """
foreach ($id in @('r2', '', '.staging', 'r1\\', '..\\releases\\r1', 'r1.')) {
    try { Add-BrowserFleetFirewallRules $id; $said += 'made' } catch { $said += "$_" }
}
$InstallRoot = 'C:\\PROGRA~1\\BrowserFleet'
try { Remove-BrowserFleetFirewallRules 'r1'; $said += 'removed' } catch { $said += "$_" }
""",
    )

    first, *others, short = found["said"]
    assert "no .complete file" in first
    assert all("is not a" in said or "is not the full path" in said for said in others)
    assert "is not the full path of a release" in short
    assert found["rules"] == [] and found["calls"] == []


_OTHERS = """
function Add-Other($Name, $Group) {
    $script:rules += New-Object PSObject -Property @{ Name = $Name; Group = $Group }
}
Add-Other 'none' $null
Add-Other 'product' 'Another'
Add-Other 'proof' "$RuleGroup C:\\Program Files\\BrowserFleetFirewallCheck\\releases\\r1"
Add-Other 'elsewhere' "$RuleGroup $InstallRoot 2\\releases\\r1"
Add-Other 'folder' "$RuleGroup $InstallRoot"
"""
_OTHER_NAMES = ["elsewhere", "folder", "none", "product", "proof"]


def test_removing_a_releases_rules_leaves_all_others(tmp_path: Path) -> None:
    _built(tmp_path, "r1")
    _built(tmp_path, "r10")

    found = _firewall(
        tmp_path,
        _OTHERS
        + """
Add-BrowserFleetFirewallRules 'r1' | Out-Null
Add-BrowserFleetFirewallRules 'r10' | Out-Null
Remove-BrowserFleetFirewallRules 'r1'
# Again, with nothing left of it to remove.
Remove-BrowserFleetFirewallRules 'r1'
""",
    )

    left = [rule for rule in found["rules"] if rule["Name"] not in _OTHER_NAMES]
    assert len(found["rules"]) == 5 + 8
    assert all(rule["Group"].endswith("\\r10") for rule in left)


def test_orphan_rules_go_and_other_products_and_roots_stay(tmp_path: Path) -> None:
    _built(tmp_path, "r1")

    found = _firewall(
        tmp_path,
        _OTHERS
        + """
Add-BrowserFleetFirewallRules 'r1' | Out-Null
Add-Other 'gone' "$RuleGroup $InstallRoot\\releases\\r2"
Add-Other 'shouted' ("$RuleGroup " + "$InstallRoot\\releases\\r3".ToUpper())
Add-Other 'pattern' "$RuleGroup $InstallRoot\\releases\\r[1]"
Remove-OrphanFirewallRules
$said = @($script:calls | Where-Object { $_ -like 'remove *' })
""",
    )

    assert found["said"] == ["remove gone", "remove shouted", "remove pattern"]
    names = {rule["Name"] for rule in found["rules"]}
    assert len(names) == 5 + 8 and set(_OTHER_NAMES) <= names


# --- uninstalling, with what needs elevation replaced

_UNINSTALL = """
function Remove-CheckService {}
function Stop-WorkerService { $script:order += 'stopped' }
function Remove-ServiceByName($Name) {}
function Get-ProcessesUnder($Folder) {}
function Assert-SafeFolders {}
function Add-ProfileLeftovers($Name) {}
function Remove-EventSource($Name) {}
function Get-ServiceSid($Name) { 'S-1-5-80-9-9-9' }
function Remove-Access($Folder, $Sid) {}
$script:order = @()
$remove = ${function:Remove-OrphanFirewallRules}
function Remove-OrphanFirewallRules { $script:order += "rules folder=$(Test-Path -LiteralPath $InstallRoot)"; & $remove }
"""


def test_uninstall_removes_rules_when_the_folders_are_gone(tmp_path: Path) -> None:
    _built(tmp_path)

    found = _firewall(
        tmp_path,
        _UNINSTALL
        + _OTHERS
        + """
Add-BrowserFleetFirewallRules 'r1' | Out-Null
$kept = @($script:rules)
Uninstall-Worker | Out-Null
$said += $script:order
$said += $script:rules.Count
# Cut off after the folders were removed: their rules go the next time.
$script:rules = $kept
Uninstall-Worker | Out-Null
$said += $Leftovers.Count
""",
    )

    assert found["said"] == ["stopped", "rules folder=False", 5, 0]
    assert sorted(rule["Name"] for rule in found["rules"]) == _OTHER_NAMES


def test_uninstall_reports_rules_it_cannot_remove(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        FIREWALL
        + _UNINSTALL
        + """
function Test-Elevated { $true }
function Lock-Installer { 'a lock' }
function Unlock-Installer($Mutex) {}
function Get-NetFirewallRule { throw 'the firewall service is not running' }
"code=$(Invoke-Installer 'Uninstall')"
""",
    )

    assert "ERROR: left behind: the firewall service is not running." in said
    assert "code=1" in said


# --- what the build of a release sees


@pytest.mark.parametrize("fails", [False, True])
def test_the_browser_download_ignores_variables_that_name_another_node_or_system(
    tmp_path: Path, fails: bool
) -> None:
    launcher = (WINDOWS / "launch.py").read_text(encoding="utf-8")
    [listed] = re.findall(r"(?s)_REMOVED_VARIABLES = \((.*?)\n\)", launcher)
    removed = re.findall(r'(?m)^\s+"(\w+)"', listed)
    assert "PLAYWRIGHT_NODEJS_PATH" in removed

    found = _json(
        tmp_path,
        f"""
$removed = @({", ".join(map(_quoted, removed))})
foreach ($name in $removed) {{ [Environment]::SetEnvironmentVariable($name, 'machine') }}
$env:PLAYWRIGHT_DOWNLOAD_HOST = 'https://mirror.example'
$env:UV_LINK_MODE = 'before'
$script:seen = @()
function Invoke-Native($Program, $Arguments) {{
    $set = @($removed | Where-Object {{ [Environment]::GetEnvironmentVariable($_) }})
    $script:seen += "$($Arguments[0]) $($Arguments[1]): $($set -join ',') $env:PLAYWRIGHT_DOWNLOAD_HOST"
    if (${str(fails).lower()} -and $Arguments -contains 'playwright') {{ throw 'no download' }}
}}
try {{ Install-Dependencies 'uv' 'python' 'C:\\rel' }} catch {{ $script:seen += "$_" }}
$after = @($removed | Where-Object {{ [Environment]::GetEnvironmentVariable($_) -eq 'machine' }})
"""
        + _result(
            "@{ list = @($RemovedVariables); seen = @($script:seen); after = $after; "
            "mode = $env:UV_LINK_MODE; browsers = [string]$env:PLAYWRIGHT_BROWSERS_PATH }"
        ),
    )

    assert sorted(found["list"]) == sorted(removed)
    mirror = "https://mirror.example"
    assert found["seen"] == [
        f"sync --directory:  {mirror}",
        f"-m playwright:  {mirror}",
        *(["no download"] if fails else []),
    ]
    # All as they were, also after a failure.
    assert sorted(found["after"]) == sorted(removed)
    assert found["mode"] == "before"
    assert "rel" not in found["browsers"]


# --- the proxy: what is accepted, and how it is stored

_GOOD = "http://good.example:3128"
_NEW = "http://new.example:3128"
_BAD = "http://bad.example:3128"
_GOOD_FILE = json.dumps({"url": _GOOD, "bypass": ""})


def _asked(proxy: str) -> str:
    return f"(New-ProxySetting {_quoted(proxy)})"


def _powershell_json(value: object) -> str:
    """An expression for a value whose text PowerShell must not read as its own."""
    text = json.dumps(value)  # ASCII only
    return f"(ConvertFrom-Json {_quoted(text)})"


def _worker_takes(
    monkeypatch: pytest.MonkeyPatch, url: str, bypass: str = ""
) -> tuple[bool, bool]:
    """Whether the browser takes the setting, and the worker's own connection."""
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("BROWSERFLEET_BROWSER_PROXY_URL", url)
    monkeypatch.setenv("BROWSERFLEET_BROWSER_PROXY_BYPASS", bypass)
    monkeypatch.setenv("HTTPS_PROXY", url)
    try:
        browser = bool(_browser_proxy())
    except ValueError:
        browser = False
    try:
        _check_proxy_setting("wss://api.example/api/v1/workers/connect")
    except Exception:  # noqa: BLE001
        return browser, False
    return browser, True


def test_whatever_proxy_the_installer_accepts_the_worker_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _json(
        tmp_path,
        f"""
$results = foreach ($url in {_powershell_json([url for url, _, _ in PROXIES])}) {{
    try {{ $setting = ConvertTo-ProxySetting $url ''; @{{ url = $setting.Url; error = '' }} }}
    catch {{ @{{ url = ''; error = $_.Exception.Message }} }}
}}
"""
        + _result("@($results)"),
    )

    assert [result["url"] for result in found] == [stored for _, stored, _ in PROXIES]
    for (url, stored, _), result in zip(PROXIES, found, strict=True):
        assert bool(result["error"]) == (not stored), url
        assert SECRET not in result["error"]
        if stored:
            # As it is stored, and as it was typed: a hand-run worker gets the latter.
            assert _worker_takes(monkeypatch, stored) == (True, True), stored
            assert _worker_takes(monkeypatch, url)[0], url
    # Nothing but the form is said of what was refused.
    assert {result["error"] for result in found if result["error"]} == {
        (
            "-Proxy must be http://host:port, with no user name or password. The host is "
            "a name, an IPv4 address written as a.b.c.d, or an IPv6 address in brackets"
        )
    }


def test_whatever_list_the_installer_accepts_the_worker_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _json(
        tmp_path,
        f"""
$results = foreach ($list in {_powershell_json([value for value, _, _ in BYPASSES])}) {{
    try {{ (ConvertTo-ProxySetting 'http://proxy:1' $list).Bypass }} catch {{ "refused $($_.Exception.Message)" }}
}}
"""
        + _result("@($results)"),
    )

    assert [result.split()[0] if result else "" for result in found] == [
        stored for _, stored, _ in BYPASSES
    ]
    for (_, stored, worker), result in zip(BYPASSES, found, strict=True):
        assert SECRET not in result
        if result.startswith("refused"):
            assert "-NoProxy" in result and stored == "refused"
        else:
            assert worker
            environment = f"localhost,{stored}".rstrip(",")
            assert _worker_takes(monkeypatch, _GOOD, environment) == (True, True)


@pytest.mark.parametrize(
    ("action", "options", "complaint"),
    [
        ("Install", "", ""),
        ("Install", "Proxy = 'http://proxy:1'", ""),
        ("Install", "Proxy = 'http://proxy:1'; NoProxy = @('a.example', 'b')", ""),
        ("Install", "ClearProxy = [switch]$true", ""),
        ("Uninstall", "UvPath = 'x'; ClearProxy = [switch]$false", ""),
        ("Check", "Proxy = 'http://proxy:1'", "not with -Check"),
        ("Rollback", "ClearProxy = [switch]$true", "not with -Rollback"),
        ("Uninstall", "NoProxy = @('a.example')", "not with -Uninstall"),
        ("Install", "NoProxy = @('a.example')", "-NoProxy goes with -Proxy"),
        (
            "Install",
            "Proxy = 'http://proxy:1'; ClearProxy = [switch]$true",
            "-ClearProxy goes with neither",
        ),
        (
            "Install",
            "NoProxy = @('a'); ClearProxy = [switch]$true",
            "-ClearProxy goes with neither",
        ),
        ("Install", "Proxy = ''", "-Proxy must be"),
        ("Install", "Proxy = 'http://proxy:1'; NoProxy = @('')", "-NoProxy"),
        ("Install", "Proxy = 'http://proxy:1'; NoProxy = @(' ,', '')", "-NoProxy"),
        ("Install", f"Proxy = 'http://u:{SECRET}@proxy:1'", "-Proxy must be"),
        (
            "Install",
            f"Proxy = 'http://proxy:1'; NoProxy = @('a', '{SECRET}@b')",
            "-NoProxy",
        ),
    ],
)
def test_proxy_options_are_looked_at_before_anything_else(
    tmp_path: Path, action: str, options: str, complaint: str
) -> None:
    said = _run(
        tmp_path,
        f"""
function Test-Elevated {{ $true }}
function Lock-Installer {{ Write-Host 'locked'; 'a lock' }}
function Unlock-Installer($Mutex) {{}}
foreach ($name in @('Install', 'Test', 'Restore', 'Uninstall')) {{
    Set-Item "function:$name-Worker" {{ param($Asked) "acted: $(if ($Asked) {{ "'$($Asked.Url)' '$($Asked.Bypass)'" }} else {{ 'kept' }})" }}
}}
"exit=$(Invoke-Installer '{action}' @{{ {options} }})"
""",
    )

    assert SECRET not in said
    if complaint:
        assert complaint in said and "exit=1" in said and "locked" not in said
        return
    assert "exit=0" in said
    expected = "kept"
    if "Proxy = 'http" in options:
        expected = f"'http://proxy:1' '{'a.example,b' if 'NoProxy' in options else ''}'"
    elif "$true" in options:
        expected = "'' ''"
    assert f"acted: {expected}" in said


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        (["-Proxy", f"http://user:{SECRET}@proxy:3128"], "not with -Check"),
        (["-NoProxy", "a.example,b.example"], "not with -Check"),
        (["-ClearProxy"], "not with -Check"),
        # A list with a space after the comma is two arguments. The second must not
        # be taken for -UvPath.
        (["-Proxy", "http://p:1", "-NoProxy", "a.example,", "b.example"], "positional"),
    ],
)
def test_the_script_refuses_proxy_options_with_another_action(
    arguments: list[str], said: str
) -> None:
    # With -Check, which changes no setting if this refusal were missing.
    done = subprocess.run(
        [
            *("powershell.exe", "-NoProfile", "-NonInteractive"),
            *("-ExecutionPolicy", "Bypass", "-File", str(INSTALLER), "-Check"),
            *arguments,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 1
    assert said in " ".join((done.stdout + done.stderr).split())
    assert SECRET not in done.stdout + done.stderr


_PLAIN_FILES = """
function Protect-File($Path) { Write-Host "protected $(Split-Path -Leaf $Path)" }
New-Item -ItemType Directory -Force $DataRoot | Out-Null
$file = Join-Path $DataRoot 'proxy.json'
"""


def test_the_proxy_file_holds_what_was_stored(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        _PLAIN_FILES
        + f"""
function Show-File {{
    if (-not (Test-Path $file)) {{ return 'none' }}
    $read = Read-ProxyFile
    "now=$($read.Now.Url)|$($read.Now.Bypass) before=$($read.Before.Url)|$($read.Before.Bypass)"
}}
$one = New-ProxySetting {_quoted(_GOOD)} 'a.example,b.example:1'
$two = New-ProxySetting {_quoted(_NEW)}
$none = New-ProxySetting
"absent=$($null -eq (Read-ProxyFile))"
Save-ProxyFile $none; Show-File
Save-ProxyFile $one; Show-File
$written = (Get-Item $file).LastWriteTimeUtc
Save-ProxyFile $one  # the same again is not written
Save-ProxyFile $two $one; Show-File
Save-ProxyFile $none $one; Show-File
Save-ProxyFile $none; Show-File
"left=$(@(Get-ChildItem $DataRoot).Count)"
""",
    )

    lines = [line for line in said.splitlines() if not line.startswith("protected")]
    assert lines == [
        "absent=True",
        "none",
        f"now={_GOOD}|a.example,b.example:1 before={_GOOD}|a.example,b.example:1",
        f"now={_NEW}| before={_GOOD}|a.example,b.example:1",
        f"now=| before={_GOOD}|a.example,b.example:1",
        "none",
        "left=0",
    ]
    # Before it takes its place, and after: that keeps the access of the file it replaced.
    assert said.count("protected proxy.json.new") == 3
    assert said.count("protected proxy.json\n") == 3


@pytest.mark.parametrize(
    "text",
    [
        "",
        f'{{"url": "{SECRET}',
        SECRET,
        "[]",
        "null",
        '{"url": "http://proxy:1"}',
        '{"url": 7, "bypass": ""}',
        '{"url": ["http://proxy:1"], "bypass": ""}',
        f'{{"url": "http://u:{SECRET}@proxy:1", "bypass": ""}}',
        f'{{"url": "http://proxy:1", "bypass": "{SECRET}@a"}}',
        '{"url": "", "bypass": "a.example"}',
        f'{{"url": "http://proxy:1", "bypass": "", "before": "{SECRET}"}}',
        '{"url": "http://proxy:1", "bypass": "", "before": null}',
    ],
)
def test_a_proxy_file_that_cannot_be_used_is_named_and_not_quoted(
    tmp_path: Path, text: str
) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "proxy.json").write_text(text, encoding="utf-8")

    said = _run(
        tmp_path, "try { Read-ProxyFile; 'read' } catch { $_.Exception.Message }"
    )

    assert "proxy.json cannot be used" in said and "read" not in said.split()
    assert "-ClearProxy" in said  # the way out
    assert SECRET not in said and "http://proxy" not in said


def test_a_proxy_file_that_someone_else_put_there_is_refused(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        """
New-Item -ItemType Directory -Force $DataRoot | Out-Null
$file = Join-Path $DataRoot 'proxy.json'
function Get-FolderOwner($Path) { if ($Path -eq $file) { 'S-1-5-21-1-2-3-1001' } else { 'S-1-5-18' } }
try { Assert-SafeFolders; 'nothing there: passed' } catch { $_.Exception.Message }
Write-Utf8 $file '{}'
try { Assert-SafeFolders; 'passed' } catch { $_.Exception.Message }
# A link to a file needs a right that a test has not got. This one is to a folder.
Remove-Item $file
New-Item -ItemType Junction -Path $file -Target $DataRoot | Out-Null
try { Assert-SafeFolders; 'passed' } catch { $_.Exception.Message }
""",
    )

    first, owner, link = said.splitlines()[:3]
    assert first == "nothing there: passed"
    assert "proxy.json is owned by S-1-5-21-1-2-3-1001" in owner
    assert "proxy.json is a link or junction" in link


def test_no_test_can_reach_this_machines_proxy_file(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="UNEXPECTED CALL: Write-ProxyFile"):
        run_functions(
            tmp_path,
            [INSTALLER],
            "Invoke-Cleanup @({ Save-ProxyFile (New-ProxySetting 'http://p:1') })",
        )


def _environment(xml: str) -> dict[str, str]:
    service = ElementTree.fromstring(xml)
    return {e.attrib["name"]: e.attrib["value"] for e in service.iter("env")}


@pytest.mark.parametrize(
    ("bypass", "listed"),
    [("a.example,b.example:1", "localhost,a.example,b.example:1"), ("", "localhost")],
)
def test_what_the_two_services_get_of_a_proxy(
    tmp_path: Path, bypass: str, listed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = _run(
        tmp_path,
        f"""
$setting = New-ProxySetting {_quoted(_GOOD)} {_quoted(bypass)}
$ExtraEnvironment = @{{ SSL_CERT_FILE = 'C:\\c.pem' }}
$definition = New-Definition 'C:\\py.exe' $SourceRoot $DataRoot (Get-WorkerEnvironment $setting)
$definition.OuterXml -replace '\\s+', ' '
(ConvertTo-CheckDefinition $definition 'C:\\rel' 'C:\\chk' $setting).OuterXml -replace '\\s+', ' '
(New-Definition 'C:\\py.exe' $SourceRoot $DataRoot (Get-WorkerEnvironment (New-ProxySetting))).OuterXml -replace '\\s+', ' '
""",
    )
    worker, check, direct = map(_environment, said.strip().splitlines())

    browser = {
        "BROWSERFLEET_BROWSER_PROXY_URL": _GOOD,
        # Always there: a machine-wide one would add exceptions nobody gave here.
        "BROWSERFLEET_BROWSER_PROXY_BYPASS": listed,
    }
    own = {"HTTPS_PROXY": _GOOD, "HTTP_PROXY": _GOOD, "NO_PROXY": listed}
    assert {n: v for n, v in worker.items() if "PROXY" in n} == browser | own
    assert worker["SSL_CERT_FILE"] == "C:\\c.pem"
    assert {n: v for n, v in check.items() if "PROXY" in n} == browser
    assert "SSL_CERT_FILE" not in check
    assert not [name for name in direct if "PROXY" in name]

    # And the worker reads it as it was meant.
    for name, value in browser.items():
        monkeypatch.setenv(name, value)
    read = _browser_proxy()
    assert read is not None and read["server"] == _GOOD
    assert ("a.example" in read["bypass"].split(",")) == bool(bypass)


# --- the proxy at a switch


def _said_and(action: str) -> str:
    """``action``, with what it prints and warns kept as its last call."""
    return f"""
$said = @(& {{ {action} }} 6>&1 | ForEach-Object {{ "$_" }})
Note ("said " + (($said + $Warnings) -join ' / '))"""


def _said(found: Any) -> str:
    [said] = [call for call in found["calls"] if call.startswith("said ")]
    return said


_UPDATE: dict[str, Any] = {"new": "b", "old": "a", "proven": ("a",)}
_AGAIN: dict[str, Any] = {"new": "a", "old": "a", "proven": ("a",)}


def test_the_proxy_is_stored_only_after_the_check(tmp_path: Path) -> None:
    for run in ("1", "2"):
        (tmp_path / run).mkdir()
    found = _switch(
        tmp_path / "1", **_UPDATE, then=f"{_ACTIONS}Install-Worker {_asked(_NEW)}"
    )
    assert found["error"] == ""
    steps = _steps(found)
    order = ["build", "check b guarded=True", "stop", "store"]
    assert sorted(order, key=steps.index) == order
    assert steps.index("store") < steps.index("register wrapperlog=False")
    assert found["starts"] == [f"b file={_NEW} before= service={_NEW}"]
    assert found["proxies"] == f"file={_NEW} service={_NEW}"

    failed = _switch(
        tmp_path / "2",
        **_UPDATE,
        stored=_GOOD_FILE,
        applied=_GOOD,
        throws={"check": 1},
        then=f"{_ACTIONS}Install-Worker {_asked(_NEW)}",
    )
    assert "nothing was switched" in failed["error"]
    assert not {"stop", "store"} & set(failed["calls"])
    assert failed["proxies"] == f"file={_GOOD} service={_GOOD}"


@pytest.mark.parametrize(
    ("action", "given", "proxy"),
    [
        ("Install-Worker", "", _GOOD),
        ("Install-Worker", _asked(_NEW), _NEW),
        ("Install-Worker", _asked(""), ""),
        ("Restore-Worker", "", _GOOD),
    ],
)
def test_the_check_and_the_worker_get_the_proxy_that_applies(
    tmp_path: Path, action: str, given: str, proxy: str
) -> None:
    found = _switch(
        tmp_path,
        new="c" if action == "Install-Worker" else "",
        old="b",
        previous="a",
        proven=("a", "b"),
        stored=_GOOD_FILE,
        applied=_GOOD,
        then=_ACTIONS
        + 'function Invoke-CheckService($Id, $Setting) { Note "checked=$($Setting.Url)" }\n'
        + _said_and(f"{action} {given}"),
    )

    assert found["error"] == ""
    assert f"checked={proxy}" in found["calls"]
    [start] = found["starts"]
    assert start.endswith(f" service={proxy}")
    assert found["proxies"] == f"file={proxy} service={proxy}"
    # Whether one is used is said, and not which.
    said = _said(found)
    assert ("proxy: none" in said) == (not proxy)
    assert ("block cloud metadata" in said) == bool(proxy)
    assert "example:3128" not in said


def test_a_given_proxy_replaces_the_stored_one_with_its_list(tmp_path: Path) -> None:
    stored = json.dumps({"url": _GOOD, "bypass": "a.example"})
    found = _switch(
        tmp_path,
        **_AGAIN,
        stored=stored,
        then=f"{_ACTIONS}Install-Worker {_asked(_NEW)}\n"
        "Note ([IO.File]::ReadAllText($proxyFile))",
    )

    assert json.loads(found["calls"][-1]) == {"url": _NEW, "bypass": ""}


@pytest.mark.parametrize("new", ["a", "b"])
@pytest.mark.parametrize("before", [_GOOD, ""])
@pytest.mark.parametrize("fails", ["", "stop", "store", "register", "grant", "start"])
def test_a_changed_proxy_that_does_not_stay_up_is_put_back(
    tmp_path: Path, new: str, before: str, fails: str
) -> None:
    found = _switch(
        tmp_path,
        new=new,
        old="a",
        proven=("a",),
        stored=_GOOD_FILE if before else None,
        applied=before,
        bad=(_BAD,),
        throws={fails: 1} if fails else None,
        then=f"{_ACTIONS}Install-Worker {_asked(_BAD)}",
    )

    assert "Went back: release a is running again" in found["error"]
    assert "with the proxy setting from before" in found["error"]
    assert "bad.example" not in found["error"]
    assert found["starts"][-1] == f"a file={before} service={before}"
    assert found["proxies"] == f"file={before} service={before}"
    assert found["current"] == "a" and found["owed"] is False


@pytest.mark.parametrize("fails", ["rules", "stop", "register", "grant", "start"])
def test_a_go_back_that_fails_too_still_restores_the_stored_proxy(
    tmp_path: Path, fails: str
) -> None:
    # After the new one was tried, whatever step of the going back is refused.
    then = f"""{_ACTIONS}
$tried = ${{function:Test-StaysRunning}}
function Test-StaysRunning {{ $stays = & $tried; if (-not $stays) {{ $script:throws['{fails}'] = 1 }}; $stays }}
Install-Worker {_asked(_BAD)}"""
    found = _switch(
        tmp_path, **_AGAIN, stored=_GOOD_FILE, applied=_GOOD, bad=(_BAD,), then=then
    )

    assert "Going back to release a failed too" in found["error"]
    assert found["proxies"].startswith(f"file={_GOOD} service=")
    assert found["owed"] is True

    # What the two then say differently, the next run puts right.
    again = _switch(
        tmp_path,
        **_AGAIN,
        again=True,
        mode="Manual",
        state="Stopped",
        bad=(_BAD,),
        then=_ACTIONS + "Install-Worker",
    )
    assert again["error"] == ""
    assert again["starts"] == [f"a file={_GOOD} service={_GOOD}"]


def test_a_proxy_file_that_cannot_be_written_does_not_stop_the_going_back(
    tmp_path: Path,
) -> None:
    # The new one was stored; the old one then cannot be. The worker still gets it.
    found = _switch(
        tmp_path,
        **_AGAIN,
        stored=_GOOD_FILE,
        applied=_GOOD,
        bad=(_BAD,),
        then=f"""{_ACTIONS}
$tried = ${{function:Test-StaysRunning}}
function Test-StaysRunning {{ $stays = & $tried; if (-not $stays) {{ $script:throws['store'] = 9 }}; $stays }}
Install-Worker {_asked(_BAD)}""",
    )
    assert "store refused" in found["error"]
    assert found["starts"][-1] == f"a file={_BAD} before={_GOOD} service={_GOOD}"
    assert "A worker is running" in found["error"]

    # The file still says what to go back to: the next run tries, and does.
    again = _switch(
        tmp_path, **_AGAIN, again=True, bad=(_BAD,), then=_ACTIONS + "Install-Worker"
    )
    assert "Went back" in again["error"]
    assert again["proxies"] == f"file={_GOOD} service={_GOOD}"


# --- a run that is killed while it changes the proxy

_KILLS = {
    # Nothing is stored yet.
    "stopped": ("$write = $write", "stop", f"file={_GOOD} service={_GOOD}"),
    "stored": (
        (
            "$store = ${function:Write-ProxyFile}\n"
            "function Write-ProxyFile($Text) { & $store $Text; Stop-Here }"
        ),
        "",
        f"file=NEW before={_GOOD} service={_GOOD}",
    ),
    "defined": (
        "function Register-WorkerService($Definition) { Stop-Here }",
        "",
        f"file=NEW before={_GOOD} service=NEW",
    ),
}


@pytest.mark.parametrize("new", ["a", "b"])
@pytest.mark.parametrize("proxy", [_NEW, _BAD])
@pytest.mark.parametrize("when", list(_KILLS))
def test_a_run_killed_while_it_changes_the_proxy_is_repaired_by_the_next(
    tmp_path: Path, new: str, proxy: str, when: str
) -> None:
    change, stop, left = _KILLS[when]
    common: dict[str, Any] = {"new": new, "old": "a", "proven": ("a",), "bad": (_BAD,)}
    killed = _switch(
        tmp_path,
        **common,
        stored=_GOOD_FILE,
        applied=_GOOD,
        stop_does="Stop-Here" if stop else "",
        then=f"{_ACTIONS}{change}\nInstall-Worker {_asked(proxy)}",
    )
    assert killed["proxies"] == left.replace("NEW", proxy)
    assert killed["owed"] is True

    # Without options, as an operator would run it.
    found = _switch(
        tmp_path,
        **common,
        again=True,
        mode="Manual",
        state="Stopped",
        then=_ACTIONS + "Install-Worker",
    )

    kept = _GOOD if when == "stopped" or proxy == _BAD else proxy
    assert found["proxies"] == f"file={kept} service={kept}"
    assert ("Went back" in found["error"]) == (when != "stopped" and proxy == _BAD)
    assert found["starts"][-1].endswith(f"file={kept} service={kept}") or (
        found["starts"][-1].endswith(f"service={kept}") and proxy == _NEW
    )
    assert found["owed"] is False


def test_a_run_killed_while_going_back_is_repaired_by_the_next(tmp_path: Path) -> None:
    killed = _switch(
        tmp_path,
        **_AGAIN,
        stored=_GOOD_FILE,
        applied=_GOOD,
        bad=(_BAD,),
        then=f"""{_ACTIONS}
$store = ${{function:Write-ProxyFile}}
$script:stores = 0
function Write-ProxyFile($Text) {{ & $store $Text; if (++$script:stores -eq 2) {{ Stop-Here }} }}
Install-Worker {_asked(_BAD)}""",
    )
    assert killed["proxies"] == f"file={_GOOD} service={_BAD}"

    found = _switch(
        tmp_path,
        **_AGAIN,
        again=True,
        state="Stopped",
        bad=(_BAD,),
        then=_ACTIONS + "Install-Worker",
    )
    assert found["error"] == ""
    assert found["proxies"] == f"file={_GOOD} service={_GOOD}"


@pytest.mark.parametrize("proxy", [_NEW, _BAD])
def test_a_rollback_after_a_killed_run_goes_back_to_the_proxy_before(
    tmp_path: Path, proxy: str
) -> None:
    common: dict[str, Any] = {
        "new": "",
        "old": "b",
        "previous": "a",
        "proven": ("a", "b"),
        "bad": (_BAD,),
    }
    update: dict[str, Any] = {**common, "new": "b"}
    _switch(
        tmp_path,
        **update,
        stored=_GOOD_FILE,
        applied=_GOOD,
        then=f"{_ACTIONS}{_KILLS['defined'][0]}\nInstall-Worker {_asked(proxy)}",
    )

    found = _switch(
        tmp_path,
        **common,
        again=True,
        state="Stopped",
        then=_ACTIONS + "Restore-Worker",
    )

    assert found["starts"][0].endswith(f"service={proxy}")
    if proxy == _NEW:
        assert (found["error"], found["current"]) == ("", "a")
        assert found["proxies"] == f"file={_NEW} service={_NEW}"
    else:
        assert "Went back: release b is running again" in found["error"]
        assert found["proxies"] == f"file={_GOOD} service={_GOOD}"


@pytest.mark.parametrize(("runs", "back"), [(True, _NEW), (False, _GOOD)])
def test_a_proxy_that_the_worker_has_run_with_is_the_one_to_go_back_to(
    tmp_path: Path, runs: bool, back: str
) -> None:
    # A killed run stored it, and the worker was started by Windows or by hand.
    found = _switch(
        tmp_path,
        **_AGAIN,
        stored=json.dumps(
            {"url": _NEW, "bypass": "", "before": {"url": _GOOD, "bypass": ""}}
        ),
        applied=_NEW,
        bad=(_BAD,),
        then=f"""{_ACTIONS}
function Get-ProcessesUnder($Folder) {{
    New-Object PSObject -Property @{{
        CommandLine = "python.exe $InstallRoot\\releases\\a\\workers\\windows\\launch.py"
        CreationDate = (Get-Date).AddSeconds({-300 if runs else -3})
    }}
}}
Install-Worker {_asked(_BAD)}""",
    )

    assert "Went back" in found["error"]
    assert found["proxies"] == f"file={back} service={back}"


# --- a proxy where no worker has run yet, or none is to be started


@pytest.mark.parametrize("fails", ["", "grant"])
@pytest.mark.parametrize("kept", [_GOOD, ""])
def test_a_first_install_with_a_bad_proxy_is_left_stopped_with_the_one_before(
    tmp_path: Path, kept: str, fails: str
) -> None:
    found = _switch(
        tmp_path,
        new="a",
        mode="Absent",
        stored=_GOOD_FILE if kept else None,  # what an uninstall kept
        bad=(_BAD,),
        throws={fails: 1} if fails else None,
        then=f"{_ACTIONS}Install-Worker {_asked(_BAD)}",
    )

    assert "left stopped" in found["error"]
    assert "with the proxy setting from before" in found["error"]
    # Not started with a setting that nobody asked for.
    assert not [start for start in found["starts"] if f"service={_BAD}" not in start]
    assert found["proxies"] == f"file={kept} service={kept}"
    assert found["calls"][-1] == "mode Manual" and found["marker"] is True


@pytest.mark.parametrize(
    ("new", "mode", "state", "markers"),
    [
        # Started by hand after a first install that failed or was not finished.
        ("a", "Manual", "Running", ("not-started",)),
        ("b", "Auto", "Running", ("not-started",)),
        # Stopped by an earlier run that did not bring it back.
        ("a", "Manual", "Stopped", ("not-started", "restart-owed")),
        ("a", "Manual", "Stopped", ("restart-owed",)),
    ],
)
def test_a_worker_comes_back_after_a_bad_proxy_whatever_markers_exist(
    tmp_path: Path, new: str, mode: str, state: str, markers: tuple[str, ...]
) -> None:
    marks = "\n".join(
        f"Write-Utf8 (Join-Path $InstallRoot '{name}.txt') ''" for name in markers
    )
    found = _switch(
        tmp_path,
        new=new,
        old="a",
        proven=("a",),
        mode=mode,
        state=state,
        stored=_GOOD_FILE,
        applied=_GOOD,
        bad=(_BAD,),
        then=f"{_ACTIONS}{marks}\nInstall-Worker {_asked(_BAD)}",
    )

    assert "Went back: release a is running again" in found["error"]
    assert found["starts"][-1] == f"a file={_GOOD} service={_GOOD}"
    assert found["marker"] is False and found["owed"] is False
    assert found["calls"][-1] != "mode Manual"


def test_a_proxy_given_before_the_config_is_kept_when_the_first_start_fails(
    tmp_path: Path,
) -> None:
    first = _switch(
        tmp_path,
        new="a",
        mode="Absent",
        config=False,
        then=f"{_ACTIONS}Install-Worker {_asked(_NEW)}",
    )
    assert first["error"] == ""
    assert first["proxies"] == f"file={_NEW} service={_NEW}"

    # A wrong credential, say: no fault of the proxy, which this run did not change.
    failed = _switch(
        tmp_path,
        new="a",
        old="a",
        again=True,
        mode="Manual",
        state="Stopped",
        failing=("a",),
        then=_ACTIONS + "Install-Worker",
    )
    assert "did not stay running" in failed["error"]
    assert failed["proxies"] == f"file={_NEW} service={_NEW}"


def test_a_proxy_that_was_never_run_with_remembers_the_one_before(
    tmp_path: Path,
) -> None:
    stopped = _switch(
        tmp_path,
        **_AGAIN,
        mode="Disabled",
        state="Stopped",
        stored=_GOOD_FILE,
        applied=_GOOD,
        then=f"{_ACTIONS}Install-Worker {_asked(_BAD)}",
    )
    assert stopped["error"] == "" and stopped["starts"] == []
    assert stopped["proxies"] == f"file={_BAD} before={_GOOD} service={_BAD}"

    enabled = _switch(
        tmp_path,
        **_AGAIN,
        again=True,
        state="Stopped",
        bad=(_BAD,),
        then=_ACTIONS + "Install-Worker",
    )
    assert "Went back" in enabled["error"]
    assert enabled["proxies"] == f"file={_GOOD} service={_GOOD}"


# --- a proxy file that is damaged, gone, or not what the service has


@pytest.mark.parametrize("action", ["Install-Worker", "Restore-Worker"])
def test_a_damaged_proxy_file_stops_the_run_before_the_build(
    tmp_path: Path, action: str
) -> None:
    found = _switch(
        tmp_path,
        new="c" if action == "Install-Worker" else "",
        old="b",
        previous="a",
        proven=("a", "b"),
        stored=SECRET,
        applied=_GOOD,
        then=_ACTIONS + action,
    )

    assert "proxy.json cannot be used" in found["error"]
    assert SECRET not in found["error"]
    assert not {"build", "stop", "store"} & set(found["calls"])


@pytest.mark.parametrize("stored", [SECRET, None])
def test_a_given_proxy_replaces_a_file_that_is_damaged_or_gone(
    tmp_path: Path, stored: str | None
) -> None:
    for run in ("1", "2"):
        (tmp_path / run).mkdir()
    common: dict[str, Any] = {**_AGAIN, "stored": stored, "applied": _GOOD}
    found = _switch(
        tmp_path / "1", **common, then=f"{_ACTIONS}Install-Worker {_asked(_NEW)}"
    )
    assert found["proxies"] == f"file={_NEW} service={_NEW}"

    # The service's own definition says what to go back to.
    failed = _switch(
        tmp_path / "2",
        **common,
        bad=(_BAD,),
        then=f"{_ACTIONS}Install-Worker {_asked(_BAD)}",
    )
    assert "Went back" in failed["error"]
    assert failed["proxies"] == f"file={_GOOD} service={_GOOD}"


@pytest.mark.parametrize(
    ("stored", "complaint"),
    [
        (_GOOD_FILE, ""),
        (json.dumps({"url": _NEW, "bypass": ""}), "not the proxy setting in"),
        (json.dumps({"url": _GOOD, "bypass": "a.b"}), "not the proxy setting in"),
        (None, "not the proxy setting in"),
        (SECRET, "cannot be used"),
    ],
)
def test_check_tries_the_services_proxy_and_says_if_another_is_stored(
    tmp_path: Path, stored: str | None, complaint: str
) -> None:
    found = _switch(
        tmp_path,
        new="",
        old="a",
        proven=("a",),
        stored=stored,
        applied=_GOOD,
        then=_ACTIONS
        + 'function Invoke-CheckService($Id, $Setting) { Note "checked=$($Setting.Url)" }\n'
        + "Test-Worker",
    )

    assert f"checked={_GOOD}" in found["calls"]
    assert not {"stop", "store"} & set(found["calls"])
    assert (complaint in found["error"]) if complaint else found["error"] == ""
    assert "example" not in found["error"] and SECRET not in found["error"]


def test_check_settles_a_proxy_that_the_worker_has_stayed_up_with(
    tmp_path: Path,
) -> None:
    def unproven(url: str) -> str:
        before = {"url": _GOOD, "bypass": ""}
        return json.dumps({"url": url, "bypass": "", "before": before})

    # what is stored, the seconds a worker has run, whether the check passes
    #   -> whether the file is written
    cases = [
        (unproven(_NEW), 300, True, True),
        (unproven(_NEW), 3, True, False),
        (unproven(_NEW), 0, True, False),  # none runs
        (unproven(_NEW), 300, False, False),
        (unproven(_BAD), 300, True, False),  # not the one that the service has
        (json.dumps({"url": _NEW, "bypass": ""}), 300, True, False),
    ]
    found = _switch(
        tmp_path,
        new="",
        old="a",
        proven=("a",),
        applied=_NEW,
        then=_ACTIONS
        + """
function Get-ProcessesUnder($Folder) {
    if (-not $case[1]) { return }
    New-Object PSObject -Property @{
        CommandLine = "python.exe $InstallRoot\\releases\\a\\workers\\windows\\launch.py"
        CreationDate = (Get-Date).AddSeconds(-$case[1])
    }
}
"""
        + f"foreach ($case in {_powershell_json(cases)}) {{"
        + """
    Write-Utf8 $proxyFile $case[0]
    if (-not $case[2]) { $script:throws['check'] = 1 }
    $script:steps.Clear()
    $wrong = ''
    try { Test-Worker } catch { $wrong = 'failed' }
    $line = "stored=$($script:steps -contains 'store') stop=$($script:steps -contains 'stop') $wrong $(Get-Proxies)"
    [void]$script:proxies.Add($line)
}""",
    )

    assert found["starts"] == [
        f"stored=True stop=False  file={_NEW} service={_NEW}",
        f"stored=False stop=False  file={_NEW} before={_GOOD} service={_NEW}",
        f"stored=False stop=False  file={_NEW} before={_GOOD} service={_NEW}",
        f"stored=False stop=False failed file={_NEW} before={_GOOD} service={_NEW}",
        f"stored=False stop=False failed file={_BAD} before={_GOOD} service={_NEW}",
        f"stored=False stop=False  file={_NEW} service={_NEW}",
    ]


# --- the machine's own variables


@pytest.mark.parametrize("name", ["WSS_PROXY", "SOCKS_PROXY"])
@pytest.mark.parametrize("action", ["Install-Worker", "Restore-Worker"])
def test_a_machine_wide_variable_that_beats_the_proxy_is_refused(
    tmp_path: Path, name: str, action: str
) -> None:
    found = _switch(
        tmp_path,
        new="c" if action == "Install-Worker" else "",
        old="b",
        previous="a",
        proven=("a", "b"),
        stored=_GOOD_FILE,
        applied=_GOOD,
        machine={name: f"http://{SECRET}:1"},
        then=_ACTIONS + action,
    )

    assert name in found["error"] and SECRET not in found["error"]
    assert not {"build", "stop"} & set(found["calls"])


@pytest.mark.parametrize(
    "name",
    [
        "WSS_PROXY",
        "SOCKS_PROXY",
        "BROWSERFLEET_BROWSER_PROXY_URL",
        "BROWSERFLEET_BROWSER_PROXY_BYPASS",
    ],
)
def test_a_machine_wide_variable_without_a_proxy_is_a_warning(
    tmp_path: Path, name: str
) -> None:
    for run in ("1", "2", "3"):
        (tmp_path / run).mkdir()
    machine = {name: f"http://{SECRET}:1"}
    clear = _ACTIONS + _said_and(f"Install-Worker {_asked('')}")
    found = _switch(
        tmp_path / "1", **_AGAIN, stored=_GOOD_FILE, machine=machine, then=clear
    )
    assert found["error"] == ""
    # The worker reads the list only with a proxy, so alone it changes nothing.
    alone = name == "BROWSERFLEET_BROWSER_PROXY_BYPASS"
    assert (name in found["warnings"]) != alone and SECRET not in found["warnings"]
    followed = name == "BROWSERFLEET_BROWSER_PROXY_URL"
    assert ("Job pages connect directly" in _said(found)) != followed
    assert ("Job pages follow the machine-wide variable" in _said(found)) == followed

    # -Check switches nothing, so it does not refuse either.
    checked = _switch(
        tmp_path / "2",
        new="",
        old="a",
        proven=("a",),
        stored=_GOOD_FILE,
        applied=_GOOD,
        machine=machine,
        then=_ACTIONS + "Test-Worker",
    )
    assert checked["error"] == ""
    # The service's own value of the last two takes the place of the machine's.
    assert (name in checked["warnings"]) == (not name.startswith("BROWSERFLEET"))

    without = _switch(tmp_path / "3", **_AGAIN, then=clear)
    assert without["warnings"] == ""


# --- what is kept, and what is shown


@pytest.mark.parametrize("stored", [_GOOD_FILE, SECRET, None])
def test_uninstall_keeps_the_proxy_without_reading_it(
    tmp_path: Path, stored: str | None
) -> None:
    file = tmp_path / "data" / "proxy.json"
    file.parent.mkdir()
    if stored is not None:
        file.write_text(stored, encoding="utf-8")

    said = _run(tmp_path, f"{FIREWALL}{_UNINSTALL}Uninstall-Worker")

    assert (file.read_text(encoding="utf-8") if file.exists() else None) == stored
    assert "removed. Kept:" in said
    assert ("proxy.json" in said) == (stored is not None)
    assert "good.example" not in said and SECRET not in said


def test_a_log_that_is_shown_does_not_tell_the_proxy(tmp_path: Path) -> None:
    said = _run(
        tmp_path,
        r"""
ConvertTo-ProxySetting 'http://Egress.Corp.Example:3128' 'intra,.hidden.example:81' | Out-Null
ConvertTo-ProxySetting 'http://[FD00:0:0::5]:3128' '10.1.2.3' | Out-Null
$logs = Join-Path $DataRoot 'logs'
New-Item -ItemType Directory -Force $logs | Out-Null
$text = "chrome --proxy-server=http://x:1 --proxy-bypass-list=localhost;y --no-first-run`n" +
    "cannot reach egress.corp.example:3128, [fd00::5]:3128 or 10.1.2.3`n" +
    "asked www.hidden.example and INTRA, not an intranet page`n" +
    '{"timestamp":"2026-12-23T10:00:00.000Z","message":"no\negress.corp.example:3128\r\nintra\tintra \u001b10.1.2.3 \\\nintra C:\\nintra \nintranet \\u001bintra"}' + "`n" +
    '2026-12-23T10:00:00.000Z ERROR worker x: no\x0aegress.corp.example:3128\x0d\x0aintra \u2028fd00::5 \U0001f600intra \x0aintranet xintra'
Write-Utf8 (Join-Path $logs 'browserfleet-worker.err.log') $text
Write-Utf8 (Join-Path $logs 'browserfleet-check.out.log') $text
Show-WorkerLog
function sc.exe {}
Show-CheckFailure $logs
""",
    )

    lines = [line for line in said.splitlines() if line and "----" not in line]
    assert (
        lines
        == [
            "chrome --proxy-server=[redacted] --proxy-bypass-list=[redacted] --no-first-run",
            "cannot reach [redacted]:3128, [[redacted]]:3128 or [redacted]",
            "asked www.[redacted] and [redacted], not an intranet page",
            # As the worker writes it, with a line break or another control character
            # right before the name. An escaped backslash is no such character.
            (
                r'{"timestamp":"2026-12-23T10:00:00.000Z","message":"no\n[redacted]:3128'
                r"\r\n[redacted]\t[redacted] \u001b[redacted] \\\n[redacted] C:\\nintra"
                r' \nintranet \\u001bintra"}'
            ),
            (
                r"2026-12-23T10:00:00.000Z ERROR worker x: no\x0a[redacted]:3128"
                r"\x0d\x0a[redacted] \u2028[redacted] \U0001f600[redacted]"
                r" \x0aintranet xintra"
            ),
        ]
        * 2
    )
