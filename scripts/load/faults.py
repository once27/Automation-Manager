"""Fault runs under load: RabbitMQ stopped and started, and the API killed and started.

    uv run --all-packages python scripts/load/faults.py --image browserfleet-worker:v1

Needs PostgreSQL (BROWSERFLEET_DATABASE_URL, a user with CREATEDB), Docker Desktop and
the worker image. Each fault gets a stack of its own: a temporary database, the API
(TLS), scheduler, publisher, three worker containers as in run.py, and a throwaway
RabbitMQ container on 127.0.0.1:--rabbit-port. The Compose broker is never touched.
Everything is removed in ``finally``.

Jobs are submitted, the fault is made while some run and others wait, and every job
must still end SUCCEEDED with its page fetched once, with no run lost or failed. The
times of recovery are read from the database (``report.recovery``). Exit code 1 when a
check fails. It fixes nothing: a lost run is a finding, to be reported as it is.

Worker loss is not here: scripts/phase6_demo.py kills worker containers.
"""

import argparse
import asyncio
import contextlib
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx2
from checks import (
    Check,
    check_containers,
    check_exactly_once,
    check_fault_hit,
    check_limits,
    check_no_run_lost,
    check_reconnected,
)
from report import (
    hardware,
    load_rows,
    recovery,
    render,
    software,
    timing_summary,
    write_report,
)
from run import (
    HOST,
    ROOT,
    TENANTS,
    _bootstrap,
    _certificate,
    _client,
    _Counts,
    _create_pools,
    _register_workflow,
    _run,
    _site,
    _start_workers,
    _wait,
    _wait_online,
)
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

RABBITMQ_IMAGE = "rabbitmq:4.1.3-management-alpine"  # as compose.yaml
FAULTS = ("rabbitmq", "api")
# Longer than the 60 s job lease for the broker, so that dispatches expire and are
# placed again. Shorter for the API: the workers are running and must reconnect.
OUTAGE_SECONDS = {"rabbitmq": 90.0, "api": 30.0}
FINISH_SECONDS = 600.0


def _now(database: Engine) -> datetime:
    """The database's clock, which the job times are on."""
    with database.connect() as connection:
        return connection.execute(text("SELECT clock_timestamp()")).scalar_one()


def _broker_answers(url: str) -> bool:
    import aio_pika

    async def probe() -> None:
        connection = await aio_pika.connect(url, timeout=2)
        await connection.close()

    try:
        asyncio.run(probe())
    except Exception:  # noqa: BLE001  (any failure means it is not there yet)
        return False
    return True


def _until(condition: Any, what: str, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise SystemExit(f"timed out waiting for {what}")
        time.sleep(0.2)


def _answers(probe: httpx2.Client) -> bool:
    try:
        return probe.get("/health").is_success
    except httpx2.HTTPError:
        return False


def _heartbeats(database: Engine) -> dict[str, datetime | None]:
    with database.connect() as connection:
        rows = connection.execute(text("SELECT name, last_heartbeat_at FROM workers"))
        return {row.name: row.last_heartbeat_at for row in rows}


def _unfinished(database: Engine) -> int:
    with database.connect() as connection:
        return connection.execute(
            text(
                "SELECT count(*) FROM jobs WHERE status NOT IN "
                "('SUCCEEDED', 'FAILED', 'CANCELLED', 'TIMED_OUT')"
            )
        ).scalar_one()


def _container_state(name: str) -> str:
    done = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}} {{.State.OOMKilled}}", name],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.stdout.strip() if done.returncode == 0 else "missing"


def run_fault(fault: str, args: argparse.Namespace) -> bool:
    """One stack, one fault. True if every check passed."""
    outage = args.outage_seconds
    if outage is None:
        outage = OUTAGE_SECONDS[fault]
    run = uuid4().hex[:8]
    started_at = datetime.now(UTC).isoformat(timespec="seconds")
    database, prefix = f"faults_{run}", f"bffault{run}"
    broker = f"browserfleet-faults-rabbit-{run}"
    user, password = "faults", secrets.token_hex(16)
    broker_url = f"amqp://{user}:{password}@127.0.0.1:{args.rabbit_port}/"
    folder = Path(tempfile.mkdtemp(prefix="bf-faults-"))
    print(
        f"== fault: {fault}. If this script is killed, remove by hand: database "
        f"{database}, container {broker}, containers browserfleet-load-*"
    )
    server_url = os.environ["BROWSERFLEET_DATABASE_URL"]
    admin = create_engine(server_url, isolation_level="AUTOCOMMIT")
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
    env.pop("BROWSERFLEET_ARTIFACT_ENDPOINT", None)
    processes: dict[str, subprocess.Popen[bytes]] = {}
    containers: list[str] = []
    site: ThreadingHTTPServer | None = None
    reader = create_engine(database_url)
    passed = False

    def start(name: str, *command: str, cwd: Path) -> None:
        with (folder / f"{name}.log").open("ab") as log:
            processes[name] = subprocess.Popen(
                command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT
            )

    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{database}"')
        _run(
            sys.executable, "-m", "alembic", "-c", "apps/api/alembic.ini",
            "upgrade", "head", env=env,
        )  # fmt: skip
        containers.append(broker)  # before it runs: a half-made one is removed too
        _run(
            "docker", "run", "-d", "--name", broker,
            "-p", f"127.0.0.1:{args.rabbit_port}:5672",
            "-e", f"RABBITMQ_DEFAULT_USER={user}",
            "-e", f"RABBITMQ_DEFAULT_PASS={password}",
            RABBITMQ_IMAGE,
            env=env,
        )  # fmt: skip
        _until(lambda: _broker_answers(broker_url), "the throwaway RabbitMQ", 120)

        keys = _bootstrap(env, TENANTS, set_limits=True)
        _certificate(folder)
        verify = str(folder / "cert.pem")
        base_url = f"https://127.0.0.1:{args.port}"
        api_command = (
            sys.executable, "-m", "uvicorn", "browserfleet_api.main:app",
            "--app-dir", "apps/api", "--host", "127.0.0.1", "--port", str(args.port),
            "--ssl-keyfile", str(folder / "key.pem"),
            "--ssl-certfile", str(folder / "cert.pem"),
        )  # fmt: skip
        probe = httpx2.Client(base_url=base_url, verify=verify, timeout=2)
        if _answers(probe):
            raise SystemExit(f"port {args.port} is in use; set --port")
        start("api", *api_command, cwd=ROOT)
        _wait(lambda: _answers(probe), "the API")
        _register_workflow(base_url, keys, verify)
        apps_api = ROOT / "apps" / "api"
        for name, module in (("publisher", "broker"), ("scheduler", "scheduler")):
            start(
                name, sys.executable, "-m", f"browserfleet_api.{module}", cwd=apps_api
            )
        worker_containers: list[str] = []
        try:
            worker_ids = _start_workers(
                args.image, TENANTS, keys, folder, env, args.port, verify,
                worker_containers,
            )  # fmt: skip
        finally:
            containers.extend(worker_containers)
        _create_pools(env, TENANTS, worker_ids)
        _wait_online(base_url, keys, verify, worker_ids)

        counts = _Counts()
        site = _site(counts, args.hold_seconds)
        threading.Thread(target=site.serve_forever, daemon=True).start()
        target = f"http://{HOST}:{site.server_address[1]}"
        submitted: dict[str, UUID] = {}
        for key in keys.values():
            api = _client(base_url, key, verify)
            for _ in range(args.jobs_per_tenant):
                tag = uuid4().hex
                response = api.post(
                    "/api/v1/jobs",
                    json={
                        "workflow": {"name": "demo_extraction", "version": "1.0.0"},
                        "execution": {"timeout_seconds": 120},
                        "requirements": {},
                        "input": {"url": f"{target}/index.html?tag={tag}"},
                        "retry_policy": {"max_attempts": 1},
                    },
                )
                response.raise_for_status()
                submitted[tag] = UUID(response.json()["id"])

        slots = sum(count for _, count, _, _ in TENANTS)
        _until(
            lambda: sum(counts.by_tag.values()) >= slots,
            "every worker slot to hold a job",
            120,
        )
        reconnect: dict[str, float | None] = {}
        booted: float | None = None
        if fault == "rabbitmq":
            _run("docker", "stop", broker, env=env)
            if _broker_answers(broker_url):
                raise SystemExit("the broker still answers after docker stop")
            down = _now(reader)
            print(f"RabbitMQ stopped; waiting {outage:.0f} s")
            time.sleep(outage)
            begun = time.monotonic()
            _run("docker", "start", broker, env=env)
            _until(lambda: _broker_answers(broker_url), "RabbitMQ to be back", 120)
            back = _now(reader)
            booted = time.monotonic() - begun
        else:
            processes["api"].kill()
            processes["api"].wait(10)
            # On Windows the .venv python is a launcher: the server must be gone too.
            _until(lambda: not _answers(probe), "the killed API to stop answering", 30)
            down = _now(reader)
            print(f"API killed; waiting {outage:.0f} s")
            time.sleep(outage)
            start("api", *api_command, cwd=ROOT)
            _until(lambda: _answers(probe), "the API to be back", 120)
            back = _now(reader)
            reconnect = dict.fromkeys(_heartbeats(reader))
        print("back; waiting for every job to end")

        def finished() -> bool:
            for name, beat in _heartbeats(reader).items() if reconnect else ():
                if reconnect[name] is None and beat is not None and beat > down:
                    reconnect[name] = max(0.0, (beat - back).total_seconds())
            return _unfinished(reader) == 0 and None not in reconnect.values()

        deadline = time.monotonic() + FINISH_SECONDS
        while not finished() and time.monotonic() < deadline:
            time.sleep(0.25)  # what has not ended by then fails the checks below

        jobs, attempts, times, tenant_limits, pool_limits, worker_limits, now = (
            load_rows(reader)
        )
        hits = {job: counts.by_tag.get(tag, 0) for tag, job in submitted.items()}
        checks: list[Check] = [
            check_exactly_once(
                jobs,
                attempts,
                hits,
                expected_jobs=len(submitted),
                allow_other_attempts=True,
                unknown_hits=[t for t in counts.by_tag if t not in submitted],
            ),
            check_no_run_lost(attempts),
            check_limits(
                attempts,
                tenant_limits=tenant_limits,
                pool_limits=pool_limits,
                worker_limits=worker_limits,
                now=now,
            ),
            check_fault_hit([(t.started, t.finished) for t in times], down=down),
            check_containers(
                {name: _container_state(name) for name in worker_containers}
            ),
        ]
        timings = {
            "outage_s": (back - down).total_seconds(),
            **recovery(times, back),
            **timing_summary(times),
        }
        if fault == "rabbitmq":
            timings["broker_start_to_ready_s"] = booted
        else:
            checks.append(check_reconnected(reconnect))
            known = [s for s in reconnect.values() if s is not None]
            timings["last_worker_back_s"] = max(known) if known else None
        header = {
            "mode": f"fault run: {fault} "
            + ("stopped and started" if fault == "rabbitmq" else "killed and started"),
            "started (UTC)": started_at,
            "hardware": hardware(),
            **software(ROOT, image=args.image),
            "workload": f"{args.jobs_per_tenant} jobs x {len(TENANTS)} tenants "
            f"submitted at once, page hold {args.hold_seconds}s, {slots} one-slot "
            f"workers, planned outage {outage:.0f}s",
            "method": "database clock; recovery counts from the first answer of the "
            "restarted service; one machine runs everything",
        }
        print(
            render(header=header, checks=checks, timings=timings, locust=None, busy={})
        )
        if args.report_file is not None:
            write_report(
                Path(f"{args.report_file}-{fault}"), header=header, checks=checks,
                timings=timings, locust=None, busy={},
            )  # fmt: skip
        passed = all(c.passed for c in checks)
    finally:
        if not passed:
            for log_name in ("api", "scheduler", "publisher"):
                with contextlib.suppress(OSError):
                    tail = (folder / f"{log_name}.log").read_text(
                        encoding="utf-8", errors="replace"
                    )
                    print(
                        f"--- {log_name}.log (last 40 lines)\n"
                        + "\n".join(tail.splitlines()[-40:])
                    )
        _remove(containers, processes, site, reader, admin, database, folder)
    return passed


def _remove(
    containers: list[str],
    processes: dict[str, subprocess.Popen[bytes]],
    site: ThreadingHTTPServer | None,
    reader: Engine,
    admin: Engine,
    database: str,
    folder: Path,
) -> None:
    """Each step on its own, so that one failure does not leave the rest behind."""

    def container(name: str) -> None:
        done = subprocess.run(
            ["docker", "rm", "-f", "-v", name],
            capture_output=True,
            text=True,
            check=False,
        )
        if done.returncode != 0 and "No such container" not in done.stderr:
            raise RuntimeError(done.stderr.strip())

    def process(found: subprocess.Popen[bytes]) -> None:
        found.terminate()
        found.wait(10)

    def drop() -> None:
        with admin.connect() as connection:
            connection.exec_driver_sql(
                f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)'
            )

    steps: list[tuple[str, Any]] = [
        (f"container {name}", partial(container, name)) for name in containers
    ]
    steps += [(f"process {n}", partial(process, p)) for n, p in processes.items()]
    if site is not None:
        steps.append(("demo page", site.shutdown))
    steps += [
        ("database connections", reader.dispose),
        (f"database {database}", drop),
        ("admin connection", admin.dispose),
        (f"folder {folder}", partial(shutil.rmtree, folder)),
    ]
    for what, step in steps:
        try:
            step()
        except Exception as error:  # noqa: BLE001  (named, and the other steps still run)
            print(f"LEFT BEHIND, remove by hand: {what} ({error!r})")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--fault", choices=(*FAULTS, "all"), default="all")
    parser.add_argument("--image", default="browserfleet-worker", help="worker image")
    parser.add_argument("--jobs-per-tenant", type=int, default=15)
    parser.add_argument(
        "--hold-seconds", type=float, default=5.0, help="time the page holds a job"
    )
    parser.add_argument(
        "--outage-seconds",
        type=float,
        help="default 90 for rabbitmq (above the 60 s job lease) and 30 for api",
    )
    parser.add_argument("--port", type=int, default=8448)
    parser.add_argument("--rabbit-port", type=int, default=5682)
    parser.add_argument(
        "--report-file", type=Path, help="save each as PATH-<fault>.txt and .json"
    )
    args = parser.parse_args()
    failed: list[str] = []
    for fault in FAULTS if args.fault == "all" else (args.fault,):
        try:
            if not run_fault(fault, args):
                failed.append(fault)
        except (Exception, SystemExit) as error:  # noqa: BLE001  (the other runs)
            print(f"fault run {fault} did not finish: {error}")
            failed.append(fault)
    if failed:
        print(f"FAILED: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
