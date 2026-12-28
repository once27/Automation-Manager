"""The Python SDK against the real API and PostgreSQL (T20-T25).

The application runs under uvicorn with no reachable broker: none of these calls
needs one. This is what notices a server change that would break the SDK.
"""

import base64
import hashlib
import io
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2
import pytest
import uvicorn
from browserfleet import (
    APIError,
    AuthenticationError,
    BrowserFleet,
    ConflictError,
    JobAccepted,
    JobStatus,
    NotFoundError,
    PermissionDeniedError,
    PreconditionFailedError,
    ServerError,
    UnprocessableError,
    WaitTimeoutError,
)
from browserfleet_api.broker.config import URL_ENV
from browserfleet_api.db.models import (
    ApiKey,
    Artifact,
    Job,
    JobAttempt,
    Tenant,
    WorkflowFamily,
)
from browserfleet_api.main import app
from minio import Minio
from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.orm import Session
from test_end_to_end import (
    database_url,  # noqa: F401  # pyright: ignore[reportUnusedImport]  (a fixture)
)

WRITER_KEY = "bf_test_sdk_writer_key_00001"
READER_KEY = "bf_test_sdk_reader_key_00001"
OTHER_KEY = "bf_test_sdk_other_key_000001"
# Nothing listens here; the API serves REST without a broker.
_NO_BROKER = "amqp://nobody:nobody@127.0.0.1:1/"
_INPUT = {"url": "https://example.com/"}
_BUCKET = "browserfleet-test"
_SESSION_SCOPES = ["session:read", "session:write"]


@dataclass
class Server:
    url: str
    engine: Engine

    def client(self, key: str = WRITER_KEY, **options: Any) -> BrowserFleet:
        return BrowserFleet(base_url=self.url, api_key=key, **options)


def _add_keys(engine: Engine) -> None:
    scopes = ["workflow:read", "workflow:write", "job:read", "job:write"]
    with Session(engine) as session:
        first = Tenant(name="SDK", slug=f"sdk-{uuid4().hex}")
        other = Tenant(name="Other", slug=f"other-{uuid4().hex}")
        session.add_all([first, other])
        session.flush()
        for tenant, key, granted in (
            (first, WRITER_KEY, scopes),
            (first, READER_KEY, ["job:read"]),
            (other, OTHER_KEY, scopes),
        ):
            session.add(
                ApiKey(
                    tenant_id=tenant.id,
                    name=key,
                    key_prefix=key[:16],
                    secret_hash=hashlib.sha256(key.encode()).hexdigest(),
                    scopes=granted + (_SESSION_SCOPES if key == WRITER_KEY else []),
                )
            )
        session.commit()


@pytest.fixture
def server(
    database_url: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Iterator[Server]:
    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", database_url)
    monkeypatch.setenv(URL_ENV, _NO_BROKER)
    monkeypatch.delenv("BROWSERFLEET_ARTIFACT_ENDPOINT", raising=False)
    monkeypatch.delenv("BROWSERFLEET_SESSION_KEY_FILE", raising=False)
    if getattr(request, "param", None) == "sessions":
        # Sessions are on only with a key file and artifact storage.
        key_file: Path = request.getfixturevalue("tmp_path") / "session-keys.json"
        key = base64.b64encode(secrets.token_bytes(32)).decode()
        key_file.write_text(json.dumps({"active": "k1", "keys": {"k1": key}}))
        monkeypatch.setenv("BROWSERFLEET_SESSION_KEY_FILE", str(key_file))
    if getattr(request, "param", None) in ("storage", "sessions"):
        endpoint = os.environ.get("BROWSERFLEET_TEST_ARTIFACT_ENDPOINT")
        if not endpoint:
            pytest.skip("set BROWSERFLEET_TEST_ARTIFACT_ENDPOINT to run the MinIO test")
        monkeypatch.setenv("BROWSERFLEET_ARTIFACT_ENDPOINT", endpoint)
        monkeypatch.setenv("BROWSERFLEET_ARTIFACT_BUCKET", _BUCKET)
        for name in ("ACCESS_KEY", "SECRET_KEY"):
            monkeypatch.setenv(
                f"BROWSERFLEET_ARTIFACT_{name}",
                os.environ[f"BROWSERFLEET_TEST_ARTIFACT_{name}"],
            )
    engine = create_engine(database_url)
    _add_keys(engine)
    api = uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning"))
    thread = threading.Thread(target=api.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not api.started:
            assert time.monotonic() < deadline, "the API did not start"
            time.sleep(0.05)
        port = api.servers[0].sockets[0].getsockname()[1]
        yield Server(f"http://127.0.0.1:{port}", engine)
    finally:
        api.should_exit = True
        thread.join(10)
        engine.dispose()


def _register_workflow(server: Server, key: str = WRITER_KEY) -> None:
    response = httpx2.post(
        f"{server.url}/api/v1/workflows",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "name": "demo_extraction",
            "version": "1.0.0",
            "package_ref": "local/demo_extraction",
            "entrypoint": "run",
            "checksum": "sha256:demo",
        },
    )
    assert response.status_code == 201, response.text


def _create(client: BrowserFleet, **changes: Any) -> JobAccepted:
    arguments: dict[str, Any] = {"input": _INPUT, **changes}
    return client.jobs.create("demo_extraction", "1.0.0", **arguments)


def _job_count(server: Server) -> int:
    with Session(server.engine) as session:
        return session.scalar(select(func.count()).select_from(Job)) or 0


class _LoseFirstAnswer(httpx2.BaseTransport):
    """Deliver the first POST to the server, then behave as if no answer came."""

    def __init__(self) -> None:
        self.inner = httpx2.HTTPTransport(trust_env=False)
        self.lost = False

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        response = self.inner.handle_request(request)
        if request.method == "POST" and not self.lost:
            self.lost = True
            response.read()
            response.close()
            raise httpx2.ReadTimeout("the answer was lost", request=request)
        return response

    def close(self) -> None:
        self.inner.close()


def test_a_job_that_is_too_large_is_refused_and_says_so(server: Server) -> None:
    """The client is still sending when the answer comes, and must not lose it."""
    _register_workflow(server)
    with server.client() as client, pytest.raises(APIError) as caught:
        _create(client, input={"text": "x" * 20_000_000}, idempotency_key="record-1")

    error = caught.value
    assert (error.status_code, error.code) == (413, "PAYLOAD_TOO_LARGE")
    assert error.details == {"max_bytes": 1024 * 1024}
    assert error.request_id
    assert not error.outcome_unknown
    assert error.idempotency_key == "record-1"
    assert _job_count(server) == 0

    # The key was not used up, and the client goes on working.
    with server.client() as client:
        _create(client, idempotency_key="record-1")
    assert _job_count(server) == 1


def test_submit_replay_and_key_reuse(server: Server) -> None:
    _register_workflow(server)
    with server.client() as client:
        first = _create(
            client,
            idempotency_key="record-1",
            execution={"mode": "headless", "session": {"mode": "ephemeral"}},
            requirements={"platforms": ["linux"]},
            retry_policy={"max_attempts": 2},
            artifacts={"screenshots": "on_failure"},
        )
        replay = _create(
            client,
            idempotency_key="record-1",
            execution={"mode": "headless", "session": {"mode": "ephemeral"}},
            requirements={"platforms": ["linux"]},
            retry_policy={"max_attempts": 2},
            artifacts={"screenshots": "on_failure"},
        )
        with pytest.raises(ConflictError) as reused:
            _create(client, idempotency_key="record-1")

        assert replay.id == first.id
        assert first.status == JobStatus.QUEUED
        assert reused.value.code == "IDEMPOTENCY_KEY_REUSED"
        assert reused.value.request_id
        assert _job_count(server) == 1


def test_a_lost_answer_does_not_make_a_second_job(server: Server) -> None:
    _register_workflow(server)
    lossy = _LoseFirstAnswer()

    with server.client(_transport=lossy) as client:
        job = _create(client)

    assert lossy.lost
    assert job.status == JobStatus.QUEUED
    assert _job_count(server) == 1


@pytest.mark.parametrize("attempt", range(5))
def test_two_submissions_at_once_with_one_key_make_one_job(
    server: Server, attempt: int
) -> None:
    del attempt  # repeated because the two must really overlap now and then
    _register_workflow(server)
    together = threading.Barrier(2)

    def submit(_: int) -> str:
        with server.client() as client:
            together.wait(10)
            return str(_create(client, idempotency_key="record-2").id)

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(submit, range(2))

    assert first == second
    assert _job_count(server) == 1


@pytest.mark.xfail(
    strict=True,
    raises=ConflictError,
    reason=(
        "server bug: a very large float in the input is stored as an exact number, "
        "read back as an int, and no longer equals the replayed request"
    ),
)
def test_a_replay_with_a_very_large_float_returns_the_job(server: Server) -> None:
    _register_workflow(server)
    with server.client() as client:
        values = {"url": "https://example.com/", "large": 1e300}
        first = _create(client, idempotency_key="record-3", input=values)
        assert _create(client, idempotency_key="record-3", input=values).id == first.id


def test_read_list_events_and_attempts(server: Server) -> None:
    _register_workflow(server)
    with server.client() as client:
        ids = [_create(client).id for _ in range(3)]

        job = client.jobs.get(ids[0])
        everything = client.jobs.list()
        page = client.jobs.list(
            status=JobStatus.QUEUED,
            workflow_id=job.workflow_family_id,
            limit=2,
            offset=2,
        )
        events = client.jobs.events(ids[0])
        attempts = client.jobs.attempts(ids[0], limit=5)

    assert job.input == _INPUT
    assert job.result is None
    assert (job.workflow_name, job.workflow_version) == ("demo_extraction", "1.0.0")
    assert [item.id for item in everything.items] == ids  # oldest first
    assert ([item.id for item in page.items], page.limit, page.offset) == (
        ids[2:],
        2,
        2,
    )
    assert [event.event_type for event in events.items] == ["job.queued"]
    assert (attempts.items, attempts.limit) == ([], 5)


def test_cancel_with_current_and_stale_versions(server: Server) -> None:
    _register_workflow(server)
    with server.client() as client:
        first, second = _create(client), _create(client)

        cancelled = client.jobs.cancel(first.id, version=first.version)
        with pytest.raises(PreconditionFailedError) as stale:
            client.jobs.cancel(first.id, version=first.version)
        unversioned = client.jobs.cancel(second.id)
        again = client.jobs.cancel(second.id)

    assert cancelled.status == JobStatus.CANCELLED
    assert cancelled.version > first.version
    assert stale.value.code == "JOB_VERSION_MISMATCH"
    assert not stale.value.outcome_unknown
    assert unversioned.status == again.status == JobStatus.CANCELLED


def test_cancel_whose_answer_was_lost_is_reported_as_done(server: Server) -> None:
    """The resent request gets 412, since the server checks the version first."""
    _register_workflow(server)
    with server.client() as client:
        submitted = _create(client)
    lossy = _LoseFirstAnswer()

    with server.client(_transport=lossy) as client:
        result = client.jobs.cancel(submitted.id, version=submitted.version)
        events = client.jobs.events(submitted.id)

    assert lossy.lost
    assert result.status == JobStatus.CANCELLED
    assert [e.event_type for e in events.items].count("job.cancelled") == 1


def _fail(server: Server, job_id: Any) -> int:
    """Leave the job as a failed first attempt would."""
    with Session(server.engine) as session:
        job = session.scalars(select(Job).where(Job.id == job_id)).one()
        job.status = "FAILED"
        job.version += 1
        job.attempt_count = 1
        session.add(
            JobAttempt(
                tenant_id=job.tenant_id,
                job_id=job.id,
                attempt_number=1,
                dispatch_id=uuid4(),
                lease_id=uuid4(),
                status="failed",
                error_code="SYNTHETIC_FAILURE",
            )
        )
        session.commit()
        return job.version


def test_retry_a_failed_job(server: Server) -> None:
    _register_workflow(server)
    with server.client() as client:
        submitted = _create(client, retry_policy={"max_attempts": 2})
        with pytest.raises(ConflictError):
            client.jobs.retry(submitted.id, version=submitted.version)
        version = _fail(server, submitted.id)
        with pytest.raises(PreconditionFailedError):
            client.jobs.retry(submitted.id, version=submitted.version)

        retried = client.jobs.retry(submitted.id, version=version)
        [attempt] = client.jobs.attempts(submitted.id).items

    assert retried.status == JobStatus.QUEUED
    assert attempt.error_code == "SYNTHETIC_FAILURE"


def test_refusals_from_the_real_api_become_typed_errors(server: Server) -> None:
    _register_workflow(server)
    with server.client() as client:
        submitted = _create(client)

        with (
            server.client("bf_test_sdk_wrong_key_000001") as wrong,
            pytest.raises(AuthenticationError) as unauthenticated,
        ):
            wrong.jobs.get(submitted.id)
        with (
            server.client(READER_KEY) as reader,
            pytest.raises(PermissionDeniedError) as forbidden,
        ):
            _create(reader)
        with server.client(OTHER_KEY) as other:
            for call in (other.jobs.get, other.jobs.events, other.jobs.cancel):
                with pytest.raises(NotFoundError) as theirs:
                    call(submitted.id)
                assert theirs.value.code == "JOB_NOT_FOUND"
            assert other.jobs.list().items == []
        with pytest.raises(NotFoundError) as unknown:
            client.jobs.get(uuid4())
        with pytest.raises(UnprocessableError) as invalid:
            client.jobs.list(limit=0)

    assert unauthenticated.value.code == "INVALID_API_KEY"
    assert forbidden.value.code == "INSUFFICIENT_SCOPE"
    assert unknown.value.code == "JOB_NOT_FOUND"
    assert invalid.value.code == "VALIDATION_ERROR"
    assert invalid.value.details is not None
    assert invalid.value.details["errors"][0]["location"] == ["query", "limit"]


def test_a_disabled_workflow_is_refused(server: Server) -> None:
    _register_workflow(server)
    with Session(server.engine) as session:
        session.scalars(select(WorkflowFamily)).one().enabled = False
        session.commit()

    with server.client() as client, pytest.raises(ConflictError) as refused:
        _create(client)

    assert refused.value.code == "WORKFLOW_DISABLED"


def test_wait_returns_a_cancelled_job_and_times_out_on_a_queued_one(
    server: Server,
) -> None:
    _register_workflow(server)
    with server.client() as client:
        cancelled, queued = _create(client), _create(client)
        client.jobs.cancel(cancelled.id)

        finished = client.jobs.wait(cancelled.id, timeout=10)
        started = time.monotonic()
        with pytest.raises(WaitTimeoutError) as caught:
            client.jobs.wait(queued.id, timeout=2, poll_interval=0.2)
        waited = time.monotonic() - started
        left = client.jobs.get(queued.id)

    assert finished.status == JobStatus.CANCELLED
    assert 2 <= waited < 10
    assert caught.value.job is not None
    assert caught.value.job.status == left.status == JobStatus.QUEUED
    assert left.version == queued.version  # waiting changed nothing


def test_artifacts_without_storage_say_so(server: Server) -> None:
    _register_workflow(server)
    with server.client() as client:
        job = _create(client)
        artifact_id = _add_artifact(server, job.id, b"png", "tenants/unused")
        with pytest.raises(ServerError) as caught:
            client.artifacts.download_url(artifact_id)
    assert caught.value.code == "ARTIFACT_STORAGE_UNAVAILABLE"


def test_a_trace_needs_a_key_with_its_scope(server: Server) -> None:
    """The permission is asked for before storage, which this server does not have."""
    _register_workflow(server)
    with Session(server.engine) as session:
        for key in session.scalars(select(ApiKey).where(ApiKey.name == READER_KEY)):
            key.scopes = ["job:read", "trace:read"]
        session.commit()
    with server.client() as client:
        job = _create(client)
        trace_id = _add_artifact(server, job.id, b"PK", "tenants/unused", kind="trace")
        [trace] = client.artifacts.list(job.id)
        assert (trace.id, trace.artifact_type) == (trace_id, "trace")
        with pytest.raises(PermissionDeniedError) as refused:
            client.artifacts.download_url(trace_id)
    assert refused.value.code == "INSUFFICIENT_SCOPE"
    with server.client(READER_KEY) as reader, pytest.raises(ServerError) as caught:
        reader.artifacts.download_url(trace_id)
    assert caught.value.code == "ARTIFACT_STORAGE_UNAVAILABLE"


def _add_artifact(
    server: Server, job_id: Any, data: bytes, key: str, *, kind: str = "screenshot"
) -> Any:
    with Session(server.engine) as session:
        job = session.scalars(select(Job).where(Job.id == job_id)).one()
        artifact = Artifact(
            tenant_id=job.tenant_id,
            job_id=job.id,
            artifact_type=kind,
            object_key=key,
            content_type="image/png",
            size_bytes=len(data),
            checksum=f"sha256:{hashlib.sha256(data).hexdigest()}",
        )
        session.add(artifact)
        session.commit()
        return artifact.id


def _storage() -> Minio:
    endpoint = urlsplit(os.environ["BROWSERFLEET_TEST_ARTIFACT_ENDPOINT"])
    return Minio(
        endpoint.netloc,
        access_key=os.environ["BROWSERFLEET_TEST_ARTIFACT_ACCESS_KEY"],
        secret_key=os.environ["BROWSERFLEET_TEST_ARTIFACT_SECRET_KEY"],
        secure=endpoint.scheme == "https",
        region="us-east-1",
    )


@pytest.mark.parametrize("server", ["storage"], indirect=True)
def test_list_and_download_an_artifact_from_real_storage(
    server: Server, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    data = b"\x89PNG\r\n\x1a\n" + os.urandom(200_000)
    key = f"tenants/sdk-test/{uuid4().hex}.png"
    storage = _storage()
    if not storage.bucket_exists(_BUCKET):
        storage.make_bucket(_BUCKET)
    storage.put_object(_BUCKET, key, io.BytesIO(data), len(data))
    _register_workflow(server)
    try:
        with server.client() as client:
            job = _create(client)
            _add_artifact(server, job.id, data, key)

            [artifact] = client.artifacts.list(job.id)
            # Every logger, as a developer chasing a problem would set it.
            caplog.set_level(logging.DEBUG)
            link = client.artifacts.download_url(artifact.id)
            target = client.artifacts.download(artifact, tmp_path / "shot.png")

            with server.client(OTHER_KEY) as other:
                with pytest.raises(NotFoundError) as job_hidden:
                    other.artifacts.list(job.id)
                with pytest.raises(NotFoundError) as artifact_hidden:
                    other.artifacts.download_url(artifact.id)
    finally:
        storage.remove_object(_BUCKET, key)

    assert artifact.artifact_type == "screenshot"
    assert target.read_bytes() == data
    assert job_hidden.value.code == "JOB_NOT_FOUND"
    assert artifact_hidden.value.code == "ARTIFACT_NOT_FOUND"
    signature = urlsplit(link.url).query.split("X-Amz-Signature=")[1].split("&")[0]
    # What this process logged as a client of storage. The storage SDK inside the
    # API, which signed the link, is not the client under test.
    ours = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith(("httpx2", "httpcore2", "browserfleet"))
    )
    assert "download-url" in ours  # the client's requests were captured
    assert signature not in ours


@pytest.mark.parametrize("server", ["sessions"], indirect=True)
def test_the_session_methods_against_the_real_api(server: Server) -> None:
    _register_workflow(server)
    with server.client() as client:
        made = client.sessions.create(
            "portal",
            workflows=["demo_extraction"],
            origins=["https://portal.example.com"],
        )
        found = client.sessions.get(made.id)
        listed = client.sessions.list(limit=5)
        runs = client.sessions.history(made.id, limit=5)
        reset = client.sessions.reset(made.id)
        revoked = client.sessions.revoke(made.id)
        with server.client(OTHER_KEY) as other, pytest.raises(PermissionDeniedError):
            other.sessions.get(made.id)

    assert found == made
    assert (made.status, made.state_version) == ("available", None)
    assert [item.id for item in listed.items] == [made.id]
    assert (runs.items, runs.limit) == ([], 5)
    assert reset.status == "available"
    assert revoked.status == "revoked" and revoked.revoked_at is not None
