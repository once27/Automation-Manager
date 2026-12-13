"""Checks on repository files that containers execute directly."""

from pathlib import Path

REPOSITORY_ROOT = Path(__file__).parents[3]


def test_shell_scripts_have_unix_line_endings() -> None:
    """A CRLF checkout breaks scripts mounted into Linux containers."""
    scripts = sorted((REPOSITORY_ROOT / "infra").glob("*.sh"))

    assert scripts
    assert [path.name for path in scripts if b"\r" in path.read_bytes()] == []
