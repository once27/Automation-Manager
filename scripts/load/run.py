"""Load test driver (Phase 6 slice 5c).

Full run (real worker containers; Docker Desktop assumed, as in phase4_demo.py):

    docker build -f workers/docker/Dockerfile -t browserfleet-worker:lane-k .
    uv run --all-packages python scripts/load/run.py --image browserfleet-worker:lane-k

Smoke run (what CI runs; the API only, plain HTTP, no workers, no Docker, so the
jobs stay QUEUED):

    uv run --all-packages python scripts/load/run.py --smoke

Submission burst (the API only, plain HTTP, no workers; how fast jobs are accepted):

    uv run --all-packages python scripts/load/run.py --burst

``--report-file PATH`` also saves the report as PATH.txt and PATH.json.

All work in a temporary database next to the one in BROWSERFLEET_DATABASE_URL
(needs CREATEDB), under their own RabbitMQ prefix, and remove everything in
``finally``. Locust submits and reads; this script then reads the database for the
timings and the pass checks (``checks.py``, ``report.py``). Exit code 1 when a check
fails. It fixes nothing: a bottleneck is reported, not worked around.
"""

import argparse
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
from collections import Counter
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from uuid import UUID, uuid4

import httpx2
from checks import Check, check_latency, check_no_errors
from report import (
    evaluate,
    hardware,
    load_rows,
    read_locust,
    render,
    software,
    timing_summary,
    utilization,
    write_report,
)
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

ROOT = Path(__file__).parents[2]
SECCOMP_PROFILE = ROOT / "workers" / "docker" / "seccomp_profile.json"
HOST = "host.docker.internal"
# Tenant slug, workers (each max_concurrency 1), pool limit, tenant limit.
# Workers belong to one tenant, so a pool and its workers cannot be shared by two.
TENANTS = (("load-a", 2, 2, 2), ("load-b", 1, 1, 1))


class _Counts:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.by_tag: Counter[str] = Counter()


def _site(counts: _Counts, hold_seconds: float) -> ThreadingHTTPServer:
    page = (ROOT / "workers/agent/tests/fixtures/demo_site/index.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            url = urlparse(self.path)
            if url.path != "/index.html":
                self.send_error(404)
                return
            tag = parse_qs(url.query).get("tag", [""])[0]
            with counts.lock:
                counts.by_tag[tag] += 1
            time.sleep(hold_seconds)  # holds the job on its worker
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

    return ThreadingHTTPServer(("0.0.0.0", 0), Handler)


def _run(*command: str, env: dict[str, str]) -> str:
    done = subprocess.run(
        command, cwd=ROOT, env=env, capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        raise SystemExit(f"{' '.join(command[:4])} failed:\n{done.stdout}{done.stderr}")
    return done.stdout


def _cli(env: dict[str, str], *args: str) -> str:
    return _run(
        "uv", "run", "--directory", "apps/api", "python", "-m", "browserfleet_api.cli", *args,
        env=env,
    )  # fmt: skip


def _wait(condition: Any, what: str, seconds: float = 90) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            if condition():
                return
        except httpx2.HTTPError:
            pass
        if time.monotonic() > deadline:
            raise SystemExit(f"timed out waiting for {what}")
        time.sleep(0.5)


def _certificate(folder: Path) -> None:
    openssl = shutil.which("openssl") or r"C:\Program Files\Git\usr\bin\openssl.exe"
    _run(
        openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-keyout", str(folder / "key.pem"), "-out", str(folder / "cert.pem"),
        "-subj", f"/CN={HOST}",
        "-addext", f"subjectAltName=DNS:{HOST},IP:127.0.0.1",
        env=dict(os.environ),
    )  # fmt: skip


async def _delete_exchanges(url: str, prefix: str) -> None:
    import aio_pika

    connection = await aio_pika.connect(url)
    async with connection:
        channel = await connection.channel()
        with contextlib.suppress(Exception):
            await channel.queue_delete(f"{prefix}.dead")
        for name in ("dispatch", "events", "dlx"):
            with contextlib.suppress(Exception):
                await channel.exchange_delete(f"{prefix}.{name}")


def _bootstrap(
    env: dict[str, str],
    tenants: tuple[tuple[str, int, int, int], ...],
    *,
    set_limits: bool,
) -> dict[str, str]:
    """Make the tenants; returns an API key for each."""
    keys: dict[str, str] = {}
    for slug, _workers, _pool, limit in tenants:
        output = _cli(
            env, "bootstrap-tenant", "--tenant-name", slug, "--tenant-slug", slug,
            "--key-name", "load", "--scope", "workflow:write", "--scope", "job:read",
            "--scope", "job:write", "--scope", "worker:read", "--scope", "worker:provision",
        )  # fmt: skip
        keys[slug] = next(word for word in output.split() if word.startswith("bf_"))
        if set_limits:
            _cli(
                env,
                "set-tenant-limit",
                "--tenant-slug",
                slug,
                "--max-concurrent-jobs",
                str(limit),
            )
    return keys


def _client(base_url: str, key: str, verify: str | bool) -> httpx2.Client:
    return httpx2.Client(
        base_url=base_url, headers={"Authorization": f"Bearer {key}"}, verify=verify
    )


def _register_workflow(base_url: str, keys: dict[str, str], verify: str | bool) -> None:
    for key in keys.values():
        _client(base_url, key, verify).post(
            "/api/v1/workflows",
            json={
                "name": "demo_extraction",
                "version": "1.0.0",
                "package_ref": "local/demo_extraction",
                "entrypoint": "run",
                "checksum": "sha256:demo_extraction",
            },
        ).raise_for_status()


def _create_pools(
    env: dict[str, str],
    tenants: tuple[tuple[str, int, int, int], ...],
    worker_ids: dict[str, list[str]],
) -> None:
    for slug, _count, pool_limit, _ in tenants:
        _cli(
            env,
            "create-pool",
            "--tenant-slug",
            slug,
            "--name",
            f"pool-{slug}",
            "--max-concurrency",
            str(pool_limit),
        )
        for worker_id in worker_ids[slug]:
            _cli(
                env,
                "set-worker-pool",
                "--tenant-slug",
                slug,
                "--worker-id",
                worker_id,
                "--pool",
                f"pool-{slug}",
            )


def _wait_online(
    base_url: str,
    keys: dict[str, str],
    verify: str | bool,
    worker_ids: dict[str, list[str]],
) -> None:
    for slug, ids in worker_ids.items():
        api = _client(base_url, keys[slug], verify)
        for worker_id in ids:
            _wait(
                lambda a=api, w=worker_id: a.get(f"/api/v1/workers/{w}").json()["status"] == "ONLINE",
                f"worker {worker_id}",
            )  # fmt: skip


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    kind = parser.add_mutually_exclusive_group()
    kind.add_argument(
        "--smoke", action="store_true", help="API only, plain HTTP, short"
    )
    kind.add_argument(
        "--burst",
        action="store_true",
        help="API only, plain HTTP, submit as fast as possible",
    )
    parser.add_argument(
        "--burst-clients",
        type=int,
        default=10,
        help="concurrent submitting clients per tenant in a burst",
    )
    parser.add_argument("--report-file", type=Path, help="save it as .txt and .json")
    parser.add_argument("--image", default="browserfleet-worker", help="worker image")
    parser.add_argument("--jobs-per-tenant", type=int)
    parser.add_argument(
        "--rate", type=float, default=5.0, help="jobs per second, all tenants"
    )
    parser.add_argument(
        "--hold-seconds", type=float, default=1.0, help="time the page holds a job"
    )
    parser.add_argument(
        "--port", type=int, default=int(os.environ.get("BF_LOAD_PORT", "8443"))
    )
    parser.add_argument(
        "--run-time",
        default=None,
        help="Locust cap, e.g. 20s (default 20s smoke, 15m full)",
    )
    parser.add_argument("--keep-output", type=Path, help="copy the Locust CSVs here")
    args = parser.parse_args()
    smoke, burst = args.smoke, args.burst
    api_only = smoke or burst
    if args.burst_clients < 1:
        parser.error("--burst-clients must be at least 1")
    jobs_per_tenant = args.jobs_per_tenant or (10 if smoke else 500 if burst else 100)
    tenants = TENANTS[:1] if smoke else TENANTS
    run_time = args.run_time or ("20s" if smoke else "5m" if burst else "15m")

    server_url = os.environ["BROWSERFLEET_DATABASE_URL"]
    broker_url = (
        os.environ.get("BROWSERFLEET_RABBITMQ_URL")
        or os.environ.get("BROWSERFLEET_TEST_RABBITMQ_URL")
        or "amqp://browserfleet:browserfleet-local@127.0.0.1:5672/"
    )
    folder = Path(tempfile.mkdtemp(prefix="bf-load-"))
    database = f"loadtest_{uuid4().hex[:8]}"
    prefix = f"bfload{uuid4().hex[:8]}"
    admin = create_engine(server_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.exec_driver_sql(f'CREATE DATABASE "{database}"')
    database_url = (
        make_url(server_url)
        .set(database=database)
        .render_as_string(hide_password=False)
    )
    env = {
        **os.environ,
        "BROWSERFLEET_DATABASE_URL": database_url,
        "BROWSERFLEET_RABBITMQ_URL": broker_url,
        "BROWSERFLEET_BROKER_PREFIX": prefix,
    }
    env.pop("BROWSERFLEET_ARTIFACT_ENDPOINT", None)  # no screenshots in a load run
    processes: list[subprocess.Popen[bytes]] = []
    containers: list[str] = []
    site: ThreadingHTTPServer | None = None
    counts = _Counts()
    code = 1
    try:
        _run(
            sys.executable,
            "-m",
            "alembic",
            "-c",
            "apps/api/alembic.ini",
            "upgrade",
            "head",
            env=env,
        )
        keys = _bootstrap(env, tenants, set_limits=not api_only)

        command = [
            sys.executable, "-m", "uvicorn", "browserfleet_api.main:app",
            "--app-dir", "apps/api", "--host", "127.0.0.1", "--port", str(args.port),
        ]  # fmt: skip
        verify: str | bool = True
        scheme = "http"
        if not api_only:
            _certificate(folder)
            command += [
                "--ssl-keyfile",
                str(folder / "key.pem"),
                "--ssl-certfile",
                str(folder / "cert.pem"),
            ]
            verify = str(folder / "cert.pem")
            scheme = "https"
        with (folder / "api.log").open("wb") as log:
            processes.append(
                subprocess.Popen(
                    command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT
                )
            )
        base_url = f"{scheme}://127.0.0.1:{args.port}"
        probe = httpx2.Client(base_url=base_url, verify=verify)
        _wait(lambda: probe.get("/health").is_success, "the API")

        _register_workflow(base_url, keys, verify)

        if not api_only:
            for name in ("publisher", "scheduler"):
                module = (
                    "browserfleet_api.broker"
                    if name == "publisher"
                    else "browserfleet_api.scheduler"
                )
                with (folder / f"{name}.log").open("wb") as log:
                    processes.append(
                        subprocess.Popen(
                            [sys.executable, "-m", module], cwd=ROOT / "apps" / "api",
                            env=env, stdout=log, stderr=subprocess.STDOUT,
                        )
                    )  # fmt: skip
            worker_ids = _start_workers(
                args.image, tenants, keys, folder, env, args.port, verify, containers
            )
            _create_pools(env, tenants, worker_ids)
            _wait_online(base_url, keys, verify, worker_ids)

        site = _site(counts, 0.0 if api_only else args.hold_seconds)
        threading.Thread(target=site.serve_forever, daemon=True).start()
        target_base = (
            f"http://{'127.0.0.1' if api_only else HOST}:{site.server_address[1]}"
        )
        submitted = folder / "submitted.jsonl"
        config = folder / "load.json"
        config.write_text(
            json.dumps(
                {
                    "tenants": [
                        {"name": slug, "api_key": keys[slug], "jobs": jobs_per_tenant}
                        for slug, *_ in tenants
                    ],
                    "target_base": target_base,
                    "rate_per_s": args.rate,
                    "wait_for_completion": not api_only,
                    "clients_per_tenant": args.burst_clients if burst else 0,
                    "verify": verify,
                    "submitted_log": str(submitted),
                }
            ),
            encoding="utf-8",
        )
        csv_prefix = folder / "locust"
        started_at = datetime.now(UTC).isoformat(timespec="seconds")
        started = time.monotonic()
        locust = subprocess.run(
            [
                sys.executable, "-m", "locust", "-f", str(ROOT / "scripts/load/locustfile.py"),
                "--headless", "-u", str(len(tenants) * (args.burst_clients if burst else 1)),
                "-r", "100" if burst else "10", "--host", base_url,
                "--run-time", run_time, "--csv", str(csv_prefix), "--only-summary",
            ],
            cwd=ROOT, env={**env, "BF_LOAD_CONFIG": str(config)}, check=False,
            capture_output=True, text=True,
        )  # fmt: skip
        elapsed = time.monotonic() - started
        (folder / "locust.log").write_text(
            locust.stdout + locust.stderr, encoding="utf-8"
        )
        totals = read_locust(Path(f"{csv_prefix}_stats.csv"))
        if args.keep_output:
            args.keep_output.mkdir(parents=True, exist_ok=True)
            for item in folder.glob("locust*"):
                shutil.copy(item, args.keep_output / item.name)

        reader = create_engine(database_url)
        try:
            jobs, attempts, times, tenant_limits, pool_limits, worker_limits, now = (
                load_rows(reader)
            )
        finally:
            reader.dispose()
        hold = 0.0 if api_only else args.hold_seconds
        if burst:
            mode = "submission burst (API only, plain HTTP, no workers)"
            workload = (
                f"{jobs_per_tenant} jobs x {len(tenants)} tenants, submitted as fast as "
                f"possible by {args.burst_clients} clients per tenant"
            )
        else:
            mode = "smoke (API only)" if smoke else "full (real worker containers, TLS)"
            workload = (
                f"{jobs_per_tenant} jobs x {len(tenants)} tenants at {args.rate}/s, "
                f"page hold {hold}s, tenants (slug, workers, pool limit, tenant limit) "
                f"{[(t[0], t[1], t[2], t[3]) for t in tenants]}"
            )
        header = {
            "mode": mode,
            "started (UTC)": started_at,
            "hardware": hardware(),
            **software(ROOT, image=None if api_only else args.image),
            "workload": workload,
            "method": "one machine runs the load generator, the control plane, "
            "PostgreSQL, RabbitMQ and any workers; job times are database times",
            "wall time": f"{elapsed:.0f}s",
        }
        if api_only:
            checks: list[Check] = [
                check_no_errors(requests=totals.requests, failures=totals.failures),
                Check(
                    "all jobs submitted",
                    len(jobs) == jobs_per_tenant * len(tenants),
                    f"{len(jobs)} jobs in the database, expected {jobs_per_tenant * len(tenants)}",
                ),
            ]
            # A burst has no latency limit: it asks for more than the API can take.
            if smoke:
                checks.append(check_latency(totals.p95_ms))
            timings: dict[str, float | None] = {}
            if burst:
                timings = {
                    "jobs_submitted": float(len(times)),
                    "submitted_per_s": timing_summary(times)["submitted_per_s"],
                }
            busy: dict[str, float] = {}
        else:
            tag_to_job = {
                (row := json.loads(line))["tag"]: UUID(row["job"])
                for line in submitted.read_text(encoding="utf-8").splitlines()
            }
            hits = {job: counts.by_tag.get(tag, 0) for tag, job in tag_to_job.items()}
            checks = evaluate(
                jobs=jobs, attempts=attempts, page_hits=hits, tenant_limits=tenant_limits,
                pool_limits=pool_limits, worker_limits=worker_limits, locust=totals,
                expected_jobs=jobs_per_tenant * len(tenants), now=now,
                unknown_hits=[t for t in counts.by_tag if t not in tag_to_job],
            )  # fmt: skip
            timings = timing_summary(times)
            busy = {}
            ends = [a.held_until for a in attempts if a.held_until is not None]
            if times and ends:
                window = (min(t.queued for t in times), max(ends))
                share = utilization(attempts, worker_limits, window=window)
                busy = {str(worker)[:8]: value for worker, value in share.items()}
        checks.append(
            Check(
                "Locust exited cleanly",
                locust.returncode == 0,
                f"exit code {locust.returncode}",
            )
        )
        print(
            render(
                header=header, checks=checks, timings=timings, locust=totals, busy=busy
            )
        )
        if args.report_file is not None:
            write_report(
                args.report_file, header=header, checks=checks, timings=timings,
                locust=totals, busy=busy,
            )  # fmt: skip
        code = 0 if all(c.passed for c in checks) else 1
    finally:
        if code != 0:
            for log in ("api.log", "locust.log", "scheduler.log", "publisher.log"):
                with contextlib.suppress(OSError):
                    tail = (folder / log).read_text(encoding="utf-8", errors="replace")
                    print(
                        f"--- {log} (last 40 lines)\n"
                        + "\n".join(tail.splitlines()[-40:])
                    )
        for name in containers:
            subprocess.run(
                ["docker", "rm", "-f", name], capture_output=True, check=False
            )
        for process in reversed(processes):
            process.terminate()
            with contextlib.suppress(Exception):
                process.wait(10)
        with contextlib.suppress(Exception):
            asyncio.run(_delete_exchanges(broker_url, prefix))
        if site is not None:
            site.shutdown()
        with admin.connect() as connection:
            connection.exec_driver_sql(
                f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'
            )
        admin.dispose()
        shutil.rmtree(folder, ignore_errors=True)
    return code


def _start_workers(
    image: str,
    tenants: tuple[tuple[str, int, int, int], ...],
    keys: dict[str, str],
    folder: Path,
    env: dict[str, str],
    port: int,
    verify: str | bool,
    containers: list[str],
) -> dict[str, list[str]]:
    ids: dict[str, list[str]] = {}
    for slug, count, _pool, _limit in tenants:
        api = httpx2.Client(
            base_url=f"https://127.0.0.1:{port}",
            headers={"Authorization": f"Bearer {keys[slug]}"},
            verify=verify,
        )
        for number in range(count):
            name = f"{slug}-w{number}"
            registered = api.post(
                "/api/v1/workers/register",
                json={
                    "worker_name": name, "platform": "linux", "environment": "docker",
                    "max_concurrency": 1,
                },
            ).json()  # fmt: skip
            config = folder / f"{name}.json"
            config.write_text(
                json.dumps(
                    {
                        "endpoint": f"wss://{HOST}:{port}/api/v1/workers/connect",
                        "credential": registered["credential"],
                        "worker_id": registered["worker"]["id"],
                        "worker_name": name,
                        "platform": "linux",
                        "environment": "docker",
                        "worker_version": "0.1.0",
                        "capabilities": {
                            "browsers": ["chromium"], "execution_modes": ["headless"],
                            "session_modes": ["ephemeral"], "max_concurrency": 1,
                        },
                        "resources": {"cpu_cores": 2, "memory_mb": 2048},
                    }
                ),
                encoding="utf-8",
            )  # fmt: skip
            container = f"browserfleet-load-{name}-{uuid4().hex[:6]}"
            _run(
                "docker", "run", "-d", "--name", container,
                "--cpus", "1", "--memory", "2g", "--pids-limit", "512",
                "--security-opt", f"seccomp={SECCOMP_PROFILE}",
                "-v", f"{config}:/run/browserfleet/worker.json:ro",
                "-v", f"{folder / 'cert.pem'}:/run/browserfleet/cert.pem:ro",
                "-e", "SSL_CERT_FILE=/run/browserfleet/cert.pem",
                image,
                env=env,
            )  # fmt: skip
            containers.append(container)
            ids.setdefault(slug, []).append(registered["worker"]["id"])
    return ids


if __name__ == "__main__":
    raise SystemExit(main())
