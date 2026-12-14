"""API to worker to real Chromium and back, against a local demo page."""

import asyncio
import hashlib
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx2
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from browserfleet_api.db.models import ApiKey, Tenant
from browserfleet_api.main import app
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import WorkerClient, WorkerTransport, connect_websocket
from browserfleet_worker.config import WorkerCapabilities, WorkerConfig, WorkerResources
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from playwright.async_api import Browser, BrowserContext
from playwright.sync_api import sync_playwright
from pydantic import SecretStr
from sqlalchemy import create_engine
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
    ) -> Browser:
        browser = await super().launch_browser(browser_name, headless, extra_args)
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
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    _wait_for(lambda: server.started, "the API to start")
    port = server.servers[0].sockets[0].getsockname()[1]
    with httpx2.Client(
        base_url=f"http://127.0.0.1:{port}",
        headers={"Authorization": f"Bearer {API_KEY}"},
    ) as client:
        yield client
    server.should_exit = True
    thread.join(10)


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


class _Link:
    """The shipped connector, with a way for the test to cut the connection."""

    def __init__(self) -> None:
        self.connections: list[WorkerTransport] = []
        self.may_reconnect = threading.Event()
        self.may_reconnect.set()

    async def connect(self, config: WorkerConfig) -> WorkerTransport:
        while not self.may_reconnect.is_set():
            await asyncio.sleep(0.05)
        connection = await connect_websocket(config)
        self.connections.append(connection)
        return connection


@dataclass
class _Worker:
    id: UUID
    shut_down: Callable[[], None]
    cut_connection: Callable[[], None]
    allow_reconnect: Callable[[], None]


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
    registered = api.post(
        "/api/v1/workers/register",
        json={
            "worker_name": "e2e-worker",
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
        worker_name="e2e-worker",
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
    link = _Link()
    client = WorkerClient(
        config,
        connector=link.connect,
        execution_manager=ExecutionManager(environment),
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
        with suppress(asyncio.CancelledError):
            loop.run_until_complete(task)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    _wait_for(
        lambda: api.get(f"/api/v1/workers/{worker_id}").json()["status"] == "ONLINE",
        "the worker to come online",
    )
    yield _Worker(worker_id, shut_down, cut_connection, link.may_reconnect.set)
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
        },
    ).json()
    dispatched = api.post(f"/api/v1/jobs/{job['id']}/dispatch")
    assert dispatched.status_code == 200, dispatched.text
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


@pytest.mark.parametrize(
    ("workflow", "url", "error_code"),
    [
        ("demo_extraction", "http://127.0.0.1:1/unreachable", "WORKFLOW_ERROR"),
        ("not_approved", "http://127.0.0.1:1/unused", "WORKFLOW_NOT_APPROVED"),
    ],
)
def test_failing_job_reports_why(
    api: httpx2.Client, worker: UUID, workflow: str, url: str, error_code: str
) -> None:
    del worker
    job, attempt = _run_job(api, workflow, url)

    assert job["status"] == "FAILED"
    assert attempt["error_code"] == error_code
    assert attempt["error_message"]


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
) -> None:
    del worker
    if not os.environ.get("BROWSERFLEET_TEST_ARTIFACT_ENDPOINT"):
        pytest.skip("set BROWSERFLEET_TEST_ARTIFACT_ENDPOINT to run the MinIO test")

    job, attempt = _run_job(
        api, "demo_extraction", demo_url, extra_input={"extract_selector": "div["}
    )

    assert job["status"] == "FAILED", attempt
    environment.assert_everything_closed()
    [artifact] = api.get(f"/api/v1/jobs/{job['id']}/artifacts").json()["items"]
    assert artifact["artifact_type"] == "screenshot"
    assert artifact["attempt_id"] == attempt["id"]
    link = api.get(f"/api/v1/artifacts/{artifact['id']}/download-url").json()
    image = httpx2.get(link["url"]).content
    assert image.startswith(b"\x89PNG")
    assert len(image) == artifact["size_bytes"]
    assert artifact["checksum"] == f"sha256:{hashlib.sha256(image).hexdigest()}"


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
