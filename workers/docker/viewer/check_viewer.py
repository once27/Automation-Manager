"""Check the live viewer beside a worker, in their real containers.

python3 workers/docker/viewer/check_viewer.py [worker image] [viewer image]

A worker (check_job.py: no API is needed) runs headed jobs; a viewer is started with
run.py's flags; noVNC's page in another container (check_client.py) is the operator.
Everything it starts has its own name and is removed afterwards. Standard library
only, and Python 3.10: CI runs it with system Python.
"""

import json
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

HERE = Path(__file__).resolve().parent
DOCKER = HERE.parent
sys.path[:0] = [str(HERE), str(DOCKER)]

import check_init
import run as launcher

PASSWORD = "vW7#pq-2"
WRONG = "wrongpw1"
COLORS = {"one": "12a4e8", "two": "e8127a", "three": "7ae812"}  # as check_job.py
SENTINEL = "written-by-the-job"
# Of a 1920x1080 screen, most of which a browser window shows as the page.
_PAGE_PIXELS = 300_000
_CLIPBOARD_CALLS = (
    b"XSetSelectionOwner",
    b"XConvertSelection",
    b"XStoreBytes",
    b"XFixesSelectSelectionInput",
)


def docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    if check and done.returncode != 0:
        raise SystemExit(f"docker {args[0]} failed:\n{done.stdout}{done.stderr}")
    return done.stdout + done.stderr


def in_container(name: str, script: str, *args: str) -> str:
    return docker("exec", name, "python3", "-c", script, *args)


def until(done: Callable[[], Any], failure: str, seconds: float = 30) -> Any:
    deadline = time.monotonic() + seconds
    while True:
        found = done()
        if found:
            return found
        if time.monotonic() > deadline:
            raise SystemExit(f"FAILED: {failure}")
        time.sleep(0.3)


def require(condition: object, failure: str) -> None:
    if not condition:
        raise SystemExit(f"FAILED: {failure}")


def ok(what: str) -> None:
    print(f"ok: {what}", flush=True)


class Operator:
    """check_client.py, one command at a time."""

    def __init__(self, name: str, network: str, image: str, folder: Path) -> None:
        self._process = subprocess.Popen(
            [
                "docker", "run", "--rm", "-i", "--name", name, "--network", network,
                "--security-opt", f"seccomp={DOCKER / 'seccomp_profile.json'}",
                "-v", f"{folder}:/check:ro",
                "--entrypoint", "/app/.venv/bin/python",
                image, "-u", "/check/check_client.py",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )  # fmt: skip
        self._answers: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.url = ""

    def _read(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            self._answers.put(line)

    def __call__(self, do: str, **options: Any) -> "dict[str, Any]":
        assert self._process.stdin is not None
        self._process.stdin.write(json.dumps({"do": do, **options}) + "\n")
        self._process.stdin.flush()
        answer: dict[str, Any] = json.loads(self._answers.get(timeout=60))
        require("error" not in answer, f"the operator's {do}: {answer.get('error')}")
        return answer

    def connect(self, host: str, password: "str | None") -> "dict[str, Any]":
        self.url = (
            f"http://{host}:6080/vnc.html"
            "?autoconnect=1&reconnect=1&reconnect_delay=1000&resize=scale"
        )
        return self("connect", url=self.url, password=password)

    def sees(self, job: str) -> bool:
        return bool(self("count", color=COLORS[job])["count"] > _PAGE_PIXELS)

    def close(self) -> None:
        assert self._process.stdin is not None
        self._process.stdin.close()
        try:
            self._process.wait(20)
        except subprocess.TimeoutExpired:
            self._process.kill()


class Check:
    def __init__(self, worker_image: str, viewer_image: str, folder: Path) -> None:
        tag = f"browserfleet-viewer-check-{uuid4().hex[:8]}"
        self.worker_image = worker_image
        self.viewer_image = viewer_image
        self.folder = folder
        self.volume = f"{tag}-x11"
        self.network = f"{tag}-net"
        self.worker = f"{tag}-worker"
        self.second_worker = f"{tag}-second"
        self.viewer = f"{tag}-viewer"
        self.control = f"{tag}-control"
        self.operator_name = f"{tag}-operator"
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.password_file = folder / "password"

    # ------------------------------------------------------------ the containers

    def start_worker(self, name: str, *command: str) -> None:
        docker(
            "run", "-d", "--name", name,
            "--cpus", "2", "--memory", "3g", "--pids-limit", "1024",
            "--security-opt", f"seccomp={DOCKER / 'seccomp_profile.json'}",
            "-e", "BROWSERFLEET_VIEWER=1",
            "-e", "PYTHONPATH=/app/workers/agent",  # for check_job.py, run by path
            "-v", f"{self.volume}:/tmp/.X11-unix",
            "-v", f"{self.folder / 'worker.json'}:/run/browserfleet/worker.json:ro",
            "-v", f"{self.folder}:/check:ro",
            *command,
        )  # fmt: skip

    def start_viewer(self) -> None:
        docker(
            "run",
            "-d",
            *launcher.flags(
                volume=self.volume,
                password_file=self.password_file,
                network=self.network,
                port=self.port,
                name=self.viewer,
            ),
            self.viewer_image,
            "--minutes",
            "30",
        )
        until(lambda: self.fetch("/vnc.html") == 200, "the viewer did not serve noVNC")

    def fetch(self, path: str) -> int:
        try:
            url = f"http://127.0.0.1:{self.port}{path}"
            with urllib.request.urlopen(url, timeout=5) as answer:
                return int(answer.status)
        except OSError:
            return 0

    # ------------------------------------------------------------------ the jobs

    def states(self, job: str) -> "list[dict[str, Any]]":
        lines = docker("logs", self.worker).splitlines()
        found = [json.loads(line[6:]) for line in lines if line.startswith("STATE ")]
        return [state for state in found if state["job"] == job]

    def latest(self, job: str) -> "dict[str, Any]":
        found = [s for s in self.states(job) if "seen" in s]
        return found[-1] if found else {}

    def start_job(self, job: str) -> str:
        docker("exec", self.worker, "touch", f"/tmp/start-{job}")
        until(lambda: self.latest(job), f"job {job} did not start")
        return str(self.states(job)[0]["id"])

    def next_state(self, job: str) -> "dict[str, Any]":
        """One reported after this call."""
        count = len(self.states(job))
        until(lambda: len(self.states(job)) >= count + 2, f"job {job} stopped working")
        return self.latest(job)

    def end_job(self, job: str) -> None:
        docker("exec", self.worker, "touch", f"/tmp/end-{job}")
        done = until(
            lambda: [s for s in self.states(job) if s.get("done")],
            f"job {job} did not end",
        )[0]
        require(done["success"], f"job {job} failed: {done}")

    # ------------------------------------------------------------------ cleanup

    def logs(self) -> str:
        names = (self.worker, self.viewer)
        return "\n".join(
            f"--- {name}\n" + docker("logs", name, check=False)[-4000:]
            for name in names
        )

    def remove(self) -> None:
        for name in (
            self.operator_name,
            self.control,
            self.second_worker,
            self.viewer,
            self.worker,
        ):
            docker("rm", "-f", name, check=False)
        docker("network", "rm", self.network, check=False)
        docker("volume", "rm", self.volume, check=False)


def check_shown(check: Check, operator: Operator) -> None:
    """A job's page is seen, the older of two first, past a dead entry."""
    first = check.start_job("one")
    check.start_job("two")
    # As a killed worker would leave it: older than both, with no display.
    in_container(
        check.worker,
        "import json, pathlib\n"
        "p = pathlib.Path('/tmp/.X11-unix/browserfleet/browserfleet-display-dead')\n"
        "p.mkdir(mode=0o700)\n"
        "(p / 'job.json').write_text(json.dumps({'job_id':"
        " '00000000-0000-0000-0000-000000000000', 'display': 77, 'started': 0}))",
    )
    check.start_viewer()
    answer = operator.connect(check.viewer, PASSWORD)
    require(answer["connected"], f"the right password was refused: {answer}")
    until(lambda: operator.sees("one"), "the job's page was not seen through noVNC")
    title = operator("state")["title"]
    require(first in title, f"the title does not name job {first}: {title}")
    require("cannot open the display" in docker("logs", check.viewer), "no dead entry")
    ok("noVNC shows the oldest job's page, past a dead entry, titled with its id")


def check_password(check: Check, operator: Operator) -> None:
    for password, what in ((None, "no"), ("", "an empty"), (WRONG, "a wrong")):
        answer = operator.connect(check.viewer, password)
        require(answer["asked"], f"{what} password: none was asked for")
        require(not answer["connected"], f"{what} password was accepted")
    # VNC ignores what follows the eighth character: that is why exactly 8 are asked.
    offered = in_container(
        check.viewer,
        "import socket\n"
        "s = socket.socket(socket.AF_UNIX); s.connect('/run/viewer/vnc.sock')\n"
        "s.recv(12); s.sendall(b'RFB 003.008\\n'); print(s.recv(16).hex())",
    ).strip()
    require(offered == "0102", f"security types offered: {offered}, not VncAuth only")
    ok("no password, an empty one and a wrong one are refused; only VncAuth is offered")

    for _ in range(5):
        operator.connect(check.viewer, WRONG)
    answer = operator.connect(check.viewer, PASSWORD)
    require(not answer["connected"], "guessing is not slowed down")
    # The lock-out is 10 s, and doubles with further failures.
    until(
        lambda: operator.connect(check.viewer, PASSWORD)["connected"],
        "still locked out after 60 s",
        60,
    )
    ok("after wrong guesses everyone is refused for a while, then let in again")
    log = docker("logs", check.viewer)
    require("login accepted" in log and "login refused" in log, "logins not logged")
    ok("the viewer's log says which logins were accepted and refused")


def check_view_only(check: Check, operator: Operator) -> None:
    before = check.next_state("one")
    operator("input")
    time.sleep(2)
    after = check.next_state("one")
    for kind in ("click", "keydown", "mousedown"):
        require(after["seen"][kind] == 0, f"a {kind} reached the page: {after}")
    require(
        after["seen"]["mousemove"] == before["seen"]["mousemove"],
        f"the pointer reached the page: {before} then {after}",
    )
    # No control shows noVNC's clipboard arriving, in either direction (not even with
    # TigerVNC's flags off), so this line alone proves nothing. What rests on evidence
    # is that the program has none of the X calls that read or set a clipboard.
    require(after["clipboard"] == SENTINEL, f"the clipboard was changed: {after}")
    program = in_container(
        check.viewer,
        "data = open('/usr/bin/X0tigervnc', 'rb').read()\n"
        f"print([n for n in {_CLIPBOARD_CALLS!r} if n in data],"
        " b'XOpenDisplay' in data)",
    ).strip()
    require(program == "[] True", f"clipboard calls in the VNC server: {program}")
    ok("clicks, keys and pointer sent by noVNC never reach the page")
    ok("the VNC server's program has none of the X clipboard calls")

    # The same input, to a server without the flags.
    docker(
        "run",
        "-d",
        *launcher.flags(
            volume=check.volume,
            password_file=check.password_file,
            network=check.network,
            port=0,
            name=check.control,
        ),
        "-v", f"{check.folder}:/check:ro",
        "--entrypoint", "/usr/bin/python3",
        check.viewer_image, "/check/check_control.py", check.states("one")[0]["id"],
    )  # fmt: skip
    listening = (
        "import socket\ns = socket.socket()\nprint(s.connect_ex(('127.0.0.1', 6080)))"
    )
    until(
        lambda: (
            "Listening on" in docker("logs", check.control)
            and in_container(check.control, listening).strip() == "0"
        ),
        "no control server",
    )
    require(operator.connect(check.control, PASSWORD)["connected"], "no control")
    until(lambda: operator.sees("one"), "the control does not show the job")
    operator("input")
    time.sleep(2)
    seen = check.next_state("one")["seen"]
    for kind in ("click", "keydown", "mousedown", "mousemove"):
        require(
            seen[kind] > after["seen"][kind],
            f"the control saw no {kind}, so the test proves nothing: {seen}",
        )
    docker("rm", "-f", check.control)
    ok("without the flags the same input does reach the page")


def check_exposure(check: Check) -> None:
    facts: dict[str, Any] = json.loads(docker("inspect", check.viewer))[0]
    host = facts["HostConfig"]
    ports: dict[str, list[dict[str, str]] | None] = facts["NetworkSettings"]["Ports"]
    bound = [b["HostIp"] for bindings in ports.values() for b in bindings or []]
    require(bound == ["127.0.0.1"], f"published on {bound}")
    require(host["ReadonlyRootfs"] and host["CapDrop"] == ["ALL"], "not locked down")
    require(host["PidsLimit"] == 64 and host["Memory"] == 256 * 1024**2, "no limits")
    require(
        any(option.startswith("seccomp=") for option in host["SecurityOpt"])
        and "no-new-privileges" in host["SecurityOpt"],
        "no seccomp profile",
    )
    status = in_container(check.viewer, "print(open('/proc/self/status').read())")
    require("Seccomp:\t2" in status and "NoNewPrivs:\t1" in status, "not filtered")
    require("CapEff:\t0000000000000000" in status, "it has capabilities")

    # This machine connecting to its own network address. It does not show what other
    # machines on the network can reach: for them this rests on run.py refusing Docker
    # Engine older than 28.0.0.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))  # sends nothing; picks the outward address
        address = probe.getsockname()[0]
    with socket.socket() as outside:
        outside.settimeout(5)
        require(
            outside.connect_ex((address, check.port)) != 0,
            "the port answers this machine on its own network address",
        )

    # Where the job's pages run.
    viewer_ip = facts["NetworkSettings"]["Networks"][check.network]["IPAddress"]
    gateway = facts["NetworkSettings"]["Networks"][check.network]["Gateway"]
    reached = json.loads(
        in_container(
            check.worker,
            "import json, socket, struct, sys\n"
            "route = [l.split() for l in open('/proc/net/route')][1:]\n"
            "own = next(socket.inet_ntoa(struct.pack('<L', int(r[2], 16)))"
            " for r in route if r[1] == '00000000')\n"
            "found = {}\n"
            "for name, host, port in [('viewer', sys.argv[1], 6080),"
            " ('its gateway', sys.argv[2], int(sys.argv[3])),"
            " ('own gateway', own, int(sys.argv[3])),"
            " ('host.docker.internal', 'host.docker.internal', int(sys.argv[3]))]:\n"
            "    try:\n"
            "        socket.create_connection((host, port), 3).close()\n"
            "        found[name] = True\n"
            "    except OSError:\n"
            "        found[name] = False\n"
            "print(json.dumps(found))",
            viewer_ip,
            gateway,
            str(check.port),
        )
    )
    desktop = "Docker Desktop" in docker("info", "--format", "{{.OperatingSystem}}")
    by_name = reached.pop("host.docker.internal")
    require(not any(reached.values()), f"a job page can reach the viewer: {reached}")
    if desktop:
        # Docker Desktop forwards that name to the host's loopback (documented).
        print(
            f"note: Docker Desktop: job pages can reach the login page through "
            f"host.docker.internal: {by_name}"
        )
    else:
        # A name that does not resolve counts as not reached.
        require(not by_name, "a job page can reach the viewer: host.docker.internal")
    ok(
        "published on loopback only, locked down, and not reached by the worker's "
        "container at the viewer's address or a gateway"
    )


def check_secrets(check: Check) -> None:
    check.fetch(f"/vnc.html?password={PASSWORD}")
    # A link made by hand can carry it to the WebSocket, whose address is logged.
    with socket.create_connection(("127.0.0.1", check.port), 5) as link:
        link.sendall(
            f"GET /websockify?password={PASSWORD} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{check.port}\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n".encode()
        )
        require(b"101" in link.recv(64), "the WebSocket was not accepted")
    until(
        lambda: "<removed>" in docker("logs", check.viewer),
        "the request's address was not logged",
    )
    processes = (
        "import pathlib\n"
        "for p in pathlib.Path('/proc').glob('[0-9]*'):\n"
        "    for name in ('cmdline', 'environ'):\n"
        "        try:\n"
        "            print((p / name).read_bytes())\n"
        "        except OSError:\n"
        "            pass\n"
    )
    places = {
        "the viewer's processes": in_container(check.viewer, processes),
        "the worker's processes": in_container(check.worker, processes),
        "docker inspect": docker("inspect", check.viewer, check.worker),
        "the viewer's log": docker("logs", check.viewer),
        "the worker's log": docker("logs", check.worker),
    }
    require("X0tigervnc" in places["the viewer's processes"], "no processes were read")
    for where, text in places.items():
        require(PASSWORD not in text, f"the password is in {where}")
    ok("the password is in no process list, environment, docker inspect or log")


def check_second_worker(check: Check) -> None:
    check.start_worker(check.second_worker, check.worker_image)
    until(
        lambda: docker(
            "inspect", "-f", "{{.State.Running}}", check.second_worker
        ).startswith("false"),
        "a second worker on the same volume kept running",
    )
    code = docker("inspect", "-f", "{{.State.ExitCode}}", check.second_worker).strip()
    logs = docker("logs", check.second_worker)
    require(code == "1" and "in use by another worker" in logs, f"exit {code}:\n{logs}")
    require("reconnecting" not in logs, "it went on to connect")
    check.next_state("one")
    ok("a second worker on the same volume exits 1; the first one's job goes on")


def check_failures(check: Check, operator: Operator) -> None:
    """The next job follows by itself; a frozen or killed viewer costs no job."""
    require(operator.connect(check.viewer, PASSWORD)["connected"], "not connected")
    until(lambda: operator.sees("one"), "job one is not shown")
    second = str(check.states("two")[0]["id"])
    check.end_job("one")
    until(
        lambda: second in operator("state")["title"] and operator.sees("two"),
        "the next job was not shown by itself",
    )
    ok("when the job ends the next one follows, without logging in again")

    docker("pause", check.viewer)
    try:
        for _ in range(3):
            state = check.next_state("two")
            require(state["screenshot_seconds"] < 3, f"the job was held up: {state}")
        third = check.start_job("three")
        check.end_job("two")  # its display must end although a client holds it
        check.next_state("three")
    finally:
        docker("unpause", check.viewer)
    ok("a frozen viewer with a client holds up no job, and no display's end")

    until(
        lambda: third in operator("state")["title"] and operator.sees("three"),
        "the viewer did not move to the third job",
    )
    shown = docker("logs", check.viewer).count("showing job")
    in_container(
        check.viewer,
        "import os, pathlib, signal\n"
        "for p in pathlib.Path('/proc').glob('[0-9]*'):\n"
        "    if (p / 'comm').read_text().strip() == 'X0tigervnc':\n"
        "        os.kill(int(p.name), signal.SIGKILL)",
    )
    until(
        lambda: (
            docker("logs", check.viewer).count("showing job") > shown
            and operator("state")["connected"]
            and operator.sees("three")
        ),
        "the VNC server was not started again",
    )
    ok("a killed VNC server is started again")

    docker("kill", check.viewer)
    check.next_state("three")
    docker("rm", check.viewer)
    check.start_viewer()
    require(operator.connect(check.viewer, PASSWORD)["connected"], "not connected")
    until(lambda: operator.sees("three"), "job three is not shown")
    ok("a killed viewer costs no job, and a new one shows it")


def check_lock(check: Check) -> None:
    """With the worker gone, the viewer cannot take the lock the next one needs."""
    answers: dict[str, str] = json.loads(
        in_container(
            check.viewer,
            "import errno, fcntl, json, os\n"
            "path = '/tmp/.X11-unix/browserfleet/lock'\n"
            "os.stat(path)\n"
            "found = {}\n"
            "for how in ('O_RDONLY', 'O_WRONLY', 'O_PATH'):\n"
            "    try:\n"
            "        fcntl.flock(os.open(path, getattr(os, how)),"
            " fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "        found[how] = 'locked'\n"
            "    except OSError as error:\n"
            "        found[how] = errno.errorcode[error.errno]\n"
            "print(json.dumps(found))",
        )
    )
    # No permission, a read-only volume, and a descriptor that takes no lock.
    expected = {"O_RDONLY": "EACCES", "O_WRONLY": "EROFS", "O_PATH": "EBADF"}
    require(answers == expected, f"the viewer against the worker's lock: {answers}")
    ok("after the worker stops, the viewer cannot take its folder's lock")


def check_stop(check: Check, operator: Operator) -> None:
    started = time.monotonic()
    docker("stop", check.worker)
    taken = time.monotonic() - started
    code = docker("inspect", "-f", "{{.State.ExitCode}}", check.worker).strip()
    require(code == "0" and taken < 9, f"worker stop: exit {code} after {taken:.1f} s")
    done = [s for s in check.states("three") if s.get("done")]
    require(done and done[0]["error"] == "WORKER_SHUTDOWN", f"job three: {done}")
    until(
        lambda: not operator("state")["connected"],
        "the operator stayed connected after the worker stopped",
    )
    ok(f"docker stop of the worker with a viewer attached: exit 0 in {taken:.1f} s")
    check_lock(check)

    started = time.monotonic()
    docker("stop", check.viewer)
    taken = time.monotonic() - started
    code = docker("inspect", "-f", "{{.State.ExitCode}}", check.viewer).strip()
    require(code == "0" and taken < 9, f"viewer stop: exit {code} after {taken:.1f} s")
    ok(f"docker stop of the viewer: exit 0 in {taken:.1f} s")


def main() -> None:
    worker_image = sys.argv[1] if len(sys.argv) > 1 else "browserfleet-worker"
    viewer_image = sys.argv[2] if len(sys.argv) > 2 else "browserfleet-viewer"
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        headed: dict[str, Any] = check_init.HEADED_CONFIG  # pyright: ignore
        config = {**headed, "worker_name": "viewer-check"}
        files = {"worker.json": json.dumps(config), "password": PASSWORD}
        for script in ("check_job.py", "check_client.py", "check_control.py"):
            files[script] = (HERE / script).read_text(encoding="utf-8")
        for file, content in files.items():
            (folder / file).write_text(content, encoding="utf-8")
            (folder / file).chmod(0o644)  # the containers' user did not write them
        folder.chmod(0o755)
        check = Check(worker_image, viewer_image, folder)
        operator = None
        try:
            docker(
                "volume", "create", "--driver", "local", "--opt", "type=tmpfs",
                "--opt", "device=tmpfs", "--opt", "o=size=16m,mode=1777", check.volume,
            )  # fmt: skip
            docker("network", "create", check.network)
            check.start_worker(
                check.worker,
                *("--entrypoint", "/usr/bin/tini", check.worker_image),
                *("-s", "--", "/app/.venv/bin/python", "/check/check_job.py"),
            )
            until(
                lambda: "can be opened on a display" in docker("logs", check.worker),
                "the worker did not pass its startup check",
            )
            operator = Operator(
                check.operator_name, check.network, worker_image, folder
            )
            check_shown(check, operator)
            check_password(check, operator)
            check_view_only(check, operator)
            check_exposure(check)
            check_secrets(check)
            check_second_worker(check)
            check_failures(check, operator)
            check_stop(check, operator)
        except BaseException:
            # The containers are about to be removed, and their logs say why.
            print(check.logs(), file=sys.stderr)
            raise
        finally:
            if operator is not None:
                operator.close()
            check.remove()


if __name__ == "__main__":
    main()
