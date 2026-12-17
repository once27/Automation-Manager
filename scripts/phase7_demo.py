"""Phase 7 demo: headed jobs on a worker in a Linux container.

The control plane (API, scheduler, publisher) runs on this machine and the worker in
a Linux container, provisioned as `linux_headed`. Needs PostgreSQL, MinIO and
RabbitMQ from `docker compose up -d`, and the image:

    docker build -f workers/docker/Dockerfile -t browserfleet-worker .
    uv run --all-packages python scripts/phase7_demo.py

Set `BROWSERFLEET_DEMO_IMAGE` to run another tag and `BROWSERFLEET_DEMO_API_PORT` for
another port (default 8445; the script refuses to start if it is taken). Like
`phase4_demo.py`, it works in a temporary database, a temporary folder and its own
RabbitMQ exchanges, and removes all of them and the container afterwards.

It shows: a headed job that succeeds, with its screenshot; Xvfb and a Chromium
without `--headless` running in the container while two headed jobs run, each on its
own display; a headless job on the same worker; a headed job that asks for a worker
this one is not, and so is never placed; and `docker stop` with the two headed jobs
still running, which must exit 0 and fail them as WORKER_SHUTDOWN.

This proves the flow on one machine. The exit gate also asks for a worker on a
separate Linux machine: LOCAL_DEVELOPMENT.md has the guide.
"""

import asyncio
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2
from phase4_demo import (
    BROKER_URL,
    HOST,
    ROOT,
    SERVER_URL,
    _artifacts,
    _certificate,
    _delete_exchanges,
    _run,
    _Site,
    _wait,
)
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

# Docker's default seccomp profile stops Chromium creating its sandbox.
SECCOMP_PROFILE = ROOT / "workers" / "docker" / "seccomp_profile.json"
API_PORT = int(os.environ.get("BROWSERFLEET_DEMO_API_PORT", "8445"))
IMAGE = os.environ.get("BROWSERFLEET_DEMO_IMAGE", "browserfleet-worker")
CONTAINER = f"browserfleet-headed-demo-{uuid4().hex[:8]}"
SLOW_SECONDS = 25  # how long a "slow" page keeps its job running


class _SlowSite(_Site):
    def do_GET(self) -> None:
        if self.path == "/slow":
            time.sleep(SLOW_SECONDS)
            self.path = "/index.html"
        super().do_GET()


def _submit(
    api: httpx2.Client,
    url: str,
    *,
    mode: str,
    screenshots: str = "never",
    requirements: dict[str, Any] | None = None,
) -> str:
    created = api.post(
        "/api/v1/jobs",
        json={
            "workflow": {"name": "demo_extraction", "version": "1.0.0"},
            "execution": {"mode": mode, "timeout_seconds": 90},
            "requirements": requirements or {},
            "input": {"url": url},
            "artifacts": {"screenshots": screenshots},
            "retry_policy": {"max_attempts": 1},
        },
    )
    created.raise_for_status()
    return f"/api/v1/jobs/{created.json()['id']}"


def _status(api: httpx2.Client, job_path: str) -> str:
    return api.get(job_path).json()["status"]


def _finished(api: httpx2.Client, job_path: str, title: str) -> None:
    _wait(
        lambda: _status(api, job_path) not in ("QUEUED", "DISPATCHED", "RUNNING"),
        f"{title} (a job that stays QUEUED is not being placed; one that stays "
        "DISPATCHED is not being delivered: are the scheduler and publisher running?)",
    )


def _report(api: httpx2.Client, job_path: str, title: str) -> None:
    job = api.get(job_path).json()
    attempt = api.get(f"{job_path}/attempts").json()["items"][-1]
    print(f"\n== {title}")
    print(f"status:   {job['status']}")
    print(f"mode:     {job['execution'].get('mode', 'headless')}")
    if job["result"]:
        print(f"result:   {json.dumps(job['result'])[:200]}")
    if attempt["error_code"]:
        print(f"error:    {attempt['error_code']}: {attempt['error_message'][:1500]}")
    for artifact in _artifacts(api, job_path, job["status"]):
        link = api.get(f"/api/v1/artifacts/{artifact['id']}/download-url").json()
        image = httpx2.get(link["url"]).content
        print(
            f"artifact: {artifact['artifact_type']}, {len(image)} bytes, "
            f"PNG={image.startswith(bytes([137]) + b'PNG')}"
        )


def _inside(*command: str) -> str:
    return _run("docker", "exec", CONTAINER, *command, env=dict(os.environ))


def _browsers_and_displays() -> tuple[list[str], list[str]]:
    """Command lines of Xvfb and of Chromium's main processes, from /proc."""
    script = (
        "for f in /proc/[0-9]*/cmdline; do "
        "tr '\\0' ' ' < $f 2>/dev/null; echo; done"
    )
    lines = _inside("sh", "-c", script).splitlines()
    xvfb = [line for line in lines if line.startswith("Xvfb ")]
    # The browser itself, not its renderer, GPU, utility or crash-report children.
    chromium = [
        line
        for line in lines
        if line.split(" ")[0].endswith("/chrome") and " --type=" not in line
    ]
    return xvfb, chromium


def _show_headed_processes(api: httpx2.Client, paths: list[str]) -> None:
    print("\n== two headed jobs running at once")
    _wait(
        lambda: all(_status(api, path) == "RUNNING" for path in paths),
        "both slow headed jobs to be RUNNING",
    )
    time.sleep(2)  # the browsers are up a moment after the job is RUNNING
    xvfb, chromium = _browsers_and_displays()
    print(f"Xvfb processes:     {len(xvfb)}")
    for line in xvfb:
        print(f"  {line.split(' -auth ')[0]}")  # no cookie file name or path
    print(f"Chromium browsers:  {len(chromium)}")
    for line in chromium:
        print(f"  --headless present: {'--headless' in line}")
    assert len(xvfb) == 2 and len(chromium) == 2, "expected one display and one browser per job"
    assert not any("--headless" in line for line in chromium), "a browser is headless"
    assert "no-sandbox" not in " ".join(chromium), "Chromium runs unsandboxed"


def _port_is_free(port: int) -> bool:
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) != 0


def main() -> None:
    sys.stdout.reconfigure(errors="replace")  # type: ignore[union-attr]  # error banners
    if not _port_is_free(API_PORT):
        raise SystemExit(f"port {API_PORT} is in use; set BROWSERFLEET_DEMO_API_PORT")
    folder = Path(tempfile.mkdtemp(prefix="bf-demo7-"))
    database = f"bf_demo7_{uuid4().hex[:8]}"
    prefix = f"bfdemo7{uuid4().hex[:8]}"
    admin = create_engine(SERVER_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.exec_driver_sql(f'CREATE DATABASE "{database}"')
    env = {
        **os.environ,
        "BROWSERFLEET_DATABASE_URL": make_url(SERVER_URL)
        .set(database=database)
        .render_as_string(hide_password=False),
        "BROWSERFLEET_RABBITMQ_URL": BROKER_URL,
        "BROWSERFLEET_BROKER_PREFIX": prefix,
        "BROWSERFLEET_ARTIFACT_ENDPOINT": "http://127.0.0.1:9000",
        "BROWSERFLEET_ARTIFACT_WORKER_ENDPOINT": f"http://{HOST}:9000",
        "BROWSERFLEET_ARTIFACT_ACCESS_KEY": os.environ.get("MINIO_ROOT_USER", "browserfleet"),
        "BROWSERFLEET_ARTIFACT_SECRET_KEY": os.environ.get(
            "MINIO_ROOT_PASSWORD", "browserfleet-local"
        ),
    }
    processes: list[subprocess.Popen[bytes]] = []
    site: ThreadingHTTPServer | None = None
    try:
        _certificate(folder)
        _run(
            sys.executable, "-m", "alembic", "-c", "apps/api/alembic.ini",
            "upgrade", "head", env=env,
        )  # fmt: skip
        output = _run(
            "uv", "run", "--directory", "apps/api", "python", "-m", "browserfleet_api.cli",
            "bootstrap-tenant", "--tenant-name", "Demo", "--tenant-slug", "demo",
            "--key-name", "demo", "--scope", "workflow:write", "--scope", "job:read",
            "--scope", "job:write", "--scope", "worker:read", "--scope", "worker:provision",
            env=env,
        )  # fmt: skip
        api_key = next(word for word in output.split() if word.startswith("bf_"))

        def start(*command: str, name: str, cwd: Path) -> None:
            with (folder / f"{name}.log").open("wb") as log:
                processes.append(
                    subprocess.Popen(
                        command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT
                    )
                )

        start(
            sys.executable, "-m", "uvicorn", "browserfleet_api.main:app",
            "--app-dir", "apps/api", "--host", "127.0.0.1", "--port", str(API_PORT),
            "--ssl-keyfile", str(folder / "key.pem"),
            "--ssl-certfile", str(folder / "cert.pem"),
            name="api", cwd=ROOT,
        )  # fmt: skip
        api = httpx2.Client(
            base_url=f"https://127.0.0.1:{API_PORT}",
            headers={"Authorization": f"Bearer {api_key}"},
            verify=str(folder / "cert.pem"),
        )
        _wait(lambda: api.get("/health").is_success, "the API")
        start(sys.executable, "-m", "browserfleet_api.broker", name="publisher", cwd=ROOT / "apps" / "api")
        start(sys.executable, "-m", "browserfleet_api.scheduler", name="scheduler", cwd=ROOT / "apps" / "api")

        registered = api.post(
            "/api/v1/workers/register",
            json={
                "worker_name": "demo-headed-worker",
                "platform": "linux",
                "environment": "linux_headed",
                "max_concurrency": 2,
            },
        ).json()
        (folder / "worker.json").write_text(
            json.dumps(
                {
                    "endpoint": f"wss://{HOST}:{API_PORT}/api/v1/workers/connect",
                    "credential": registered["credential"],
                    "worker_id": registered["worker"]["id"],
                    "worker_name": "demo-headed-worker",
                    "platform": "linux",
                    "environment": "linux_headed",
                    "worker_version": "0.1.0",
                    "capabilities": {
                        "browsers": ["chromium"],
                        "execution_modes": ["headless", "headed"],
                        "session_modes": ["ephemeral"],
                        "max_concurrency": 2,
                    },
                    "resources": {"cpu_cores": 2, "memory_mb": 2048},
                }
            ),
            encoding="utf-8",
        )
        # Two headed jobs: 1024 processes, as LOCAL_DEVELOPMENT.md says.
        _run(
            "docker", "run", "-d", "--name", CONTAINER,
            "--cpus", "2", "--memory", "2g", "--pids-limit", "1024",
            "--security-opt", f"seccomp={SECCOMP_PROFILE}",
            "-v", f"{folder / 'worker.json'}:/run/browserfleet/worker.json:ro",
            "-v", f"{folder / 'cert.pem'}:/run/browserfleet/cert.pem:ro",
            "-e", "SSL_CERT_FILE=/run/browserfleet/cert.pem",
            IMAGE,
            env=env,
        )  # fmt: skip
        worker_path = f"/api/v1/workers/{registered['worker']['id']}"
        _wait(
            lambda: api.get(worker_path).json()["status"] == "ONLINE",
            "the container worker (did its headed startup check pass? "
            f"`docker logs {CONTAINER}`)",
        )
        logs = subprocess.run(
            ["docker", "logs", CONTAINER], capture_output=True, text=True, check=False
        )
        if "headed browsers can be opened" not in logs.stdout + logs.stderr:
            raise SystemExit(
                f"the worker did not run its headed startup check: is {IMAGE} built "
                "from this branch? Rebuild it, or set BROWSERFLEET_DEMO_IMAGE"
            )
        worker = api.get(worker_path).json()
        print(
            f"worker:   ONLINE, environment {worker['environment']}, "
            f"modes {worker['capabilities']['execution_modes']}"
        )

        api.post(
            "/api/v1/workflows",
            json={
                "name": "demo_extraction",
                "version": "1.0.0",
                "package_ref": "local/demo_extraction",
                "entrypoint": "run",
                "checksum": "sha256:demo_extraction",
            },
        ).raise_for_status()
        site = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            partial(_SlowSite, directory=str(ROOT / "workers/agent/tests/fixtures/demo_site")),
        )
        threading.Thread(target=site.serve_forever, daemon=True).start()
        base = f"http://{HOST}:{site.server_address[1]}"

        path = _submit(api, f"{base}/index.html", mode="headed", screenshots="always")
        _finished(api, path, "headed job")
        _report(api, path, "headed job, screenshot always")

        path = _submit(api, f"{base}/index.html", mode="headless")
        _finished(api, path, "headless job")
        _report(api, path, "headless job on the same worker")

        path = _submit(
            api, f"{base}/index.html", mode="headed", requirements={"environments": ["docker"]}
        )
        _wait(
            lambda: api.get(path).json()["scheduling_reason"] is not None,
            "the scheduler to say why a headed job on a docker worker waits",
        )
        job = api.get(path).json()
        print("\n== headed job that asks for a docker worker")
        print(f"status:   {job['status']} (never placed, never run headless)")
        print(f"reason:   {job['scheduling_reason']}")
        api.post(f"{path}/cancel", headers={"If-Match": api.get(path).headers["ETag"]})

        slow = [
            _submit(api, f"{base}/slow", mode="headed"),
            _submit(api, f"{base}/slow", mode="headed"),
        ]
        _show_headed_processes(api, slow)

        print("\n== docker stop with both jobs running")
        started = time.monotonic()
        _run("docker", "stop", CONTAINER, env=env)
        seconds = time.monotonic() - started
        code = _run("docker", "inspect", "-f", "{{.State.ExitCode}}", CONTAINER, env=env).strip()
        print(f"stopped in {seconds:.1f} s, exit code {code}")
        for index, path in enumerate(slow, start=1):
            _finished(api, path, f"slow job {index} to be reported")
            attempt = api.get(f"{path}/attempts").json()["items"][-1]
            print(f"job {index}:    {_status(api, path)}, {attempt['error_code']}")
        if code != "0":
            raise SystemExit("the worker did not stop cleanly")
    finally:
        subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True, check=False)
        for process in reversed(processes):
            process.terminate()
            with contextlib.suppress(Exception):
                process.wait(10)
        with contextlib.suppress(Exception):
            asyncio.run(_delete_exchanges(prefix))
        if site is not None:
            site.shutdown()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        admin.dispose()
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    main()
