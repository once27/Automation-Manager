# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""The job log, uploaded once the job has its result, and the path it takes."""

import asyncio
import hashlib
import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import httpx2
import pytest
from artifact_support import Bucket, bucket, put
from browserfleet_api.artifacts import retention, storage
from browserfleet_api.artifacts.keys import (
    artifact_object_key,
    kind_artifact_id,
    upload_key,
)
from browserfleet_api.artifacts.kinds import KIND_RULES, ArtifactKind
from browserfleet_api.artifacts.retention import ArtifactCleanUp
from browserfleet_api.artifacts.storage import (
    ArtifactStore,
    ChecksumMismatchError,
    StorageUnavailableError,
    StoredObject,
    UploadRefusedError,
)
from browserfleet_api.db.models import (
    Artifact,
    Job,
    JobAttempt,
    JobEvent,
    Tenant,
    WorkerCredential,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs.dispatch_message import build_payload, reserve_upload_room
from browserfleet_api.workers import job_artifacts
from browserfleet_api.workers.job_artifacts import JobArtifacts, record_uploads
from browserfleet_api.workers.protocol import JobArtifactsPayload, server_envelope
from browserfleet_api.workers.service import WorkerPrincipal
from fastapi.testclient import TestClient
from log_support import Lines, clean_logging, lines
from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session
from test_phase4_dispatch import (
    AUTH,
    FEATURES,
    Seed,
    _dispatch,
    _heartbeat_applied,
    _register,
    _report,
    _send_heartbeat,
    _wait_until,
    api_client,
    migrated_engine,
    seed,
)
from test_phase5_leases import _accept, _answer, _attempts, _job, _send
from test_phase6_cancellation import _connect
from test_phase6_loss import _lose, _silent

__all__ = [
    "api_client",
    "bucket",
    "clean_logging",
    "lines",
    "migrated_engine",
    "seed",
]

UPLOADS = [*FEATURES, "job.artifacts"]
LOG = '{"event":"run.accepted","message":"é"}\n'.encode()
OTHER = LOG.replace(b"accepted", b"ACCEPTED")  # as long
RULES = KIND_RULES[ArtifactKind.LOG]
Execution = dict[str, Any]


def _sha256(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _use(client: TestClient, store: object) -> None:
    cast(Any, client.app).state.artifact_store = store


def _rows(engine: Engine) -> list[Artifact]:
    with Session(engine) as session:
        return list(session.scalars(select(Artifact)))


def _files(execution: Execution, data: bytes = LOG, **changes: Any) -> dict[str, Any]:
    file = {
        "kind": "log",
        "size_bytes": len(data),
        "checksum": _sha256(data),
        **changes,
    }
    return {**execution, "files": [file]}


def _finish(client: TestClient, websocket: Any, seed: Seed) -> Execution:
    """The seeded job, run to its acknowledged result."""
    _register(websocket, seed.worker_id, features=UPLOADS)
    execution, answer = _accept(
        websocket, seed, _dispatch(client, websocket, seed.job_id)
    )
    assert answer["granted"] is True
    _send(websocket, seed, "job.completed", _report("job.completed", execution))
    _answer(websocket, "job.report.ack")
    return execution


def _ask(websocket: Any, seed: Seed, payload: dict[str, Any]) -> list[dict[str, str]]:
    """The links given for these files."""
    sent = _send(websocket, seed, "job.artifacts.ready", payload)
    answer = _answer(websocket, "job.artifact.upload_url")
    assert (answer["message_id"], answer["job_id"]) == (sent, payload["job_id"])
    return answer["uploads"]


def _confirm(websocket: Any, seed: Seed, payload: dict[str, Any]) -> None:
    sent = _send(websocket, seed, "job.artifacts.uploaded", payload)
    assert _answer(websocket, "job.report.ack") == {
        "message_id": sent,
        "job_id": payload["job_id"],
    }


def _still_open(websocket: Any, engine: Engine, seed: Seed) -> None:
    _send_heartbeat(websocket, seed, 0.4)
    _wait_until(engine, _heartbeat_applied(seed, 0.4))


def _events(lines: Lines, event: str) -> list[dict[str, Any]]:
    return [line for line in lines.all() if line.get("event") == event]


def _principal(engine: Engine, seed: Seed) -> WorkerPrincipal:
    with Session(engine) as session:
        credential = session.scalars(select(WorkerCredential)).one()
        return WorkerPrincipal(
            tenant_id=credential.tenant_id,
            worker_id=seed.worker_id,
            credential_id=credential.id,
        )


def _key(engine: Engine, seed: Seed) -> str:
    [attempt] = _attempts(engine, seed.job_id)
    return artifact_object_key(
        tenant_id=attempt.tenant_id,
        job_id=attempt.job_id,
        attempt_id=attempt.id,
        artifact_id=kind_artifact_id(attempt.id, ArtifactKind.LOG),
    )


# ------------------------------------------------------------------ the whole path


def test_a_log_is_recorded_and_its_tenant_can_download_it(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, bucket: Bucket
) -> None:
    _use(api_client, bucket.store())
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        [link] = _ask(websocket, seed, _files(execution))
        assert link["kind"] == "log"
        assert put(link["url"], LOG) == 200
        _confirm(websocket, seed, _files(execution))

    [attempt] = _attempts(migrated_engine, seed.job_id)
    listed = api_client.get(f"/api/v1/jobs/{seed.job_id}/artifacts", headers=AUTH)
    [item] = listed.json()["items"]
    assert {name: item[name] for name in item if name not in ("id", "created_at")} == {
        "attempt_id": str(attempt.id),
        "artifact_type": "log",
        "content_type": "text/plain; charset=utf-8",
        "size_bytes": len(LOG),
        "checksum": _sha256(LOG),
        "retention_until": None,
    }
    url = api_client.get(
        f"/api/v1/artifacts/{item['id']}/download-url", headers=AUTH
    ).json()["url"]
    served = httpx2.get(url)
    assert served.content == LOG
    assert served.headers["content-type"] == "text/plain; charset=utf-8"
    # Never shown as a page of the storage's address.
    assert served.headers["content-disposition"] == "attachment"


def test_a_link_writes_only_its_holding_key(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, bucket: Bucket
) -> None:
    _use(api_client, bucket.store())
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        [link] = _ask(websocket, seed, _files(execution))
        assert put(link["url"], LOG) == 200
        key = _key(migrated_engine, seed)
        assert bucket.names() == {upload_key(key)}
        _confirm(websocket, seed, _files(execution))
        assert bucket.names() == {upload_key(key), key}

        assert put(link["url"], OTHER) == 200

    assert bucket.read(key) == LOG
    assert httpx2.get(link["url"]).status_code == 403
    assert "X-Amz-Expires=900" in link["url"]


# ----------------------------------------------------------------------- dispatch


@pytest.mark.parametrize(
    ("features", "storage_on", "offered"),
    [(FEATURES, True, False), (UPLOADS, True, True), (UPLOADS, False, False)],
    ids=["older", "newer", "storage-off"],
)
def test_an_older_worker_gets_the_same_dispatch(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    bucket: Bucket,
    features: list[str],
    storage_on: bool,
    offered: bool,
) -> None:
    """It would refuse the whole dispatch over a name it does not know."""
    del migrated_engine
    _use(api_client, bucket.store() if storage_on else None)
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=features)
        dispatch = _dispatch(api_client, websocket, seed.job_id)

    assert ("artifact_kinds" in dispatch) is offered
    assert dispatch.get("artifact_kinds", ["log"]) == ["log"]


def test_the_size_check_leaves_room_for_the_kinds() -> None:
    payload = build_payload(
        job_id=uuid4(),
        attempt_number=1,
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        lease_expires_at=datetime.now(UTC),
        workflow_name="demo_extraction",
        workflow_version="1.0.0",
        execution_config={},
        timeout_seconds=30,
        input_payload={},
        artifact_policy={"screenshots": "never"},
    )

    reserve_upload_room(payload)

    assert payload.model_dump(mode="json")["artifact_kinds"] == list(ArtifactKind)


# -------------------------------------------------------------------- who gets links


def _other(name: str) -> Callable[[Engine, Seed, dict[str, Any]], None]:
    def change(engine: Engine, seed: Seed, payload: dict[str, Any]) -> None:
        payload[name] = str(uuid4())

    return change


def _attempt_is(**values: Any) -> Callable[[Engine, Seed, dict[str, Any]], None]:
    def change(engine: Engine, seed: Seed, payload: dict[str, Any]) -> None:
        with Session(engine) as session, session.begin():
            session.execute(
                update(JobAttempt)
                .where(JobAttempt.job_id == seed.job_id)
                .values(**values)
            )

    return change


def _another_workers(engine: Engine, seed: Seed, payload: dict[str, Any]) -> None:
    from scheduling_support import make_worker

    with Session(engine) as session, session.begin():
        tenant = session.scalars(select(Tenant)).one()
        other = make_worker(session, tenant, name="other").id
        session.execute(update(JobAttempt).values(worker_id=other))


def _suspended(engine: Engine, seed: Seed, payload: dict[str, Any]) -> None:
    with Session(engine) as session, session.begin():
        session.execute(update(Tenant).values(status="suspended"))


def _revoked(engine: Engine, seed: Seed, payload: dict[str, Any]) -> None:
    with Session(engine) as session, session.begin():
        session.execute(update(WorkerCredential).values(revoked_at=func.now()))


def _file(**changes: Any) -> Callable[[Engine, Seed, dict[str, Any]], None]:
    def change(engine: Engine, seed: Seed, payload: dict[str, Any]) -> None:
        payload["files"][0].update(changes)

    return change


@pytest.mark.parametrize(
    "change",
    [
        _other("job_id"),
        _other("dispatch_id"),
        _other("lease_id"),
        _other("execution_id"),
        _another_workers,
        _attempt_is(status="RUNNING"),
        _attempt_is(created_at=func.now() - timedelta(hours=25)),
        _suspended,
        _revoked,
        _file(size_bytes=0),
        _file(size_bytes=RULES.max_bytes + 1),
        _file(kind="trace"),
        _file(kind="screenshot"),
    ],
    ids=[
        "job",
        "dispatch",
        "lease",
        "execution",
        "worker",
        "running",
        "old",
        "suspended",
        "revoked",
        "empty",
        "large",
        "unknown-kind",
        "screenshot",
    ],
)
def test_a_worker_gets_links_only_for_its_own_runs(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    bucket: Bucket,
    change: Callable[[Engine, Seed, dict[str, Any]], None],
) -> None:
    """And only for a file that could be recorded. No link, but an answer."""
    _use(api_client, bucket.store())
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        asked = _files(execution)
        assert len(_ask(websocket, seed, asked)) == 1
        change(migrated_engine, seed, asked)

        assert _ask(websocket, seed, asked) == []


@pytest.mark.parametrize(
    ("change", "recorded", "logged"),
    [
        (_suspended, False, 1),
        (_revoked, False, 1),
        (_file(size_bytes=0), False, 1),
        (_file(size_bytes=RULES.max_bytes + 1), False, 1),
        (_file(kind="trace"), False, 0),
        (_file(), True, 0),
        (_suspended, True, 0),
    ],
    ids=[
        "suspended",
        "revoked",
        "empty",
        "large",
        "unknown-kind",
        "recorded",
        "recorded-suspended",
    ],
)
def test_a_refused_link_is_logged(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    bucket: Bucket,
    lines: Lines,
    change: Callable[[Engine, Seed, dict[str, Any]], None],
    recorded: bool,
    logged: int,
) -> None:
    """But not a repeated request, nor a kind that only a newer worker knows."""
    _use(api_client, bucket.store())
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        asked = _files(execution)
        if recorded:
            [link] = _ask(websocket, seed, asked)
            put(link["url"], LOG)
            _confirm(websocket, seed, asked)
        change(migrated_engine, seed, asked)
        assert _ask(websocket, seed, asked) == []

    refused = _events(lines, "artifact.refused")
    assert [line["job_id"] for line in refused] == [str(seed.job_id)] * logged
    if not logged:
        assert "gets no upload link" not in lines.text


def test_switching_off_stops_waiting_uploads(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rule is asked again: what it allowed at dispatch may be withdrawn."""
    asked: list[UUID] = []

    def none(session: Session, job: Job) -> tuple[ArtifactKind, ...]:
        asked.append(job.id)
        return ()

    _use(api_client, bucket.store())
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        monkeypatch.setattr(job_artifacts, "artifact_kinds", none)
        assert _ask(websocket, seed, _files(execution)) == []

    assert asked == [seed.job_id]


def test_there_is_no_link_for_a_file_that_is_recorded(
    api_client: TestClient, seed: Seed, bucket: Bucket
) -> None:
    _use(api_client, bucket.store())
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        [link] = _ask(websocket, seed, _files(execution))
        put(link["url"], LOG)
        _confirm(websocket, seed, _files(execution))

        assert _ask(websocket, seed, _files(execution)) == []


def test_a_late_run_can_upload(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, bucket: Bucket
) -> None:
    """It was declared lost while its worker was away, and reports now."""
    _use(api_client, bucket.store())
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=UPLOADS)
        execution, _ = _accept(
            websocket, seed, _dispatch(api_client, websocket, seed.job_id)
        )
        websocket.close()
    _silent(migrated_engine, seed.job_id)
    assert _lose(migrated_engine) == 1

    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=UPLOADS)
        _send(websocket, seed, "job.completed", _report("job.completed", execution))
        _answer(websocket, "job.report.ack")
        [link] = _ask(websocket, seed, _files(execution))
        put(link["url"], LOG)
        _confirm(websocket, seed, _files(execution))

    assert [row.artifact_type for row in _rows(migrated_engine)] == ["log"]


# ----------------------------------------------------------------- what is recorded


@pytest.mark.parametrize(
    ("uploaded", "declared", "event"),
    [
        (OTHER, _files({}, LOG), "artifact.checksum_mismatch"),
        (LOG + b"more\n", _files({}, LOG), "artifact.checksum_mismatch"),
        (LOG, _files({}, LOG, checksum="nonsense"), "artifact.checksum_mismatch"),
        (LOG, _files({}, LOG, checksum=None), "artifact.checksum_mismatch"),
        (b"\xff\xfe" + LOG, _files({}, b"\xff\xfe" + LOG), "artifact.refused"),
        (LOG + b"\xc3", _files({}, LOG + b"\xc3"), "artifact.refused"),
        (None, _files({}, LOG), "artifact.refused"),
    ],
    ids=["other", "longer", "malformed", "null", "not-utf8", "cut-short", "absent"],
)
def test_wrong_files_are_not_recorded(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    bucket: Bucket,
    lines: Lines,
    uploaded: bytes | None,
    declared: dict[str, Any],
    event: str,
) -> None:
    """But acknowledged, so that the worker does not ask for ever."""
    _use(api_client, bucket.store())
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        [link] = _ask(websocket, seed, _files(execution))
        if uploaded is not None:
            assert put(link["url"], uploaded) == 200
        _confirm(websocket, seed, {**execution, **declared})
        _still_open(websocket, migrated_engine, seed)

    assert _rows(migrated_engine) == []
    # Nothing was copied to where recorded files are.
    assert _key(migrated_engine, seed) not in bucket.names()
    [line] = [
        one for one in lines.all() if one.get("event", "").startswith("artifact.")
    ]
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (line["event"], line["level"]) == (event, "WARNING")
    assert (line["job_id"], line["attempt_id"]) == (str(seed.job_id), str(attempt.id))
    assert _sha256(LOG).removeprefix("sha256:") not in lines.text
    assert _job(migrated_engine, seed.job_id).status == "SUCCEEDED"


def test_a_file_over_its_limit_is_refused(
    bucket: Bucket, seed: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    del seed
    store = bucket.store()
    data = b"x" * (RULES.max_bytes + 1)
    put(store.upload_url("a", expires=timedelta(minutes=1)), data)

    with pytest.raises(UploadRefusedError, match="its size is"):
        store.take("a", RULES, size_bytes=len(data), checksum=_sha256(data))

    data = b"x" * RULES.max_bytes
    put(store.upload_url("a", expires=timedelta(minutes=1)), data)
    taken = store.take("a", RULES, size_bytes=len(data), checksum=_sha256(data))
    assert taken == StoredObject(len(data), _sha256(data), bucket.name)
    monkeypatch.setattr(storage, "UPLOAD_ACCEPTED_FOR", timedelta(seconds=-60))
    with pytest.raises(UploadRefusedError, match="too long ago"):
        store.take("a", RULES, size_bytes=len(data), checksum=_sha256(data))


def test_a_repeated_confirmation_records_once(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, bucket: Bucket
) -> None:
    _use(api_client, bucket.store())
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        [link] = _ask(websocket, seed, _files(execution))
        put(link["url"], LOG)
        _confirm(websocket, seed, _files(execution))
        # Someone else who holds the link; then the worker, which lost the answer.
        put(link["url"], OTHER)
        websocket.close()
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=UPLOADS)
        _confirm(websocket, seed, _files(execution))

    [row] = _rows(migrated_engine)
    assert row.checksum == _sha256(bucket.read(row.object_key)) == _sha256(LOG)


def test_two_checks_at_once_record_one(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As in two API processes: both have read the upload when the first writes."""
    store = bucket.store()
    _use(api_client, store)
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        [link] = _ask(websocket, seed, _files(execution))
        put(link["url"], LOG)
    take = store.take
    both = threading.Barrier(2)

    def together(*args: Any, **kwargs: Any) -> StoredObject:
        found = take(*args, **kwargs)
        both.wait(10)
        return found

    monkeypatch.setattr(store, "take", together)
    answers: list[Any] = []

    def check() -> None:
        answers.append(
            record_uploads(
                create_session_factory(migrated_engine),
                _principal(migrated_engine, seed),
                store,
                uuid4(),
                JobArtifactsPayload.model_validate(_files(execution)),
            )
        )

    threads = [threading.Thread(target=check) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)

    assert [answer.message_type for answer in answers] == ["job.report.ack"] * 2
    assert len(_rows(migrated_engine)) == 1


def test_a_check_that_comes_after_the_record_does_not_change_the_file(
    bucket: Bucket,
) -> None:
    """Another process may have recorded it, and the link still writes."""
    store = bucket.store()
    link = store.upload_url("a", expires=timedelta(minutes=1))
    put(link, LOG)
    store.take("a", RULES, size_bytes=len(LOG), checksum=_sha256(LOG))
    put(link, OTHER)

    with pytest.raises(ChecksumMismatchError):
        store.take("a", RULES, size_bytes=len(LOG), checksum=_sha256(LOG))

    assert bucket.read("a") == LOG


def test_an_upload_replaced_after_it_was_read_is_not_copied(
    bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = bucket.store()
    link = store.upload_url("a", expires=timedelta(minutes=1))
    put(link, LOG)
    digest = store._digest

    def replaced(key: str, *args: Any) -> tuple[str, str]:
        found = digest(key, *args)
        put(link, OTHER)
        return found

    monkeypatch.setattr(store, "_digest", replaced)

    with pytest.raises(UploadRefusedError, match="PreconditionFailed"):
        store.take("a", RULES, size_bytes=len(LOG), checksum=_sha256(LOG))

    assert bucket.names() == {"uploads/a"}


def test_a_job_deleted_meanwhile_has_no_file(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
    lines: Lines,
) -> None:
    store = bucket.store()
    _use(api_client, store)
    take = store.take

    def deleted(*args: Any, **kwargs: Any) -> StoredObject:
        found = take(*args, **kwargs)
        with Session(migrated_engine) as session, session.begin():
            for table in (JobEvent, JobAttempt):
                session.execute(delete(table).where(table.job_id == seed.job_id))
            session.execute(delete(Job).where(Job.id == seed.job_id))
        return found

    monkeypatch.setattr(store, "take", deleted)
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        [link] = _ask(websocket, seed, _files(execution))
        put(link["url"], LOG)
        _confirm(websocket, seed, _files(execution))

    assert _rows(migrated_engine) == []
    assert len(_events(lines, "artifact.refused")) == 1


def test_the_expiry_is_that_of_the_tenant(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, bucket: Bucket
) -> None:
    _use(api_client, bucket.store())
    with Session(migrated_engine) as session, session.begin():
        session.execute(update(Tenant).values(artifact_retention_days=3))
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        [link] = _ask(websocket, seed, _files(execution))
        put(link["url"], LOG)
        _confirm(websocket, seed, _files(execution))

    [row] = _rows(migrated_engine)
    assert row.retention_until is not None
    assert row.retention_until - row.created_at == timedelta(days=3)


@pytest.mark.parametrize("confirmed", [True, False])
def test_an_upload_is_cleaned_up(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
    confirmed: bool,
) -> None:
    """At the next pass once it is recorded, and after a day if it never was."""
    store = bucket.store()
    _use(api_client, store)
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        [link] = _ask(websocket, seed, _files(execution))
        put(link["url"], LOG)
        if confirmed:
            _confirm(websocket, seed, _files(execution))
    if not confirmed:
        monkeypatch.setattr(retention, "UPLOAD_KEPT_FOR", timedelta(seconds=-60))

    ArtifactCleanUp(create_session_factory(migrated_engine), store)()

    assert bucket.names() == ({_key(migrated_engine, seed)} if confirmed else set())


# ----------------------------------------------------------- storage slow or down


class _Slow:
    """Storage whose reads wait, then find the file or get no answer."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.reading = threading.Event()
        self.answers = threading.Event()

    def ensure_bucket(self) -> bool:
        return True

    def upload_url(self, key: str, *, expires: timedelta) -> str:
        return f"http://storage.test/{key}"

    def take(
        self, key: str, *args: Any, size_bytes: int, checksum: str
    ) -> StoredObject:
        self.reading.set()
        assert self.answers.wait(10)
        if self.error is not None:
            raise self.error
        return StoredObject(size_bytes, checksum, "artifacts")


def test_storage_down_costs_only_the_file(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    down = ArtifactStore(
        endpoint="http://127.0.0.1:9",
        worker_endpoint="http://127.0.0.1:9",
        access_key="test",
        secret_key="test-secret",
        bucket="test",
    )
    slow = _Slow()
    _use(api_client, slow)
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        websocket.close()
    _use(api_client, down)
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=UPLOADS)

        assert _ask(websocket, seed, _files(execution)) == []

        _still_open(websocket, migrated_engine, seed)
    assert _job(migrated_engine, seed.job_id).status == "SUCCEEDED"


def test_no_answer_from_storage_is_no_answer_to_the_worker(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, lines: Lines
) -> None:
    """The upload is still there: the worker asks again, and is then answered."""
    store = _Slow(StorageUnavailableError("down"))
    store.answers.set()
    _use(api_client, store)
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        _send(websocket, seed, "job.artifacts.uploaded", _files(execution))
        _wait_until(
            migrated_engine, lambda _: "its worker will ask again" in lines.text
        )
        store.error = None
        # The next message from the server is the answer to this one.
        _confirm(websocket, seed, _files(execution))

    assert len(_rows(migrated_engine)) == 1


def test_an_unexpected_error_is_logged_and_not_answered(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, lines: Lines
) -> None:
    store = _Slow(RuntimeError("bug"))
    store.answers.set()
    _use(api_client, store)
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        _send(websocket, seed, "job.artifacts.uploaded", _files(execution))
        _wait_until(
            migrated_engine, lambda _: "could not handle the files" in lines.text
        )
        store.error = None
        _confirm(websocket, seed, _files(execution))


def test_a_slow_check_does_not_hold_up_the_socket(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    store = _Slow()
    _use(api_client, store)
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        sent = _send(websocket, seed, "job.artifacts.uploaded", _files(execution))
        assert store.reading.wait(5)

        _still_open(websocket, migrated_engine, seed)
        assert _rows(migrated_engine) == []

        store.answers.set()
        assert _answer(websocket, "job.report.ack")["message_id"] == sent


def test_the_answer_goes_only_to_the_connection_that_asked(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """The worker asks again on its new one."""
    store = _Slow()
    _use(api_client, store)
    with _connect(api_client) as first:
        execution = _finish(api_client, first, seed)
        _send(first, seed, "job.artifacts.uploaded", _files(execution))
        assert store.reading.wait(5)
        with _connect(api_client) as second:
            _register(second, seed.worker_id, features=UPLOADS)
            store.answers.set()
            _wait_until(migrated_engine, lambda _: bool(_rows(migrated_engine)))
            # Its first answer is to its own message.
            _confirm(second, seed, _files(execution))


def test_a_worker_cannot_pile_up_requests(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, lines: Lines
) -> None:
    store = _Slow()
    _use(api_client, store)
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
        for _ in range(6):
            _send(websocket, seed, "job.artifacts.uploaded", _files(execution))
        _still_open(websocket, migrated_engine, seed)
        pending = cast(Any, api_client.app).state.job_artifacts.pending
        store.answers.set()
        for _ in range(4):
            _answer(websocket, "job.report.ack")
        # There is room again.
        _wait_until(
            migrated_engine,
            lambda _: cast(Any, api_client.app).state.job_artifacts.pending == 0,
        )
        _confirm(websocket, seed, _files(execution))

    assert pending == 4
    assert lines.text.count("ignoring another") == 2


def test_an_api_that_stops_does_not_wait_or_write(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    store = _Slow()
    _use(api_client, store)
    with _connect(api_client) as websocket:
        execution = _finish(api_client, websocket, seed)
    payload = JobArtifactsPayload.model_validate(_files(execution))
    results: list[object] = []
    sent: list[object] = []
    finished = threading.Event()

    def check(stopping: Callable[[], bool]) -> None:
        results.append(
            record_uploads(
                create_session_factory(migrated_engine),
                _principal(migrated_engine, seed),
                cast(ArtifactStore, store),
                uuid4(),
                payload,
                stopping,
            )
        )
        finished.set()

    async def answer(message: object) -> None:
        sent.append(message)

    async def scenario() -> float:
        requests = JobArtifacts()
        requests.start(check, answer, worker_id=seed.worker_id, job_id=seed.job_id)
        assert await asyncio.to_thread(store.reading.wait, 5)
        before = time.monotonic()
        await requests.close()
        assert requests.pending == 0
        return time.monotonic() - before

    assert asyncio.run(scenario()) < 1
    store.answers.set()
    assert finished.wait(5)
    assert results == [None]
    assert sent == []
    assert _rows(migrated_engine) == []


# ------------------------------------------------------------------------ messages


@pytest.mark.parametrize(
    "files",
    [
        [],
        [{"kind": "log", "size_bytes": 1, "checksum": None}] * 11,
        [{"kind": "", "size_bytes": 1, "checksum": None}],
        [{"kind": "log", "size_bytes": -1, "checksum": None}],
        [{"kind": "log", "size_bytes": 1}],
        [{"kind": "log", "size_bytes": 1, "checksum": None, "path": "/etc"}],
    ],
    ids=["none", "many", "no-kind", "negative", "no-checksum", "extra"],
)
def test_a_message_that_is_not_the_protocol_closes_the_socket(
    api_client: TestClient, seed: Seed, files: list[dict[str, Any]]
) -> None:
    from starlette.websockets import WebSocketDisconnect

    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=UPLOADS)
        ids = ("job_id", "dispatch_id", "lease_id", "execution_id")
        payload = {**{name: str(uuid4()) for name in ids}, "files": files}
        _send(websocket, seed, "job.artifacts.ready", payload)
        with pytest.raises(WebSocketDisconnect) as closed:
            websocket.receive_json()

    assert closed.value.code == 1008


def test_the_answer_with_every_link_fits_in_one_message() -> None:
    from browserfleet_api.workers.protocol import (
        MAX_MESSAGE_BYTES,
        JobArtifactLink,
        JobArtifactUploadUrlPayload,
    )

    links = [JobArtifactLink(kind=kind, url="x" * 4096) for kind in ArtifactKind]
    answer = server_envelope(
        message_type="job.artifact.upload_url",
        worker_id=uuid4(),
        payload=JobArtifactUploadUrlPayload(
            message_id=uuid4(), job_id=uuid4(), uploads=links
        ),
    )
    assert len(json.dumps(answer.model_dump(mode="json"))) < MAX_MESSAGE_BYTES
