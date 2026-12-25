"""Artifacts expire by policy: hidden at once, then deleted (ADR-0012)."""

import hashlib
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import urllib3
from artifact_support import Bucket, bucket
from browserfleet_api import cli
from browserfleet_api import main as api_main
from browserfleet_api.artifacts import cli as artifacts_cli
from browserfleet_api.artifacts import retention
from browserfleet_api.artifacts.keys import upload_key
from browserfleet_api.artifacts.kinds import ArtifactKind
from browserfleet_api.artifacts.retention import (
    RETENTION_DAYS_ENV,
    TRACE_RETENTION_DAYS_ENV,
    ArtifactCleanUp,
    CleanUpThread,
    default_retention_days,
    new_artifact_expiry,
    trace_retention_days,
)
from browserfleet_api.artifacts.storage import (
    ArtifactStore,
    BucketMissingError,
    StorageRefusedError,
    StorageUnavailableError,
    Upload,
)
from browserfleet_api.broker.config import URL_ENV
from browserfleet_api.db.models import ApiKey, Artifact, Tenant
from browserfleet_api.main import app
from fastapi.testclient import TestClient
from minio import Minio
from minio.commonconfig import ENABLED
from minio.error import InvalidResponseError, S3Error, ServerError
from minio.versioningconfig import SUSPENDED, VersioningConfig
from retention_support import (
    Factory,
    RecordingStore,
    Run,
    artifact_ids,
    expire,
    factory,
    kept_for,
    make_run,
    recorded_run,
    set_policy,
    wait_until,
)
from scheduling_support import migrated_engine
from sqlalchemy import Engine, event, func, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError

__all__ = ["bucket", "factory", "migrated_engine"]


@pytest.fixture(autouse=True)
def no_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(RETENTION_DAYS_ENV, raising=False)
    monkeypatch.delenv(TRACE_RETENTION_DAYS_ENV, raising=False)


# ------------------------------------------------------------------------- policy


@pytest.mark.parametrize(
    ("tenant_days", "default", "kept"),
    [(7, "30", 7), (None, "30", 30), (None, None, None), (0, "30", None), (7, None, 7)],
)
def test_expiry_is_set_from_the_policy(
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    tenant_days: int | None,
    default: str | None,
    kept: int | None,
) -> None:
    if default is not None:
        monkeypatch.setenv(RETENTION_DAYS_ENV, default)
    run = make_run(factory)
    make_other = make_run(factory)
    set_policy(factory, run.tenant_id, tenant_days)
    set_policy(factory, make_other.tenant_id, 3)

    run.record(factory, RecordingStore())

    assert kept_for(factory, run) == (None if kept is None else timedelta(days=kept))


@pytest.mark.parametrize("value", ["0", "3651", "-1", "1.5", "month"])
def test_a_bad_default_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(RETENTION_DAYS_ENV, value)
    with pytest.raises(ValueError, match=RETENTION_DAYS_ENV):
        default_retention_days()

    with pytest.raises(ValueError, match=RETENTION_DAYS_ENV), TestClient(app):
        pass


@pytest.mark.parametrize(("value", "days"), [("", None), (" 1 ", 1), ("3650", 3650)])
def test_default_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str, days: int | None
) -> None:
    monkeypatch.setenv(RETENTION_DAYS_ENV, value)

    assert default_retention_days() == days


@pytest.mark.parametrize("value", ["0", "3651", "-1", "1.5", "week"])
def test_a_bad_limit_for_traces_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(TRACE_RETENTION_DAYS_ENV, value)
    with pytest.raises(ValueError, match=TRACE_RETENTION_DAYS_ENV):
        trace_retention_days()

    with pytest.raises(ValueError, match=TRACE_RETENTION_DAYS_ENV), TestClient(app):
        pass


@pytest.mark.parametrize(("value", "days"), [("", 7), (" 1 ", 1), ("3650", 3650)])
def test_the_limit_for_traces_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str, days: int
) -> None:
    monkeypatch.setenv(TRACE_RETENTION_DAYS_ENV, value)

    assert trace_retention_days() == days


@pytest.mark.parametrize(
    ("tenant_days", "default", "limit", "trace", "log"),
    [
        (None, None, None, 7, None),
        (0, "3", None, 7, None),
        (None, "3", None, 3, 3),
        (30, None, None, 7, 30),
        (30, None, "60", 30, 30),
        (0, None, "60", 60, None),
    ],
)
def test_the_shorter_period_holds_for_a_trace(
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    tenant_days: int | None,
    default: str | None,
    limit: str | None,
    trace: int,
    log: int | None,
) -> None:
    for name, value in (
        (RETENTION_DAYS_ENV, default),
        (TRACE_RETENTION_DAYS_ENV, limit),
    ):
        if value is not None:
            monkeypatch.setenv(name, value)
    run = make_run(factory)
    set_policy(factory, run.tenant_id, tenant_days)

    def days(kind: ArtifactKind) -> int | None:
        with factory() as session:
            expiry = new_artifact_expiry(session, run.tenant_id, kind)
            if expiry is None:
                return None
            left = session.scalar(select(expiry - func.now()))
            assert left is not None
            return cast(timedelta, left).days

    assert (days(ArtifactKind.TRACE), days(ArtifactKind.LOG)) == (trace, log)


@pytest.mark.parametrize("days", [-1, 3651])
def test_the_database_refuses_an_impossible_policy(factory: Factory, days: int) -> None:
    run = make_run(factory)
    with pytest.raises(IntegrityError, match="ck_tenants_artifact_retention_days"):
        set_policy(factory, run.tenant_id, days)


# ------------------------------------------------------------------- what is shown

KEY = "bf_test_retention_key_000001"
AUTH = {"Authorization": f"Bearer {KEY}"}


def _give_key(factory: Factory, tenant_id: UUID) -> None:
    with factory.begin() as session:
        session.add(
            ApiKey(
                tenant_id=tenant_id,
                name="reader",
                key_prefix=KEY[:16],
                secret_hash=hashlib.sha256(KEY.encode()).hexdigest(),
                scopes=["job:read"],
            )
        )


@pytest.fixture
def client(factory: Factory) -> TestClient:
    """The routes alone: no lifespan, so no clean-up of its own."""
    app.state.session_factory = factory
    app.state.artifact_store = RecordingStore()
    return TestClient(app)


def _shown(client: TestClient, run: Run) -> tuple[list[dict[str, Any]], int]:
    listed = client.get(f"/api/v1/jobs/{run.job_id}/artifacts", headers=AUTH)
    assert listed.status_code == 200, listed.text
    link = client.get(f"/api/v1/artifacts/{run.artifact_id}/download-url", headers=AUTH)
    if link.status_code == 404:
        assert link.json()["error"]["code"] == "ARTIFACT_NOT_FOUND"
    return listed.json()["items"], link.status_code


def test_expired_artifact_is_hidden_at_once(
    client: TestClient, factory: Factory
) -> None:
    run = make_run(factory)
    _give_key(factory, run.tenant_id)
    run.record(factory, RecordingStore())
    [item], link = _shown(client, run)
    assert (item["retention_until"], link) == (None, 200)

    set_policy(factory, run.tenant_id, 7)
    expire(factory, run, ago=-timedelta(hours=1))
    [item], link = _shown(client, run)
    until = datetime.fromisoformat(item["retention_until"])
    assert item["retention_until"].endswith("Z") and link == 200
    assert until > datetime.now(UTC)

    expire(factory, run, ago=timedelta(seconds=1))
    assert _shown(client, run) == ([], 404)
    # Hidden, not deleted yet.
    assert artifact_ids(factory) == {run.artifact_id}


def test_expired_artifact_is_hidden_while_storage_is_off(
    client: TestClient, factory: Factory
) -> None:
    run = make_run(factory)
    _give_key(factory, run.tenant_id)
    run.record(factory, RecordingStore())
    app.state.artifact_store = None
    assert _shown(client, run)[1] == 503

    expire(factory, run)

    assert _shown(client, run) == ([], 404)


# ----------------------------------------------------------------------- deleting


def test_expired_artifact_is_deleted_from_storage_and_database(
    factory: Factory, bucket: Bucket
) -> None:
    due, kept, other = (recorded_run(factory, bucket) for _ in range(3))
    just = recorded_run(factory, bucket, due.tenant_id)
    ArtifactCleanUp(factory, bucket.store())()  # the uploads they came from
    set_policy(factory, due.tenant_id, 1)
    set_policy(factory, other.tenant_id, 30)
    expire(factory, due)
    expire(factory, just, ago=timedelta(minutes=9))  # its last link may still be used
    expire(factory, other, ago=-timedelta(days=30))

    ArtifactCleanUp(factory, bucket.store())()

    assert artifact_ids(factory) == {
        kept.artifact_id,
        other.artifact_id,
        just.artifact_id,
    }
    assert bucket.names() == {kept.key, other.key, just.key}


class _Store(RecordingStore):
    """Storage in memory whose deletes a test can watch and make fail."""

    def __init__(self, before: Callable[[str], None] = lambda key: None) -> None:
        super().__init__()
        self.deleted: list[str] = []
        self.before = before

    def delete(self, key: str) -> None:
        self.before(key)
        self.deleted.append(key)

    def uploads(self) -> Any:
        return iter(list[Upload]())

    def keeps_old_versions(self) -> bool:
        return False

    def check_bucket(self) -> None:
        self.before("the bucket")


def _expired_runs(factory: Factory, count: int) -> list[Run]:
    """Runs of one tenant, the one that expired first in front."""
    runs: list[Run] = []
    for index in range(count):
        run = make_run(factory, runs[0].tenant_id if runs else None)
        run.record(factory, RecordingStore())
        expire(factory, run, ago=timedelta(hours=count - index))
        runs.append(run)
    return runs


def test_pass_finishes_after_a_crash_between_object_and_row(
    factory: Factory, bucket: Bucket, migrated_engine: Engine
) -> None:
    run = recorded_run(factory, bucket)
    ArtifactCleanUp(factory, bucket.store())()  # the upload it came from
    expire(factory, run)

    class Crash(BaseException):
        pass

    def crash(*arguments: Any) -> None:
        if str(arguments[2]).startswith("DELETE FROM artifacts"):
            raise Crash

    event.listen(migrated_engine, "before_cursor_execute", crash)
    try:
        with pytest.raises(Crash):
            ArtifactCleanUp(factory, bucket.store())()
    finally:
        event.remove(migrated_engine, "before_cursor_execute", crash)
    assert run.key not in bucket.names()
    assert artifact_ids(factory) == {run.artifact_id}

    ArtifactCleanUp(factory, bucket.store())()

    assert artifact_ids(factory) == set()
    assert bucket.names() == set()


def test_two_passes_at_once(factory: Factory, caplog: pytest.LogCaptureFixture) -> None:
    runs = _expired_runs(factory, 3)
    # Both have read the same page before either deletes anything.
    both_read = threading.Barrier(2, timeout=10)

    def meet(key: str) -> None:
        if key == runs[0].key:
            both_read.wait()

    stores = [_Store(meet), _Store(meet)]
    errors: list[BaseException] = []

    def clean(store: ArtifactStore) -> None:
        try:
            ArtifactCleanUp(factory, store)()
        except BaseException as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=clean, args=(store,)) for store in stores]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
        assert not thread.is_alive()

    assert errors == []
    assert artifact_ids(factory) == set()
    assert [store.deleted[0] for store in stores] == [runs[0].key] * 2
    assert {key for store in stores for key in store.deleted} == {r.key for r in runs}
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_expiry_moved_during_the_pass_keeps_the_row(factory: Factory) -> None:
    [run] = _expired_runs(factory, 1)

    def extend(key: str) -> None:
        expire(factory, run, ago=-timedelta(days=1))

    ArtifactCleanUp(factory, _Store(extend))()

    assert artifact_ids(factory) == {run.artifact_id}


def test_no_transaction_is_open_while_storage_is_slow(
    factory: Factory, migrated_engine: Engine
) -> None:
    _expired_runs(factory, 2)
    open_connections: list[int] = []
    pool = cast(Any, migrated_engine.pool)

    ArtifactCleanUp(
        factory, _Store(lambda key: open_connections.append(pool.checkedout()))
    )()

    assert open_connections == [0, 0]


def test_one_object_that_cannot_be_deleted_does_not_stop_the_others(
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(retention, "_PAGE", 2)
    runs = _expired_runs(factory, 7)
    locked = {run.key for run in runs[:5]}

    def refuse(key: str) -> None:
        if key in locked:
            raise StorageRefusedError("AccessDenied")

    store = _Store(refuse)
    ArtifactCleanUp(factory, store)()

    assert store.deleted == [run.key for run in runs[5:]]
    assert artifact_ids(factory) == {run.artifact_id for run in runs[:5]}
    assert runs[0].key in caplog.text
    assert "5 object(s) could not be deleted" in caplog.text


def test_one_object_that_storage_fails_on_does_not_stop_the_others(
    factory: Factory,
) -> None:
    runs = _expired_runs(factory, 3)

    def fail(key: str) -> None:
        if key == runs[0].key:
            raise StorageUnavailableError("500 InternalError")

    ArtifactCleanUp(factory, _Store(fail))()

    assert artifact_ids(factory) == {runs[0].artifact_id}


def test_pass_ends_early_while_storage_is_down(
    factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    runs = _expired_runs(factory, 6)
    tried: list[str] = []

    def down(key: str) -> None:
        tried.append(key)
        raise StorageUnavailableError("connection refused")

    clean_up = ArtifactCleanUp(factory, _Store(down))
    clean_up()

    assert tried == [*(run.key for run in runs[:3]), "the bucket"]
    assert len(artifact_ids(factory)) == 6
    assert "artifact storage unavailable" in caplog.text

    clean_up._store = _Store()  # pyright: ignore[reportPrivateUsage]
    clean_up()  # it is back
    assert artifact_ids(factory) == set()


@pytest.mark.parametrize("bucket_answer", [None, StorageRefusedError("AccessDenied")])
def test_objects_that_always_fail_do_not_block_the_clean_up(
    factory: Factory, bucket_answer: Exception | None
) -> None:
    """Storage answers for the bucket, or refuses to: either way it is not down."""
    runs = _expired_runs(factory, 7)
    broken = {run.key for run in runs[:6]}
    leftover = make_run(factory)
    asked: list[str] = []

    def fail(key: str) -> None:
        asked.append(key)
        if key in broken:
            raise StorageUnavailableError("500 InternalError")
        if key == "the bucket" and bucket_answer is not None:
            raise bucket_answer

    class WithLeftover(_Store):
        def uploads(self) -> Any:
            yield Upload(
                upload_key(leftover.key), datetime.now(UTC) - timedelta(days=2)
            )

    store = WithLeftover(fail)
    clean_up = ArtifactCleanUp(factory, store)
    clean_up()

    assert store.deleted == [runs[6].key, leftover.key, upload_key(leftover.key)]
    assert asked.count("the bucket") == 2  # after every third failure
    late = make_run(factory)
    late.record(factory, RecordingStore())
    expire(factory, late)
    clean_up()

    assert artifact_ids(factory) == {run.artifact_id for run in runs[:6]}


def test_a_bucket_that_vanishes_during_the_pass_ends_it(factory: Factory) -> None:
    runs = _expired_runs(factory, 4)
    tried: list[str] = []

    def vanish(key: str) -> None:
        tried.append(key)
        if key == "the bucket":
            raise BucketMissingError("NoSuchBucket")
        raise StorageUnavailableError("500 InternalError")

    ArtifactCleanUp(factory, _Store(vanish))()

    assert tried == [*(run.key for run in runs[:3]), "the bucket"]
    assert len(artifact_ids(factory)) == 4


def test_real_storage_that_is_down_changes_nothing(
    factory: Factory, bucket: Bucket, caplog: pytest.LogCaptureFixture
) -> None:
    run = recorded_run(factory, bucket)
    expire(factory, run)

    ArtifactCleanUp(factory, bucket.store(endpoint="http://127.0.0.1:9"))()

    assert "artifact storage unavailable" in caplog.text
    assert artifact_ids(factory) == {run.artifact_id}
    assert run.key in bucket.names()


def test_missing_bucket_is_nothing_to_do(
    factory: Factory, bucket: Bucket, caplog: pytest.LogCaptureFixture
) -> None:
    ArtifactCleanUp(factory, bucket.store(bucket=f"bftest-{uuid4().hex}"))()

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_a_bucket_that_is_gone_does_not_delete_the_rows(
    factory: Factory, bucket: Bucket, caplog: pytest.LogCaptureFixture
) -> None:
    """It may come back, and nothing else names the objects in it."""
    run = recorded_run(factory, bucket)
    expire(factory, run)
    gone = f"bftest-{uuid4().hex}"
    with factory.begin() as session:
        session.execute(update(Artifact).values(bucket=gone))

    ArtifactCleanUp(factory, bucket.store(bucket=gone))()

    assert artifact_ids(factory) == {run.artifact_id}
    assert "does not exist" in caplog.text


@pytest.mark.parametrize("status", [None, ENABLED, SUSPENDED])
def test_a_bucket_that_keeps_old_versions_is_reported_once(
    factory: Factory,
    bucket: Bucket,
    caplog: pytest.LogCaptureFixture,
    status: str | None,
) -> None:
    if status is not None:
        bucket.client.set_bucket_versioning(bucket.name, VersioningConfig(status))
    clean_up = ArtifactCleanUp(factory, bucket.store())

    clean_up()
    clean_up()

    assert caplog.text.count("keeps old versions") == int(status is not None)


def test_a_key_that_may_not_read_versioning_still_cleans_up(
    factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    _expired_runs(factory, 1)

    class Denied(_Store):
        def keeps_old_versions(self) -> bool:
            raise StorageRefusedError("AccessDenied")

    clean_up = ArtifactCleanUp(factory, Denied())
    clean_up()
    clean_up()

    assert artifact_ids(factory) == set()
    assert caplog.text.count("could not check") == 1


@pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
        (403, "AccessDenied", StorageRefusedError),
        (501, "NotImplemented", StorageRefusedError),
        (500, "InternalError", StorageUnavailableError),
        (503, "SlowDown", StorageUnavailableError),
        (404, "NoSuchBucket", BucketMissingError),
    ],
)
def test_storage_errors_are_told_apart(
    monkeypatch: pytest.MonkeyPatch, status: int, code: str, expected: type[Exception]
) -> None:
    def fail(client: Minio, *args: Any) -> None:
        response = urllib3.HTTPResponse(status=status)
        raise S3Error(response, code, code, None, None, None)

    monkeypatch.setattr(Minio, "remove_object", fail)
    monkeypatch.setattr(Minio, "get_bucket_versioning", fail)

    with pytest.raises(expected):
        RecordingStore().delete("key")
    with pytest.raises(expected):
        RecordingStore().keeps_old_versions()


def _answer(status: int) -> urllib3.HTTPResponse:
    return urllib3.HTTPResponse(status=status)


_SECRET = "session-12345"
_KEY = "tenants/t/artifact"


@pytest.mark.parametrize(
    ("error", "expected", "message"),
    [
        (
            InvalidResponseError(502, "text/html", f"<html>{_SECRET}</html>"),
            StorageUnavailableError,
            "InvalidResponseError (status 502)",
        ),
        (
            ServerError(f"failed {_SECRET}", 503),
            StorageUnavailableError,
            "ServerError (status 503)",
        ),
        (
            S3Error(_answer(403), "AccessDenied", _SECRET, _KEY, None, None, "b", _KEY),
            StorageRefusedError,
            "S3Error (AccessDenied, status 403)",
        ),
        (
            S3Error(_answer(404), "NoSuchBucket", _SECRET, _KEY, None, None),
            BucketMissingError,
            "S3Error (NoSuchBucket, status 404)",
        ),
        (  # the code is text of the answer too
            S3Error(_answer(500), f"<p>{_SECRET}", None, None, None, None),
            StorageUnavailableError,
            "S3Error (status 500)",
        ),
        (
            urllib3.exceptions.MaxRetryError(
                cast(Any, None), f"/b/{_KEY}?{_SECRET}", OSError(_SECRET)
            ),
            StorageUnavailableError,
            "MaxRetryError (OSError)",
        ),
        (ValueError(f"bad key {_KEY}"), StorageRefusedError, "ValueError"),
    ],
)
def test_storage_errors_quote_nothing_of_the_answer(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    expected: type[Exception],
    message: str,
) -> None:
    def fail(client: Minio, *args: Any, **kwargs: Any) -> None:
        raise error

    for name in ("remove_object", "make_bucket", "list_objects", "stat_object"):
        monkeypatch.setattr(Minio, name, fail)

    def missing(client: Minio, name: str) -> bool:
        return False

    monkeypatch.setattr(Minio, "bucket_exists", missing)
    store = RecordingStore()

    for call in (lambda: store.delete(_KEY), lambda: list(store.uploads())):
        with pytest.raises(expected) as raised:
            call()
        assert str(raised.value) == message
    # The same errors where they are logged and not raised.
    assert store.ensure_bucket() is False
    assert ArtifactStore.inspect(store, "some-key") is None
    assert caplog.text.count(message) == 2
    assert _SECRET not in caplog.text and _KEY not in caplog.text


def test_check_bucket_says_whether_storage_answers_for_it(bucket: Bucket) -> None:
    bucket.store().check_bucket()

    with pytest.raises(BucketMissingError):
        bucket.store(bucket=f"bftest-{uuid4().hex}").check_bucket()
    with pytest.raises(StorageRefusedError):
        bucket.store(secret_key="not the secret").check_bucket()
    with pytest.raises(StorageUnavailableError):
        bucket.store(endpoint="http://127.0.0.1:9").check_bucket()


# -------------------------------------------------------------------- the process


def test_clean_up_goes_on_after_a_failed_pass(
    factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    [run] = _expired_runs(factory, 1)
    calls = 0

    def sessions() -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("SELECT", {}, Exception("database is down"))
        return factory()

    broken = cast(Factory, sessions)
    cast(Any, broken).begin = factory.begin
    clean_up = CleanUpThread(broken, _Store(), interval_seconds=0.02)
    clean_up.start()
    try:
        wait_until(lambda: artifact_ids(factory) == set(), "the second pass")
    finally:
        clean_up.stop()
        clean_up.join(10)

    assert not clean_up.is_alive()
    assert "artifact clean-up failed" in caplog.text
    assert run.artifact_id not in artifact_ids(factory)


@pytest.fixture
def api_settings(
    monkeypatch: pytest.MonkeyPatch, migrated_engine: Engine
) -> pytest.MonkeyPatch:
    """What the API needs to start: this schema, and a broker that is not there."""
    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", "postgresql+psycopg://unused")
    monkeypatch.setenv(URL_ENV, "amqp://nobody:nothing@127.0.0.1:9/")

    def use_test_schema(_url: str) -> Engine:
        return migrated_engine

    monkeypatch.setattr(api_main, "create_engine", use_test_schema)
    monkeypatch.setattr(api_main, "ARTIFACT_CLEAN_UP_INTERVAL_SECONDS", 0.05)
    return monkeypatch


def _clean_up_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "artifact-clean-up"]


def test_shutdown_does_not_wait_for_storage(
    factory: Factory, api_settings: pytest.MonkeyPatch
) -> None:
    [run] = _expired_runs(factory, 1)
    reached, released = threading.Event(), threading.Event()

    def hang(key: str) -> None:
        reached.set()
        assert released.wait(30)

    def load() -> ArtifactStore:
        return _Store(hang)

    api_settings.setattr(api_main, "load_artifact_store", load)
    try:
        with TestClient(app) as client:
            assert reached.wait(10), "no pass ran"
            assert client.get("/health").status_code == 200
            started = time.monotonic()
        stopped_after = time.monotonic() - started
        [thread] = _clean_up_threads()
        assert thread.daemon  # nor does the exit of the process
    finally:
        released.set()
        for thread in _clean_up_threads():
            thread.join(timeout=10)

    assert stopped_after < 5
    assert _clean_up_threads() == []
    # Nothing is written once the API is stopping; the next pass finishes.
    assert artifact_ids(factory) == {run.artifact_id}


def test_no_clean_up_while_storage_is_off(
    factory: Factory, api_settings: pytest.MonkeyPatch
) -> None:
    [run] = _expired_runs(factory, 1)
    api_settings.delenv("BROWSERFLEET_ARTIFACT_ENDPOINT", raising=False)

    with TestClient(app):
        assert _clean_up_threads() == []

    assert artifact_ids(factory) == {run.artifact_id}


@pytest.mark.parametrize("days", [None, "30"])
def test_the_policy_is_logged_at_startup(
    api_settings: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    days: str | None,
) -> None:
    if days is not None:
        api_settings.setenv(RETENTION_DAYS_ENV, days)
    caplog.set_level(logging.INFO, "browserfleet_api")
    api_settings.setattr(api_main, "load_artifact_store", _Store)

    with TestClient(app):
        pass
    for thread in _clean_up_threads():
        thread.join(timeout=10)

    assert ("kept forever" in caplog.text) == (days is None)
    assert ("kept for 30 day(s)" in caplog.text) == (days is not None)
    assert "traces are kept for at most 7 day(s)" in caplog.text


# --------------------------------------------------------------------------- CLI

Command = Callable[..., tuple[int, str, str]]


@pytest.fixture
def run_cli(
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Command:
    def use_test_schema(_url: str) -> Engine:
        return migrated_engine

    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", "postgresql+psycopg://unused")
    monkeypatch.setattr(artifacts_cli, "create_engine", use_test_schema)

    def call(slug: str, *arguments: str) -> tuple[int, str, str]:
        code = cli.main(["set-artifact-retention", "--tenant-slug", slug, *arguments])
        printed = capsys.readouterr()
        return code, printed.out, printed.err

    return call


def _slug(factory: Factory, run: Run) -> str:
    with factory() as session:
        return session.get_one(Tenant, run.tenant_id).slug


def _policy(factory: Factory, run: Run) -> int | None:
    with factory() as session:
        return session.get_one(Tenant, run.tenant_id).artifact_retention_days


def test_cli_sets_the_policy_of_one_tenant(run_cli: Command, factory: Factory) -> None:
    run, other = make_run(factory), make_run(factory)
    run.record(factory, RecordingStore())
    slug = _slug(factory, run)

    code, out, _ = run_cli(slug, "--days", "30")
    assert (code, _policy(factory, run)) == (0, 30)
    assert "platform default -> 30 day(s)" in out
    code, out, _ = run_cli(slug, "--keep-forever")
    assert (code, _policy(factory, run)) == (0, 0)
    assert "30 day(s) -> keep forever" in out
    code, out, _ = run_cli(slug, "--use-default")
    assert (code, _policy(factory, run)) == (0, None)
    assert "keep forever -> platform default" in out

    assert _policy(factory, other) is None
    assert kept_for(factory, run) is None  # existing ones only when asked


def test_cli_works_for_a_suspended_tenant(run_cli: Command, factory: Factory) -> None:
    run = make_run(factory)
    with factory.begin() as session:
        session.get_one(Tenant, run.tenant_id).status = "suspended"

    assert run_cli(_slug(factory, run), "--days", "1")[0] == 0
    assert _policy(factory, run) == 1


def test_cli_applies_the_policy_to_existing_artifacts(
    run_cli: Command, factory: Factory
) -> None:
    fresh = make_run(factory)
    old, expired = (make_run(factory, fresh.tenant_id) for _ in range(2))
    other = make_run(factory)
    for run in (fresh, old, expired, other):
        run.record(factory, RecordingStore())
    with factory.begin() as session:
        session.execute(
            update(Artifact)
            .where(Artifact.id == old.artifact_id)
            .values(created_at=Artifact.created_at - timedelta(days=40))
        )
    expire(factory, expired)
    slug = _slug(factory, fresh)

    code, out, _ = run_cli(slug, "--days", "30", "--apply-to-existing")

    assert code == 0
    assert "2 existing artifact(s) changed; 1 expired at once" in out
    assert kept_for(factory, fresh) == kept_for(factory, old) == timedelta(days=30)
    assert kept_for(factory, other) is None
    # The expired one is not brought back: it may be half deleted.
    already = kept_for(factory, expired)
    assert already is not None and already < timedelta(0)

    code, out, _ = run_cli(slug, "--days", "30", "--apply-to-existing")
    assert "0 existing artifact(s) changed" in out
    code, out, _ = run_cli(slug, "--keep-forever", "--apply-to-existing")
    assert "1 existing artifact(s) changed; 0 expired at once" in out
    assert kept_for(factory, fresh) is None
    assert kept_for(factory, old) == timedelta(days=30)


def _as_trace(factory: Factory, run: Run, days: int) -> None:
    """Turn the run's artifact into a trace that was recorded with this expiry."""
    with factory.begin() as session:
        artifact = session.get_one(Artifact, run.artifact_id)
        artifact.artifact_type = "trace"
        artifact.retention_until = artifact.created_at + timedelta(days=days)


def test_cli_never_keeps_an_existing_trace_for_longer(
    run_cli: Command, factory: Factory
) -> None:
    trace = make_run(factory)
    shot = make_run(factory, trace.tenant_id)
    for run in (trace, shot):
        run.record(factory, RecordingStore())
    _as_trace(factory, trace, 7)
    slug = _slug(factory, trace)

    def after(*arguments: str) -> tuple[timedelta | None, timedelta | None]:
        code, out, _ = run_cli(slug, *arguments, "--apply-to-existing")
        assert code == 0
        assert "1 existing artifact(s) changed" in out  # the screenshot
        return kept_for(factory, trace), kept_for(factory, shot)

    week, month = timedelta(days=7), timedelta(days=30)
    assert after("--days", "30") == (week, month)
    assert after("--keep-forever") == (week, None)
    code, out, _ = run_cli(slug, "--days", "2", "--apply-to-existing")
    assert (code, "2 existing artifact(s) changed" in out) == (0, True)
    two = timedelta(days=2)
    assert (kept_for(factory, trace), kept_for(factory, shot)) == (two, two)


def test_cli_switches_traces_of_one_tenant(
    factory: Factory, run_cli: Command, capsys: pytest.CaptureFixture[str]
) -> None:
    del run_cli  # it points the command at the test database
    run, other = make_run(factory), make_run(factory)
    slug = _slug(factory, run)
    with factory.begin() as session:  # it is worth switching off all the same
        session.get_one(Tenant, run.tenant_id).status = "suspended"

    def switch(slug: str, *arguments: str) -> tuple[int, str]:
        code = cli.main(["set-artifact-capture", "--tenant-slug", slug, *arguments])
        printed = capsys.readouterr()
        return code, printed.out + printed.err

    def allowed(run: Run) -> bool:
        with factory() as session:
            return session.get_one(Tenant, run.tenant_id).capture_traces

    assert (allowed(run), allowed(other)) == (False, False)
    code, out = switch(slug, "--traces", "on")
    assert (code, allowed(run), allowed(other)) == (0, True, False)
    assert "traces: off -> on" in out and "passwords and cookies" in out
    code, out = switch(slug, "--traces", "off")
    assert (code, allowed(run)) == (0, False)
    assert "traces: on -> off" in out and "until they expire" in out

    code, out = switch("no-such-tenant", "--traces", "on")
    assert (code, "does not exist" in out) == (1, True)
    for bad in ((), ("--traces", "yes"), ("--traces",)):
        with pytest.raises(SystemExit) as refused:
            switch(slug, *bad)
        assert refused.value.code == 2


def test_cli_refusals(run_cli: Command, factory: Factory) -> None:
    run = make_run(factory)
    slug = _slug(factory, run)

    code, _, error = run_cli("no-such-tenant", "--days", "1")
    assert (code, "does not exist" in error) == (1, True)
    code, _, error = run_cli(slug, "--use-default", "--apply-to-existing")
    assert (code, "--days" in error) == (1, True)
    for bad in (
        ("--days", "0"),
        ("--days", "3651"),
        ("--days", "x"),
        ("--days", "1", "--keep-forever"),
        (),
    ):
        with pytest.raises(SystemExit) as refused:
            run_cli(slug, *bad)
        assert refused.value.code == 2
    assert _policy(factory, run) is None


def test_cli_does_not_wait_past_the_clean_up_delay(
    run_cli: Command,
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It could otherwise extend an artifact whose object is already deleted."""
    limit = artifacts_cli.APPLY_TIMEOUT
    assert limit < retention.DELETE_DELAY
    run = make_run(factory)
    run.record(factory, RecordingStore())
    monkeypatch.setattr(artifacts_cli, "APPLY_TIMEOUT", timedelta(seconds=0.3))

    with factory() as holder:
        holder.execute(
            select(Artifact.id).where(Artifact.id == run.artifact_id).with_for_update()
        )
        code, _, error = run_cli(
            _slug(factory, run), "--days", "1", "--apply-to-existing"
        )

    assert (code, "nothing was changed" in error) == (1, True)
    assert _policy(factory, run) is None
    assert kept_for(factory, run) is None


def test_recording_does_not_wait_for_a_policy_change(factory: Factory) -> None:
    run = make_run(factory)
    with factory() as holder:
        holder.execute(
            select(Tenant.id)
            .where(Tenant.id == run.tenant_id)
            .with_for_update(key_share=True)
        )
        with factory() as session:
            session.execute(text("SELECT 1"))
        done = threading.Event()

        def record() -> None:
            run.record(factory, RecordingStore())
            done.set()

        thread = threading.Thread(target=record)
        thread.start()
        finished = done.wait(5)
        holder.rollback()
        thread.join(timeout=10)

    assert finished
    assert artifact_ids(factory) == {run.artifact_id}
    assert upload_key(run.key).startswith("uploads/tenants/")
