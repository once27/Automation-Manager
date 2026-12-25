"""Phase 4 demo: API on this machine, the worker in its Linux container.

Needs PostgreSQL, MinIO and RabbitMQ from `docker compose up -d`, and the image:

    docker build -f workers/docker/Dockerfile -t browserfleet-worker .
    uv run --all-packages python scripts/phase4_demo.py

It starts the API, the scheduler (`python -m browserfleet_api.scheduler`), which
places queued jobs on workers, and the outbox publisher
(`python -m browserfleet_api.broker`): a placed job is delivered only while the
publisher runs. It works in a
temporary database, a temporary folder and its own RabbitMQ exchanges, and removes
all of them and the worker container afterwards. Docker Desktop is assumed: the container
reaches this machine as `host.docker.internal`.
"""

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import aio_pika
import httpx2
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

ROOT = Path(__file__).parents[1]
HOST = "host.docker.internal"
API_PORT = 8443
CONTAINER = f"browserfleet-demo-{uuid4().hex[:8]}"
# Docker's default seccomp profile stops Chromium creating its sandbox.
SECCOMP_PROFILE = ROOT / "workers" / "docker" / "seccomp_profile.json"
SERVER_URL = os.environ.get(
    "BROWSERFLEET_DEMO_SERVER_URL",
    "postgresql+psycopg://browserfleet:browserfleet-local@127.0.0.1:5432/browserfleet",
)
BROKER_URL = os.environ.get(
    "BROWSERFLEET_DEMO_RABBITMQ_URL",
    "amqp://browserfleet:browserfleet-local@127.0.0.1:5672/",
)


class _Site(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def do_GET(self) -> None:
        if self.path == "/never-loads":
            time.sleep(15)
            return
        super().do_GET()


def _run(*command: str, env: dict[str, str]) -> str:
    done = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise SystemExit(f"{' '.join(command[:4])} failed:\n{done.stdout}{done.stderr}")
    return done.stdout


def _certificate(folder: Path) -> None:
    openssl = shutil.which("openssl") or r"C:\Program Files\Git\usr\bin\openssl.exe"
    _run(
        openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-keyout", str(folder / "key.pem"), "-out", str(folder / "cert.pem"),
        "-subj", f"/CN={HOST}",
        "-addext", f"subjectAltName=DNS:{HOST},IP:127.0.0.1",
        env=dict(os.environ),
    )  # fmt: skip


def _wait(condition: Any, what: str) -> None:
    deadline = time.monotonic() + 90
    while True:
        try:
            if condition():
                return
        except httpx2.HTTPError:
            pass
        if time.monotonic() > deadline:
            raise SystemExit(f"timed out waiting for {what}")
        time.sleep(0.5)


def _artifacts(api: httpx2.Client, job_path: str) -> list[Any]:
    """What a job left is recorded shortly after it finishes, its log last.

    A worker from before job logs has none, so this gives up after a while.
    """
    deadline = time.monotonic() + 5
    while True:
        items = api.get(f"{job_path}/artifacts").json()["items"]
        if (
            any(item["artifact_type"] == "log" for item in items)
            or time.monotonic() >= deadline
        ):
            return items
        time.sleep(0.2)


def print_artifacts(api: httpx2.Client, job_path: str) -> None:
    for artifact in _artifacts(api, job_path):
        link = api.get(f"/api/v1/artifacts/{artifact['id']}/download-url").json()
        content = httpx2.get(link["url"]).content
        kind = artifact["artifact_type"]
        if kind == "log":
            events = [json.loads(line)["event"] for line in content.splitlines()]
            detail = " -> ".join(events)
        else:
            detail = f"PNG={content.startswith(bytes([137]) + b'PNG')}"
        print(f"artifact: {kind}, {len(content)} bytes, {detail}")


def _job(
    api: httpx2.Client,
    title: str,
    url: str,
    *,
    workflow: str = "demo_extraction",
    timeout_seconds: int = 60,
    extra_input: dict[str, str] | None = None,
) -> None:
    created = api.post(
        "/api/v1/jobs",
        json={
            "workflow": {"name": workflow, "version": "1.0.0"},
            "execution": {"timeout_seconds": timeout_seconds},
            "requirements": {},
            "input": {"url": url, **(extra_input or {})},
            "retry_policy": {"max_attempts": 1},
        },
    )
    created.raise_for_status()
    job_path = f"/api/v1/jobs/{created.json()['id']}"
    if workflow == "not_approved":
        # No worker advertises it, so the scheduler never places it and says why.
        _wait(
            lambda: api.get(job_path).json()["scheduling_reason"] is not None,
            f"{title} (the scheduler should say why the job waits)",
        )
        job = api.get(job_path).json()
        print(f"\n== {title}")
        print(f"status:   {job['status']} (never placed)")
        print(f"reason:   {job['scheduling_reason']}")
        return
    _wait(
        lambda: api.get(job_path).json()["status"]
        not in ("QUEUED", "DISPATCHED", "RUNNING"),
        f"{title} (a job that stays QUEUED is not being placed: is the scheduler "
        "running? one that stays DISPATCHED is not being delivered: is the "
        "publisher running?)",
    )
    job = api.get(job_path).json()
    attempt = api.get(f"{job_path}/attempts").json()["items"][-1]
    events = api.get(f"{job_path}/events").json()["items"]
    print(f"\n== {title}")
    print(f"status:   {job['status']}")
    print(f"timeline: {' -> '.join(event['event_type'] for event in events)}")
    if job["result"]:
        print(f"result:   {json.dumps(job['result'])}")
    if attempt["error_code"]:
        message = attempt["error_message"].splitlines()[0][:150]
        print(f"error:    {attempt['error_code']}: {message}")
    print_artifacts(api, job_path)


async def _delete_exchanges(prefix: str) -> None:
    connection = await aio_pika.connect(BROKER_URL)
    async with connection:
        channel = await connection.channel()
        with contextlib.suppress(Exception):
            await channel.queue_delete(f"{prefix}.dead")
        for name in ("dispatch", "events", "dlx"):
            with contextlib.suppress(Exception):
                await channel.exchange_delete(f"{prefix}.{name}")


def main() -> None:
    folder = Path(tempfile.mkdtemp(prefix="bf-demo-"))
    database = f"bf_demo_{uuid4().hex[:8]}"
    prefix = f"bfdemo{uuid4().hex[:8]}"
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
    server: subprocess.Popen[bytes] | None = None
    publisher: subprocess.Popen[bytes] | None = None
    scheduler: subprocess.Popen[bytes] | None = None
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

        with (folder / "api.log").open("wb") as log:
            server = subprocess.Popen(
                [
                    sys.executable, "-m", "uvicorn", "browserfleet_api.main:app",
                    "--app-dir", "apps/api", "--host", "127.0.0.1", "--port", str(API_PORT),
                    "--ssl-keyfile", str(folder / "key.pem"),
                    "--ssl-certfile", str(folder / "cert.pem"),
                ],
                cwd=ROOT,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        api = httpx2.Client(
            base_url=f"https://127.0.0.1:{API_PORT}",
            headers={"Authorization": f"Bearer {api_key}"},
            verify=str(folder / "cert.pem"),
        )
        _wait(lambda: api.get("/health").is_success, "the API")
        with (folder / "publisher.log").open("wb") as log:
            publisher = subprocess.Popen(
                [sys.executable, "-m", "browserfleet_api.broker"],
                cwd=ROOT / "apps" / "api",
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )

        with (folder / "scheduler.log").open("wb") as log:
            scheduler = subprocess.Popen(
                [sys.executable, "-m", "browserfleet_api.scheduler"],
                cwd=ROOT / "apps" / "api",
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )

        registered = api.post(
            "/api/v1/workers/register",
            json={
                "worker_name": "demo-worker",
                "platform": "linux",
                "environment": "docker",
                "max_concurrency": 1,
            },
        ).json()
        (folder / "worker.json").write_text(
            json.dumps(
                {
                    "endpoint": f"wss://{HOST}:{API_PORT}/api/v1/workers/connect",
                    "credential": registered["credential"],
                    "worker_id": registered["worker"]["id"],
                    "worker_name": "demo-worker",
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
            ),
            encoding="utf-8",
        )
        _run(
            "docker", "run", "-d", "--name", CONTAINER,
            "--cpus", "2", "--memory", "2g", "--pids-limit", "512",
            "--security-opt", f"seccomp={SECCOMP_PROFILE}",
            "-v", f"{folder / 'worker.json'}:/run/browserfleet/worker.json:ro",
            "-v", f"{folder / 'cert.pem'}:/run/browserfleet/cert.pem:ro",
            "-e", "SSL_CERT_FILE=/run/browserfleet/cert.pem",
            "browserfleet-worker",
            env=env,
        )  # fmt: skip
        worker_path = f"/api/v1/workers/{registered['worker']['id']}"
        _wait(
            lambda: api.get(worker_path).json()["status"] == "ONLINE",
            "the container worker",
        )
        user = _run("docker", "exec", CONTAINER, "id", "-un", env=env).strip()
        print(f"worker:   ONLINE, container user {user}")

        for workflow in ("demo_extraction", "not_approved"):
            api.post(
                "/api/v1/workflows",
                json={
                    "name": workflow,
                    "version": "1.0.0",
                    "package_ref": f"local/{workflow}",
                    "entrypoint": "run",
                    "checksum": f"sha256:{workflow}",
                },
            ).raise_for_status()
        site = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            partial(_Site, directory=str(ROOT / "workers/agent/tests/fixtures/demo_site")),
        )
        threading.Thread(target=site.serve_forever, daemon=True).start()
        base = f"http://{HOST}:{site.server_address[1]}"

        _job(api, "successful extraction", f"{base}/index.html")
        _job(api, "failing workflow", f"{base}/index.html", extra_input={"extract_selector": "div["})
        _job(api, "deadline exceeded", f"{base}/never-loads", timeout_seconds=3)
        _job(api, "unapproved workflow", f"{base}/index.html", workflow="not_approved")
        _job(api, "local file refused", "file:///run/browserfleet/worker.json")
    finally:
        subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True, check=False)
        for process in (scheduler, publisher, server):
            if process is not None:
                process.terminate()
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
