"""Phase 10's exit gate: two jobs reuse one login, against the whole system.

PostgreSQL, RabbitMQ, MinIO, the scheduler, the publisher and the API as in
``test_end_to_end``, whose fixtures these are; a worker that keeps sessions, as a
process of its own with its real log output, so that it can be killed; Chromium; and
the website of ``scripts/session_demo_site.py``.

Both tests also look for the value of the login cookie in everything that the API and
the worker wrote or answer, and in the stored state.
"""

# The imported fixtures are used by name, which the linters do not see.
# ruff: noqa: F811
# pyright: reportUnusedImport=false, reportPrivateUsage=false

import base64
import gzip
import hashlib
import importlib.util
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import zlib
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx2
import pytest
from browserfleet_api.db.models import ApiKey, Tenant
from minio import Minio
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session
from test_end_to_end import (
    REPOSITORY_ROOT,
    _wait_for,
    api,  # noqa: F401  (fixtures)
    chromium,  # noqa: F401
    database_url,  # noqa: F401
)

_SITE_SCRIPT = REPOSITORY_ROOT / "scripts/session_demo_site.py"
_ENDED = ("SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED")
_SCOPES = [
    "workflow:read",
    "workflow:write",
    "job:read",
    "job:write",
    "worker:read",
    "worker:write",
    "worker:provision",
    "session:read",
    "session:use",
    "session:write",
    "result:read",
    "audit:read",
]

# The shipped client, connector, adapter and log handler. Only TLS is left out.
_WORKER_PROGRAM = """
import asyncio, logging, os
from uuid import UUID
from browserfleet_worker.client import WorkerClient
from browserfleet_worker.config import WorkerCapabilities, WorkerConfig, WorkerResources
from browserfleet_worker.structured_logs import configure_logging
from pydantic import SecretStr

configure_logging(logging.DEBUG)
config = WorkerConfig(
    endpoint="wss://fleet.local/api/v1/workers/connect",
    credential=SecretStr(os.environ["E2E_CREDENTIAL"]),
    worker_id=UUID(os.environ["E2E_WORKER_ID"]),
    worker_name=os.environ["E2E_WORKER_NAME"],
    platform="linux",
    environment="docker",
    worker_version="0.1.0",
    capabilities=WorkerCapabilities(
        browsers=["chromium"],
        execution_modes=["headless"],
        session_modes=["ephemeral", "persistent"],
        max_concurrency=2,
    ),
    resources=WorkerResources(cpu_cores=2, memory_mb=2048),
).model_copy(update={"endpoint": os.environ["E2E_ENDPOINT"]})
# A session worker is configured only with the sandbox on. This test's browser runs
# as in the other end-to-end tests, because a CI host cannot always make a sandbox.
del os.environ["BROWSERFLEET_CHROMIUM_SANDBOX"]
asyncio.run(WorkerClient(config).run())
"""


@pytest.fixture
def storage_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> httpx2.Client:
    """The running system with sessions on: artifact storage and a key file."""
    if not os.environ.get("BROWSERFLEET_TEST_ARTIFACT_ENDPOINT"):
        pytest.skip("set BROWSERFLEET_TEST_ARTIFACT_ENDPOINT to run the MinIO test")
    key_file = tmp_path / "session-keys.json"
    key = base64.b64encode(secrets.token_bytes(32)).decode()
    key_file.write_text(json.dumps({"active": "k1", "keys": {"k1": key}}))
    monkeypatch.setenv("BROWSERFLEET_SESSION_KEY_FILE", str(key_file))
    # Only now: the API reads the variable when it starts.
    client: httpx2.Client = request.getfixturevalue("api")
    token = f"bf_{uuid4().hex}"
    engine = create_engine(request.getfixturevalue("database_url"))
    with Session(engine) as session, session.begin():
        session.add(
            ApiKey(
                tenant_id=session.scalars(select(Tenant.id)).one(),
                name="sessions",
                key_prefix=token[:16],
                secret_hash=hashlib.sha256(token.encode()).hexdigest(),
                scopes=_SCOPES,
            )
        )
    engine.dispose()
    client.headers["Authorization"] = f"Bearer {token}"
    return client


@pytest.fixture
def site() -> Iterator[Any]:
    spec = importlib.util.spec_from_file_location("session_demo_site", _SITE_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    server = module.SessionDemoSite(slow_seconds=60)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.release()
    server.shutdown()
    server.server_close()


@dataclass
class _Process:
    id: str
    process: subprocess.Popen[bytes]
    log: Path

    def output(self) -> str:
        return self.log.read_text(encoding="utf-8", errors="replace")

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(10)


@contextmanager
def _worker(api: httpx2.Client, name: str, folder: Path) -> Generator[_Process]:
    registered = api.post(
        "/api/v1/workers/register",
        json={
            "worker_name": name,
            "platform": "linux",
            "environment": "docker",
            "max_concurrency": 2,
        },
    ).json()
    worker_id: str = registered["worker"]["id"]
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in ("DEBUG", "DEBUGP", "PWDEBUG", "BROWSERFLEET_LOG_FORMAT")
    }
    environment |= {
        "PYTHONPATH": str(REPOSITORY_ROOT / "workers/agent"),
        "BROWSERFLEET_CHROMIUM_SANDBOX": "1",
        "E2E_CREDENTIAL": registered["credential"],
        "E2E_WORKER_ID": worker_id,
        "E2E_WORKER_NAME": name,
        "E2E_ENDPOINT": f"ws://127.0.0.1:{api.base_url.port}/api/v1/workers/connect",
    }
    log = folder / f"{name}.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-c", _WORKER_PROGRAM],
            env=environment,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    worker = _Process(worker_id, process, log)

    def online() -> bool:
        assert process.poll() is None, worker.output()
        return api.get(f"/api/v1/workers/{worker_id}").json()["status"] == "ONLINE"

    try:
        _wait_for(online, "the worker to come online")
        yield worker
    finally:
        worker.kill()


def _new_session(api: httpx2.Client, origin: str) -> str:
    api.post(
        "/api/v1/workflows",
        json={
            "name": "session_demo",
            "version": "1.0.0",
            "package_ref": "local/session_demo",
            "entrypoint": "run",
            "checksum": "sha256:session_demo",
        },
    ).raise_for_status()
    created = api.post(
        "/api/v1/sessions",
        json={"name": "demo", "workflows": ["session_demo"], "origins": [origin]},
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _submit(api: httpx2.Client, session_id: str, url: str) -> str:
    submitted = api.post(
        "/api/v1/jobs",
        json={
            "workflow": {"name": "session_demo", "version": "1.0.0"},
            "execution": {
                "browser": "chromium",
                "mode": "headless",
                "timeout_seconds": 120,
                "session": {"mode": "persistent", "session_id": session_id},
            },
            "requirements": {},
            "input": {"url": url},
            "retry_policy": {"max_attempts": 1},
        },
    )
    assert submitted.status_code in (201, 202), submitted.text
    return submitted.json()["id"]


def _job(api: httpx2.Client, job_id: str) -> dict[str, Any]:
    return api.get(f"/api/v1/jobs/{job_id}").json()


def _ended(api: httpx2.Client, job_id: str, status: str) -> dict[str, Any]:
    _wait_for(lambda: _job(api, job_id)["status"] in _ENDED, "the job to end")
    job = _job(api, job_id)
    attempts = api.get(f"/api/v1/jobs/{job_id}/attempts").json()["items"]
    assert job["status"] == status, attempts
    return job


def _waits_for_the_session(api: httpx2.Client, job_id: str) -> None:
    _wait_for(
        lambda: _job(api, job_id)["scheduling_reason"] == "SESSION_IN_USE",
        "the job to wait for the session",
    )
    assert _job(api, job_id)["status"] == "QUEUED"
    assert api.get(f"/api/v1/jobs/{job_id}/attempts").json()["items"] == []


def _saved(api: httpx2.Client, session_id: str, version: int) -> None:
    """The upload was checked and is the session's state, and nothing holds it."""

    def done() -> bool:
        found = api.get(f"/api/v1/sessions/{session_id}").json()
        return found["state_version"] == version and found["current_job_id"] is None

    _wait_for(done, f"version {version} of the state")


def _outcomes(api: httpx2.Client, session_id: str) -> list[str]:
    """Of the runs that had the session, oldest first."""
    history = api.get(f"/api/v1/sessions/{session_id}/history").json()["items"]
    return [lease["outcome"] for lease in reversed(history)]


def _job_log(api: httpx2.Client, job_id: str) -> str:
    def logs() -> list[dict[str, Any]]:
        items = api.get(f"/api/v1/jobs/{job_id}/artifacts").json()["items"]
        return [item for item in items if item["artifact_type"] == "log"]

    _wait_for(logs, "the job log")
    [artifact] = logs()
    link = api.get(f"/api/v1/artifacts/{artifact['id']}/download-url").json()
    return httpx2.get(link["url"]).text


def _stored_states(database_url: str, session_id: str) -> list[bytes]:
    engine = create_engine(database_url)
    with engine.connect() as connection:
        tenant_id: UUID = connection.execute(select(Tenant.id)).scalar_one()
    engine.dispose()
    endpoint = urlsplit(os.environ["BROWSERFLEET_TEST_ARTIFACT_ENDPOINT"])
    client = Minio(
        endpoint.netloc,
        access_key=os.environ["BROWSERFLEET_TEST_ARTIFACT_ACCESS_KEY"],
        secret_key=os.environ["BROWSERFLEET_TEST_ARTIFACT_SECRET_KEY"],
        secure=endpoint.scheme == "https",
    )
    states: list[bytes] = []
    for item in client.list_objects(
        "browserfleet-test",
        prefix=f"sessions/{tenant_id}/{session_id}/",
        recursive=True,
    ):
        response = client.get_object("browserfleet-test", str(item.object_name))
        try:
            states.append(response.read())
        finally:
            response.close()
            response.release_conn()
    return states


def _assert_the_cookie_is_nowhere(
    api: httpx2.Client,
    token: str,
    session_id: str,
    job_ids: list[str],
    written: dict[str, str],
    states: list[bytes],
) -> None:
    """``written``: the output of the processes. To it come the job logs of the
    ended jobs that have one, and every API answer about the session and its jobs."""
    for job_id in job_ids:
        path = f"/api/v1/jobs/{job_id}"
        for suffix in ("", "/events", "/attempts", "/artifacts"):
            written[path + suffix] = api.get(path + suffix).text
    for path in (
        f"/api/v1/sessions/{session_id}",
        f"/api/v1/sessions/{session_id}/history",
        "/api/v1/audit-logs",
    ):
        answer = api.get(path)
        assert answer.status_code == 200, answer.text
        written[path] = answer.text
    forms = (token, base64.b64encode(token.encode()).decode().rstrip("="))
    for where, content in written.items():
        assert not any(form in content for form in forms), f"the cookie is in {where}"
    assert states, "no stored state was found to look into"
    for state in states:
        assert state.startswith(b"BFS1")
        assert token.encode() not in state
        # The state is gzipped before it is sealed, so the cookie is not to be
        # seen either way. Only encryption keeps the rest from being unpacked.
        for start in (len(b"BFS1"), len(b"BFS1") + 12):  # without and with nonce
            with pytest.raises((gzip.BadGzipFile, zlib.error, EOFError)):
                gzip.decompress(state[start:])


def _api_output(
    capfd: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> str:
    """What the API, the scheduler and the publisher of this process wrote."""
    # Or a search of it would prove nothing.
    assert any(
        record.name.startswith("browserfleet_api")
        for record in caplog.get_records("call")
    )
    out, err = capfd.readouterr()
    return out + err + caplog.text


def test_the_second_job_uses_the_first_ones_login_and_waits_for_its_turn(
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    chromium: None,
    storage_api: httpx2.Client,
    database_url: str,
    site: Any,
    tmp_path: Path,
) -> None:
    for name in (None, "browserfleet_api", "browserfleet_worker"):
        caplog.set_level(logging.DEBUG, logger=name)
    api = storage_api
    session_id = _new_session(api, site.origin)

    with _worker(api, "session-worker", tmp_path) as worker:
        site.hold()
        first = _submit(api, session_id, f"{site.origin}/slow")
        _wait_for(site.reached.is_set, "the first job to be on the website")
        # The worker has a free slot: only the session keeps this one waiting.
        second = _submit(api, session_id, f"{site.origin}/slow")
        _waits_for_the_session(api, second)
        assert api.get(f"/api/v1/sessions/{session_id}").json()["current_job_id"] == (
            first
        )
        site.release()

        assert _ended(api, first, "SUCCEEDED")["result"]["was_logged_in"] is False
        assert _ended(api, second, "SUCCEEDED")["result"]["was_logged_in"] is True
        assert site.logins == 1
        _saved(api, session_id, 2)

        # A run that fails after the website logged it out changes nothing.
        third = _submit(api, session_id, f"{site.origin}/broken")
        _ended(api, third, "FAILED")
        fourth = _submit(api, session_id, f"{site.origin}/account")
        assert _ended(api, fourth, "SUCCEEDED")["result"]["was_logged_in"] is True
        assert site.logins == 1
        _saved(api, session_id, 3)
        assert _outcomes(api, session_id) == ["saved", "saved", "run_failed", "saved"]

        jobs = [first, second, third, fourth]
        logs = {job_id: _job_log(api, job_id) for job_id in jobs}
    assert '"session.new"' in logs[first]
    assert '"session.restored"' in logs[second]
    assert '"session.restored"' in logs[fourth]

    written = {f"the job log of {job_id}": log for job_id, log in logs.items()}
    written["the worker's output"] = worker.output()
    written["the API's output"] = _api_output(capfd, caplog)
    # Or the search below would prove nothing.
    assert first in written["the worker's output"]
    _assert_the_cookie_is_nowhere(
        api,
        site.token,
        session_id,
        jobs,
        written,
        _stored_states(database_url, session_id),
    )


def test_a_worker_killed_mid_run_leaves_the_last_good_state_usable(
    capfd: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    chromium: None,
    storage_api: httpx2.Client,
    database_url: str,
    site: Any,
    tmp_path: Path,
) -> None:
    for name in (None, "browserfleet_api", "browserfleet_worker"):
        caplog.set_level(logging.DEBUG, logger=name)
    api = storage_api
    session_id = _new_session(api, site.origin)
    engine = create_engine(database_url)

    with _worker(api, "doomed-worker", tmp_path) as doomed:
        first = _submit(api, session_id, f"{site.origin}/account")
        _ended(api, first, "SUCCEEDED")
        _saved(api, session_id, 1)
        first_log = _job_log(api, first)

        site.hold()
        lost = _submit(api, session_id, f"{site.origin}/slow")
        _wait_for(site.reached.is_set, "the second job to be on the website")
        assert site.reached_logged_in, "it was not yet working with the saved login"
        doomed.kill()
        site.release()

    _wait_for(
        lambda: api.get(f"/api/v1/workers/{doomed.id}").json()["status"] == "OFFLINE",
        "the dead worker's socket to be noticed",
    )
    # The lease and the API's age are moved instead of being waited for.
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE job_attempts "
                "SET lease_expires_at = now() - interval '5 seconds'"
            )
        )
        connection.execute(
            text("UPDATE api_instances SET alive_since = now() - interval '2 minutes'")
        )
    _ended(api, lost, "FAILED")
    [attempt] = api.get(f"/api/v1/jobs/{lost}/attempts").json()["items"]
    assert (attempt["status"], attempt["error_code"]) == ("LOST", "WORKER_LOST")

    with _worker(api, "second-worker", tmp_path) as second:
        after = _submit(api, session_id, f"{site.origin}/account")
        # The cut-off browser of a lost run may still act with the login.
        _waits_for_the_session(api, after)
        with engine.begin() as connection:
            aged = connection.execute(
                text(
                    "UPDATE session_leases "
                    "SET released_at = released_at - interval '2 minutes' "
                    "WHERE outcome = 'lost'"
                )
            )
            assert aged.rowcount == 1

        assert _ended(api, after, "SUCCEEDED")["result"]["was_logged_in"] is True
        assert site.logins == 1
        _saved(api, session_id, 2)
        assert _outcomes(api, session_id) == ["saved", "lost", "saved"]
        after_log = _job_log(api, after)
    engine.dispose()
    assert '"session.restored"' in after_log

    written = {
        "the job log of the first run": first_log,
        "the job log of the run after the loss": after_log,
        "the killed worker's output": doomed.output(),
        "the second worker's output": second.output(),
        "the API's output": _api_output(capfd, caplog),
    }
    assert lost in written["the killed worker's output"]
    assert after in written["the second worker's output"]
    _assert_the_cookie_is_nowhere(
        api,
        site.token,
        session_id,
        [first, lost, after],
        written,
        _stored_states(database_url, session_id),
    )
