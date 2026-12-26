"""The launcher the Windows service starts, ``workers/windows/launch.py``.

It is run here as the service runs it: ``-I -S``, so that neither the machine's
Python settings nor any installed package can reach it.
"""

from __future__ import annotations

import json
import os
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


@pytest.mark.skipif(sys.platform != "win32", reason="a release has Windows' layout")
def test_launcher_starts_the_real_worker_from_the_checkout(tmp_path: Path) -> None:
    # The checkout is laid out as a release is: source, and .venv beside it.
    result = _launch(LAUNCHER, tmp_path, "--help")

    assert result.returncode == 0, result.stderr
    assert "--config" in result.stdout
