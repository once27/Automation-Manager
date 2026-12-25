# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""The three real processes and one job, with a collector and with a dead one."""

import hashlib
import json
import socket
import time
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx2
from broker_support import broker_settings  # noqa: F401  (fixture)
from browserfleet_api.broker.config import PREFIX_ENV, URL_ENV, BrokerSettings
from browserfleet_api.db.models import ApiKey
from browserfleet_api.tracing import ENDPOINT_ENV, SPAN_FIELDS, TOKEN_FILE_ENV
from browserfleet_api.workers.provisioning import create_worker
from log_support import KEY, SECRET
from scheduling_support import (
    make_tenant,
    make_workflow,
    migrated_engine,  # noqa: F401  (fixture)
)
from sqlalchemy import Engine
from sqlalchemy.orm import Session
from test_phase9_log_correlation import Tenant, Worker
from test_phase9_log_processes import (
    Running,
    _free_port,  # pyright: ignore[reportPrivateUsage]
    _run,  # pyright: ignore[reportPrivateUsage]
    _schema_url,  # pyright: ignore[reportPrivateUsage]
    _wait,  # pyright: ignore[reportPrivateUsage]
)
from trace_support import (
    Collector,
    attributes_of,
    collector,  # noqa: F401  (fixture)
)
from websockets.sync.client import connect
from websockets.sync.connection import Connection


class _Socket:
    def __init__(self, connection: Connection) -> None:
        self._connection = connection

    def send_text(self, text: str) -> None:
        self._connection.send(text)

    def receive_json(self) -> Any:
        return json.loads(self._connection.recv(30))


def _prepare(engine: Engine) -> Tenant:
    with Session(engine) as session, session.begin():
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        worker, credential = create_worker(
            session,
            tenant_id=tenant.id,
            worker_name="linux-01",
            platform="linux",
            environment="docker",
            hostname=None,
            max_concurrency=1,
        )
        session.add(
            ApiKey(
                tenant_id=tenant.id,
                name="client",
                key_prefix=KEY[:16],
                secret_hash=hashlib.sha256(KEY.encode()).hexdigest(),
                scopes=["job:read", "job:write"],
            )
        )
        return Tenant(
            id=tenant.id,
            auth={"Authorization": f"Bearer {KEY}"},
            workflow_id=workflow.id,
            worker_id=worker.id,
            worker_auth={"Authorization": f"Worker {credential}"},
        )


def _env(engine: Engine, settings: BrokerSettings, endpoint: str) -> dict[str, str]:
    return {
        "BROWSERFLEET_DATABASE_URL": _schema_url(engine),
        URL_ENV: settings.url,
        PREFIX_ENV: settings.names.dispatch.removesuffix(".dispatch"),
        "BROWSERFLEET_SCHEDULER_POLL_SECONDS": "0.2",
        "BROWSERFLEET_LOG_FORMAT": "",
        ENDPOINT_ENV: endpoint,
    }


class _Stops:
    """How long each process took to stop."""

    def __init__(self) -> None:
        self.seconds: dict[str, float] = {}

    @contextmanager
    def run(
        self, service: str, env: dict[str, str], folder: Path, port: int = 0
    ) -> Generator[Running]:
        asked = 0.0
        with _run(service, env, folder, port) as running:
            try:
                yield running
            finally:
                asked = time.monotonic()
        self.seconds[service] = time.monotonic() - asked


def _submit(client: httpx2.Client) -> UUID:
    reply = client.post(
        f"/api/v1/jobs?token={SECRET}",
        json={
            "workflow": {"name": "demo_extraction", "version": "1.0.0"},
            "execution": {},
            "requirements": {},
            "input": {"password": SECRET},
            "retry_policy": {},
        },
    )
    assert reply.status_code == 202, reply.text
    return UUID(reply.json()["id"])


def _do_one_job(client: httpx2.Client, port: int, tenant: Tenant) -> tuple[UUID, UUID]:
    """Returns the job and its dispatch."""
    job_id = _submit(client)
    with connect(
        f"ws://127.0.0.1:{port}/api/v1/workers/connect",
        additional_headers=tenant.worker_auth,
    ) as connection:
        worker = Worker(_Socket(connection), tenant)
        worker.register("job.context")
        run = worker.accept()
        assert run["job_id"] == str(job_id)
        assert worker.dispatch["tenant_id"] == str(tenant.id)
        if worker.dispatch.get("trace_id") == job_id.hex:
            worker.steps(run, ("browser_launch", 0, 1, True), (SECRET, 1, 1, False))
        now = datetime.now(UTC).isoformat()
        worker.send("job.started", {**run, "started_at": now})
        worker.send(
            "job.failed",
            {
                **run,
                "started_at": now,
                "finished_at": now,
                "error_code": "zqsecret_code",
                "error_message": SECRET,
            },
        )
        worker.next("job.report.ack")
    return job_id, UUID(run["dispatch_id"])


def test_one_job_gives_one_trace_across_the_processes(
    migrated_engine: Engine,
    broker_settings: BrokerSettings,
    collector: Collector,
    tmp_path: Path,
) -> None:
    tenant = _prepare(migrated_engine)
    token = tmp_path / "token"
    token.write_text("collector-token")
    env = _env(migrated_engine, broker_settings, collector.url)
    env[TOKEN_FILE_ENV] = str(token)
    port = _free_port()
    with (
        _run("api", env, tmp_path, port) as api,
        _run("publisher", env, tmp_path) as publisher,
        _run("scheduler", env, tmp_path) as scheduler,
        httpx2.Client(
            base_url=f"http://127.0.0.1:{port}", headers=tenant.auth, timeout=20
        ) as client,
    ):
        _wait(lambda: "Uvicorn running on" in api.text, "the API", api)
        job_id, dispatch_id = _do_one_job(client, port, tenant)
    # Whatever was still waiting is sent when a process stops.
    sent = collector.spans()
    assert sorted((service, span.name) for service, span in sent) == [
        ("api", "job.attempt"),
        ("api", "job.deliver"),
        ("api", "job.submit"),
        ("api", "worker.browser_launch"),
        ("api", "worker.other"),
        ("publisher", "job.publish"),
        ("scheduler", "job.place"),
    ]
    spans = {span.name: span for _, span in sent}
    assert {span.trace_id for span in spans.values()} == {job_id.bytes}
    root, run = job_id.bytes[8:], dispatch_id.bytes[8:]
    assert {name: span.parent_span_id for name, span in spans.items()} == {
        "job.submit": b"",
        "job.place": root,
        "job.attempt": root,
        "job.publish": run,
        "job.deliver": run,
        "worker.browser_launch": run,
        "worker.other": run,
    }
    assert spans["job.submit"].span_id == root
    assert spans["job.attempt"].span_id == run
    assert attributes_of(spans["job.attempt"])["error_code"] == "unknown"
    for span in spans.values():
        assert set(attributes_of(span)) <= set(SPAN_FIELDS)
        assert not span.events and not span.status.message

    raw = collector.raw
    for secret in (
        SECRET,
        KEY,
        tenant.worker_auth["Authorization"].removeprefix("Worker "),
        "demo_extraction",
        "SELECT",
        "http",
        "postgresql",
    ):
        assert secret.encode() not in raw, secret
    assert {headers["authorization"] for _, headers, _ in collector.requests} == {
        "Bearer collector-token"
    }
    for service in (api, publisher, scheduler):
        about = [x for x in service.lines() if x.get("job_id") == str(job_id)]
        assert about and {line["trace_id"] for line in about} == {job_id.hex}
        assert "collector-token" not in service.text
        assert collector.url not in service.text
    for service in (publisher, scheduler):
        assert service.process.returncode == 0


def test_a_dead_collector_does_not_hold_up_a_job_or_a_stop(
    migrated_engine: Engine, broker_settings: BrokerSettings, tmp_path: Path
) -> None:
    """It accepts connections and never answers, the slowest way to be down."""
    tenant = _prepare(migrated_engine)
    port = _free_port()
    stops = _Stops()
    with socket.socket() as dead:
        dead.bind(("127.0.0.1", 0))
        dead.listen()
        endpoint = f"http://127.0.0.1:{dead.getsockname()[1]}/{uuid4().hex}"
        env = _env(migrated_engine, broker_settings, endpoint)
        with (
            stops.run("api", env, tmp_path, port) as api,
            stops.run("publisher", env, tmp_path) as publisher,
            stops.run("scheduler", env, tmp_path) as scheduler,
            httpx2.Client(
                base_url=f"http://127.0.0.1:{port}", headers=tenant.auth, timeout=20
            ) as client,
        ):
            _wait(lambda: "Uvicorn running on" in api.text, "the API", api)
            job_id, _ = _do_one_job(client, port, tenant)
            detail = client.get(f"/api/v1/jobs/{job_id}")
            assert detail.json()["status"] == "FAILED"  # as the worker reported
            started = time.monotonic()
            for _ in range(20):
                _submit(client)
            assert time.monotonic() - started < 10
            told = "the trace collector cannot be reached"
            _wait(lambda: told in api.text, "the outage in the log", api)
    # Docker kills a container after 10 seconds.
    assert max(stops.seconds.values()) < 8, stops.seconds
    for service in (publisher, scheduler):
        assert service.process.returncode == 0, service.text
    for service in (api, publisher, scheduler):
        found = [line for line in service.lines() if told in line["message"]]
        assert len(found) <= 1
        assert not [line for line in service.lines() if line["level"] == "ERROR"]
        assert endpoint not in service.text and "urllib3" not in service.text


def test_a_bad_trace_setting_stops_the_process(tmp_path: Path) -> None:
    env = {
        ENDPOINT_ENV: f"http://{SECRET}.example/v1/traces",
        URL_ENV: "amqp://u:p@127.0.0.1:1/",
        "BROWSERFLEET_DATABASE_URL": "postgresql+psycopg://u:p@127.0.0.1:1/d",
        "BROWSERFLEET_LOG_FORMAT": "",
    }
    for service in ("api", "publisher", "scheduler"):
        with _run(service, env, tmp_path, _free_port()) as run:
            run.process.wait(60)
        assert run.process.returncode == (3 if service == "api" else 2)
        assert f"{ENDPOINT_ENV} uses http:// to a host" in run.text
        assert SECRET not in run.text
