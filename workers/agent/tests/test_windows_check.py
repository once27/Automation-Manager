"""The Windows release check, ``workers/windows/check.py``."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from browserfleet_worker.environments.windows_native import WindowsNativeEnvironment

ROOT = Path(__file__).resolve().parents[3]
CHECK = ROOT / "workers" / "windows" / "check.py"
SECRET = "marker-credential-that-must-not-be-printed"
windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="reads Windows process tokens"
)


def _load() -> ModuleType:
    specification = importlib.util.spec_from_file_location("windows_check", CHECK)
    assert specification and specification.loader
    module = importlib.util.module_from_spec(specification)
    path = list(sys.path)
    try:
        specification.loader.exec_module(module)
    finally:
        sys.path[:] = path  # it adds its own folder, for the service's sake
    return module


class _Anything:
    """A browser, context and page that do nothing."""

    def __getattr__(self, name: str) -> Any:
        async def nothing(*args: object, **kwargs: object) -> _Anything:
            return _Anything()

        return nothing


class _Environment:
    def __init__(self) -> None:
        self.closed = self.stopped = False

    async def start(self) -> None:
        pass

    async def launch_browser(self, name: str = "chromium") -> _Anything:
        return _Anything()

    async def create_context(self, browser: object) -> _Anything:
        return _Anything()

    async def close_browser(self, browser: object) -> None:
        self.closed = True

    async def stop(self) -> None:
        self.stopped = True


def _check_with(
    monkeypatch: pytest.MonkeyPatch, levels: list[int] | Exception
) -> tuple[bool, _Environment]:
    check = _load()

    def read() -> list[int]:
        if isinstance(levels, Exception):
            raise levels
        return levels

    monkeypatch.setattr(check, "renderer_levels", read)
    environment = _Environment()
    return asyncio.run(check.check_browser(environment)), environment


def test_check_passes_when_every_renderer_is_untrusted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    passed, environment = _check_with(monkeypatch, [0, 0])

    assert passed
    assert capsys.readouterr().out.startswith("ok: headless Chromium")
    assert environment.closed and environment.stopped


@pytest.mark.parametrize(
    ("levels", "reason"),
    [
        ([0, 0x2000], "0x2000"),
        ([0x3000], "0x3000"),
        ([], "no renderer"),
        (OSError("access is denied"), "access is denied"),
    ],
)
def test_check_fails_when_a_renderer_is_not_untrusted(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    levels: list[int] | Exception,
    reason: str,
) -> None:
    passed, environment = _check_with(monkeypatch, levels)

    output = capsys.readouterr().out
    assert not passed
    assert output.startswith("FAILED: ") and reason in output
    assert "ok:" not in output
    assert environment.closed and environment.stopped


@windows_only
def test_real_unsandboxed_chromium_fails_the_check(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The control: without it, a reading that is always 0 would pass for a sandbox."""

    class Unsandboxed(WindowsNativeEnvironment):
        def _sandbox_enabled(self) -> bool:
            return False

    passed = asyncio.run(_load().check_browser(Unsandboxed()))

    output = capsys.readouterr().out
    assert not passed
    assert "integrity" in output, output


def _run(*arguments: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", str(CHECK), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        cwd=cwd,
        env={**os.environ},
        check=False,
    )


@windows_only
def test_real_check_opens_a_sandboxed_chromium(tmp_path: Path) -> None:
    result = _run(cwd=tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok: headless Chromium opens, sandboxed (renderer 0x0)" in result.stdout


def _worker_json(**changes: object) -> dict[str, object]:
    return {
        "endpoint": "wss://control.example/api/v1/workers/connect",
        "credential": SECRET,
        "worker_id": "00000000-0000-0000-0000-000000000000",
        "worker_name": "windows-check",
        "platform": "windows",
        "environment": "windows_native",
        "worker_version": "0.1.0",
        "capabilities": {
            "browsers": ["chromium"],
            "execution_modes": ["headless"],
            "session_modes": ["ephemeral"],
            "max_concurrency": 1,
        },
        "resources": {"cpu_cores": 2, "memory_mb": 2048},
    } | changes


def _check_config(folder: Path, content: str) -> subprocess.CompletedProcess[str]:
    path = folder / "worker.json"
    path.write_text(content, encoding="utf-8")
    return _run("--config", str(path), cwd=folder)


def test_check_loads_a_windows_native_config(tmp_path: Path) -> None:
    result = _check_config(tmp_path, json.dumps(_worker_json()))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok: worker.json loads" in result.stdout
    assert SECRET not in result.stdout + result.stderr


def test_bad_config_names_fields_and_no_values(tmp_path: Path) -> None:
    content = json.dumps(
        _worker_json(endpoint=f"ws://{SECRET}", worker_id=SECRET, extra=SECRET)
    )

    result = _check_config(tmp_path, content)

    assert result.returncode == 1
    for field in ("endpoint", "worker_id", "extra"):
        assert f"FAILED: worker.json: {field} (" in result.stdout
    assert SECRET not in result.stdout + result.stderr


@pytest.mark.parametrize("environment", ["docker", "linux_headed"])
def test_config_for_another_environment_is_refused(
    tmp_path: Path, environment: str
) -> None:
    # It loads, and the worker would then run without the Windows adapter's
    # startup check and forced sandbox.
    content = json.dumps(_worker_json(platform="linux", environment=environment))

    result = _check_config(tmp_path, content)

    assert result.returncode == 1
    assert "FAILED: worker.json: environment (" in result.stdout
    assert "ok:" not in result.stdout
    assert SECRET not in result.stdout + result.stderr


@pytest.mark.parametrize("content", [f'{{"credential": "{SECRET}"', "[]"])
def test_unreadable_config_is_refused_without_quoting_it(
    tmp_path: Path, content: str
) -> None:
    result = _check_config(tmp_path, content)

    assert result.returncode == 1
    assert "FAILED: worker.json" in result.stdout
    assert SECRET not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "arguments", [("--config",), ("--blocked", "1"), ("--confg", "worker.json")]
)
def test_arguments_it_does_not_know_never_report_success(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    result = _run(*arguments, cwd=tmp_path)

    assert result.returncode == 1
    assert "FAILED: usage" in result.stdout
    assert "ok:" not in result.stdout
