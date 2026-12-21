"""Check that the worker image cleans up after its jobs and still stops cleanly.

python3 workers/docker/check_init.py [image]

It starts the image with its own entrypoint, with and without Docker's --init, and
removes the containers afterwards. The worker is given an address where nothing
listens, so no API is needed. A worker provisioned as ``linux_headed`` is also run:
it must pass its startup check and stop with exit 0, and without Xvfb it must exit 1
before it connects. Standard library only: CI runs it with system Python.
"""

import json
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

DOCKER = Path(__file__).parent
# Not a real worker: the worker only has to stay up and retry.
CONFIG = {
    "endpoint": "wss://127.0.0.1:1/api/v1/workers/connect",
    "credential": "not-a-real-worker-credential",
    "worker_id": "00000000-0000-0000-0000-000000000000",
    "worker_name": "init-check",
    "platform": "linux",
    "environment": "docker",
    "worker_version": "0.1.0",
    "capabilities": {
        "browsers": ["chromium"],
        "execution_modes": ["headless"],
        "session_modes": ["ephemeral"],
        "max_concurrency": 1,
    },
    "resources": {"cpu_cores": 2, "memory_mb": 2048},
}


HEADED_CONFIG = {
    **CONFIG,
    "worker_name": "init-check-headed",
    "environment": "linux_headed",
    "capabilities": {**CONFIG["capabilities"], "execution_modes": ["headless", "headed"]},
}  # type: ignore[dict-item]


def _docker(*args: str, stdin: str | None = None) -> str:
    """Run a docker command and return what it wrote to stdout and stderr."""
    done = subprocess.run(
        ["docker", *args],
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    if done.returncode != 0:
        raise SystemExit(f"docker {args[0]} failed:\n{done.stdout}{done.stderr}")
    return done.stdout + done.stderr


def _wait(done: Callable[[], bool], failure: str) -> None:
    deadline = time.monotonic() + 20
    while not done():
        if time.monotonic() > deadline:
            raise SystemExit(f"FAILED: {failure}")
        time.sleep(0.2)


def _zombies(name: str) -> list[str]:
    script = "grep -l '^State:.Z' /proc/[0-9]*/status 2>/dev/null || true"
    return _docker("exec", name, "sh", "-c", script).split()


def _leftovers(name: str) -> str:
    """What a headed job started: processes, and the files of its display."""
    script = (
        "grep -lE '^Name:.(Xvfb|chrom)' /proc/[0-9]*/status 2>/dev/null; "
        "ls -d /tmp/browserfleet-display-* /tmp/.X11-unix/X* "
        "/tmp/.X11-unix/browserfleet/browserfleet-display-* 2>/dev/null; true"
    )
    return _docker("exec", name, "sh", "-c", script).strip()


def _check(image: str, config: Path, *flags: str, headed: bool = False) -> None:
    name = f"browserfleet-init-check-{uuid4().hex[:8]}"
    label = " ".join(flags) or "no --init"
    if headed:
        label = f"headed worker, {label}"
    try:
        _docker(
            "run", "-d", "--name", name, *flags,
            "--cpus", "2", "--memory", "2g", "--pids-limit", "512",
            "--security-opt", f"seccomp={DOCKER / 'seccomp_profile.json'}",
            "-v", f"{config}:/run/browserfleet/worker.json:ro",
            image,
        )  # fmt: skip
        # Its signal handlers are in place once it has tried to connect.
        _wait(
            lambda: "reconnecting" in _docker("logs", name), "the worker did not start"
        )
        if headed:  # it was logged before the worker first tried to connect
            logs = _docker("logs", name)
            if "headed browsers can be opened" not in logs:
                raise SystemExit(f"FAILED: {label}: no startup check\n{logs}")

        # The shell exits at once, which leaves sleep to the container's init.
        orphan = _docker(
            "exec", name, "sh", "-c", "sleep 0.5 >/dev/null 2>&1 & echo $!"
        ).strip()
        gone = f"test -e /proc/{orphan} && echo there || echo gone"
        _wait(
            lambda: _docker("exec", name, "sh", "-c", gone).strip() == "gone",
            f"{label}: an orphaned process was left as a zombie",
        )

        # The same with the processes that Chromium really leaves behind.
        smoke = (DOCKER / "smoke.py").read_text(encoding="utf-8")
        _docker("exec", "-i", name, "/app/.venv/bin/python", "-", stdin=smoke)
        _wait(lambda: not _zombies(name), f"{label}: a job left zombie processes")

        # Headed jobs also start a display each.
        for _ in range(2):
            _docker(
                *("exec", "-i", name, "/app/.venv/bin/python", "-", "headed"),
                stdin=smoke,
            )
        _wait(
            lambda: not _zombies(name) and not _leftovers(name),
            f"{label}: a headed job left something behind",
        )

        _docker("stop", name)
        code = _docker("inspect", "-f", "{{.State.ExitCode}}", name).strip()
        logs = _docker("logs", name)
        if code != "0":
            raise SystemExit(f"FAILED: {label}: docker stop gave exit {code}\n{logs}")
        if "tini (" in logs.lower():  # how tini signs its warnings
            raise SystemExit(f"FAILED: {label}: the init complained\n{logs}")
        print(f"ok: {label}: orphans reaped, headed jobs cleaned up, stop exit 0")
    except SystemExit:
        # The container is about to be removed, and its logs say why.
        subprocess.run(["docker", "logs", name], check=False)
        raise
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


def _check_without_display(image: str, config: Path) -> None:
    """A headed worker that cannot start a display must say why and exit 1."""
    name = f"browserfleet-init-check-{uuid4().hex[:8]}"
    try:
        _docker(
            "run", "-d", "--name", name,
            "--cpus", "2", "--memory", "2g", "--pids-limit", "512",
            "--security-opt", f"seccomp={DOCKER / 'seccomp_profile.json'}",
            "-v", f"{config}:/run/browserfleet/worker.json:ro",
            "-e", "PATH=/app/.venv/bin",  # so that Xvfb is not found
            image,
        )  # fmt: skip
        _wait(
            lambda: _docker("inspect", "-f", "{{.State.Running}}", name).strip()
            == "false",
            "the worker did not exit",
        )
        code = _docker("inspect", "-f", "{{.State.ExitCode}}", name).strip()
        logs = _docker("logs", name)
        if code != "1" or "cannot open a headed chromium" not in logs:
            raise SystemExit(f"FAILED: no display: exit {code}\n{logs}")
        if "reconnecting" in logs:
            raise SystemExit(f"FAILED: no display: the worker went on to connect\n{logs}")
        print("ok: no display: exit 1, reason logged, never connected")
    except SystemExit:
        subprocess.run(["docker", "logs", name], check=False)
        raise
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


def main() -> None:
    image = sys.argv[1] if len(sys.argv) > 1 else "browserfleet-worker"
    with tempfile.TemporaryDirectory() as folder:
        config = Path(folder) / "worker.json"
        config.write_text(json.dumps(CONFIG), encoding="utf-8")
        # The container's user is not the one who wrote it.
        Path(folder).chmod(0o755)
        config.chmod(0o644)
        _check(image, config)
        _check(image, config, "--init")
        headed = Path(folder) / "headed.json"
        headed.write_text(json.dumps(HEADED_CONFIG), encoding="utf-8")
        headed.chmod(0o644)
        _check(image, headed, headed=True)
        _check(image, headed, "--init", headed=True)
        _check_without_display(image, headed)


if __name__ == "__main__":
    main()
