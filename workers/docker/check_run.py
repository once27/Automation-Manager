"""CI only: show that run.py's limits are in force and Chromium keeps its sandbox.

sudo CI=true python3 workers/docker/check_run.py [image]

It installs the workers' network (network.py), starts workers with run.py, asks the
kernel for their limits, runs headless and headed jobs under them and fills the disk
and the memory. No API is needed: a worker stays up and retries. It changes the
firewall, so it runs on a throwaway machine only and refuses without CI=true.
Standard library only.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import check_init
import network

HERE = Path(__file__).resolve().parent
NAME = "bf-check-worker"
VOLUME = "bf-check-x11"
WORKER_USER = 1001  # the image's pwuser, which run.py names in its warnings
PYTHON = "/app/.venv/bin/python"
MB = 1024 * 1024
SMOKE = (HERE / "smoke.py").read_text(encoding="utf-8")

docker = check_init._docker
wait = check_init._wait


def fail(what: str) -> None:
    raise SystemExit(f"FAILED: {what}")


def ok(what: str) -> None:
    print(f"ok: {what}", flush=True)


def expect(what: str, found: object, wanted: object) -> None:
    if found != wanted:
        fail(f"{what} is {found!r}, not {wanted!r}")


def start(*arguments: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, str(HERE / "run.py"), "--name", NAME, *arguments],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def started(*arguments: str) -> str:
    """Start a worker and wait until it tries to connect; returns its log."""
    done = start(*arguments)
    if done.returncode != 0:
        fail(f"run.py {' '.join(arguments)}:\n{done.stdout}{done.stderr}")
    if "cannot read" in done.stderr or "every user" in done.stderr:
        fail(f"run.py warns about a file with the right mode:\n{done.stderr}")
    wait(lambda: "reconnecting" in docker("logs", NAME), "the worker did not start")
    return docker("logs", NAME)


def refused(reason: str, *arguments: str) -> None:
    done = start(*arguments)
    if done.returncode == 0 or reason not in done.stderr:
        fail(f"run.py did not refuse with {reason!r}:\n{done.stdout}{done.stderr}")
    if NAME in docker("ps", "-a", "--format", "{{.Names}}"):
        fail("run.py refused, but there is a container")
    ok(f"refused: {reason}")


def shell(command: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        ["docker", "exec", NAME, "sh", "-c", command],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def python(code: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        ["docker", "exec", NAME, PYTHON, "-c", code],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def job(mode: str) -> "subprocess.CompletedProcess[str]":
    """One job with the real adapter, in the running worker's container."""
    return subprocess.run(
        ["docker", "exec", "-i", NAME, PYTHON, "-", mode],
        input=SMOKE,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def must_run(mode: str, when: str) -> None:
    done = job(mode)
    if done.returncode != 0:
        fail(f"a {mode} job {when}:\n{done.stdout}{done.stderr}")
    ok(f"a {mode} job {when}")


# ---------------------------------------------------------------- the limits


def check_limits(*, processes: int, memory_mb: int) -> None:
    cgroup = {
        "pids.max": str(processes),
        "memory.max": str(memory_mb * MB),
        "memory.swap.max": "0",
        "cpu.max": "200000 100000",
    }
    for name, wanted in cgroup.items():
        expect(name, shell(f"cat /sys/fs/cgroup/{name}").stdout.strip(), wanted)
    ok(f"the kernel's limits: {cgroup}")

    status = dict(
        line.split(":", 1) for line in shell("cat /proc/1/status").stdout.splitlines()
    )
    for name, wanted in {
        "CapEff": 0,
        "CapPrm": 0,
        "CapAmb": 0,
        "CapBnd": 1 << 18,  # CAP_SYS_CHROOT
    }.items():
        expect(name, int(status[name], 16), wanted)
    expect("NoNewPrivs", status["NoNewPrivs"].strip(), "1")
    expect("Seccomp", status["Seccomp"].strip(), "2")
    expect("the worker's user", status["Uid"].split()[0], str(WORKER_USER))
    ok("the worker is not root and holds no capability")

    [found] = json.loads(docker("inspect", NAME))
    expect("network", list(found["NetworkSettings"]["Networks"]), [network.NETWORK])
    log = found["HostConfig"]["LogConfig"]
    if log["Type"] in ("json-file", "local"):
        expect("log", log["Config"], {"max-size": "10m", "max-file": "3"})


def check_disk() -> None:
    # The user's own folder, so that only the read-only root can refuse it.
    done = shell("touch /home/pwuser/x")
    if done.returncode == 0 or "Read-only file system" not in done.stderr:
        fail(f"writing outside /tmp: {done.stderr or 'it worked'}")
    displays = shell("stat -c '%u %a' /tmp/.X11-unix").stdout.strip()
    expect("the display folder's owner and mode", displays, "0 1777")

    done = python("""
import errno
size = 0
try:
    with open("/tmp/fill", "wb", buffering=0) as file:
        while size < 1024:
            file.write(bytes(1024 * 1024))
            size += 1
    print(size, "written")
except OSError as error:
    print(size, errno.errorcode[error.errno])
""")
    size, _, reason = done.stdout.strip().partition(" ")
    if reason != "ENOSPC" or not 400 <= int(size) <= 512:
        fail(f"filling /tmp: {done.stdout}{done.stderr}")
    ok(f"/tmp is full after {size} MB, and nothing else can be written to")
    # Either is fine: Chromium can open a small page without room for its files.
    how = "runs" if job("headless").returncode == 0 else "fails"
    print(f"note: a small job with a full /tmp {how}", flush=True)
    shell("rm /tmp/fill")
    must_run("headless", "after it")


def check_exhaustion() -> None:
    """The process that takes too much ends; the worker goes on."""
    done = python("data = b'x' * (3 * 1024 ** 3); print(len(data))")
    expect("exit of a process that takes 3 GB", done.returncode, 137)
    done = python("""
import threading
started = 0
gate = threading.Event()
try:
    while started < 5000:
        threading.Thread(target=gate.wait, daemon=True).start()
        started += 1
except RuntimeError:
    pass
gate.set()
print(started)
""")
    count = int(done.stdout.strip() or "0")
    if not 0 < count < 512:
        fail(f"{count} threads started under a limit of 512: {done.stderr}")
    expect(
        "running", docker("inspect", "-f", "{{.State.Running}}", NAME).strip(), "true"
    )
    ok(f"3 GB are refused, and more than {count} threads; the worker goes on")
    must_run("headless", "after that")


# ---------------------------------------------------------------- the sandbox


def _filters(pid: str) -> int:
    for line in Path("/proc", pid, "status").read_text().splitlines():
        if line.startswith("Seccomp_filters:"):
            return int(line.split()[1])
    fail("this kernel does not say how many seccomp filters a process has")
    return 0


def _renderers(main: str) -> "list[str]":
    """Process ids, as this machine numbers them, in the worker's container."""
    group = Path("/proc", main, "cgroup").read_text().strip().partition("::")[2]
    found = []
    for pid in Path(f"/sys/fs/cgroup{group}/cgroup.procs").read_text().split():
        try:
            command = Path("/proc", pid, "cmdline").read_bytes()
        except OSError:  # it has just ended
            continue
        if b"--type=renderer" in command:
            if b"--no-sandbox" in command:
                fail("a renderer runs without the sandbox")
            found.append(pid)
    return found


def check_sandbox(mode: str) -> None:
    """Look at the renderer from outside, while a page is open."""
    process = subprocess.Popen(
        ["docker", "exec", "-i", NAME, PYTHON, "-", mode, "127.0.0.1", "15"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(SMOKE)
    process.stdin.close()
    if process.stdout.readline().strip() != "holding":
        fail(f"{mode}: no page was opened")
    main = docker("inspect", "-f", "{{.State.Pid}}", NAME).strip()
    renderers = _renderers(main)
    if not renderers:
        fail(f"{mode}: no renderer was found")
    for pid in renderers:
        for space in ("user", "pid", "net"):
            links = [os.readlink(f"/proc/{p}/ns/{space}") for p in (pid, main)]
            if links[0] == links[1]:
                fail(f"{mode}: the renderer shares the worker's {space} namespace")
        if _filters(pid) <= _filters(main):
            fail(f"{mode}: the renderer has no seccomp filter of Chromium's own")
    rest = process.stdout.read()
    if process.wait(120) != 0:
        fail(f"the {mode} job:\n{rest}")
    ok(f"a {mode} job ran, {len(renderers)} renderer(s) sandboxed")


def note_whether_chroot_is_needed(image: str) -> None:
    """For the record only: if Chromium runs without it, run.py can drop it."""
    done = subprocess.run(
        [
            *("docker", "run", "--rm", "-i", "--network", "none", "--read-only"),
            *("--tmpfs", "/tmp:size=512m,mode=1777", "-e", "HOME=/tmp"),
            *("--cap-drop", "ALL", "--security-opt", "no-new-privileges"),
            *("--security-opt", f"seccomp={HERE / 'seccomp_profile.json'}"),
            *("--entrypoint", PYTHON, image, "-"),
        ],
        input=SMOKE,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    needed = "is needed" if done.returncode != 0 else "IS NOT NEEDED: take it out"
    print(f"note: SYS_CHROOT {needed}", flush=True)


# ---------------------------------------------------------------- all of it


def _write(folder: Path, name: str, config: "dict[str, Any]") -> str:
    path = folder / name
    path.write_text(json.dumps(config), encoding="utf-8")
    # As the guide says: the worker's, readable by the operator's group, no one else's.
    if hasattr(os, "chown"):
        os.chown(path, WORKER_USER, 0)
    path.chmod(0o440)
    return str(path)


def _all(image: str, folder: Path) -> None:
    tag = ("--image", image)
    headless = _write(folder, "headless.json", check_init.CONFIG)
    config: dict[str, Any] = json.loads(json.dumps(check_init.HEADED_CONFIG))
    config["capabilities"]["max_concurrency"] = 3
    headed = _write(folder, "headed.json", config)

    refused("there is no network", "--config", headless, *tag)
    subprocess.run([sys.executable, str(HERE / "network.py"), "install"], check=True)

    print("== a headless worker", flush=True)
    started("--config", headless, *tag)
    check_limits(processes=512, memory_mb=2048)
    check_sandbox("headless")
    check_disk()
    check_exhaustion()
    if start("--config", headless, *tag).returncode == 0:
        fail("a second worker of the same name was started")
    docker("stop", NAME)
    code = docker("inspect", "-f", "{{.State.ExitCode}}", NAME).strip()
    expect("exit after docker stop", code, "0")
    ok("docker stop: exit 0")
    docker("rm", NAME)

    print("== a headed worker for 3 jobs", flush=True)
    log = started("--config", headed, *tag)
    if "headed browsers can be opened" not in log:
        fail(f"no startup check:\n{log}")
    if "process limit" in log:
        fail(f"the worker finds its process limit too low:\n{log}")
    check_limits(processes=1224, memory_mb=2198)
    check_sandbox("headed")
    check_sandbox("headless")
    docker("rm", "-f", NAME)

    print("== the same with the live viewer's volume", flush=True)
    docker(
        *("volume", "create", "--driver", "local", "--opt", "type=tmpfs"),
        *("--opt", "device=tmpfs", "--opt", "o=size=16m,mode=1777", VOLUME),
    )
    started("--config", headed, *tag, "--viewer-volume", VOLUME)
    if shell("test -e /tmp/.X11-unix/browserfleet/lock").returncode != 0:
        fail("the worker does not use the viewer's volume")
    must_run("headed", "with the viewer's volume")
    docker("rm", "-f", NAME)

    print("== the rules are lost", flush=True)
    subprocess.run(["nft", "delete", "table", "inet", network.TABLE], check=True)
    refused("not in force", "--config", headless, *tag)
    started("--config", headless, *tag, "--unprotected-network")
    ok("--unprotected-network starts it all the same")
    docker("rm", "-f", NAME)

    note_whether_chroot_is_needed(image)


def _quietly(*command: str) -> None:
    subprocess.run(command, capture_output=True, check=False)


def main(image: str) -> None:
    if os.environ.get("CI") != "true" or not hasattr(os, "geteuid") or os.geteuid():
        raise SystemExit("for CI only, as root: it changes this machine")
    if network.CONFIG.exists() or network.UNIT_FILE.exists():
        fail("something is already installed here")
    with tempfile.TemporaryDirectory() as folder:
        Path(folder).chmod(0o755)
        try:
            _all(image, Path(folder))
        except BaseException:
            subprocess.run(["docker", "logs", NAME], check=False)
            raise
        finally:
            _quietly("docker", "rm", "-f", NAME)
            _quietly("docker", "volume", "rm", VOLUME)
            _quietly(sys.executable, str(HERE / "network.py"), "remove")
            network.CONFIG.unlink(missing_ok=True)
    ok("the launcher passed")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else network.IMAGE)
