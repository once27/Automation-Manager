"""Start the installed Windows worker from the release this file is in.

    <python>\\python.exe -I -S -B -X utf8 <release>\\workers\\windows\\launch.py ...

The service runs the pinned base interpreter itself, not the virtual environment's
python.exe, which follows a newer patch release of Python and would break a
rollback. -I -S keeps out the machine's Python settings and its installed packages,
so the release's own are added here. The arguments are the worker's.
"""

import os
import site
import sys
from pathlib import Path

RELEASE = Path(__file__).resolve().parents[2]
# Each makes Playwright or its Node driver print, or open, what the logs and the
# machine must not have: "pw:api" prints URLs with their tokens. A service gets the
# machine's variables, so they are removed here.
_DEBUG_VARIABLES = ("DEBUG", "PWDEBUG", "NODE_OPTIONS")


def _source(release: Path) -> Path:
    return release / "workers" / "agent"


def _packages(release: Path) -> Path:
    return release / ".venv" / "Lib" / "site-packages"


def prepare(release: Path) -> None:
    """Make the release importable. Before anything of the worker's is imported."""
    for name in _DEBUG_VARIABLES:
        os.environ.pop(name, None)
    sys.path.insert(0, str(_source(release)))
    site.addsitedir(str(_packages(release)))


def main(arguments: list[str]) -> int:
    for folder in (_source(RELEASE), _packages(RELEASE)):
        if not folder.is_dir():
            print(f"incomplete release: {folder} is missing", file=sys.stderr)
            return 1
    prepare(RELEASE)
    from browserfleet_worker.main import main as run_worker

    return run_worker(arguments)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
