"""API to worker to real Chromium and back, against a local demo page."""

import asyncio
import hashlib
import io
import json
import logging
import os
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime
from functools import partial
from http.server import (
    BaseHTTPRequestHandler,
    SimpleHTTPRequestHandler,
    ThreadingHTTPServer,
)
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx2
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from broker_support import PublisherThread, delete_topology, rabbitmq_test_url
from browserfleet_api import main as api_main
from browserfleet_api.broker.config import PREFIX_ENV, URL_ENV, load_broker_settings
from browserfleet_api.broker.messages import classify
from browserfleet_api.broker.transport import AioPikaPublisher
from browserfleet_api.db.models import ApiKey, OutboxEvent, Tenant
from browserfleet_api.db.session import create_engine as create_api_engine
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.main import app
from browserfleet_api.scheduler import main as scheduler_main
from browserfleet_api.workers import router as worker_routes
from browserfleet_api.workers import service as worker_service
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import (
    ConnectionRejectedError,
    WorkerClient,
    WorkerTransport,
    connect_websocket,
)
from browserfleet_worker.config import WorkerCapabilities, WorkerConfig, WorkerResources
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.job_secrets import REDACTED, SECRETS_DIR_ENV, JobSecrets
from browserfleet_worker.workflows.registry import WorkflowRegistry
from playwright.async_api import Browser, BrowserContext, Page, Route
from playwright.sync_api import sync_playwright
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

REPOSITORY_ROOT = Path(__file__).parents[3]
DEMO_SITE = REPOSITORY_ROOT / "workers/agent/tests/fixtures/demo_site"
ALEMBIC_INI = REPOSITORY_ROOT / "apps/api/alembic.ini"
API_KEY = "bf_test_end_to_end_key_000001"
PROMPT_SECONDS = 8  # inside Docker's 10 second stop timeout


class _RecordingEnvironment(DockerLinuxEnvironment):
    """The real adapter, remembering what it opened and what was closed."""

    def __init__(self) -> None:
        super().__init__()
        self.browsers: list[Browser] = []
        self.contexts = 0
        self.contexts_closed = 0

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Browser:
        browser = await super().launch_browser(
            browser_name, headless, extra_args, traces_dir
        )
        self.browsers.append(browser)
        return browser

    async def create_context(
        self, browser: Any, options: dict[str, Any] | None = None
    ) -> BrowserContext:
        context = await super().create_context(browser, options)
        self.contexts += 1
        context.on("close", self._closed)
        return context

    def _closed(self, _: BrowserContext) -> None:
        self.contexts_closed += 1

    def assert_everything_closed(self) -> None:
        assert self.contexts >= 1
        assert self.contexts_closed == self.contexts
        assert [browser.is_connected() for browser in self.browsers] == [False] * len(
            self.browsers
        )


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def do_GET(self) -> None:
        if self.path == "/never-loads":
            time.sleep(10)  # longer than the job timeout that visits it
            return
        if self.path == "/slow":
            time.sleep(3)  # long enough to act while the job is running
            self.path = "/index.html"
        super().do_GET()


def _wait_for(condition: Any, what: str) -> None:
    deadline = time.monotonic() + 60
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(f"timed out waiting for {what}")
        time.sleep(0.1)


@pytest.fixture(scope="module")
def chromium() -> None:
    with sync_playwright() as playwright:
        installed = Path(playwright.chromium.executable_path).exists()
    if installed:
        return
    if os.environ.get("CI"):
        pytest.fail("Chromium must be installed in CI before the tests run")
    pytest.skip("run `pnpm run browsers:install` to run the end-to-end test")


@pytest.fixture
def database_url() -> Iterator[str]:
    """A migrated temporary schema, addressed by URL so the real app can use it."""
    base = os.environ.get("BROWSERFLEET_TEST_DATABASE_URL")
    if base is None:
        pytest.skip(
            "set BROWSERFLEET_TEST_DATABASE_URL to run PostgreSQL integration tests"
        )
    admin = create_engine(base)
    schema = f"test_{uuid4().hex}"
    with admin.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    url = (
        make_url(base)
        .update_query_dict({"options": f"-csearch_path={schema}"})
        .render_as_string(hide_password=False)
    )
    engine = create_engine(url)
    try:
        config = Config(str(ALEMBIC_INI))
        config.attributes["version_table_schema"] = schema
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            connection.commit()
        with Session(engine) as session:
            tenant = Tenant(name="E2E", slug=f"e2e-{uuid4().hex}")
            session.add(tenant)
            session.flush()
            session.add(
                ApiKey(
                    tenant_id=tenant.id,
                    name="e2e",
                    key_prefix=API_KEY[:16],
                    secret_hash=hashlib.sha256(API_KEY.encode()).hexdigest(),
                    scopes=[
                        "workflow:write",
                        "job:read",
                        "job:write",
                        "worker:read",
                        "worker:write",
                        "worker:provision",
                    ],
                )
            )
            session.commit()
        yield url
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()


@pytest.fixture
def api(database_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[httpx2.Client]:
    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", database_url)
    storage = os.environ.get("BROWSERFLEET_TEST_ARTIFACT_ENDPOINT")
    if storage:
        monkeypatch.setenv("BROWSERFLEET_ARTIFACT_ENDPOINT", storage)
        monkeypatch.setenv("BROWSERFLEET_ARTIFACT_BUCKET", "browserfleet-test")
        for name in ("ACCESS_KEY", "SECRET_KEY"):
            monkeypatch.setenv(
                f"BROWSERFLEET_ARTIFACT_{name}",
                os.environ[f"BROWSERFLEET_TEST_ARTIFACT_{name}"],
            )
    # The API refuses to start without a broker, and a dispatch is delivered only
    # while a publisher runs: both are the real thing, against the real RabbitMQ.
    broker_url = rabbitmq_test_url()
    if broker_url is None:
        pytest.skip("set BROWSERFLEET_TEST_RABBITMQ_URL to run the end-to-end test")
    settings = load_broker_settings(
        {URL_ENV: broker_url, PREFIX_ENV: f"bftest{uuid4().hex[:12]}"}
    )
    monkeypatch.setenv(URL_ENV, settings.url)
    monkeypatch.setenv(PREFIX_ENV, settings.names.dispatch.removesuffix(".dispatch"))
    publisher = PublisherThread(database_url, settings)
    publisher.start()
    # The scheduler places queued jobs, as its own process does (ADR-0008).
    scheduler_engine = create_api_engine(database_url)
    stop_scheduler = threading.Event()
    scheduler = threading.Thread(
        target=scheduler_main.run,
        args=(create_session_factory(scheduler_engine), stop_scheduler),
        kwargs={"interval": 0.05},
        daemon=True,
    )
    scheduler.start()
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        _wait_for(lambda: server.started, "the API to start")
        port = server.servers[0].sockets[0].getsockname()[1]
        with httpx2.Client(
            base_url=f"http://127.0.0.1:{port}",
            headers={"Authorization": f"Bearer {API_KEY}"},
        ) as client:
            yield client
    finally:
        server.should_exit = True
        thread.join(10)
        stop_scheduler.set()
        scheduler.join(10)
        scheduler_engine.dispose()
        publisher.stop()
        asyncio.run(delete_topology(settings))


@pytest.fixture
def demo_url() -> Iterator[str]:
    site = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(_QuietHandler, directory=str(DEMO_SITE))
    )
    threading.Thread(target=site.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{site.server_address[1]}/index.html"
    site.shutdown()
    site.server_close()


@pytest.fixture
def environment() -> _RecordingEnvironment:
    return _RecordingEnvironment()


class _Recorded:
    def __init__(self, inner: WorkerTransport, frames: list[str]) -> None:
        self._inner = inner
        self._frames = frames

    async def send(self, data: str) -> None:
        self._frames.append(data)
        await self._inner.send(data)

    async def recv(self) -> str:
        data = await self._inner.recv()
        self._frames.append(data)
        return data

    async def close(self) -> None:
        await self._inner.close()


class _Link:
    """The shipped connector, with a way for the test to cut the connection. It keeps
    every frame that goes either way."""

    def __init__(self) -> None:
        self.frames: list[str] = []
        self.connections: list[WorkerTransport] = []
        self.may_reconnect = threading.Event()
        self.may_reconnect.set()

    async def connect(self, config: WorkerConfig) -> WorkerTransport:
        while not self.may_reconnect.is_set():
            await asyncio.sleep(0.05)
        connection = _Recorded(await connect_websocket(config), self.frames)
        self.connections.append(connection)
        return connection


@dataclass
class _Worker:
    id: UUID
    shut_down: Callable[[], None]
    cut_connection: Callable[[], None]
    allow_reconnect: Callable[[], None]
    connections: Callable[[], int]


@pytest.fixture
def max_concurrency() -> int:
    return 1


@pytest.fixture
def worker_process(
    api: httpx2.Client,
    chromium: None,
    environment: _RecordingEnvironment,
    max_concurrency: int,
) -> Iterator[_Worker]:
    """Run the shipped client, connector and Chromium adapter in a thread."""
    with _running_worker(api, environment, max_concurrency) as worker:
        yield worker


@contextmanager
def _running_worker(
    api: httpx2.Client,
    environment: _RecordingEnvironment,
    max_concurrency: int = 1,
    name: str = "e2e-worker",
    registry: WorkflowRegistry | None = None,
    link: _Link | None = None,
) -> Generator[_Worker]:
    registered = api.post(
        "/api/v1/workers/register",
        json={
            "worker_name": name,
            "platform": "linux",
            "environment": "docker",
            "max_concurrency": max_concurrency,
        },
    ).json()
    worker_id = UUID(registered["worker"]["id"])
    config = WorkerConfig(
        endpoint="wss://fleet.local/api/v1/workers/connect",
        credential=SecretStr(registered["credential"]),
        worker_id=worker_id,
        worker_name=name,
        platform="linux",
        environment="docker",
        worker_version="0.1.0",
        capabilities=WorkerCapabilities(
            browsers=["chromium"],
            execution_modes=["headless"],
            session_modes=["ephemeral"],
            max_concurrency=max_concurrency,
        ),
        resources=WorkerResources(cpu_cores=2, memory_mb=2048),
        # TLS is terminated outside the process, so the test dials plain ws.
    ).model_copy(
        update={
            "endpoint": f"ws://127.0.0.1:{api.base_url.port}/api/v1/workers/connect"
        }
    )
    loop = asyncio.new_event_loop()
    link = link or _Link()
    client = WorkerClient(
        config,
        connector=link.connect,
        execution_manager=ExecutionManager(environment, registry),
    )

    async def run() -> None:
        try:
            await client.run()
        finally:
            await environment.stop()

    task = loop.create_task(run())

    def shut_down() -> None:
        """What the command line does on SIGTERM, then wait for the client to end."""
        loop.call_soon_threadsafe(client.request_shutdown)
        thread.join(PROMPT_SECONDS)
        assert not thread.is_alive(), "the worker did not stop in time"
        assert task.exception() is None

    def cut_connection() -> None:
        link.may_reconnect.clear()
        closing = link.connections[-1].close()
        asyncio.run_coroutine_threadsafe(closing, loop).result(10)

    def serve() -> None:
        # A disabled worker's reconnect is refused, which ends it.
        with suppress(asyncio.CancelledError, ConnectionRejectedError):
            loop.run_until_complete(task)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    _wait_for(
        lambda: api.get(f"/api/v1/workers/{worker_id}").json()["status"] == "ONLINE",
        "the worker to come online",
    )
    yield _Worker(
        worker_id,
        shut_down,
        cut_connection,
        link.may_reconnect.set,
        lambda: len(link.connections),
    )
    if thread.is_alive():
        loop.call_soon_threadsafe(task.cancel)
    thread.join(20)
    loop.close()


@pytest.fixture
def worker(worker_process: _Worker) -> UUID:
    return worker_process.id


def _submit_job(
    api: httpx2.Client,
    workflow: str,
    url: str,
    *,
    timeout_seconds: int = 60,
    extra_input: dict[str, str] | None = None,
    artifacts: dict[str, str] | None = None,
) -> dict[str, Any]:
    api.post(
        "/api/v1/workflows",
        json={
            "name": workflow,
            "version": "1.0.0",
            "package_ref": f"local/{workflow}",
            "entrypoint": "run",
            "checksum": f"sha256:{workflow}",
        },
    )
    job = api.post(
        "/api/v1/jobs",
        json={
            "workflow": {"name": workflow, "version": "1.0.0"},
            "execution": {
                "browser": "chromium",
                "mode": "headless",
                "timeout_seconds": timeout_seconds,
            },
            "requirements": {},
            "input": {"url": url, **(extra_input or {})},
            "retry_policy": {"max_attempts": 1},
            "artifacts": artifacts or {},
        },
    ).json()
    return job


def _run_job(
    api: httpx2.Client,
    workflow: str,
    url: str,
    *,
    timeout_seconds: int = 60,
    extra_input: dict[str, str] | None = None,
) -> tuple[dict[str, Any], Any]:
    job = _submit_job(
        api, workflow, url, timeout_seconds=timeout_seconds, extra_input=extra_input
    )
    _wait_for(
        lambda: (
            api.get(f"/api/v1/jobs/{job['id']}").json()["status"]
            in ("SUCCEEDED", "FAILED", "TIMED_OUT")
        ),
        "the job to finish",
    )
    attempt = api.get(f"/api/v1/jobs/{job['id']}/attempts").json()["items"][-1]
    return api.get(f"/api/v1/jobs/{job['id']}").json(), attempt


def test_job_runs_in_chromium_and_reports_its_result(
    api: httpx2.Client,
    worker: UUID,
    environment: _RecordingEnvironment,
    demo_url: str,
) -> None:
    job, attempt = _run_job(api, "demo_extraction", demo_url)

    assert job["status"] == "SUCCEEDED", attempt
    assert job["result"]["title"] == "BrowserFleet demo invoices"
    assert job["result"]["items_count"] == 3
    assert attempt["worker_id"] == str(worker)
    environment.assert_everything_closed()
    events = api.get(f"/api/v1/jobs/{job['id']}/events").json()["items"]
    assert [event["event_type"] for event in events] == [
        "job.queued",
        "job.dispatched",
        "job.accepted",
        "job.started",
        "job.progress",
        "job.progress",
        "job.completed",
    ]


def test_failing_job_reports_why(api: httpx2.Client, worker: UUID) -> None:
    del worker
    job, attempt = _run_job(api, "demo_extraction", "http://127.0.0.1:1/unreachable")

    assert job["status"] == "FAILED"
    assert attempt["error_code"] == "WORKFLOW_ERROR"
    assert attempt["error_message"]


def test_a_workflow_no_worker_approves_is_never_sent(
    api: httpx2.Client, worker: UUID
) -> None:
    """The scheduler only places a job on a worker that advertises its workflow; the
    worker still refuses what it has not approved (covered by its own tests)."""
    del worker
    job = _submit_job(api, "not_approved", "http://127.0.0.1:1/unused")
    job_path = f"/api/v1/jobs/{job['id']}"

    _wait_for(
        lambda: (
            api.get(job_path).json()["scheduling_reason"] == "WORKFLOW_NOT_ADVERTISED"
        ),
        "the scheduler to say why the job waits",
    )

    detail = api.get(job_path).json()
    assert detail["status"] == "QUEUED"
    assert api.get(f"{job_path}/attempts").json()["items"] == []


def test_job_past_its_deadline_times_out_and_closes_the_browser(
    api: httpx2.Client,
    worker: UUID,
    environment: _RecordingEnvironment,
    demo_url: str,
) -> None:
    del worker
    url = demo_url.replace("index.html", "never-loads")

    job, attempt = _run_job(api, "demo_extraction", url, timeout_seconds=3)

    assert job["status"] == "TIMED_OUT", attempt
    assert attempt["error_code"] == "JOB_TIMEOUT"
    assert "3 seconds" in attempt["error_message"]
    environment.assert_everything_closed()


def test_shutting_the_worker_down_fails_its_running_job(
    api: httpx2.Client,
    worker_process: _Worker,
    environment: _RecordingEnvironment,
    demo_url: str,
) -> None:
    url = demo_url.replace("index.html", "never-loads")
    job = _submit_job(api, "demo_extraction", url)
    job_path = f"/api/v1/jobs/{job['id']}"
    _wait_for(
        lambda: (
            api.get(job_path).json()["status"] == "RUNNING"
            and environment.contexts == 1
        ),
        "the job to be running",
    )

    worker_process.shut_down()

    _wait_for(lambda: api.get(job_path).json()["status"] != "RUNNING", "the job to end")
    assert api.get(job_path).json()["status"] == "FAILED"
    attempt = api.get(f"{job_path}/attempts").json()["items"][-1]
    assert attempt["error_code"] == "WORKER_SHUTDOWN"
    environment.assert_everything_closed()
    # Not DRAINING, which would outlive a restart of the worker.
    worker_path = f"/api/v1/workers/{worker_process.id}"
    _wait_for(
        lambda: api.get(worker_path).json()["status"] == "OFFLINE",
        "the worker to go offline",
    )


def _request_cancel(api: httpx2.Client, job_path: str) -> dict[str, Any]:
    response = api.post(
        f"{job_path}/cancel", headers={"If-Match": api.get(job_path).headers["etag"]}
    )
    assert response.status_code == 202, response.text
    return response.json()


@pytest.mark.parametrize("max_concurrency", [2])
def test_cancel_stops_a_running_job_end_to_end(
    api: httpx2.Client,
    worker: UUID,
    environment: _RecordingEnvironment,
    demo_url: str,
) -> None:
    """Through RabbitMQ to the shipped worker; the job beside it is left alone."""
    del worker
    other = _submit_job(api, "demo_extraction", demo_url.replace("index.html", "slow"))
    job = _submit_job(
        api, "demo_extraction", demo_url.replace("index.html", "never-loads")
    )
    job_path, other_path = (f"/api/v1/jobs/{item['id']}" for item in (job, other))

    def timeline() -> list[str]:
        items = api.get(f"{job_path}/events").json()["items"]
        return [event["event_type"] for event in items]

    # The second progress report is sent just before the workflow begins.
    _wait_for(
        lambda: timeline().count("job.progress") == 2 and environment.contexts == 2,
        "both jobs to be running",
    )

    requested = time.monotonic()
    assert _request_cancel(api, job_path)["status"] == "CANCEL_REQUESTED"
    _wait_for(
        lambda: api.get(job_path).json()["status"] == "CANCELLED", "the job to stop"
    )

    # The page takes 10 seconds and the next heartbeat comes after 15.
    assert time.monotonic() - requested < 5
    [attempt] = api.get(f"{job_path}/attempts").json()["items"]
    assert (attempt["status"], attempt["error_code"]) == (
        "CANCELLED",
        "CANCELLED_DURING_RUN",
    )
    assert attempt["outcome_unknown"] is True
    assert timeline()[-2:] == ["job.cancel_requested", "job.cancelled"]
    _wait_for(
        lambda: api.get(other_path).json()["status"] == "SUCCEEDED",
        "the other job to finish",
    )
    environment.assert_everything_closed()


def test_result_survives_a_lost_connection(
    api: httpx2.Client,
    worker_process: _Worker,
    environment: _RecordingEnvironment,
    demo_url: str,
) -> None:
    job = _submit_job(api, "demo_extraction", demo_url.replace("index.html", "slow"))
    job_path = f"/api/v1/jobs/{job['id']}"
    worker_path = f"/api/v1/workers/{worker_process.id}"
    _wait_for(
        lambda: (
            api.get(job_path).json()["status"] == "RUNNING"
            and environment.contexts == 1
        ),
        "the job to be running",
    )

    worker_process.cut_connection()
    _wait_for(
        lambda: api.get(worker_path).json()["status"] == "OFFLINE",
        "the API to notice",
    )
    # The job finishes with no connection to report it on.
    _wait_for(lambda: environment.contexts_closed == 1, "the job to finish")
    assert api.get(job_path).json()["status"] == "RUNNING"
    worker_process.allow_reconnect()

    _wait_for(
        lambda: api.get(job_path).json()["status"] == "SUCCEEDED",
        "the held result to arrive",
    )
    assert api.get(job_path).json()["result"]["items_count"] == 3
    [attempt] = api.get(f"{job_path}/attempts").json()["items"]
    assert attempt["status"] == "SUCCEEDED"


@pytest.mark.parametrize("max_concurrency", [2])
def test_one_worker_runs_two_browsers_at_once(
    api: httpx2.Client,
    worker: UUID,
    environment: _RecordingEnvironment,
    demo_url: str,
) -> None:
    del worker
    url = demo_url.replace("index.html", "slow")
    jobs = [_submit_job(api, "demo_extraction", url) for _ in range(2)]

    _wait_for(
        lambda: (
            [api.get(f"/api/v1/jobs/{job['id']}").json()["status"] for job in jobs]
            == ["RUNNING", "RUNNING"]
            and environment.contexts == 2
        ),
        "both jobs to be running",
    )
    assert environment.contexts_closed == 0
    _wait_for(
        lambda: (
            [api.get(f"/api/v1/jobs/{job['id']}").json()["status"] for job in jobs]
            == ["SUCCEEDED", "SUCCEEDED"]
        ),
        "both jobs to succeed",
    )
    environment.assert_everything_closed()


def test_failed_job_keeps_a_screenshot_the_tenant_can_download(
    api: httpx2.Client,
    worker: UUID,
    environment: _RecordingEnvironment,
    demo_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del worker
    if not os.environ.get("BROWSERFLEET_TEST_ARTIFACT_ENDPOINT"):
        pytest.skip("set BROWSERFLEET_TEST_ARTIFACT_ENDPOINT to run the MinIO test")
    declared: list[dict[UUID, str | None]] = []
    record = worker_routes.record_uploaded_screenshot

    def recording(*args: Any, checksums: dict[UUID, str | None], **kwargs: Any) -> None:
        declared.append(checksums)
        record(*args, checksums=checksums, **kwargs)

    monkeypatch.setattr(worker_routes, "record_uploaded_screenshot", recording)

    job, attempt = _run_job(
        api, "demo_extraction", demo_url, extra_input={"extract_selector": "div["}
    )

    assert job["status"] == "FAILED", attempt
    environment.assert_everything_closed()
    artifacts = f"/api/v1/jobs/{job['id']}/artifacts"

    def screenshots() -> list[dict[str, Any]]:
        items = api.get(artifacts).json()["items"]
        return [item for item in items if item["artifact_type"] == "screenshot"]

    # Recorded after the job finishes, once the upload has been read back.
    _wait_for(screenshots, "the screenshot")
    [artifact] = screenshots()
    assert artifact["attempt_id"] == attempt["id"]
    link = api.get(f"/api/v1/artifacts/{artifact['id']}/download-url").json()
    image = httpx2.get(link["url"]).content
    assert image.startswith(b"\x89PNG")
    assert len(image) == artifact["size_bytes"]
    assert artifact["checksum"] == f"sha256:{hashlib.sha256(image).hexdigest()}"
    # The worker said so before it was read back.
    assert declared == [{UUID(artifact["id"]): artifact["checksum"]}]


@pytest.mark.parametrize(
    ("extra_input", "status", "steps"),
    [
        ({}, "SUCCEEDED", ["workflow.finished"]),
        (
            {"extract_selector": "div["},
            "FAILED",
            ["workflow.failed", "screenshot.uploaded"],
        ),
    ],
    ids=["succeeds", "fails"],
)
def test_every_run_leaves_a_log_the_tenant_can_download(
    api: httpx2.Client,
    worker: UUID,
    demo_url: str,
    extra_input: dict[str, str],
    status: str,
    steps: list[str],
    database_url: str,
) -> None:
    if not os.environ.get("BROWSERFLEET_TEST_ARTIFACT_ENDPOINT"):
        pytest.skip("set BROWSERFLEET_TEST_ARTIFACT_ENDPOINT to run the MinIO test")

    job, attempt = _run_job(api, "demo_extraction", demo_url, extra_input=extra_input)

    assert job["status"] == status, attempt
    artifacts = f"/api/v1/jobs/{job['id']}/artifacts"

    def logs() -> list[dict[str, Any]]:
        items = api.get(artifacts).json()["items"]
        return [item for item in items if item["artifact_type"] == "log"]

    _wait_for(logs, "the job log")
    [artifact] = logs()
    assert artifact["attempt_id"] == attempt["id"]
    link = api.get(f"/api/v1/artifacts/{artifact['id']}/download-url").json()
    content = httpx2.get(link["url"]).content
    assert artifact["checksum"] == f"sha256:{hashlib.sha256(content).hexdigest()}"
    lines = [json.loads(line) for line in content.splitlines()]
    assert [line["event"] for line in lines] == [
        "run.accepted",
        "run.granted",
        "browser.started",
        "workflow.started",
        *steps,
        "run.finished",
    ]
    for line in lines:
        assert line["job_id"] == job["id"]
        assert line["worker_id"] == str(worker)
        assert line["attempt_number"] == attempt["attempt_number"]
    # Measured once: the metrics get the number that the log has.
    engine = create_engine(database_url)
    with engine.connect() as connection:
        measured = connection.scalar(text("SELECT metrics FROM job_attempts"))
    engine.dispose()
    assert measured["browser_launch_ms"] == lines[2]["duration_ms"] > 0
    # Neither what the job was given nor what the page showed.
    assert demo_url.encode() not in content
    assert b"div[" not in content
    assert b"BrowserFleet demo" not in content


def test_an_allowed_tenant_gets_a_trace_of_a_failed_job(
    api: httpx2.Client, worker: UUID, demo_url: str, database_url: str
) -> None:
    del worker
    if not os.environ.get("BROWSERFLEET_TEST_ARTIFACT_ENDPOINT"):
        pytest.skip("set BROWSERFLEET_TEST_ARTIFACT_ENDPOINT to run the MinIO test")
    reader = f"bf_{uuid4().hex}"
    broken = {"extract_selector": "div["}

    def types(job: dict[str, Any]) -> list[str]:
        items = api.get(f"/api/v1/jobs/{job['id']}/artifacts").json()["items"]
        return sorted(item["artifact_type"] for item in items)

    # Nobody has allowed it, so the policy's default, on_failure, records nothing.
    before, _ = _run_job(api, "demo_extraction", demo_url, extra_input=broken)
    _wait_for(lambda: types(before) == ["log", "screenshot"], "the log")

    engine = create_engine(database_url)
    with Session(engine) as session, session.begin():
        tenant = session.scalars(select(Tenant)).one()
        tenant.capture_traces = True
        session.add(
            ApiKey(
                tenant_id=tenant.id,
                name="reader",
                key_prefix=reader[:16],
                secret_hash=hashlib.sha256(reader.encode()).hexdigest(),
                scopes=["job:read", "trace:read"],
            )
        )
    engine.dispose()
    succeeded, _ = _run_job(api, "demo_extraction", demo_url)
    failed, attempt = _run_job(api, "demo_extraction", demo_url, extra_input=broken)

    assert (succeeded["status"], failed["status"]) == ("SUCCEEDED", "FAILED")
    _wait_for(lambda: types(failed) == ["log", "screenshot", "trace"], "the trace")
    # Its files were sent before those of the failed job.
    assert types(succeeded) == ["log"]
    assert types(before) == ["log", "screenshot"]
    items = api.get(f"/api/v1/jobs/{failed['id']}/artifacts").json()["items"]
    [trace] = [item for item in items if item["artifact_type"] == "trace"]
    assert trace["attempt_id"] == attempt["id"]
    assert trace["retention_until"] is not None
    link = f"/api/v1/artifacts/{trace['id']}/download-url"
    assert api.get(link).status_code == 403
    answer = api.get(link, headers={"Authorization": f"Bearer {reader}"})
    content = httpx2.get(answer.json()["url"]).content
    assert trace["checksum"] == f"sha256:{hashlib.sha256(content).hexdigest()}"
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        steps = b"".join(archive.read(n) for n in names if n.endswith(".trace"))
    assert demo_url.encode() in steps  # it is a trace of this run


def test_source_code_in_the_input_is_only_data(
    api: httpx2.Client, worker: UUID, demo_url: str, tmp_path: Path
) -> None:
    del worker
    marker = tmp_path / "executed"
    source = f"__import__('pathlib').Path({str(marker)!r}).write_text('x')"

    job, attempt = _run_job(
        api,
        "demo_extraction",
        demo_url,
        extra_input={"script": source, "code": source},
    )

    assert job["status"] == "SUCCEEDED", attempt
    assert not marker.exists()


class _HeldStorage(BaseHTTPRequestHandler):
    """Just enough of S3: takes uploads, answers no object read until released."""

    protocol_version = "HTTP/1.1"
    released: threading.Event
    objects: dict[str, bytes]
    reads: list[str]  # the paths of the objects it was asked for

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_PUT(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.split("?")[0]
        source = self.headers.get("x-amz-copy-source")
        if source is not None:
            self.objects[path] = self.objects[source]
            self._answer(
                b"<CopyObjectResult><ETag>test</ETag><LastModified>"
                b"2026-12-14T00:00:00.000Z</LastModified></CopyObjectResult>"
            )
            return
        self.objects[path] = body
        self._answer(b"")

    def do_HEAD(self) -> None:
        self._read_object(send_body=False)

    def do_GET(self) -> None:
        self._read_object(send_body=True)

    def _read_object(self, *, send_body: bool) -> None:
        path = self.path.split("?")[0]
        if "/tenants/" not in path:  # the bucket check
            self._answer(b"")
            return
        self.reads.append(path)
        self.released.wait(30)
        self._answer(self.objects[path], send_body=send_body)

    def _answer(self, body: bytes, *, send_body: bool = True) -> None:
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "image/png")
        self.send_header("ETag", '"test"')
        # A fresh upload: an old one is not recorded.
        self.send_header(
            "Last-Modified", format_datetime(datetime.now(UTC), usegmt=True)
        )
        self.end_headers()
        if send_body:
            self.wfile.write(body)


@pytest.fixture
def held_storage(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[_HeldStorage]]:
    """Point the API and its workers at storage that answers reads once released."""
    state: dict[str, Any] = {"released": threading.Event(), "objects": {}, "reads": []}
    handler = type("_Storage", (_HeldStorage,), state)
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv(
        "BROWSERFLEET_TEST_ARTIFACT_ENDPOINT",
        f"http://127.0.0.1:{server.server_address[1]}",
    )
    monkeypatch.setenv("BROWSERFLEET_TEST_ARTIFACT_ACCESS_KEY", "browserfleet")
    monkeypatch.setenv("BROWSERFLEET_TEST_ARTIFACT_SECRET_KEY", "browserfleet-local")
    yield handler
    handler.released.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def short_lease(monkeypatch: pytest.MonkeyPatch) -> float:
    """A three second lease, swept twice a second, with a heartbeat every second."""
    lease = 3
    monkeypatch.setattr(worker_service, "WORKER_LEASE_DURATION_SECONDS", lease)
    monkeypatch.setattr(worker_routes, "WORKER_LEASE_DURATION_SECONDS", lease)
    monkeypatch.setattr(worker_routes, "WORKER_IDLE_TIMEOUT_SECONDS", lease)
    monkeypatch.setattr(worker_routes, "WORKER_HEARTBEAT_LIMIT_SECONDS", lease)
    monkeypatch.setattr(worker_routes, "HEARTBEAT_INTERVAL_SECONDS", 1)
    monkeypatch.setattr(api_main, "_WORKER_LEASE_SWEEP_INTERVAL_SECONDS", 0.5)
    return lease


def test_slow_storage_delays_only_the_screenshot(
    short_lease: float,
    held_storage: type[_HeldStorage],
    api: httpx2.Client,
    worker_process: _Worker,
    environment: _RecordingEnvironment,
    demo_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading a screenshot once held up the heartbeats and reports behind it."""

    async def capture(page: Any) -> bytes:
        """Chromium now and then refuses one, which is not what this tests."""
        del page
        return b"\x89PNG\r\n\x1a\n"

    monkeypatch.setattr(environment, "capture_screenshot", capture)

    def status(job: dict[str, Any]) -> str:
        return api.get(f"/api/v1/jobs/{job['id']}").json()["status"]

    def artifacts(job: dict[str, Any]) -> int:
        items = api.get(f"/api/v1/jobs/{job['id']}/artifacts").json()["items"]
        return len([one for one in items if one["artifact_type"] == "screenshot"])

    jobs: list[dict[str, Any]] = []
    for _ in range(2):
        job = _submit_job(
            api, "demo_extraction", demo_url, artifacts={"screenshots": "always"}
        )
        # The report is applied before its screenshot is read. No tight limit on the
        # job, which would also count the browser's start on a busy machine.
        _wait_for(
            lambda job_id=job["id"]: any(job_id in path for path in held_storage.reads),
            "storage to be asked for the screenshot",
        )
        assert status(job) == "SUCCEEDED", "the report waited for storage"
        jobs.append(job)

    time.sleep(short_lease + 1)  # past the lease and a sweep, storage still silent
    worker_url = f"/api/v1/workers/{worker_process.id}"
    assert api.get(worker_url).json()["status"] == "ONLINE"
    assert worker_process.connections() == 1
    assert [artifacts(job) for job in jobs] == [0, 0]

    held_storage.released.set()

    # Only the last: the API gives up a read after about 20 seconds, which the first
    # one may have reached while the second job ran.
    _wait_for(lambda: artifacts(jobs[-1]) == 1, "the last screenshot")


def test_duplicate_broker_delivery_executes_once(
    api: httpx2.Client,
    worker: UUID,
    database_url: str,
    environment: _RecordingEnvironment,
    demo_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The broker may deliver a dispatch twice (ADR-0004): the job still runs once."""
    registry = app.state.worker_connections
    original = registry.send_if_current
    sends: list[str] = []
    reached = 0
    # The real dispatch and the three copies below.
    expected = 4

    async def counting(*args: Any, **kwargs: Any) -> bool:
        nonlocal reached
        text = args[2]
        if '"job.dispatch"' in text:
            # Hold every dispatch until all of them have been checked against the
            # database. Without this the real one reaches the worker first, the
            # attempt becomes RUNNING, and the consumer rightly drops the copies
            # (ADR-0004): the worker's own repeat check would then go untested.
            reached += 1
            deadline = time.monotonic() + 20
            while reached < expected and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
        sent = await original(*args, **kwargs)
        # Other answers to the worker, such as upload links, go this way too.
        if sent and '"job.dispatch"' in text:
            sends.append(text)
        return sent  # type: ignore[no-any-return]

    monkeypatch.setattr(registry, "send_if_current", counting)
    job = _submit_job(api, "demo_extraction", demo_url)

    # What a publisher that crashed after the confirm does: the same message again.
    engine = create_engine(database_url)

    def placed() -> bool:
        with Session(engine) as session:
            return (
                session.scalars(
                    select(OutboxEvent).where(OutboxEvent.event_type == "job.dispatched")
                ).first()
                is not None
            )

    # The scheduler places the job a moment after it is submitted.
    _wait_for(placed, "the scheduler to place the job")
    with Session(engine) as session:
        row = session.scalars(
            select(OutboxEvent).where(OutboxEvent.event_type == "job.dispatched")
        ).one()
        outgoing = classify(
            row_id=row.id,
            aggregate_type=row.aggregate_type,
            aggregate_id=row.aggregate_id,
            event_type=row.event_type,
            payload=row.payload,
        )
    engine.dispose()
    settings = load_broker_settings()

    async def publish_copies() -> None:
        publisher = AioPikaPublisher(settings)
        try:
            for index in range(3):
                await publisher.publish(
                    "dispatch",
                    outgoing.routing_key,
                    outgoing.body,
                    message_id=f"copy-{index}",
                    mandatory=False,
                )
        finally:
            await publisher.close()

    asyncio.run(publish_copies())
    _wait_for(
        lambda: (
            api.get(f"/api/v1/jobs/{job['id']}").json()["status"]
            in ("SUCCEEDED", "FAILED", "TIMED_OUT")
        ),
        "the job to finish",
    )

    assert api.get(f"/api/v1/jobs/{job['id']}").json()["status"] == "SUCCEEDED"
    attempts = api.get(f"/api/v1/jobs/{job['id']}/attempts").json()["items"]
    assert len(attempts) == 1
    events = [
        e["event_type"]
        for e in api.get(f"/api/v1/jobs/{job['id']}/events").json()["items"]
    ]
    assert events.count("job.started") == 1
    assert events.count("job.dispatched") == 1
    assert environment.contexts == 1
    assert len(sends) == expected, "the copies must actually have reached the worker"


# ------------------------------------------------------------------- worker loss

# The shipped client, connector and Chromium adapter as a process of their own, so
# that it can be killed. Only TLS is left out, as in ``worker_process``.
_WORKER_PROGRAM = """
import asyncio, os
from uuid import UUID
from browserfleet_worker.client import WorkerClient
from browserfleet_worker.config import WorkerCapabilities, WorkerConfig, WorkerResources
from pydantic import SecretStr

config = WorkerConfig(
    endpoint="wss://fleet.local/api/v1/workers/connect",
    credential=SecretStr(os.environ["E2E_CREDENTIAL"]),
    worker_id=UUID(os.environ["E2E_WORKER_ID"]),
    worker_name="doomed-worker",
    platform="linux",
    environment="docker",
    worker_version="0.1.0",
    capabilities=WorkerCapabilities(
        browsers=["chromium"],
        execution_modes=["headless"],
        session_modes=["ephemeral"],
        max_concurrency=1,
    ),
    resources=WorkerResources(cpu_cores=2, memory_mb=2048),
).model_copy(update={"endpoint": os.environ["E2E_ENDPOINT"]})
asyncio.run(WorkerClient(config).run())
"""


def test_killed_worker_job_is_lost_end_to_end(
    api: httpx2.Client,
    chromium: None,
    demo_url: str,
    database_url: str,
    tmp_path: Path,
) -> None:
    """A worker process dies mid-job. The scheduler ends its job once the lease is
    out; the lease and the API's age are moved back instead of being waited for."""
    registered = api.post(
        "/api/v1/workers/register",
        json={
            "worker_name": "doomed-worker",
            "platform": "linux",
            "environment": "docker",
            "max_concurrency": 1,
        },
    ).json()
    worker_path = f"/api/v1/workers/{registered['worker']['id']}"
    log = tmp_path / "worker.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-c", _WORKER_PROGRAM],
            env={
                **os.environ,
                "PYTHONPATH": str(REPOSITORY_ROOT / "workers/agent"),
                "E2E_CREDENTIAL": registered["credential"],
                "E2E_WORKER_ID": registered["worker"]["id"],
                "E2E_ENDPOINT": (
                    f"ws://127.0.0.1:{api.base_url.port}/api/v1/workers/connect"
                ),
            },
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    engine = create_engine(database_url)
    try:
        url = demo_url.replace("index.html", "never-loads")
        job = _submit_job(api, "demo_extraction", url)
        job_path = f"/api/v1/jobs/{job['id']}"

        def workflow_running() -> bool:
            assert process.poll() is None, log.read_text(errors="replace")
            events = api.get(f"{job_path}/events").json()["items"]
            return any(
                event["payload"].get("message") == "running workflow"
                for event in events
            )

        _wait_for(workflow_running, "the workflow to run")

        process.kill()
        process.wait(10)
        _wait_for(
            lambda: api.get(worker_path).json()["status"] == "OFFLINE",
            "the dead worker's socket to be noticed",
        )
        assert api.get(job_path).json()["status"] == "RUNNING"
        with engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE job_attempts "
                    "SET lease_expires_at = now() - interval '5 seconds'"
                )
            )
            # The API itself writes this row: exactly one process is alive.
            aged = connection.execute(
                text(
                    "UPDATE api_instances SET alive_since = now() - interval '2 minutes'"
                )
            )
            assert aged.rowcount == 1

        _wait_for(
            lambda: api.get(job_path).json()["status"] != "RUNNING", "the job to end"
        )

        assert api.get(job_path).json()["status"] == "FAILED"
        [attempt] = api.get(f"{job_path}/attempts").json()["items"]
        assert (attempt["status"], attempt["error_code"]) == ("LOST", "WORKER_LOST")
        assert attempt["outcome_unknown"] is True
        refused = api.post(
            f"{job_path}/retry",
            headers={"If-Match": api.get(job_path).headers["etag"]},
        )
        assert refused.json()["error"]["code"] == "OUTCOME_UNKNOWN"
    finally:
        engine.dispose()
        if process.poll() is None:
            process.kill()
            process.wait(10)


def test_disabling_a_worker_stops_its_browser_end_to_end(
    api: httpx2.Client,
    worker: UUID,
    environment: _RecordingEnvironment,
    demo_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The worker must read ``job.cancel`` before it sees its socket close."""
    caplog.set_level(logging.INFO, logger="browserfleet_worker.client")
    url = demo_url.replace("index.html", "never-loads")
    job = _submit_job(api, "demo_extraction", url)
    job_path = f"/api/v1/jobs/{job['id']}"
    _wait_for(
        lambda: (
            api.get(job_path).json()["status"] == "RUNNING"
            and environment.contexts == 1
        ),
        "the job to be running",
    )

    asked = time.monotonic()
    assert api.post(f"/api/v1/workers/{worker}/disable").status_code == 204
    _wait_for(lambda: environment.contexts_closed == 1, "the browser to close")

    # Well inside the job's own deadline, which is what ended it before.
    assert time.monotonic() - asked < PROMPT_SECONDS
    assert "worker_disabled" in caplog.text
    # It cannot report, so the job waits for its lease to run out.
    assert api.get(job_path).json()["status"] == "RUNNING"
    environment.assert_everything_closed()


def test_revoking_a_credential_stops_the_worker_end_to_end(
    api: httpx2.Client,
    worker: UUID,
    environment: _RecordingEnvironment,
    demo_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The shipped worker needs no change: it stops its browser and is not let in again."""
    caplog.set_level(logging.INFO, logger="browserfleet_worker.client")
    url = demo_url.replace("index.html", "never-loads")
    job = _submit_job(api, "demo_extraction", url)
    job_path = f"/api/v1/jobs/{job['id']}"
    _wait_for(
        lambda: (
            api.get(job_path).json()["status"] == "RUNNING"
            and environment.contexts == 1
        ),
        "the job to be running",
    )

    credentials = f"/api/v1/workers/{worker}/credentials"
    [own] = api.get(credentials).json()["items"]
    asked = time.monotonic()
    assert api.post(f"{credentials}/{own['id']}/revoke").status_code == 204
    _wait_for(lambda: environment.contexts_closed == 1, "the browser to close")

    assert time.monotonic() - asked < PROMPT_SECONDS
    assert "credential_revoked" in caplog.text
    _wait_for(
        lambda: api.get(f"/api/v1/workers/{worker}").json()["status"] == "OFFLINE",
        "the worker to be shown offline",
    )
    # It cannot report, so the job waits for its lease to run out.
    assert api.get(job_path).json()["status"] == "RUNNING"
    environment.assert_everything_closed()


def test_killed_worker_safe_job_succeeds_elsewhere_end_to_end(
    api: httpx2.Client,
    database_url: str,
    worker_process: _Worker,
    demo_url: str,
) -> None:
    """Cut off mid-run and never back: the run is lost, retried and done elsewhere."""
    api.post(
        "/api/v1/workflows",
        json={
            "name": "demo_extraction",
            "version": "1.0.0",
            "package_ref": "local/demo_extraction",
            "entrypoint": "run",
            "checksum": "sha256:demo_extraction",
            "retry_safe": True,
        },
    ).raise_for_status()
    submitted = api.post(
        "/api/v1/jobs",
        json={
            "workflow": {"name": "demo_extraction", "version": "1.0.0"},
            "execution": {"timeout_seconds": 60},
            "requirements": {},
            "input": {"url": demo_url.replace("index.html", "slow")},
            "retry_policy": {"max_attempts": 2, "initial_backoff_seconds": 1},
        },
    )
    submitted.raise_for_status()
    job_path = f"/api/v1/jobs/{submitted.json()['id']}"

    def status() -> str:
        return api.get(job_path).json()["status"]

    _wait_for(lambda: status() == "RUNNING", "the job to be running")
    worker_process.cut_connection()
    _wait_for(
        lambda: (
            api.get(f"/api/v1/workers/{worker_process.id}").json()["status"]
            == "OFFLINE"
        ),
        "the API to notice",
    )
    # Not waited out: the job's lease has run out, and the loss pass, which waits
    # until an API has been alive for a minute, is told that one has.
    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE api_instances SET alive_since = alive_since "
                "- interval '120 seconds'"
            )
        )
        connection.execute(
            text(
                "UPDATE job_attempts SET lease_expires_at = now() - interval '1 second'"
            )
        )
    engine.dispose()

    with _running_worker(api, _RecordingEnvironment(), name="e2e-second") as second:
        _wait_for(lambda: status() == "SUCCEEDED", "the retry to succeed")

        first_attempt, retry = api.get(f"{job_path}/attempts").json()["items"]
        assert (first_attempt["status"], first_attempt["error_code"]) == (
            "LOST",
            "WORKER_LOST",
        )
        assert first_attempt["worker_id"] == str(worker_process.id)
        assert (retry["status"], retry["worker_id"]) == ("SUCCEEDED", str(second.id))
        events = api.get(f"{job_path}/events").json()["items"]
        types = [event["event_type"] for event in events]
        assert types.count("job.retry_scheduled") == 1
        assert types.count("job.retry_ready") == 1
        assert "job.failed" not in types


_SECRET_SITE = "https://portal.example.com"


class _SecretLogin:
    """For this test only: no shipped workflow uses a secret. It returns what it
    typed, which the worker has to remove."""

    secret_names = frozenset({"password"})

    async def run_with_secrets(
        self, page: Page, input_payload: dict[str, Any], secrets: JobSecrets
    ) -> dict[str, Any]:
        async def serve(route: Route) -> None:
            await route.fulfill(
                content_type="text/html", body='<input id="password" type="password">'
            )

        await page.route("**/*", serve)
        await page.goto(f"{_SECRET_SITE}/login")
        field = page.locator("#password")
        await secrets.fill(field, "password")
        return {"typed": await field.input_value()}


def test_a_job_with_a_secret_end_to_end(
    api: httpx2.Client,
    chromium: None,
    environment: _RecordingEnvironment,
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    value = "made-up-end-to-end/value"
    (tmp_path / "portal").write_bytes(value.encode())
    rule = {"file": "portal", "workflows": ["secret_login"], "origins": [_SECRET_SITE]}
    (tmp_path / "secrets.json").write_text(
        json.dumps({"version": 1, "secrets": {"portal": rule}}), encoding="utf-8"
    )
    monkeypatch.setenv(SECRETS_DIR_ENV, str(tmp_path))
    registry = WorkflowRegistry()
    registry.register("secret_login", "1.0.0", _SecretLogin())
    link = _Link()

    with _running_worker(api, environment, registry=registry, link=link):
        registered = api.post(
            "/api/v1/workflows",
            json={
                "name": "secret_login",
                "version": "1.0.0",
                "package_ref": "local/secret_login",
                "entrypoint": "run",
                "checksum": "sha256:secret_login",
            },
        )
        assert registered.status_code == 201, registered.text
        job = api.post(
            "/api/v1/jobs",
            json={
                "workflow": {"name": "secret_login", "version": "1.0.0"},
                "execution": {"browser": "chromium", "mode": "headless"},
                "requirements": {},
                "input": {},
                "retry_policy": {"max_attempts": 1},
                "secrets": {"password": "portal"},
            },
        ).json()
        _wait_for(
            lambda: (
                api.get(f"/api/v1/jobs/{job['id']}").json()["status"]
                in ("SUCCEEDED", "FAILED", "TIMED_OUT")
            ),
            "the job to finish",
        )
        assert api.get(f"/api/v1/jobs/{job['id']}").json()["status"] == "SUCCEEDED"

    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            stored = "\n".join(
                row
                for table in inspect(connection).get_table_names()
                for row in connection.execute(
                    text(f'SELECT t::text FROM "{table}" AS t')
                ).scalars()
            )
    finally:
        engine.dispose()
    frames = "\n".join(link.frames)
    assert "portal" in frames and "portal" in stored  # the name did travel
    assert REDACTED in frames and REDACTED in stored
    assert value not in frames
    assert value not in stored
    assert value not in caplog.text
