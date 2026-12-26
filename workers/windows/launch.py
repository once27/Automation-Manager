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
# A service gets the machine's variables, so these are removed here.
_REMOVED_VARIABLES = (
    # These make Playwright or its Node driver print, or open, what the logs and the
    # machine must not have: "pw:api" prints URLs with their tokens.
    "DEBUG",
    "PWDEBUG",
    "npm_config_pwdebug",  # Playwright reads these two when PWDEBUG is not set
    "npm_package_config_pwdebug",
    "NODE_OPTIONS",
    # These make it start another Node, look for another system's browser, or use a
    # browser on another machine: none is a program the firewall rules name.
    "PLAYWRIGHT_NODEJS_PATH",
    "PLAYWRIGHT_HOST_PLATFORM_OVERRIDE",
    "SELENIUM_REMOTE_URL",
)


def _source(release: Path) -> Path:
    return release / "workers" / "agent"


def _packages(release: Path) -> Path:
    return release / ".venv" / "Lib" / "site-packages"


def prepare(release: Path) -> None:
    """Make the release importable. Before anything of the worker's is imported."""
    for name in _REMOVED_VARIABLES:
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

    return run_worker(arguments, own_process=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
