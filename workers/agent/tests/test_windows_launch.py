"""The launcher the Windows service starts, ``workers/windows/launch.py``.

It is run here as the service runs it: ``-I -S``, so that neither the machine's
Python settings nor any installed package can reach it.
"""

from __future__ import annotations

import importlib.util
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[3]
LAUNCHER = ROOT / "workers" / "windows" / "launch.py"
_REMOVED = {
    "DEBUG": "pw:api",
    "PWDEBUG": "1",
    "npm_config_pwdebug": "1",
    "npm_package_config_pwdebug": "1",
    "NODE_OPTIONS": "--inspect",
    "PLAYWRIGHT_NODEJS_PATH": "C:\\elsewhere\\node.exe",
    "PLAYWRIGHT_HOST_PLATFORM_OVERRIDE": "ubuntu24.04-x64",
    "SELENIUM_REMOTE_URL": "http://hub.invalid:4444",
}

# Stands for Playwright: what it can see is what the real driver would inherit.
_FAKE_PLAYWRIGHT = f"""
import os

SEEN = {{name: os.environ.get(name) for name in {tuple(_REMOVED)!r}}}
"""
_FAKE_MAIN = """
import importlib.util
import json
import os

import playwright


def main(argv, *, own_process=False):
    print(json.dumps({
        "argv": argv,
        "own_process": own_process,
        "seen": playwright.SEEN,
        "playwright": playwright.__file__,
        "worker": __file__,
        "kept": os.environ.get("BROWSERFLEET_KEPT"),
    }))
    return 7
"""


def _release(folder: Path) -> Path:
    release = folder / "release"
    package = release / "workers" / "agent" / "browserfleet_worker"
    library = release / ".venv" / "Lib" / "site-packages" / "playwright"
    for path in (package, library, release / "workers" / "windows"):
        path.mkdir(parents=True)
    shutil.copy(LAUNCHER, release / "workers" / "windows" / "launch.py")
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "main.py").write_text(_FAKE_MAIN, encoding="utf-8")
    (library / "__init__.py").write_text(_FAKE_PLAYWRIGHT, encoding="utf-8")
    return release


def _launch(
    launcher: Path, folder: Path, *arguments: str, **environment: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(launcher), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        cwd=folder,
        env={**os.environ, **environment},
        check=False,
    )


def test_launcher_removes_variables_that_change_what_playwright_does(
    tmp_path: Path,
) -> None:
    release = _release(tmp_path)

    result = _launch(
        release / "workers" / "windows" / "launch.py",
        tmp_path,
        "--config",
        "C:\\a folder\\worker.json",
        "--log-timestamps",
        BROWSERFLEET_KEPT="kept",
        PYTHONPATH=str(tmp_path / "elsewhere"),
        **_REMOVED,
    )

    assert result.returncode == 7, result.stderr
    seen: dict[str, Any] = json.loads(result.stdout)
    assert seen["seen"] == dict.fromkeys(_REMOVED)
    assert seen["argv"] == ["--config", "C:\\a folder\\worker.json", "--log-timestamps"]
    assert seen["own_process"] is True
    assert seen["kept"] == "kept"
    assert Path(seen["playwright"]).is_relative_to(release / ".venv")
    assert Path(seen["worker"]).is_relative_to(release / "workers" / "agent")


@pytest.mark.parametrize("missing", [".venv", "workers/agent"])
def test_launcher_says_what_an_incomplete_release_lacks(
    tmp_path: Path, missing: str
) -> None:
    release = _release(tmp_path)
    shutil.rmtree(release / missing)

    result = _launch(release / "workers" / "windows" / "launch.py", tmp_path)

    assert result.returncode == 1
    assert "incomplete release" in result.stderr
    assert str(release) in result.stderr


# Asks Windows, from a process that the worker started, for the limits it is under.
_LIMITED_MAIN = """
import json
import subprocess
import sys

QUERY = '''
import ctypes, json

def query(kind, size):
    value = (ctypes.c_uint64 * size)()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if not kernel32.QueryInformationJobObject(
        None, kind, value, ctypes.sizeof(value), None
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return value

# 64-bit offsets: LimitFlags 16, ActiveProcessLimit 40, JobMemoryLimit 120.
limits, rate = query(9, 18), query(15, 1)
print(json.dumps({
    "flags": limits[2] & 0xFFFFFFFF,
    "processes": limits[5] & 0xFFFFFFFF,
    "memory": limits[15],
    "cpu_flags": rate[0] & 0xFFFFFFFF,
}))
'''


def main(argv, *, own_process=False):
    # Not sys.executable: a virtual environment's python.exe starts the real one in a
    # job of its own, and Windows answers for the innermost job only.
    child = [sys._base_executable, "-I", "-S", "-c", QUERY]
    return subprocess.run(child, check=False).returncode
"""


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows'")
def test_launcher_puts_the_worker_and_what_it_starts_under_limits(
    tmp_path: Path,
) -> None:
    release = _release(tmp_path)
    package = release / "workers" / "agent" / "browserfleet_worker"
    (package / "main.py").write_text(_LIMITED_MAIN, encoding="utf-8")

    result = _launch(
        release / "workers" / "windows" / "launch.py",
        tmp_path,
        BROWSERFLEET_WORKER_CPUS="1",
        BROWSERFLEET_WORKER_MEMORY_MB="3000",
        BROWSERFLEET_WORKER_PROCESSES="50",
    )

    assert result.returncode == 0, result.stderr
    seen: dict[str, int] = json.loads(result.stdout)
    assert seen["flags"] == 0x208  # job memory and active processes
    assert seen["processes"] == 50
    assert seen["memory"] == 3000 * 1024 * 1024
    if (os.cpu_count() or 1) > 1:
        assert seen["cpu_flags"] == 0x5  # enabled, a hard cap


def test_the_limits_have_defaults_and_zero_takes_one_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launcher = runpy.run_path(str(LAUNCHER), run_name="launcher")
    for name in launcher["_LIMITS"]:
        monkeypatch.delenv(name, raising=False)
    assert launcher["read_limits"]() == {
        "BROWSERFLEET_WORKER_CPUS": 2,
        "BROWSERFLEET_WORKER_MEMORY_MB": 4096,
        "BROWSERFLEET_WORKER_PROCESSES": 128,
    }

    monkeypatch.setenv("BROWSERFLEET_WORKER_MEMORY_MB", "0")
    assert launcher["read_limits"]()["BROWSERFLEET_WORKER_MEMORY_MB"] == 0


@pytest.mark.parametrize("value", ["2g", "-1", "1.5", "9999999999"])
def test_launcher_does_not_start_a_worker_with_a_limit_it_cannot_read(
    tmp_path: Path, value: str
) -> None:
    release = _release(tmp_path)

    result = _launch(
        release / "workers" / "windows" / "launch.py",
        tmp_path,
        BROWSERFLEET_WORKER_MEMORY_MB=value,
    )

    assert result.returncode == 1
    assert "BROWSERFLEET_WORKER_MEMORY_MB" in result.stderr
    assert result.stdout == ""  # the worker was not started


def test_launcher_starts_no_worker_when_windows_refuses_a_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = importlib.util.spec_from_file_location("browserfleet_launch", LAUNCHER)
    assert spec is not None and spec.loader is not None
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    for name in launcher._LIMITS:
        monkeypatch.delenv(name, raising=False)

    def refuse(limits: dict[str, int]) -> None:
        raise OSError("access is denied")

    def not_reached(release: Path) -> None:
        raise AssertionError("the launcher went on to the worker")

    monkeypatch.setattr(launcher, "RELEASE", _release(tmp_path))
    monkeypatch.setattr(launcher, "apply_limits", refuse)
    monkeypatch.setattr(launcher, "prepare", not_reached)
    # An import of the worker would now raise too.
    monkeypatch.setitem(sys.modules, "browserfleet_worker.main", None)

    assert launcher.main([]) == 1
    assert "access is denied" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "win32", reason="a release has Windows' layout")
def test_launcher_starts_the_real_worker_from_the_checkout(tmp_path: Path) -> None:
    # The checkout is laid out as a release is: source, and .venv beside it.
    result = _launch(LAUNCHER, tmp_path, "--help")

    assert result.returncode == 0, result.stderr
    assert "--config" in result.stdout
