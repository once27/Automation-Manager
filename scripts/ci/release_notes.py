"""Check that a release has a version and notes, before anything is built.

The version is the one in the root ``pyproject.toml``; every other component is
held to it by ``apps/api/tests/test_versions.py``. ``--tag`` must name that
version, and ``CHANGELOG.md`` must have a section for it, headed ``## X.Y.Z``
(a date may follow after `` - ``).

Prints ``version=X.Y.Z``, the line a step appends to ``$GITHUB_OUTPUT``, and
writes the section to ``--notes``. Exits 1 with the reason if a check fails.
"""

import argparse
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class ReleaseError(Exception):
    pass


def section(changelog: str, version: str) -> str:
    """The text under the version's heading, up to the next heading of its level."""
    heading = re.compile(rf"## {re.escape(version)}(?: - .*)?")
    lines = changelog.splitlines()
    for number, line in enumerate(lines):
        if heading.fullmatch(line.rstrip()):
            body: list[str] = []
            for following in lines[number + 1 :]:
                if following.startswith("## "):
                    break
                body.append(following)
            text = "\n".join(body).strip()
            if not text:
                raise ReleaseError(f"CHANGELOG.md has nothing under {version}")
            return text + "\n"
    raise ReleaseError(f"CHANGELOG.md has no section headed '## {version}'")


def release(root: Path, tag: str | None) -> tuple[str, str]:
    """The version and its notes. Without a tag (a dry run), no tag is compared."""
    project = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))
    version = str(project["project"]["version"])
    if tag is not None and tag != f"v{version}":
        raise ReleaseError(
            f"the tag {tag!r} is not v{version}, the version of the code"
        )
    changelog = root / "CHANGELOG.md"
    if not changelog.is_file():
        raise ReleaseError("there is no CHANGELOG.md")
    return version, section(changelog.read_text("utf-8"), version)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag")
    parser.add_argument("--notes", type=Path)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    try:
        version, notes = release(args.root, args.tag)
    except ReleaseError as error:
        print(f"release refused: {error}", file=sys.stderr)
        return 1
    if args.notes is not None:
        args.notes.write_text(notes, encoding="utf-8")
    print(f"version={version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
