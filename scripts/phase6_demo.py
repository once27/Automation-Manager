"""Phase 6 demo: several worker containers, and what happens when two of them die.

The control plane (API, scheduler, publisher, metrics exporter) runs on this machine,
three workers in Linux containers. Needs PostgreSQL, MinIO and RabbitMQ from
`docker compose up -d`, and the image:

    docker build -f workers/docker/Dockerfile -t browserfleet-worker .
    uv run --all-packages python scripts/phase6_demo.py

Settings (environment): `BROWSERFLEET_DEMO_IMAGE` (image tag), `BROWSERFLEET_DEMO_API_PORT`
(default 8446), `BROWSERFLEET_DEMO_METRICS_PORT` (default 9474), `BROWSERFLEET_DEMO_SERVER_URL`
(a database URL on the PostgreSQL server, used only to create and drop the demo's own
database), `BROWSERFLEET_DEMO_RABBITMQ_URL`. A busy port stops the script and names the
setting. Like `phase4_demo.py`, it works in a temporary database, a temporary folder and
its own RabbitMQ exchanges, and removes all of them and the containers afterwards.

It shows:

1. Six short jobs spread over three containers.
2. A crash. One job of an unsafe workflow version and one of a retry-safe version are
   running, each in its own container, when both containers are killed with `docker kill`
   (SIGKILL: no goodbye is sent). The demo's page counts every GET it gets per job.
   Nothing is written to the database to cause the loss: the leases run out. The safe job
   runs again on the third container (the page sees it twice); the unsafe job fails with
   an unknown outcome (the page saw it once), and retrying it by hand is refused.
3. The contrast: a job whose dispatch is never delivered (the publisher is stopped) ends
   its attempt EXPIRED with a known outcome and runs once when the publisher returns.
4. `docker stop` of the surviving worker exits 0.

The whole run takes about 5 to 6 minutes: the lost runs are noticed only after the
60 s lease and only once an API process has been alive for 60 s.
"""

import asyncio
import contextlib
import json
import os
import re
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
from urllib.parse import parse_qs, urlsplit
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
    _Site,
    _wait,
)
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url

API_PORT = int(os.environ.get("BROWSERFLEET_DEMO_API_PORT", "8446"))
METRICS_PORT = int(os.environ.get("BROWSERFLEET_DEMO_METRICS_PORT", "9474"))
IMAGE = os.environ.get("BROWSERFLEET_DEMO_IMAGE", "browserfleet-worker")
RUN = uuid4().hex[:8]
HOLD_SECONDS = 40  # how long a "slow" key's first reply is held (workflow timeout: 120 s)
WORKFLOW = "side_effect_demo"
UNSAFE_VERSION, SAFE_VERSION = "1.0.0", "1.1.0"
START = time.monotonic()


def say(text: str = "") -> None:
    print(f"[{time.monotonic() - START:6.1f}s] {text}" if text else "", flush=True)


class Hits:
    """The demo page's own record: every GET it got, per key."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}

    def add(self, key: str) -> int:
        with self._lock:
            self._counts[key] = self._counts.get(key, 0) + 1
            return self._counts[key]

    def count(self, key: str) -> int:
        with self._lock:
            return self._counts.get(key, 0)


class _CountingSite(_Site):
    """`/hit?key=K[&slow=1]` counts GETs of K; the first GET of a slow key is held."""

    hits = Hits()

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        if parts.path != "/hit":
            super().do_GET()
            return
        query = parse_qs(parts.query)
        key = query.get("key", ["?"])[0]
        first = self.hits.add(key) == 1
        if first and query.get("slow") == ["1"]:
            time.sleep(HOLD_SECONDS)
        body = f"<title>hit {key}</title><body>visited</body>".encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass  # the worker was killed while it waited


def _port_is_free(port: int) -> bool:
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) != 0


def _submit(
    api: httpx2.Client, url: str, *, version: str, max_attempts: int, backoff: int = 1
) -> str:
    created = api.post(
        "/api/v1/jobs",
        json={
            "workflow": {"name": WORKFLOW, "version": version},
            "execution": {"timeout_seconds": 300},
            "requirements": {},
            "input": {"url": url},
            "retry_policy": {
                "max_attempts": max_attempts,
                "initial_backoff_seconds": backoff,
                "max_backoff_seconds": backoff,
            },
        },
    )
    created.raise_for_status()
    return f"/api/v1/jobs/{created.json()['id']}"


def _status(api: httpx2.Client, path: str) -> str:
    return str(api.get(path).json()["status"])


def _attempts(api: httpx2.Client, path: str) -> list[dict[str, Any]]:
    return list(api.get(f"{path}/attempts").json()["items"])


def _events(api: httpx2.Client, path: str) -> str:
    items = api.get(f"{path}/events").json()["items"]
    return " -> ".join(event["event_type"] for event in items)


def _wait_long(condition: Any, what: str, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise SystemExit(f"timed out waiting for {what}")
        time.sleep(1)


def _check(ok: bool, text: str) -> None:
    say(f"  {'ok  ' if ok else 'FAIL'} {text}")
    if not ok:
        raise SystemExit(f"assertion failed: {text}")


def _gauges(metrics: httpx2.Client) -> str:
    """The exporter's totals; printed as evidence, never asserted (cached for 5 s)."""
    time.sleep(5.5)  # the exporter reads the database at most every 5 s
    body = metrics.get("/metrics").text
    wanted = (
        "browserfleet_workers_online",
        "browserfleet_worker_active_jobs",
        "browserfleet_queue_depth",
    )
    found = [
        line
        for line in body.splitlines()
        if line.startswith(wanted) and not line.startswith("#")
    ]
    return "; ".join(re.sub(r"^browserfleet_", "", line.replace(" ", "=", 1)) for line in found)


def _cleanup(
    *,
    containers: list[str],
    processes: dict[str, subprocess.Popen[bytes]],
    site: ThreadingHTTPServer | None,
    prefix: str | None,
    admin: Engine | None,
    database: str,
    folder: Path | None,
) -> list[str]:
    """Undo everything the run created. Each step runs on its own: one failing step
    (for example a missing docker CLI) never skips the others. Returns what failed."""
    problems: list[str] = []

    def attempt(what: str, step: Any) -> None:
        try:
            step()
        except Exception as error:  # noqa: BLE001  (reported, and the other steps still run)
            problems.append(f"{what}: {error!r}")

    def remove_container(container: str) -> None:
        done = subprocess.run(
            ["docker", "rm", "-f", container], capture_output=True, text=True, check=False
        )
        if done.returncode != 0 and "No such container" not in done.stderr:
            raise RuntimeError(done.stderr.strip() or f"exit code {done.returncode}")

    def stop_process(process: subprocess.Popen[bytes]) -> None:
        try:
            process.terminate()
        finally:
            with contextlib.suppress(Exception):
                process.wait(10)

    def drop_database() -> None:
        assert admin is not None
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')

    for container in containers:
        attempt(f"docker rm -f {container}", partial(remove_container, container))
    for name, process in reversed(list(processes.items())):
        attempt(f"stop {name}", partial(stop_process, process))
    if prefix is not None and processes:
        attempt("delete the RabbitMQ exchanges", lambda: asyncio.run(_delete_exchanges(prefix)))
    if site is not None:
        attempt("stop the demo page", site.shutdown)
    if admin is not None:
        attempt(f"DROP DATABASE {database}", drop_database)
        attempt("dispose the engine", admin.dispose)
    if folder is not None:
        attempt(f"remove {folder}", partial(shutil.rmtree, folder))
    return problems


def main() -> None:
    sys.stdout.reconfigure(errors="replace")  # type: ignore[union-attr]
    for port, setting in (
        (API_PORT, "BROWSERFLEET_DEMO_API_PORT"),
        (METRICS_PORT, "BROWSERFLEET_DEMO_METRICS_PORT"),
    ):
        if not _port_is_free(port):
            raise SystemExit(f"port {port} is in use; set {setting}")
    if shutil.which("docker") is None:
        raise SystemExit("the docker CLI was not found on PATH; this demo runs workers in containers")
    database = f"bf_demo6_{RUN}"
    prefix = f"bfdemo6{RUN}"
    folder: Path | None = None
    admin: Engine | None = None
    containers: list[str] = []
    processes: dict[str, subprocess.Popen[bytes]] = {}
    site: ThreadingHTTPServer | None = None
    try:
        folder = Path(tempfile.mkdtemp(prefix="bf-demo6-"))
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
            "BROWSERFLEET_METRICS_TOKEN_FILE": str(folder / "metrics-token"),
            "BROWSERFLEET_METRICS_PORT": str(METRICS_PORT),
        }
        (folder / "metrics-token").write_text(uuid4().hex + uuid4().hex, encoding="ascii")
        token = (folder / "metrics-token").read_text(encoding="ascii")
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

        def start(name: str, *command: str, cwd: Path) -> None:
            with (folder / f"{name}.log").open("wb") as log:
                processes[name] = subprocess.Popen(
                    command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT
                )

        start(
            "api", sys.executable, "-m", "uvicorn", "browserfleet_api.main:app",
            "--app-dir", "apps/api", "--host", "127.0.0.1", "--port", str(API_PORT),
            "--ssl-keyfile", str(folder / "key.pem"),
            "--ssl-certfile", str(folder / "cert.pem"),
            cwd=ROOT,
        )  # fmt: skip
        api = httpx2.Client(
            base_url=f"https://127.0.0.1:{API_PORT}",
            headers={"Authorization": f"Bearer {api_key}"},
            verify=str(folder / "cert.pem"),
        )
        _wait(lambda: api.get("/health").is_success, "the API")
        start("publisher", sys.executable, "-m", "browserfleet_api.broker", cwd=ROOT / "apps/api")
        start(
            "scheduler", sys.executable, "-m", "browserfleet_api.scheduler", cwd=ROOT / "apps/api"
        )
        start("metrics", sys.executable, "-m", "browserfleet_api.metrics", cwd=ROOT / "apps/api")
        metrics = httpx2.Client(
            base_url=f"http://127.0.0.1:{METRICS_PORT}",
            headers={"Authorization": f"Bearer {token}"},
        )
        _wait(lambda: metrics.get("/metrics").is_success, "the metrics exporter")

        # Three workers, one credential and one worker.json each, one job at a time each.
        names = ["demo-w1", "demo-w2", "demo-w3"]
        worker_ids: dict[str, str] = {}  # worker id -> name
        container_of: dict[str, str] = {}  # worker name -> container
        for name in names:
            registered = api.post(
                "/api/v1/workers/register",
                json={
                    "worker_name": name,
                    "platform": "linux",
                    "environment": "docker",
                    "max_concurrency": 1,
                },
            ).json()
            worker_ids[registered["worker"]["id"]] = name
            config = folder / f"{name}.json"
            config.write_text(
                json.dumps(
                    {
                        "endpoint": f"wss://{HOST}:{API_PORT}/api/v1/workers/connect",
                        "credential": registered["credential"],
                        "worker_id": registered["worker"]["id"],
                        "worker_name": name,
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
            container = f"browserfleet-crash-{RUN}-{name}"
            container_of[name] = container
            containers.append(container)
            _run(
                "docker", "run", "-d", "--name", container,
                "--cpus", "2", "--memory", "2g", "--pids-limit", "512",
                "--security-opt", f"seccomp={SECCOMP_PROFILE}",
                "-v", f"{config}:/run/browserfleet/worker.json:ro",
                "-v", f"{folder / 'cert.pem'}:/run/browserfleet/cert.pem:ro",
                "-e", "SSL_CERT_FILE=/run/browserfleet/cert.pem",
                IMAGE,
                env=env,
            )  # fmt: skip
        for wid, name in worker_ids.items():
            _wait(
                lambda wid=wid: api.get(f"/api/v1/workers/{wid}").json()["status"] == "ONLINE",
                f"{name} to be ONLINE (`docker logs {container_of[name]}`)",
            )
        say("three workers ONLINE: " + ", ".join(names))
        say("exporter: " + _gauges(metrics))

        for name, version, safe in (
            ("demo_extraction", "1.0.0", False),
            (WORKFLOW, UNSAFE_VERSION, False),
        ):
            created = api.post(
                "/api/v1/workflows",
                json={
                    "name": name,
                    "version": version,
                    "package_ref": f"local/{name}",
                    "entrypoint": "run",
                    "checksum": f"sha256:{name}-{version}",
                    "retry_safe": safe,
                },
            )
            created.raise_for_status()
            if name == WORKFLOW:
                api.post(
                    f"/api/v1/workflows/{created.json()['id']}/versions",
                    json={
                        "version": SAFE_VERSION,
                        "package_ref": f"local/{name}",
                        "entrypoint": "run",
                        "checksum": f"sha256:{name}-{SAFE_VERSION}",
                        "retry_safe": True,
                    },
                ).raise_for_status()
        site = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            partial(_CountingSite, directory=str(ROOT / "workers/agent/tests/fixtures/demo_site")),
        )
        threading.Thread(target=site.serve_forever, daemon=True).start()
        base = f"http://{HOST}:{site.server_address[1]}"
        hits = _CountingSite.hits

        # 1. Six short jobs over three containers.
        say("")
        say("== 1. six short jobs on three containers")
        paths: list[str] = []
        for _ in range(6):
            created = api.post(
                "/api/v1/jobs",
                json={
                    "workflow": {"name": "demo_extraction", "version": "1.0.0"},
                    "execution": {"timeout_seconds": 60},
                    "requirements": {},
                    "input": {"url": f"{base}/index.html"},
                    "retry_policy": {"max_attempts": 1},
                },
            )
            created.raise_for_status()
            paths.append(f"/api/v1/jobs/{created.json()['id']}")
        _wait_long(
            lambda: all(_status(api, p) not in ("QUEUED", "DISPATCHED", "RUNNING") for p in paths),
            "the six jobs (is the scheduler running? is the publisher?)",
            120,
        )
        used: dict[str, int] = {name: 0 for name in names}
        for path in paths:
            used[worker_ids[_attempts(api, path)[-1]["worker_id"]]] += 1
        say("jobs per worker: " + ", ".join(f"{n}={c}" for n, c in used.items()))
        _check(all(_status(api, p) == "SUCCEEDED" for p in paths), "all six jobs SUCCEEDED")
        _check(sum(1 for c in used.values() if c) >= 2, "the jobs ran on at least two workers")

        # 2. The crash.
        say("")
        say("== 2. two running jobs, two containers killed")
        unsafe = _submit(
            api, f"{base}/hit?key=unsafe&slow=1", version=UNSAFE_VERSION, max_attempts=2
        )
        safe = _submit(api, f"{base}/hit?key=safe&slow=1", version=SAFE_VERSION, max_attempts=2)
        _wait_long(
            lambda: hits.count("unsafe") == 1
            and hits.count("safe") == 1
            and _status(api, unsafe) == "RUNNING"
            and _status(api, safe) == "RUNNING",
            "both jobs to be RUNNING and to have reached the page",
            120,
        )
        holders = {
            "unsafe": worker_ids[_attempts(api, unsafe)[-1]["worker_id"]],
            "safe": worker_ids[_attempts(api, safe)[-1]["worker_id"]],
        }
        say(f"unsafe job ({WORKFLOW} {UNSAFE_VERSION}, retry_safe false) runs on {holders['unsafe']}")
        say(f"safe job   ({WORKFLOW} {SAFE_VERSION}, retry_safe true)  runs on {holders['safe']}")
        _check(holders["unsafe"] != holders["safe"], "they run on two different workers")
        third = next(n for n in names if n not in holders.values())
        say("exporter: " + _gauges(metrics))
        killed_at = time.monotonic()
        for name in dict.fromkeys(holders.values()):
            _run("docker", "kill", container_of[name], env=env)  # SIGKILL, no goodbye
        say(f"docker kill sent to {', '.join(holders.values())} (the {HOLD_SECONDS} s page replies are still held)")
        say("(losses are noticed only after the 60 s lease and once an API has been alive 60 s)")

        seen: dict[str, str] = {}

        def watch(label: str, path: str) -> str:
            current = _status(api, path)
            if seen.get(label) != current:
                seen[label] = current
                say(f"  {label} job: {current}")
            return current

        _wait_long(
            lambda: watch("unsafe", unsafe) == "FAILED" and watch("safe", safe) != "RUNNING",
            "the lost runs to be noticed (needs the 60 s lease and a settled API)",
            240,
        )
        detected = time.monotonic() - killed_at
        say(f"lost runs noticed {detected:.0f} s after the kill")
        say("exporter: " + _gauges(metrics))
        _wait_long(
            lambda: watch("safe", safe) == "SUCCEEDED", "the safe job to run again", 180
        )
        recovered = time.monotonic() - killed_at
        say(f"safe job succeeded {recovered:.0f} s after the kill")

        say("")
        say("unsafe job: " + _events(api, unsafe))
        for attempt in _attempts(api, unsafe):
            say(
                f"  attempt {attempt['attempt_number']}: {attempt['status']}, "
                f"{attempt['error_code']}, outcome_unknown={attempt['outcome_unknown']}, "
                f"worker {worker_ids[attempt['worker_id']]}"
            )
        say(f"  the page saw it {hits.count('unsafe')} time(s)")
        say("safe job: " + _events(api, safe))
        safe_attempts = _attempts(api, safe)
        for attempt in safe_attempts:
            say(
                f"  attempt {attempt['attempt_number']}: {attempt['status']}, "
                f"{attempt['error_code']}, outcome_unknown={attempt['outcome_unknown']}, "
                f"worker {worker_ids[attempt['worker_id']]}"
            )
        say(f"  the page saw it {hits.count('safe')} time(s)")

        unsafe_attempts = _attempts(api, unsafe)
        _check(_status(api, unsafe) == "FAILED", "unsafe job FAILED")
        _check(
            len(unsafe_attempts) == 1
            and unsafe_attempts[0]["status"] == "LOST"
            and unsafe_attempts[0]["error_code"] == "WORKER_LOST"
            and unsafe_attempts[0]["outcome_unknown"] is True,
            "unsafe job: one attempt, LOST / WORKER_LOST, outcome unknown",
        )
        _check(hits.count("unsafe") == 1, "the page saw the unsafe job once")
        retried = api.post(f"{unsafe}/retry", headers={"If-Match": api.get(unsafe).headers["ETag"]})
        _check(
            retried.status_code == 409 and retried.json()["error"]["code"] == "OUTCOME_UNKNOWN",
            "a manual retry of the unsafe job answers 409 OUTCOME_UNKNOWN "
            "(?confirm_unknown_outcome=true would force it)",
        )
        _check(
            [a["status"] for a in safe_attempts] == ["LOST", "SUCCEEDED"]
            and safe_attempts[0]["error_code"] == "WORKER_LOST"
            and safe_attempts[0]["outcome_unknown"] is True,
            "safe job: first attempt LOST / WORKER_LOST, second SUCCEEDED",
        )
        _check(
            worker_ids[safe_attempts[1]["worker_id"]] == third,
            f"the safe job's second run was on the third worker ({third})",
        )
        _check(hits.count("safe") == 2, "the page saw the safe job twice")
        say("exporter: " + _gauges(metrics))

        # 3. The contrast: a dispatch that never reaches a worker.
        say("")
        say("== 3. contrast: the publisher is stopped, so the dispatch is never delivered")
        processes["publisher"].terminate()
        processes["publisher"].wait(10)
        started = time.monotonic()
        never = _submit(api, f"{base}/hit?key=never", version=UNSAFE_VERSION, max_attempts=1)
        _wait_long(
            lambda: any(a["status"] == "EXPIRED" for a in _attempts(api, never)),
            "the undelivered dispatch to expire (about 60 s)",
            180,
        )
        say(f"dispatch expired {time.monotonic() - started:.0f} s after submission; publisher restarts")
        first = _attempts(api, never)[0]
        say(
            f"  attempt 1: {first['status']}, {first['error_code']}, "
            f"outcome_unknown={first['outcome_unknown']}, worker started: {first['started_at']}"
        )
        start(
            "publisher2", sys.executable, "-m", "browserfleet_api.broker", cwd=ROOT / "apps/api"
        )
        _wait_long(lambda: _status(api, never) == "SUCCEEDED", "the job to run once", 120)
        say("job: " + _events(api, never))
        _check(
            first["status"] == "EXPIRED"
            and first["error_code"] == "DISPATCH_EXPIRED"
            and first["outcome_unknown"] is False
            and first["started_at"] is None,
            "never delivered: EXPIRED / DISPATCH_EXPIRED, outcome known, never started",
        )
        _check(hits.count("never") == 1, "the page saw the job once, and it succeeded (max_attempts 1)")

        say("")
        say(f"== 4. docker stop on the surviving worker ({third})")
        stopped = time.monotonic()
        _run("docker", "stop", container_of[third], env=env)
        code = _run(
            "docker", "inspect", "-f", "{{.State.ExitCode}}", container_of[third], env=env
        ).strip()
        say(f"stopped in {time.monotonic() - stopped:.1f} s, exit code {code}")
        _check(code == "0", "docker stop exits 0")

        say("")
        say("== why")
        say("- A killed worker says nothing. Its run is declared LOST only when its lease runs out,")
        say("  and then nobody knows how much of the run happened: outcome_unknown is true.")
        say("- The safe version is registered retry_safe, so repeating it is allowed: the job")
        say("  waits RETRY_PENDING and runs again on another worker (the page saw two visits).")
        say("- The unsafe version is not: the job FAILS and a retry by hand needs an explicit")
        say("  confirm_unknown_outcome=true, because the side effect may have happened.")
        say("- A dispatch that never reached a worker did nothing, so it is put back at once.")
        say("everything above passed")
    finally:
        problems = _cleanup(
            containers=containers, processes=processes, site=site, prefix=prefix,
            admin=admin, database=database, folder=folder,
        )  # fmt: skip
        for problem in problems:
            say(f"cleanup problem: {problem}")


if __name__ == "__main__":
    main()
