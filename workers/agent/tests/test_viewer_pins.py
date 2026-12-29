"""CI's check that Ubuntu offers nothing newer than the viewer image's pins.

Ubuntu keeps a release's old versions installable, so an exact pin goes on building
after a security update. ``check_pins.py`` is what says so. These tests give it the
answers of a container instead of starting one.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from typing import Any

import pytest

_VIEWER = Path(__file__).resolve().parents[3] / "workers" / "docker" / "viewer"
_DOCKERFILE = _VIEWER / "Dockerfile"


def _module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "viewer_check_pins", _VIEWER / "check_pins.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_pins = _module()
PINS: dict[str, str] = check_pins.read_dockerfile(_DOCKERFILE.read_text("utf-8"))[1]


def _sources(*suites: str) -> str:
    return "Package files:\n" + "".join(
        f" 500 http://archive.ubuntu.com/ubuntu {suite}/main amd64 Packages\n"
        f"     release v=24.04,o=Ubuntu,a={suite},n=noble,l=Ubuntu,c=main\n"
        for suite in suites
    )


def _answer(
    candidates: dict[str, str],
    suites: tuple[str, ...] = ("noble", "noble-updates", "noble-security"),
) -> str:
    blocks = "".join(
        f"{name}:\n  Installed: (none)\n  Candidate: {version}\n  Version table:\n"
        for name, version in candidates.items()
    )
    return f"{_sources(*suites)}::packages::\n{blocks}::codename::noble\n"


def _run(
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
    status: int = 0,
    dockerfile: Path = _DOCKERFILE,
) -> int:
    def run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        assert command[:2] == ["docker", "run"]
        assert any(word.split("@")[0] == "ubuntu:24.04" for word in command)
        return subprocess.CompletedProcess(command, status, answer, "E: no network\n")

    monkeypatch.setattr(check_pins.subprocess, "run", run)
    return check_pins.main([str(dockerfile)])


def test_every_package_the_dockerfile_takes_from_ubuntu_is_checked() -> None:
    assert set(PINS) == {
        "novnc",  # taken by download, in the first stage
        "tigervnc-scraping-server",
        "tigervnc-tools",
        "websockify",
        "python3-websockify",
    }


def test_current_pins_pass(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(monkeypatch, _answer(PINS)) == 0
    assert "novnc" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["novnc", "websockify"])
def test_a_newer_version_fails_and_is_named(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    newer = PINS[name] + "ubuntu0.1"

    assert _run(monkeypatch, _answer({**PINS, name: newer})) == 1

    assert f"{name}: pinned {PINS[name]}, candidate {newer}" in capsys.readouterr().err


@pytest.mark.parametrize("candidate", [None, "(none)"])
def test_a_missing_candidate_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    candidate: str | None,
) -> None:
    candidates = {name: v for name, v in PINS.items() if name != "websockify"}
    if candidate is not None:
        candidates["websockify"] = candidate

    assert _run(monkeypatch, _answer(candidates)) == 1

    assert "websockify: no candidate" in capsys.readouterr().err


def test_a_failed_apt_update_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(monkeypatch, _answer(PINS), status=100) == 1
    assert "E: no network" in capsys.readouterr().err
    # Without this, apt-get update exits 0 when it cannot fetch a list.
    assert "APT::Update::Error-Mode=any" in check_pins.SCRIPT


@pytest.mark.parametrize("missing", ["noble-updates", "noble-security"])
def test_a_missing_pocket_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    missing: str,
) -> None:
    suites = tuple({"noble", "noble-updates", "noble-security"} - {missing})

    assert _run(monkeypatch, _answer(PINS, suites)) == 1

    assert missing in capsys.readouterr().err


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("apt-get install -y novnc", "not pinned to one exact version"),
        ("apt-get install -y novnc=1.*", "not pinned to one exact version"),
        ("apt-get install -y novnc=$NOVNC", "not pinned to one exact version"),
        ("apt-get install -y python3", "found no pinned package"),
        ('sh -c "apt-get install -y novnc=1"', "cannot read the packages of"),
        ("apt-get install novnc=1 && apt-get install novnc=2", "two versions"),
        # An option's value is not the subcommand: the install must not be skipped.
        (
            "apt-get install novnc=1 && apt-get -o Acquire::Retries=3 install x=1",
            "cannot read the packages of",
        ),
    ],
)
def test_a_dockerfile_it_cannot_read_fully_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    body: str,
    message: str,
) -> None:
    path = tmp_path / "Dockerfile"
    path.write_text(f"FROM ubuntu:24.04\nRUN {body}\n", "utf-8")

    assert _run(monkeypatch, _answer({"novnc": "1"}), dockerfile=path) == 1

    assert message in capsys.readouterr().err


def test_two_base_images_fail() -> None:
    dockerfile = "FROM debian:13\nFROM ubuntu:24.04\nRUN apt-get install novnc=1\n"

    with pytest.raises(check_pins.CheckFailed, match="one base image"):
        check_pins.read_dockerfile(dockerfile)
