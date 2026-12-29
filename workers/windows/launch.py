"""Start the installed Windows worker from the release this file is in.

    <python>\\python.exe -I -S -B -X utf8 <release>\\workers\\windows\\launch.py ...

The service runs the pinned base interpreter itself, not the virtual environment's
python.exe, which follows a newer patch release of Python and would break a
rollback. -I -S keeps out the machine's Python settings and its installed packages,
so the release's own are added here. The arguments are the worker's.

Before the worker starts, this process puts itself in a job object with limits on
CPU, memory and processes. Everything it starts, the browsers included, is in that job
too. It serves the service and the headed worker's scheduled task.
"""

import ctypes
import json
import os
import site
import sys
from datetime import UTC, datetime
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


# Of the whole worker, not of one job. The machine's variable of the same name changes a
# limit, and 0 takes it away.
_LIMITS = {
    "BROWSERFLEET_WORKER_CPUS": 2,
    "BROWSERFLEET_WORKER_MEMORY_MB": 4096,
    "BROWSERFLEET_WORKER_PROCESSES": 128,
}
# Windows' own numbers: kinds of information, and which limits of them count.
_EXTENDED_LIMITS = 9
_CPU_RATE = 15
_LIMIT_ACTIVE_PROCESS = 0x8
_LIMIT_JOB_MEMORY = 0x200
_CPU_HARD_CAP = 0x1 | 0x4  # enabled, and never more


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _CpuRate(ctypes.Structure):
    _fields_ = [("ControlFlags", ctypes.c_uint32), ("CpuRate", ctypes.c_uint32)]


def read_limits() -> dict[str, int]:
    """The limits asked for. A value that is not a whole number is an error."""
    limits: dict[str, int] = {}
    for name, default in _LIMITS.items():
        text = os.environ.get(name, "").strip()
        if text and not (text.isascii() and text.isdecimal() and len(text) < 10):
            raise ValueError(f"{name} must be a whole number; 0 means no limit")
        limits[name] = int(text) if text else default
    return limits


def apply_limits(limits: dict[str, int]) -> None:
    """Put this process, and all that it starts from now on, under ``limits``.

    Raises OSError if Windows refuses: a worker must not run with fewer limits than
    it says. Windows only; elsewhere the release is not run, only its launcher.
    """
    if sys.platform != "win32":
        return
    cpus = limits["BROWSERFLEET_WORKER_CPUS"]
    memory = limits["BROWSERFLEET_WORKER_MEMORY_MB"] * 1024 * 1024
    processes = limits["BROWSERFLEET_WORKER_PROCESSES"]
    all_cpus = os.cpu_count() or 1
    capped = 0 < cpus < all_cpus
    if not (capped or memory or processes):
        return
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = ctypes.c_void_p
    kernel32.CreateJobObjectW.restype = handle
    kernel32.CreateJobObjectW.argtypes = [handle, ctypes.c_wchar_p]
    kernel32.SetInformationJobObject.argtypes = [
        handle,
        ctypes.c_int,
        handle,
        ctypes.c_uint32,
    ]
    kernel32.AssignProcessToJobObject.argtypes = [handle, handle]
    kernel32.GetCurrentProcess.restype = handle
    kernel32.CloseHandle.argtypes = [handle]

    def need(done: object) -> None:
        if not done:
            raise ctypes.WinError(ctypes.get_last_error())

    job = kernel32.CreateJobObjectW(None, None)
    need(job)
    try:
        extended = _ExtendedLimits()
        if memory:
            extended.BasicLimitInformation.LimitFlags |= _LIMIT_JOB_MEMORY
            extended.JobMemoryLimit = memory
        if processes:
            extended.BasicLimitInformation.LimitFlags |= _LIMIT_ACTIVE_PROCESS
            extended.BasicLimitInformation.ActiveProcessLimit = processes
        need(
            kernel32.SetInformationJobObject(
                job,
                _EXTENDED_LIMITS,
                ctypes.byref(extended),
                ctypes.sizeof(extended),
            )
        )
        if capped:
            # Of all the machine's processors, in hundredths of a percent.
            rate = _CpuRate(_CPU_HARD_CAP, max(1, cpus * 10_000 // all_cpus))
            need(
                kernel32.SetInformationJobObject(
                    job, _CPU_RATE, ctypes.byref(rate), ctypes.sizeof(rate)
                )
            )
        # Also inside another job, as a scheduled task is (Windows 8 and later).
        need(kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess()))
    finally:
        kernel32.CloseHandle(job)  # the job lasts as long as a process is in it


def _say(level: str, message: str) -> None:
    """A line like the worker's own, whose logging is not set up yet."""
    now = datetime.now(UTC).isoformat(timespec="milliseconds")
    line = {
        "timestamp": now.replace("+00:00", "Z"),
        "level": level,
        "service": "worker",
        "logger": "launch",
        "message": message,
    }
    print(json.dumps(line, separators=(",", ":")), file=sys.stderr, flush=True)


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
    try:
        limits = read_limits()
        apply_limits(limits)
    except (OSError, ValueError) as error:
        _say("ERROR", f"worker stopped: the resource limits were not set: {error}")
        return 1
    if sys.platform == "win32":
        said = ", ".join(f"{name}={value}" for name, value in limits.items())
        _say("INFO", f"resource limits of the worker (0 is none): {said}")
    prepare(RELEASE)
    from browserfleet_worker.main import main as run_worker

    return run_worker(arguments, own_process=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
