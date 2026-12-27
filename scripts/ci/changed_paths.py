"""Decide which optional CI jobs a pull request needs, from the files it changes.

Reads the changed file names (NUL-separated, ``git diff --name-only --no-renames -z``,
so a moved file counts under both its old and its new path) on stdin
and prints ``workers=true|false`` and ``dashboard=true|false``, the lines a step
appends to ``$GITHUB_OUTPUT``.

It leans toward running a job: with ``--all`` (a push to main), with no file names
at all, or with an unreadable list, both are ``true``. Skipping is only for a diff
that is known and touches none of the paths below.
"""

import sys

# The worker image and the native worker are built from these.
# scripts/ci/ is this decision itself: a change to it must not skip its own checks.
WORKER_PREFIXES = ("workers/", ".github/workflows/", "scripts/")
# The load-test scripts are for the python job only. The other scripts (the demos)
# are read by the worker tests, which the Windows job runs.
WORKER_EXCLUDED_PREFIXES = ("scripts/load/",)
WORKER_FILES = (
    "uv.lock",
    "apps/api/browserfleet_api/workers/protocol.py",
    # The Python version of uv, the image's build context and line endings.
    ".python-version",
    ".dockerignore",
    ".gitattributes",
)
# Any pyproject.toml: the image and the installer sync every workspace member.
WORKER_NAMES = ("pyproject.toml",)

DASHBOARD_PREFIXES = ("apps/dashboard/", ".github/workflows/", "scripts/ci/")
DASHBOARD_FILES = (
    "package.json",
    "pnpm-lock.yaml",
    "pnpm-workspace.yaml",
    ".node-version",
    ".gitattributes",
    # A dashboard test compares its sentences with the error codes in it.
    "apps/api/browserfleet_api/jobs/categories.py",
)


def _starts(path: str, prefixes: tuple[str, ...]) -> bool:
    return path.startswith(prefixes)


def needs_workers(path: str) -> bool:
    if _starts(path, WORKER_EXCLUDED_PREFIXES):
        return False
    return (
        _starts(path, WORKER_PREFIXES)
        or path in WORKER_FILES
        or path.rsplit("/", 1)[-1] in WORKER_NAMES
    )


def needs_dashboard(path: str) -> bool:
    return _starts(path, DASHBOARD_PREFIXES) or path in DASHBOARD_FILES


def decide(paths: list[str], *, everything: bool = False) -> dict[str, bool]:
    if everything or not paths:
        return {"workers": True, "dashboard": True}
    return {
        "workers": any(needs_workers(path) for path in paths),
        "dashboard": any(needs_dashboard(path) for path in paths),
    }


def main(argv: list[str]) -> int:
    names = [name for name in sys.stdin.read().split("\0") if name]
    result = decide(names, everything="--all" in argv)
    for key, value in result.items():
        print(f"{key}={'true' if value else 'false'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
