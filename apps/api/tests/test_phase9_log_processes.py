# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""The four real processes: what each one writes, read back from its output."""

import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import httpx2
import pytest
from broker_support import broker_settings  # noqa: F401  (fixture)
from browserfleet_api.broker.config import PREFIX_ENV, URL_ENV, BrokerSettings
from browserfleet_api.db.models import ApiKey, OutboxEvent
from browserfleet_api.workers.provisioning import create_worker
from database_support import fresh_migrated_engine  # noqa: F401  (fixture)
from log_support import KEY, SECRET
from scheduling_support import (
    make_tenant,
    make_worker,
    make_workflow,
)
from sqlalchemy import Engine, make_url, text
from sqlalchemy.orm import Session
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

API_ROOT = Path(__file__).parents[1]
MODULES = {
    "publisher": ["browserfleet_api.broker"],
    "scheduler": ["browserfleet_api.scheduler"],
    "metrics": ["browserfleet_api.metrics"],
}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _command(service: str, port: int) -> list[str]:
    module = MODULES.get(
        service, ["uvicorn", "browserfleet_api.main:app", "--port", str(port)]
    )
    return [sys.executable, "-m", *module]


class Running:
    def __init__(self, process: subprocess.Popen[bytes], output: Path) -> None:
        self.process = process
        self._output = output

    @property
    def text(self) -> str:
        return self._output.read_text("utf-8", errors="replace")

    def lines(self) -> list[dict[str, Any]]:
        """Every line but the ones uvicorn writes before the API is loaded (D12)."""
        found = [line for line in self.text.splitlines() if line.strip()]
        while found and found[0].startswith("INFO:  "):
            del found[0]
        return [json.loads(line) for line in found]


def _wait(condition: Callable[[], object], what: str, *runs: Running) -> None:
    ends = time.monotonic() + 40
    while not condition():
        if time.monotonic() > ends:
            pytest.fail(f"timed out waiting for {what}: {[run.text for run in runs]}")
        time.sleep(0.05)


@contextmanager
def _run(
    service: str, env: dict[str, str], folder: Path, port: int = 0
) -> Generator[Running]:
    """Run one process, and stop it as an operator does."""
    output = folder / f"{service}.log"
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP
    with output.open("wb") as log:
        process = subprocess.Popen(
            _command(service, port),
            env={**os.environ, **env},
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            cwd=API_ROOT,
        )
        try:
            yield Running(process, output)
        finally:
            if process.poll() is None:
                if sys.platform == "win32":
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    process.terminate()
                try:
                    process.wait(20)
                finally:
                    process.kill()
                    process.wait()


def _schema_url(engine: Engine) -> str:
    with engine.connect() as connection:
        schema = connection.scalar(text("SELECT current_schema()"))
    url = make_url(os.environ["BROWSERFLEET_TEST_DATABASE_URL"])
    return url.update_query_dict(
        {"options": f"-csearch_path={schema},public"}
    ).render_as_string(hide_password=False)


def _prepare(engine: Engine) -> tuple[str, str]:
    """Data that each process trips over, with the secret in the row it is about."""
    with Session(engine) as session:
        tenant = make_tenant(session)
        make_workflow(session, tenant)
        make_worker(session, tenant)
        _, credential = create_worker(
            session,
            tenant_id=tenant.id,
            worker_name="other",
            platform="linux",
            environment="docker",
            hostname=None,
            max_concurrency=1,
        )
        session.add_all(
            [
                ApiKey(
                    tenant_id=tenant.id,
                    name="client",
                    key_prefix=KEY[:16],
                    secret_hash=hashlib.sha256(KEY.encode()).hexdigest(),
                    scopes=["job:read", "job:write"],
                ),
                OutboxEvent(
                    aggregate_type="job",
                    aggregate_id=uuid4(),
                    event_type="job.queued",
                    payload={"note": SECRET},
                    status="pending",
                ),
            ]
        )
        for statement in (
            "ALTER TABLE jobs ADD CONSTRAINT no_seven CHECK (priority <> 7)",
            "ALTER TABLE jobs ADD CONSTRAINT no_run CHECK (status <> 'DISPATCHED')",
            "ALTER TABLE outbox_events ADD CONSTRAINT no_send CHECK (status <> 'published')",
        ):
            session.execute(text(statement))
        session.commit()
        return str(tenant.id), credential


def _passwords(*urls: str) -> set[str]:
    """The passwords in these URLs, as they are and as a URL writes them."""
    found: set[str] = set()
    for url in urls:
        password = make_url(url).password
        assert password, "a URL without a password would check nothing"
        found |= {str(password), quote(str(password), safe="")}
    return found


def test_passwords_are_read_from_the_urls() -> None:
    assert _passwords("postgresql+psycopg://u:a%40b@h/d", "amqp://u:other@h:5672/") == {
        "a@b",
        "a%40b",
        "other",
    }


def _refused(line: dict[str, Any], constraint: str) -> bool:
    return any(
        entry.get("constraint") == constraint for entry in line.get("exception", [])
    )


def test_every_process_writes_json_lines(
    fresh_migrated_engine: Engine, broker_settings: BrokerSettings, tmp_path: Path
) -> None:
    """Also: refused input, credentials and query strings reach no log."""
    migrated_engine = fresh_migrated_engine
    tenant_id, credential = _prepare(migrated_engine)
    token = tmp_path / "token"
    token.write_text(f"{SECRET}-token")
    port, metrics_port = _free_port(), _free_port()
    url = _schema_url(migrated_engine)
    env = {
        "BROWSERFLEET_DATABASE_URL": url,
        URL_ENV: broker_settings.url,
        PREFIX_ENV: broker_settings.names.dispatch.removesuffix(".dispatch"),
        "BROWSERFLEET_SCHEDULER_POLL_SECONDS": "0.2",
        "BROWSERFLEET_METRICS_TOKEN_FILE": str(token),
        "BROWSERFLEET_METRICS_PORT": str(metrics_port),
        "BROWSERFLEET_LOG_FORMAT": "",
    }
    base = f"http://127.0.0.1:{port}"
    auth = {"Authorization": f"Bearer {KEY}", "Cookie": f"session={SECRET}"}
    job: dict[str, Any] = {
        "workflow": {"name": "demo_extraction", "version": "1.0.0"},
        "execution": {},
        "requirements": {},
        "input": {"password": SECRET},
        "retry_policy": {},
    }
    with (
        _run("api", env, tmp_path, port) as api,
        _run("metrics", env, tmp_path) as metrics,
        _run("publisher", env, tmp_path) as publisher,
        httpx2.Client(base_url=base, headers=auth, timeout=20) as client,
    ):
        _wait(lambda: "Application startup complete" in api.text, "the API", api)
        _wait(lambda: "exporter listening" in metrics.text, "the exporter", metrics)
        accepted = client.post(f"/api/v1/jobs?token={SECRET}", json=job)
        assert accepted.status_code == 202, accepted.text
        failed = client.post("/api/v1/jobs", json={**job, "priority": 7})
        assert failed.status_code == 500
        # uvicorn closes it after this: the next request must not be sent on it.
        assert failed.headers["Connection"] == "close"
        assert client.get(f"/api/v1/jobs/{KEY}").status_code == 422
        address = f"ws://127.0.0.1:{port}/api/v1/workers/connect?token={SECRET}"
        with connect(
            address, additional_headers={"Authorization": f"Worker {credential}"}
        ) as worker:
            worker.send(json.dumps({"password": SECRET}))
            with pytest.raises(WebSocketException):
                worker.recv(10)
        with pytest.raises(WebSocketException):
            connect(address, additional_headers={"Authorization": f"Worker {SECRET}"})
        scraped = httpx2.get(
            f"http://127.0.0.1:{metrics_port}/metrics?token={SECRET}",
            headers={"Authorization": f"Bearer {SECRET}-token"},
            timeout=20,
        )
        assert scraped.status_code == 200
        with _run("scheduler", env, tmp_path) as scheduler:
            _wait(lambda: "could not place job" in scheduler.text, "a pass", scheduler)
            _wait(lambda: "pass failed" in publisher.text, "a publish", publisher)

    runs = {
        "api": api,
        "metrics": metrics,
        "publisher": publisher,
        "scheduler": scheduler,
    }
    passwords = _passwords(url, broker_settings.url)
    for service, run in runs.items():
        found = run.lines()
        assert found, service
        for line in found:
            assert line["service"] == service
            assert {"timestamp", "level", "logger", "message"} <= set(line)
        for secret in (SECRET, credential, "search_path", *passwords):
            assert secret not in run.text, service
    # uvicorn is told to exit by a signal it raises again, so only these end with 0.
    for service in ("publisher", "scheduler", "metrics"):
        assert runs[service].process.returncode == 0

    # The unexpected error is one line, from uvicorn, which knows whose request it was.
    request_id = failed.headers["X-Request-ID"]
    [crash] = [line for line in api.lines() if line["level"] == "ERROR"]
    assert crash["logger"] == "uvicorn.error"
    assert crash["request_id"] == request_id == failed.json()["error"]["request_id"]
    assert crash["tenant_id"] == tenant_id
    assert _refused(crash, "no_seven")
    assert not [line for line in api.lines() if line["logger"] == "uvicorn.access"]
    [submitted] = [line for line in api.lines() if line.get("event") == "job.queued"]
    assert submitted["job_id"] == accepted.json()["id"]
    placing = next(line for line in scheduler.lines() if "could not" in line["message"])
    assert placing["job_id"] == accepted.json()["id"]
    assert placing["tenant_id"] == tenant_id
    assert _refused(placing, "no_run")
    assert any(_refused(line, "no_send") for line in publisher.lines())


@pytest.mark.parametrize("service", ["api", "publisher", "scheduler", "metrics"])
@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://user:ab@cd:zqsecret@127.0.0.1:5432/x",
        "postgresql+psycopg://user:ab@zqsecret@127.0.0.1/x",
        "zqsecret-not-a-url",
        "postgresql+psycopg://user:zqsecret@/x?host=h1&host=h2&port=1&port=2",
        "postgresql+psycopg://user:p@127.0.0.1/x?plugin=zqsecret",
        "sqlite:///zqsecret",
    ],
    ids=["port", "host", "no-url", "hosts", "plugin", "sqlite"],
)
def test_a_bad_database_url_is_reported_without_its_text(
    service: str, url: str, tmp_path: Path
) -> None:
    token = tmp_path / "token"
    token.write_text("token")
    env = {
        "BROWSERFLEET_DATABASE_URL": url,
        URL_ENV: "amqp://u:p@127.0.0.1:1/",
        "BROWSERFLEET_METRICS_TOKEN_FILE": str(token),
        "BROWSERFLEET_LOG_FORMAT": "",
    }
    with _run(service, env, tmp_path, _free_port()) as run:
        run.process.wait(60)
    assert run.process.returncode == (3 if service == "api" else 2)
    [told] = [
        line for line in run.lines() if "BROWSERFLEET_DATABASE_URL" in line["message"]
    ]
    assert told["level"] == "ERROR"
    assert "not a PostgreSQL URL that can be used" in told["message"]
    assert "must begin with postgresql+psycopg://" in told["message"]
    assert SECRET not in run.text


@pytest.mark.parametrize("service", ["api", "publisher", "scheduler", "metrics"])
def test_an_unknown_log_format_stops_the_process(service: str, tmp_path: Path) -> None:
    env = {"BROWSERFLEET_LOG_FORMAT": SECRET, URL_ENV: "amqp://u:p@127.0.0.1:1/"}
    with _run(service, env, tmp_path, _free_port()) as run:
        run.process.wait(60)
    assert run.process.returncode == (3 if service == "api" else 2)
    assert "BROWSERFLEET_LOG_FORMAT must be json or text" in run.text
    assert SECRET not in run.text


def test_text_format(tmp_path: Path) -> None:
    env = {
        "BROWSERFLEET_LOG_FORMAT": "text",
        "BROWSERFLEET_DATABASE_URL": (
            "postgresql+psycopg://u:zqsecret@127.0.0.1:1/d?connect_timeout=2"
        ),
    }
    with _run("scheduler", env, tmp_path) as run:
        run.process.wait(60)
    assert run.process.returncode == 1
    line, *rest = run.text.splitlines()
    assert (
        " ERROR scheduler browserfleet_api.scheduler.main: scheduler stopped: " in line
    )
    assert any("OperationalError" in more for more in rest)
    assert all(more.startswith("    ") for more in rest)
    assert SECRET not in run.text


@pytest.mark.parametrize("service", ["publisher", "scheduler", "metrics"])
@pytest.mark.parametrize(
    ("change", "kind", "shown"),
    [
        ({"query": {SECRET: "1"}}, "psycopg.ProgrammingError", None),
        # PostgreSQL's refusal names the user.
        (
            {"username": f"password={SECRET}"},
            "psycopg.OperationalError",
            "password=[redacted]",
        ),
    ],
    ids=["option", "password"],
)
def test_a_process_that_stops_says_why(
    service: str, change: dict[str, Any], kind: str, shown: str | None, tmp_path: Path
) -> None:
    """The error is on the line, through the same redaction as any other."""
    url = make_url(os.environ["BROWSERFLEET_TEST_DATABASE_URL"])
    token = tmp_path / "token"
    token.write_text("token")
    env = {
        "BROWSERFLEET_DATABASE_URL": url.set(**change).render_as_string(False),
        URL_ENV: "amqp://u:p@127.0.0.1:1/",
        "BROWSERFLEET_METRICS_TOKEN_FILE": str(token),
        "BROWSERFLEET_METRICS_PORT": str(_free_port()),
        "BROWSERFLEET_LOG_FORMAT": "",
    }
    with _run(service, env, tmp_path) as run:
        run.process.wait(60)
    assert run.process.returncode == 1
    [stopped] = [line for line in run.lines() if "stopped: " in line["message"]]
    assert stopped["level"] == "ERROR"
    [cause] = [entry for entry in stopped["exception"] if entry["type"] == kind]
    assert cause["frames"]
    if shown is None:
        assert "message" not in cause
    else:
        assert shown in cause["message"]
    assert SECRET not in run.text
