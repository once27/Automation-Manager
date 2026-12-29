"""The stage of the product demo (Phase 13): one temporary stack, shown step by step.

    uv run --all-packages python scripts/product_demo.py
    uv run --all-packages python scripts/product_demo.py --segments loss

It stops before each step until Enter is pressed, so that a recording can be cut, and
removes everything it made when it ends (also with Ctrl+C). The steps are those of the
demo script in docs/architecture/BROWSERFLEET_PHASES.md; step 1 is the start of this
script, and step 10 (saved logins) is not part of it. All data is made up here: the
pages, the tenant "Demo" and its keys, which are never printed.

Needs `docker compose up -d postgres rabbitmq minio`, the worker image
(`docker build -f workers/docker/Dockerfile -t browserfleet-worker .`), for the viewer
segment the viewer image (`docker build -t browserfleet-viewer workers/docker/viewer`),
Chromium (`pnpm run browsers:install`) and Docker Desktop. Nothing is built by this
script.

Segments (each records one part; all by default): fleet (steps 2 to 4), viewer (5),
evidence (6), loss (7 to 9), metrics (11). Fewer segments start fewer workers, which
matters where memory is short.

Settings (environment): BROWSERFLEET_DEMO_IMAGE, BROWSERFLEET_DEMO_API_PORT (8447),
BROWSERFLEET_DEMO_METRICS_PORT (9475), BROWSERFLEET_DEMO_SERVER_URL,
BROWSERFLEET_DEMO_RABBITMQ_URL. The dashboard uses port 3000 and the viewer 6080.
"""

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2
from phase4_demo import (
    BROKER_URL,
    HOST,
    ROOT,
    SECCOMP_PROFILE,
    SERVER_URL,
    _certificate,
    _delete_exchanges,
    _run,
    _wait,
)
from phase6_demo import (
    HOLD_SECONDS,
    SAFE_VERSION,
    UNSAFE_VERSION,
    WORKFLOW,
    _attempts,
    _check,
    _CountingSite,
    _events,
    _gauges,
    _status,
    _wait_long,
    say,
)
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

SEGMENTS = ("fleet", "viewer", "evidence", "loss", "metrics")
API_PORT = int(os.environ.get("BROWSERFLEET_DEMO_API_PORT", "8447"))
METRICS_PORT = int(os.environ.get("BROWSERFLEET_DEMO_METRICS_PORT", "9475"))
DASHBOARD_PORT = 3000
VIEWER_PORT = 6080
DASHBOARD = f"http://127.0.0.1:{DASHBOARD_PORT}"
VIEWER_NAME = "browserfleet-viewer"  # fixed by workers/docker/viewer/run.py
IMAGE = os.environ.get("BROWSERFLEET_DEMO_IMAGE", "browserfleet-worker")
DASHBOARD_SCOPES = ("job:read", "worker:read", "workflow:read", "session:read")
BATCH_SECONDS = 8  # how long a batch page takes, so that jobs are seen running
WATCH_SECONDS = 90  # how long the watched headed job stays on screen
WAITING = ("QUEUED", "DISPATCHED", "RUNNING")


class WorkerSpec(NamedTuple):
    name: str
    environment: str  # docker, linux_headed or windows_native


class BatchJob(NamedTuple):
    mode: str
    environment: str | None  # required of the worker, if any
    on_host: bool  # the page is reached on 127.0.0.1, not through Docker


def parse_segments(text: str) -> tuple[str, ...]:
    """The chosen segments, in the order of the demo script."""
    chosen = {part.strip() for part in text.split(",") if part.strip()}
    unknown = sorted(chosen - set(SEGMENTS))
    if unknown or not chosen:
        raise ValueError(
            f"segments are {', '.join(SEGMENTS)}; not {', '.join(unknown) or 'nothing'}"
        )
    return tuple(s for s in SEGMENTS if s in chosen)


def needed_workers(segments: Sequence[str], *, windows: bool) -> list[WorkerSpec]:
    """Only what the chosen segments use: every worker costs memory."""
    # The loss segment kills two containers and runs the safe job on a third.
    if "loss" in segments:
        linux = 3
    elif "fleet" in segments:
        linux = 2
    elif "viewer" in segments and "evidence" not in segments:
        linux = 0
    else:
        linux = 1
    found = [WorkerSpec(f"demo-linux-{n}", "docker") for n in range(1, linux + 1)]
    if "fleet" in segments or "viewer" in segments:
        found.append(WorkerSpec("demo-headed", "linux_headed"))
    if "fleet" in segments and windows:
        found.append(WorkerSpec("demo-windows", "windows_native"))
    return found


def batch_jobs(*, windows: bool) -> list[BatchJob]:
    """Step 3. A headed job says nothing of the environment: only one worker offers it."""
    jobs = [BatchJob("headless", "docker", False)] * 6
    jobs += [BatchJob("headed", None, False)] * 2
    if windows:
        jobs += [BatchJob("headless", "windows_native", True)] * 2
    return jobs


def clean_env(base: Mapping[str, str]) -> dict[str, str]:
    """For a program that must not hold the control plane's database or storage secrets."""
    return {
        name: value
        for name, value in base.items()
        if not name.upper().startswith(
            ("BROWSERFLEET_", "MINIO_", "POSTGRES_", "RABBITMQ_")
        )
    }


def dashboard_env(
    base: Mapping[str, str], *, key: str, api_url: str, certificate: Path
) -> dict[str, str]:
    """The dashboard's own settings: a key that only reads, and nothing else of ours."""
    return {
        **clean_env(base),
        "BROWSERFLEET_DASHBOARD_API_KEY": key,
        "BROWSERFLEET_DASHBOARD_API_URL": api_url,
        "NODE_EXTRA_CA_CERTS": str(certificate),
    }


class DemoSite(_CountingSite):
    """Made-up pages. ``/wait`` answers late; ``/watch`` draws first and ends later, so
    that its job stays running with something on the screen."""

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/wait":
            time.sleep(BATCH_SECONDS)
            self.path = "/index.html"
        if path != "/watch":
            super().do_GET()
            return
        with contextlib.suppress(OSError):  # the browser may be gone
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()  # no length: the page ends when the connection does
            head = (
                "<!doctype html><title>Demo invoices</title>"
                "<body style='font:32px sans-serif'><h1>Open invoices (demo data)</h1>"
                "<ul><li>INV-001 120.00</li><li>INV-002 75.50</li></ul>"
            )
            self.wfile.write((head + " " * 4096).encode())  # enough to be drawn
            for second in range(1, WATCH_SECONDS + 1):
                time.sleep(1)
                self.wfile.write(f"<span>{second} </span>".encode())
                self.wfile.flush()


def pause(step: str, *, wait: bool) -> None:
    say("")
    say(f"== {step}")
    if wait:
        with contextlib.suppress(EOFError):
            input("   [Enter to go on] ")


def kill_tree(process: subprocess.Popen[bytes]) -> None:
    """A process this script started, with its children (pnpm and uv have some)."""
    if process.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(process.pid)],
            capture_output=True,
            check=False,
        )
    else:
        process.terminate()
    process.wait(15)


def _port_is_free(port: int) -> bool:
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) != 0


def _exists(kind: str, name: str) -> bool:
    done = subprocess.run(
        ["docker", kind, "inspect", name], capture_output=True, check=False
    )
    return done.returncode == 0


class Stack:
    """Everything the run starts, and how to remove it."""

    def __init__(self) -> None:
        run = uuid4().hex[:8]
        self.run = run
        self.folder = Path(tempfile.mkdtemp(prefix="bf-product-"))
        self.database = f"bf_product_{run}"
        self.prefix = f"bfproduct{run}"
        self.volume = f"bf-product-x11-{run}"
        self.admin = create_engine(SERVER_URL, isolation_level="AUTOCOMMIT")
        self.processes: dict[str, subprocess.Popen[bytes]] = {}
        self.containers: list[str] = []
        self.site: ThreadingHTTPServer | None = None
        self.volume_made = False
        self.viewer_network_made = False
        self.viewer_started = False
        self.env = {
            **os.environ,
            "BROWSERFLEET_DATABASE_URL": make_url(SERVER_URL)
            .set(database=self.database)
            .render_as_string(hide_password=False),
            "BROWSERFLEET_RABBITMQ_URL": BROKER_URL,
            "BROWSERFLEET_BROKER_PREFIX": self.prefix,
            "BROWSERFLEET_ARTIFACT_ENDPOINT": "http://127.0.0.1:9000",
            "BROWSERFLEET_ARTIFACT_WORKER_ENDPOINT": f"http://{HOST}:9000",
            "BROWSERFLEET_ARTIFACT_ACCESS_KEY": os.environ.get(
                "MINIO_ROOT_USER", "browserfleet"
            ),
            "BROWSERFLEET_ARTIFACT_SECRET_KEY": os.environ.get(
                "MINIO_ROOT_PASSWORD", "browserfleet-local"
            ),
            "BROWSERFLEET_METRICS_TOKEN_FILE": str(self.folder / "metrics-token"),
            "BROWSERFLEET_METRICS_PORT": str(METRICS_PORT),
        }

    def start(
        self,
        name: str,
        command: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> None:
        with (self.folder / f"{name}.log").open("wb") as log:
            self.processes[name] = subprocess.Popen(
                list(command), cwd=cwd, env=dict(env or self.env),
                stdout=log, stderr=subprocess.STDOUT,
            )  # fmt: skip

    def cli(self, *args: str) -> str:
        return _run(
            "uv", "run", "--directory", "apps/api", "python", "-m", "browserfleet_api.cli", *args,
            env=self.env,
        )  # fmt: skip

    def docker(self, *args: str) -> str:
        return _run("docker", *args, env=self.env)

    def show_logs(self) -> None:
        for log in sorted(self.folder.glob("*.log")):
            text = log.read_text(encoding="utf-8", errors="replace")
            print(
                f"--- {log.name} (last 30 lines)\n" + "\n".join(text.splitlines()[-30:])
            )

    def remove(self) -> None:
        """Each step on its own, so that one failure does not leave the rest behind."""

        def quiet(*command: str) -> None:
            done = subprocess.run(command, capture_output=True, text=True, check=False)
            if done.returncode != 0 and "No such" not in done.stderr:
                raise RuntimeError(done.stderr.strip())

        def drop() -> None:
            with self.admin.connect() as connection:
                connection.exec_driver_sql(
                    f'DROP DATABASE IF EXISTS "{self.database}" WITH (FORCE)'
                )

        steps: list[tuple[str, Any]] = []
        if self.viewer_started:
            steps.append(("the viewer", partial(quiet, "docker", "stop", VIEWER_NAME)))
        steps += [
            (f"container {c}", partial(quiet, "docker", "rm", "-f", c))
            for c in self.containers
        ]
        steps += [
            (f"process {n}", partial(kill_tree, p)) for n, p in self.processes.items()
        ]
        if self.volume_made:
            steps.append(
                (
                    f"volume {self.volume}",
                    partial(quiet, "docker", "volume", "rm", self.volume),
                )
            )
        if self.viewer_network_made:
            steps.append(
                (
                    "viewer network",
                    partial(quiet, "docker", "network", "rm", VIEWER_NAME),
                )
            )
        if "publisher" in self.processes:
            steps.append(
                (
                    "RabbitMQ exchanges",
                    lambda: asyncio.run(_delete_exchanges(self.prefix)),
                )
            )
        if self.site is not None:
            steps.append(("demo pages", self.site.shutdown))
        steps += [
            (f"database {self.database}", drop),
            ("database connections", self.admin.dispose),
            ("temporary folder", partial(shutil.rmtree, self.folder)),
        ]
        for what, step in steps:
            try:
                step()
            except Exception as error:  # noqa: BLE001  (named, and the other steps still run)
                say(f"LEFT BEHIND, remove by hand: {what} ({error!r})")


def _new_key(stack: Stack, command: str, *args: str) -> str:
    output = stack.cli(command, "--tenant-slug", "demo", *args)
    return next(word for word in output.split() if word.startswith("bf_"))


def _scopes(scopes: Sequence[str]) -> list[str]:
    return [word for scope in scopes for word in ("--scope", scope)]


def _start_control_plane(stack: Stack) -> tuple[httpx2.Client, str]:
    with stack.admin.connect() as connection:
        connection.exec_driver_sql(f'CREATE DATABASE "{stack.database}"')
    _certificate(stack.folder)
    _run(
        sys.executable, "-m", "alembic", "-c", "apps/api/alembic.ini",
        "upgrade", "head", env=stack.env,
    )  # fmt: skip
    key = _new_key(
        stack, "bootstrap-tenant", "--tenant-name", "Demo", "--key-name", "demo",
        *_scopes((
            "workflow:read", "workflow:write", "job:read", "job:write", "worker:read",
            "worker:provision", "trace:read",
        )),
    )  # fmt: skip
    read_key = _new_key(
        stack, "create-api-key", "--name", "dashboard", "--expires-in-days", "1",
        *_scopes(DASHBOARD_SCOPES),
    )  # fmt: skip
    stack.cli("set-artifact-capture", "--tenant-slug", "demo", "--traces", "on")
    token = secrets.token_hex(32)
    (stack.folder / "metrics-token").write_text(token, encoding="ascii")
    stack.start(
        "api",
        (
            sys.executable, "-m", "uvicorn", "browserfleet_api.main:app",
            "--app-dir", "apps/api", "--host", "127.0.0.1", "--port", str(API_PORT),
            "--ssl-keyfile", str(stack.folder / "key.pem"),
            "--ssl-certfile", str(stack.folder / "cert.pem"),
        ),
        cwd=ROOT,
    )  # fmt: skip
    api = httpx2.Client(
        base_url=f"https://127.0.0.1:{API_PORT}",
        headers={"Authorization": f"Bearer {key}"},
        verify=str(stack.folder / "cert.pem"),
    )
    _wait(lambda: api.get("/health").is_success, "the API")
    for name, module in (
        ("publisher", "broker"),
        ("scheduler", "scheduler"),
        ("metrics", "metrics"),
    ):
        stack.start(
            name,
            (sys.executable, "-m", f"browserfleet_api.{module}"),
            cwd=ROOT / "apps" / "api",
        )
    _register_workflows(api)
    stack.cli(
        "set-workflow-result-access", "--tenant-slug", "demo", "--name", "demo_extraction",
        "--version", "1.0.0", "--access", "job_readers",
    )  # fmt: skip
    return api, read_key


def _register_workflows(api: httpx2.Client) -> None:
    def body(name: str, version: str, retry_safe: bool) -> dict[str, Any]:
        return {
            "version": version,
            "package_ref": f"local/{name}",
            "entrypoint": "run",
            "checksum": f"sha256:{name}-{version}",
            "retry_safe": retry_safe,
        }

    for name, version in (("demo_extraction", "1.0.0"), (WORKFLOW, UNSAFE_VERSION)):
        created = api.post(
            "/api/v1/workflows", json={"name": name, **body(name, version, False)}
        )
        created.raise_for_status()
    api.post(
        f"/api/v1/workflows/{created.json()['id']}/versions",
        json=body(WORKFLOW, SAFE_VERSION, True),
    ).raise_for_status()


def _start_dashboard(stack: Stack, mode: str, read_key: str) -> None:
    pnpm = shutil.which("pnpm")
    if pnpm is None:
        raise SystemExit("pnpm was not found; use --dashboard none")
    env = dashboard_env(
        os.environ,
        key=read_key,
        api_url=f"https://127.0.0.1:{API_PORT}",
        certificate=stack.folder / "cert.pem",
    )
    stack.start(
        "dashboard",
        (pnpm, "--filter", "@browserfleet/dashboard", mode),
        cwd=ROOT,
        env=env,
    )
    _wait(lambda: httpx2.get(DASHBOARD, timeout=30).status_code < 500, "the dashboard")


def _start_worker(
    stack: Stack, api: httpx2.Client, spec: WorkerSpec, *, viewer: bool
) -> tuple[str, str]:
    """Register and start one worker. Returns its ID and its container ("" on Windows)."""
    windows = spec.environment == "windows_native"
    headed = spec.environment == "linux_headed"
    jobs = 2 if headed else 1
    registered = api.post(
        "/api/v1/workers/register",
        json={
            "worker_name": spec.name,
            "platform": "windows" if windows else "linux",
            "environment": spec.environment,
            "max_concurrency": jobs,
        },
    )
    registered.raise_for_status()
    worker_id = registered.json()["worker"]["id"]
    config = stack.folder / f"{spec.name}.json"
    config.write_text(
        json.dumps(
            {
                "endpoint": f"wss://{'127.0.0.1' if windows else HOST}:{API_PORT}"
                "/api/v1/workers/connect",
                "credential": registered.json()["credential"],
                "worker_id": worker_id,
                "worker_name": spec.name,
                "platform": "windows" if windows else "linux",
                "environment": spec.environment,
                "capabilities": {
                    "browsers": ["chromium"],
                    "execution_modes": ["headless", "headed"]
                    if headed
                    else ["headless"],
                    "session_modes": ["ephemeral"],
                    "max_concurrency": jobs,
                },
                "resources": {"cpu_cores": 2, "memory_mb": 2048},
            }
        ),
        encoding="utf-8",
    )
    if windows:
        env = {
            **clean_env(os.environ),
            "SSL_CERT_FILE": str(stack.folder / "cert.pem"),
            "NO_PROXY": "127.0.0.1,localhost",
        }
        stack.start(
            spec.name,
            (sys.executable, "-m", "browserfleet_worker", "--config", str(config)),
            cwd=ROOT / "workers" / "agent",
            env=env,
        )
        return worker_id, ""
    container = f"browserfleet-product-{stack.run}-{spec.name}"
    extra: list[str] = []
    if headed and viewer:
        extra = ["-e", "BROWSERFLEET_VIEWER=1", "-v", f"{stack.volume}:/tmp/.X11-unix"]
    stack.containers.append(container)
    stack.docker(
        "run", "-d", "--name", container,
        "--cpus", "2", "--memory", "2g", "--pids-limit", "1024" if headed else "512",
        "--security-opt", f"seccomp={SECCOMP_PROFILE}",
        "-v", f"{config}:/run/browserfleet/worker.json:ro",
        "-v", f"{stack.folder / 'cert.pem'}:/run/browserfleet/cert.pem:ro",
        "-e", "SSL_CERT_FILE=/run/browserfleet/cert.pem",
        *extra,
        IMAGE,
    )  # fmt: skip
    return worker_id, container


def _submit(
    api: httpx2.Client,
    url: str,
    *,
    workflow: str = "demo_extraction",
    version: str = "1.0.0",
    mode: str = "headless",
    environment: str | None = None,
    attempts: int = 1,
    artifacts: dict[str, str] | None = None,
) -> str:
    body: dict[str, Any] = {
        "workflow": {"name": workflow, "version": version},
        "execution": {"mode": mode, "timeout_seconds": 300},
        "requirements": {"environments": [environment]} if environment else {},
        "input": {"url": url},
        "artifacts": artifacts or {"screenshots": "never", "trace": "never"},
        "retry_policy": {
            "max_attempts": attempts,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 1,
        },
    }
    created = api.post("/api/v1/jobs", json=body)
    created.raise_for_status()
    return f"/api/v1/jobs/{created.json()['id']}"


def _finish(api: httpx2.Client, paths: Sequence[str], what: str) -> None:
    _wait_long(lambda: all(_status(api, p) not in WAITING for p in paths), what, 240)


class Demo:
    def __init__(
        self,
        stack: Stack,
        api: httpx2.Client,
        *,
        wait: bool,
        workers: dict[str, str],
        containers: dict[str, str],
        base: str,
        host_base: str,
    ) -> None:
        self.stack, self.api, self.wait = stack, api, wait
        self.names = workers  # worker id -> name
        self.containers = containers  # worker name -> container
        self.base, self.host_base = base, host_base

    def pause(self, step: str) -> None:
        pause(step, wait=self.wait)

    def holder(self, path: str) -> str:
        return self.names[_attempts(self.api, path)[-1]["worker_id"]]

    def fleet(self) -> None:
        windows = "demo-windows" in self.names.values()
        self.pause(f"Step 2: the workers, on {DASHBOARD}/workers")
        for worker_id, name in self.names.items():
            worker = self.api.get(f"/api/v1/workers/{worker_id}").json()
            say(
                f"  {name}: {worker['status']}, {worker['environment']}, "
                f"modes {worker['capabilities']['execution_modes']}"
            )
        self.pause(f"Step 3: a batch of jobs, on {DASHBOARD}/jobs")
        paths: list[tuple[BatchJob, str]] = []
        for job in batch_jobs(windows=windows):
            base = self.host_base if job.on_host else self.base
            path = _submit(
                self.api, f"{base}/wait", mode=job.mode, environment=job.environment
            )
            paths.append((job, path))
        say(f"  {len(paths)} jobs submitted")
        _finish(self.api, [p for _, p in paths], "the batch")
        self.pause("Step 4: each job ran where it could")
        placed = Counter(
            (self.holder(p), j.mode, j.environment or "any") for j, p in paths
        )
        for (name, mode, environment), count in sorted(placed.items()):
            say(f"  {name}: {count} {mode} job(s), asked for environment {environment}")
        _check(
            all(_status(self.api, p) == "SUCCEEDED" for _, p in paths),
            "every job SUCCEEDED",
        )

    def viewer(self) -> None:
        self.pause(
            "Step 5: a headed job in the live viewer (view only, behind a password)"
        )
        password = secrets.token_urlsafe(6)  # exactly 8 characters
        password_file = self.stack.folder / "viewer-password"
        password_file.write_text(password, encoding="ascii")
        if not _exists("network", VIEWER_NAME):
            self.stack.viewer_network_made = True  # the viewer's own script makes it
        self.stack.viewer_started = True
        self.stack.start(
            "viewer",
            (
                sys.executable, str(ROOT / "workers/docker/viewer/run.py"),
                "--password-file", str(password_file), "--volume", self.stack.volume,
                "--minutes", "30",
            ),
            cwd=ROOT,
        )  # fmt: skip
        watched = _submit(
            self.api,
            f"{self.base}/watch",
            workflow=WORKFLOW,
            version=UNSAFE_VERSION,
            mode="headed",
        )
        _wait_long(
            lambda: _status(self.api, watched) == "RUNNING", "the headed job", 120
        )
        _wait(
            lambda: not _port_is_free(VIEWER_PORT), "the viewer (is its image built?)"
        )
        if sys.platform == "win32":
            subprocess.run(["clip"], input=password.encode("ascii"), check=True)
            say("  the password is on the clipboard: paste it, do not show it")
        else:
            say("  the password is in the file viewer-password of the temporary folder")
        say(
            f"  open http://127.0.0.1:{VIEWER_PORT}/vnc.html?autoconnect=1&reconnect=1&resize=scale"
        )
        say(
            f"  (once only: reloading locks the login). The job runs for {WATCH_SECONDS} s"
        )
        _finish(self.api, [watched], "the watched job")
        say(f"  watched job: {_status(self.api, watched)}")

    def evidence(self) -> None:
        self.pause("Step 6: the record of one job: timeline, log, screenshot, trace")
        path = _submit(
            self.api,
            f"{self.base}/index.html",
            environment="docker",
            artifacts={"screenshots": "always", "trace": "always"},
        )
        _finish(self.api, [path], "the job")

        def kinds() -> set[str]:
            items = self.api.get(f"{path}/artifacts").json()["items"]
            return {item["artifact_type"] for item in items}

        _wait_long(lambda: {"screenshot", "trace", "log"} <= kinds(), "its files", 90)
        say(f"  open {DASHBOARD}/jobs/{path.rsplit('/', 1)[1]}")
        say(f"  timeline: {_events(self.api, path)}")
        self.pause(
            "Step 6, the trace: the dashboard's key may not open it, this one may"
        )
        items = self.api.get(f"{path}/artifacts").json()["items"]
        trace = next(i for i in items if i["artifact_type"] == "trace")
        link = self.api.get(f"/api/v1/artifacts/{trace['id']}/download-url").json()[
            "url"
        ]
        downloaded = self.stack.folder / "trace.zip"
        downloaded.write_bytes(httpx2.get(link, timeout=60).raise_for_status().content)
        self.stack.start(
            "trace-viewer",
            (sys.executable, "-m", "playwright", "show-trace", str(downloaded)),
            cwd=ROOT,
        )
        self.pause("Close the trace viewer when it has been shown")
        kill_tree(self.stack.processes["trace-viewer"])

    def loss(self) -> None:
        api, hits = self.api, DemoSite.hits
        self.pause("Step 7: a worker is stopped during a controlled workflow")

        def side_effect(key: str, version: str) -> str:
            return _submit(
                api, f"{self.base}/hit?key={key}&slow=1", workflow=WORKFLOW,
                version=version, environment="docker", attempts=2,
            )  # fmt: skip

        unsafe = side_effect("unsafe", UNSAFE_VERSION)
        safe = side_effect("safe", SAFE_VERSION)
        _wait_long(
            lambda: (
                hits.count("unsafe") == 1
                and hits.count("safe") == 1
                and _status(api, unsafe) == "RUNNING"
                and _status(api, safe) == "RUNNING"
            ),
            "both jobs to run and to have reached the page",
            120,
        )
        holders = {self.holder(unsafe), self.holder(safe)}
        _check(len(holders) == 2, "the two jobs run on two workers")
        say(
            f"  unsafe job on {self.holder(unsafe)}, retry-safe job on {self.holder(safe)}"
        )
        self.pause(
            f"Kill {', '.join(sorted(holders))} ({HOLD_SECONDS} s page replies are held)"
        )
        killed = time.monotonic()
        for name in holders:
            self.stack.docker("kill", self.containers[name])
        self.pause(
            "Step 8: the leases run out (cut this wait in the video, and say so)"
        )
        _wait_long(
            lambda: (
                _status(api, unsafe) == "FAILED" and _status(api, safe) != "RUNNING"
            ),
            "the lost runs to be noticed",
            240,
        )
        say(f"  lost runs noticed {time.monotonic() - killed:.0f} s after the kill")
        _wait_long(
            lambda: _status(api, safe) == "SUCCEEDED", "the safe job to run again", 180
        )
        say(
            f"  retry-safe job succeeded {time.monotonic() - killed:.0f} s after the kill"
        )
        self.pause("Step 9: safe retry, and an unknown outcome")
        say(f"  unsafe job: {_status(api, unsafe)}; page visits {hits.count('unsafe')}")
        say(f"    {_events(api, unsafe)}")
        say(f"  retry-safe job: {_status(api, safe)}; page visits {hits.count('safe')}")
        say(f"    {_events(api, safe)}")
        refused = api.post(
            f"{unsafe}/retry", headers={"If-Match": api.get(unsafe).headers["ETag"]}
        )
        _check(
            refused.status_code == 409
            and refused.json()["error"]["code"] == "OUTCOME_UNKNOWN",
            "retrying the unsafe job by hand answers 409 OUTCOME_UNKNOWN",
        )

    def metrics(self) -> None:
        self.pause(
            "Step 11: fleet metrics, then the measured results (from the saved reports)"
        )
        token = (self.stack.folder / "metrics-token").read_text(encoding="ascii")
        client = httpx2.Client(
            base_url=f"http://127.0.0.1:{METRICS_PORT}",
            headers={"Authorization": f"Bearer {token}"},
        )
        _wait(lambda: client.get("/metrics").is_success, "the metrics exporter")
        for gauge in _gauges(client).split("; "):
            say(f"  {gauge}")
        say(f"  overview: {DASHBOARD}/")


def _preflight(segments: Sequence[str], dashboard: str) -> None:
    if shutil.which("docker") is None:
        raise SystemExit("the docker CLI was not found")
    ports = [
        (API_PORT, "BROWSERFLEET_DEMO_API_PORT"),
        (METRICS_PORT, "BROWSERFLEET_DEMO_METRICS_PORT"),
    ]
    if dashboard != "none":
        ports.append((DASHBOARD_PORT, "stop what listens there, or --dashboard none"))
    if "viewer" in segments:
        ports.append((VIEWER_PORT, "stop what listens there"))
        if _exists("container", VIEWER_NAME):
            raise SystemExit(
                f"a container {VIEWER_NAME} exists already; this script leaves it"
            )
    for port, remedy in ports:
        if not _port_is_free(port):
            raise SystemExit(f"port {port} is in use ({remedy})")
    images = [IMAGE, *([VIEWER_NAME] if "viewer" in segments else [])]
    for image in images:
        if not _exists("image", image):
            raise SystemExit(f"there is no image {image}: build it first (see --help)")


def main() -> int:
    sys.stdout.reconfigure(errors="replace")  # type: ignore[union-attr]
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--segments", default=",".join(SEGMENTS), type=parse_segments)
    parser.add_argument("--no-windows", action="store_true", help="no Windows worker")
    parser.add_argument(
        "--dashboard",
        choices=("dev", "start", "none"),
        default="dev",
        help="start needs `pnpm run build` first, and shows no development badge",
    )
    parser.add_argument("--no-pause", action="store_true", help="for a dry run")
    args = parser.parse_args()
    segments: tuple[str, ...] = args.segments
    windows = sys.platform == "win32" and not args.no_windows
    _preflight(segments, args.dashboard)
    stack = Stack()
    say(
        f"If this script is killed, remove by hand: database {stack.database}, "
        f"containers browserfleet-product-{stack.run}-*, volume {stack.volume}"
    )
    finished = False
    try:
        say("Step 1: starting the control plane (API, scheduler, publisher, metrics)")
        api, read_key = _start_control_plane(stack)
        if args.dashboard != "none":
            _start_dashboard(stack, args.dashboard, read_key)
        specs = needed_workers(segments, windows=windows)
        viewer = "viewer" in segments
        if viewer:
            stack.volume_made = True
            stack.docker(
                "volume", "create", "--driver", "local", "--opt", "type=tmpfs",
                "--opt", "device=tmpfs", "--opt", "o=size=16m,mode=1777", stack.volume,
            )  # fmt: skip
        workers: dict[str, str] = {}
        containers: dict[str, str] = {}
        for spec in specs:
            worker_id, containers[spec.name] = _start_worker(
                stack, api, spec, viewer=viewer
            )
            workers[worker_id] = spec.name
        for worker_id, name in workers.items():
            _wait(
                lambda w=worker_id: (
                    api.get(f"/api/v1/workers/{w}").json()["status"] == "ONLINE"
                ),
                f"{name} to be ONLINE",
            )
        say(f"workers ONLINE: {', '.join(workers.values())}")
        stack.site = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            partial(
                DemoSite, directory=str(ROOT / "workers/agent/tests/fixtures/demo_site")
            ),
        )
        threading.Thread(target=stack.site.serve_forever, daemon=True).start()
        port = stack.site.server_address[1]
        demo = Demo(
            stack, api, wait=not args.no_pause, workers=workers, containers=containers,
            base=f"http://{HOST}:{port}", host_base=f"http://127.0.0.1:{port}",
        )  # fmt: skip
        for segment in segments:
            getattr(demo, segment)()
        demo.pause("End: everything this script made is removed now")
        finished = True
    except KeyboardInterrupt:
        say("stopped")
        finished = True
    finally:
        if not finished:
            stack.show_logs()
        stack.remove()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
