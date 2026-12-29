"""What a release is refused for, and what ``release.yml`` may publish."""

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).parents[3]
SCRIPT = ROOT / "scripts" / "ci" / "release_notes.py"
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
CHANGELOG = """# Changelog

## 1.2.30

Another release.

## 1.2.3 - 2027-01-02

### Added

- A thing.

## 1.2.2

An older one.
"""


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("release_notes", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release_notes = _load()


def _repository(root: Path, changelog: str | None) -> Path:
    project = '[project]\nname = "x"\nversion = "1.2.3"\n'
    (root / "pyproject.toml").write_text(project, encoding="utf-8")
    if changelog is not None:
        (root / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    return root


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_the_notes_are_the_section_of_the_version(tmp_path: Path) -> None:
    root = _repository(tmp_path, CHANGELOG)
    notes = tmp_path / "notes.md"

    result = _run("--root", str(root), "--tag", "v1.2.3", "--notes", str(notes))

    assert (result.returncode, result.stdout) == (0, "version=1.2.3\n")
    assert notes.read_text("utf-8") == "### Added\n\n- A thing.\n"


@pytest.mark.parametrize(
    ("tag", "changelog", "reason"),
    [
        ("v1.2.4", CHANGELOG, "is not v1.2.3"),
        ("1.2.3", CHANGELOG, "is not v1.2.3"),
        ("v1.2.3", None, "there is no CHANGELOG.md"),
        ("v1.2.3", "## 1.2.30\n\nAnother.\n", "has no section"),
        ("v1.2.3", "## 1.2.3\n\n## 1.2.2\n\nOlder.\n", "has nothing under"),
    ],
)
def test_a_release_is_refused(
    tmp_path: Path, tag: str, changelog: str | None, reason: str
) -> None:
    root = _repository(tmp_path, changelog)

    result = _run("--root", str(root), "--tag", tag)

    assert result.returncode == 1
    assert result.stdout == ""
    assert reason in result.stderr


@pytest.mark.skipif(
    not (ROOT / "CHANGELOG.md").is_file(),
    reason="CHANGELOG.md is not tracked; a release is refused without it",
)
def test_the_changelog_has_notes_for_the_version_of_the_code() -> None:
    version, notes = release_notes.release(ROOT, None)

    assert version and notes.strip()


def _job(name: str) -> str:
    text = WORKFLOW.read_text("utf-8")
    match = re.search(
        rf"^  {name}:\n(.*?)(?=^  [\w-]+:\n|\Z)", text, re.MULTILINE | re.DOTALL
    )
    assert match is not None, name
    return match.group(1)


def test_only_an_approved_tag_of_a_licensed_repository_publishes() -> None:
    publish = _job("publish")

    assert "environment: release" in publish
    assert "github.event_name == 'push' && github.ref_type == 'tag'" in publish
    assert re.search(r"needs: \[[^\]]*\bgate\b", publish)
    # Again in the job itself, ahead of the login to the registry.
    assert publish.index("test -f LICENSE") < publish.index("docker login")
    assert "test -f LICENSE" in _job("gate")
    text = WORKFLOW.read_text("utf-8")
    assert text.count("packages: write") == 1
    assert "packages: write" in publish


def test_the_release_workflow_pins_actions_by_commit() -> None:
    uses = re.findall(r"uses: (\S+)", WORKFLOW.read_text("utf-8"))

    remote = [use for use in uses if not use.startswith("./")]
    assert remote
    assert all(re.fullmatch(r"[^@]+@[0-9a-f]{40}", use) for use in remote)
