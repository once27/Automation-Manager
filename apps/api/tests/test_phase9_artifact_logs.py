# pyright: reportPrivateUsage=false
"""Which run a log line about an artifact names: its own, or none."""

import asyncio
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from artifact_support import Bucket, bucket
from browserfleet_api.artifacts import retention, storage
from browserfleet_api.artifacts.keys import upload_key
from browserfleet_api.artifacts.retention import ArtifactCleanUp, CleanUpThread
from browserfleet_api.artifacts.storage import (
    ArtifactStore,
    BucketMissingError,
    StorageRefusedError,
    StorageUnavailableError,
    Upload,
)
from browserfleet_api.db.models import Artifact
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.structured_logs import (
    bind_log_context,
    current_log_context,
    log_context,
    start_log_context,
)
from browserfleet_api.workers.screenshots import ScreenshotChecks
from database_support import fresh_migrated_engine
from log_support import SECRET, Lines, clean_logging, lines
from minio import Minio
from retention_support import (
    Factory,
    RecordingStore,
    Run,
    artifact_ids,
    expire,
    factory,
    make_run,
    wait_until,
)
from scheduling_support import migrated_engine
from sqlalchemy import Engine, text, update

__all__ = [
    "bucket",
    "clean_logging",
    "factory",
    "fresh_migrated_engine",
    "lines",
    "migrated_engine",
]

IDS = ("tenant_id", "job_id", "attempt_id", "worker_id", "dispatch_id")
Line = dict[str, Any]


@pytest.fixture
def own_factory(fresh_migrated_engine: Engine) -> Factory:
    """For a test that changes the schema, which the others share."""
    return create_session_factory(fresh_migrated_engine)


class Store(RecordingStore):
    """Storage in memory: a test decides what each request does."""

    def __init__(self, before: Callable[[str], None] = lambda key: None) -> None:
        super().__init__()
        self.before = before
        self.held: list[Upload] = []

    def delete(self, key: str) -> None:
        self.before(key)

    def holds(self, key: str) -> bool:
        self.before(key)
        return True

    def uploads(self) -> Iterator[Upload]:
        return iter(self.held)

    def keeps_old_versions(self) -> bool:
        return False

    def check_bucket(self) -> None:
        self.before("the bucket")


def _fail(error: Exception, *keys: str) -> Callable[[str], None]:
    """Fail for these keys, or for everything if there are none."""

    def before(key: str) -> None:
        if not keys or key in keys:
            raise error

    return before


def _expired(factory: Factory, count: int) -> list[Run]:
    """Each of another tenant, the one that expired first in front."""
    runs = [make_run(factory) for _ in range(count)]
    for index, run in enumerate(runs):
        run.record(factory, RecordingStore())
        expire(factory, run, ago=timedelta(hours=count - index))
    return runs


def _ids(line: Line) -> dict[str, str]:
    return {name: line[name] for name in IDS if name in line}


def _of(run: Run) -> dict[str, str]:
    return {
        "tenant_id": str(run.tenant_id),
        "job_id": str(run.job_id),
        "attempt_id": str(run.attempt_id),
    }


def _with(lines: Lines, words: str) -> list[Line]:
    return [line for line in lines.all() if words in line["message"]]


def _refuse_writes(factory: Factory, run: Run, operation: str) -> None:
    """The database refuses to change this one row, and quotes a value in saying so."""
    with factory.begin() as session:
        session.execute(
            text(
                "CREATE FUNCTION refuse_row() RETURNS trigger LANGUAGE plpgsql AS "
                f"$$ BEGIN RAISE EXCEPTION '{SECRET}'; END $$"
            )
        )
        session.execute(
            text(
                f"CREATE TRIGGER refuse BEFORE {operation} ON artifacts FOR EACH ROW "
                f"WHEN (OLD.id = '{run.artifact_id}') EXECUTE FUNCTION refuse_row()"
            )
        )


# ------------------------------------------------------------------------ expired


def test_each_expired_artifact_is_logged_with_its_own_ids(
    factory: Factory, lines: Lines
) -> None:
    runs = _expired(factory, 3)
    refused = StorageRefusedError("AccessDenied")

    ArtifactCleanUp(factory, Store(_fail(refused, runs[0].key, runs[1].key)))()

    found = _with(lines, "could not check or delete")
    assert [_ids(line) for line in found] == [_of(run) for run in runs[:2]]
    # The key is not taken for a secret.
    assert all(
        run.key in line["message"] for run, line in zip(runs, found, strict=False)
    )
    [total] = _with(lines, "2 object(s) could not be deleted")
    assert _ids(total) == {}
    assert artifact_ids(factory) == {run.artifact_id for run in runs[:2]}


def test_what_is_wrong_with_the_storage_names_no_run(
    factory: Factory, lines: Lines
) -> None:
    runs = _expired(factory, 4)

    ArtifactCleanUp(factory, Store(_fail(StorageUnavailableError("no answer"))))()

    found = _with(lines, "could not check or delete")
    assert [_ids(line) for line in found] == [_of(run) for run in runs[:3]]
    [ended] = _with(lines, "clean-up ended early")
    [total] = _with(lines, "3 object(s) could not be deleted")
    assert _ids(ended) == _ids(total) == {}


def test_a_missing_bucket_names_no_run(factory: Factory, lines: Lines) -> None:
    _expired(factory, 1)

    ArtifactCleanUp(factory, Store(_fail(BucketMissingError("NoSuchBucket"))))()

    line = lines.one()
    assert "the bucket does not exist" in line["message"]
    assert _ids(line) == {}


@pytest.mark.parametrize("operation", ["DELETE", "UPDATE"])
def test_a_row_the_database_refuses_is_named(
    own_factory: Factory, lines: Lines, operation: str
) -> None:
    """In the line that says the pass failed. As before, that ends the pass."""
    factory = own_factory
    runs = _expired(factory, 3)
    with factory.begin() as session:  # recorded before buckets were: both writes run
        session.execute(update(Artifact).values(bucket=None))
    _refuse_writes(factory, runs[1], operation)
    clean_up = CleanUpThread(factory, Store(), interval_seconds=0.02)
    clean_up.start()
    try:
        wait_until(lambda: len(_with(lines, "clean-up failed")) >= 2, "two passes")
    finally:
        clean_up.stop()
        clean_up.join(10)

    assert not clean_up.is_alive()
    for line in lines.all():
        assert line["message"] == "artifact clean-up failed; retrying next interval"
        assert _ids(line) == _of(runs[1])
        assert line["exception"][0]["sqlstate"] == "P0001"
    assert SECRET not in lines.text
    assert artifact_ids(factory) == {run.artifact_id for run in runs[1:]}


def test_a_failure_outside_a_row_does_not_name_the_last_one(
    own_factory: Factory, lines: Lines
) -> None:
    """Neither a row that was done nor the one that ended the pass before."""
    factory = own_factory
    runs = _expired(factory, 2)
    _refuse_writes(factory, runs[0], "DELETE")
    down = threading.Event()

    def sessions() -> Any:
        if down.is_set():
            raise RuntimeError("no connection")
        return factory()

    broken = cast(Factory, sessions)
    cast(Any, broken).begin = factory.begin
    clean_up = CleanUpThread(broken, Store(), interval_seconds=0.02)
    clean_up.start()
    try:
        wait_until(lambda: bool(_with(lines, "clean-up failed")), "a refused row")
        down.set()
        wait_until(
            lambda: lines.all()[-1]["exception"][0]["type"] == "RuntimeError",
            "a pass with no database",
        )
    finally:
        clean_up.stop()
        clean_up.join(10)

    assert _ids(lines.all()[0]) == _of(runs[0])
    for line in lines.all():
        if line["exception"][0]["type"] == "RuntimeError":
            assert _ids(line) == {}


# ---------------------------------------------------------------------- left over


def _held(run: Run) -> Upload:
    return Upload(upload_key(run.key), datetime.now(UTC) - timedelta(days=2))


def test_each_left_over_upload_is_logged_with_its_own_ids(
    factory: Factory, lines: Lines
) -> None:
    recorded, reported_never = make_run(factory), make_run(factory)
    recorded.record(factory, RecordingStore())
    unknown = Run(*(uuid4() for _ in range(6)))
    store = Store(
        _fail(
            StorageRefusedError("AccessDenied"),
            upload_key(recorded.key),
            reported_never.key,
        )
    )
    store.held = [
        _held(recorded),
        _held(unknown),
        _held(reported_never),
        Upload("uploads/other", datetime.now(UTC)),
    ]

    ArtifactCleanUp(factory, store)()

    found = _with(lines, "could not check or delete")
    assert [_ids(line) for line in found] == [_of(recorded), _of(reported_never)]
    [foreign] = _with(lines, "2 object(s) under uploads/ are not")
    [total] = _with(lines, "2 object(s) could not be deleted")
    assert _ids(foreign) == _ids(total) == {}


@pytest.mark.parametrize("reads_that_work", [0, 1])
def test_a_failed_read_names_the_upload_it_was_about(
    factory: Factory,
    lines: Lines,
    monkeypatch: pytest.MonkeyPatch,
    reads_that_work: int,
) -> None:
    """The first read is about the whole page, the second about one upload."""
    run = make_run(factory)
    store = Store()
    store.held = [_held(run)]
    clean_up = CleanUpThread(factory, store, interval_seconds=0.02)
    known = clean_up._clean_up._known
    calls = 0

    def fail_after(identities: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls > reads_that_work:
            raise RuntimeError("no connection")
        return known(identities)

    monkeypatch.setattr(clean_up._clean_up, "_known", fail_after)
    clean_up.start()
    try:
        wait_until(lambda: bool(_with(lines, "clean-up failed")), "the failure")
    finally:
        clean_up.stop()
        clean_up.join(10)

    expected = _of(run) if reads_that_work else {}
    assert _ids(lines.all()[0]) == expected


# ------------------------------------------------------------------ reading an upload


def test_the_reading_thread_keeps_the_ids_it_started_with(
    lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also after the deadline, when its caller has gone on to something else."""
    answered, finished = threading.Event(), threading.Event()

    def slow(*_args: Any, **_kwargs: Any) -> Any:
        assert answered.wait(10)
        return SimpleNamespace(size=None)

    too_big = ArtifactStore._too_big

    def then_done(key: str, size: int | None) -> bool:
        try:
            return too_big(key, size)
        finally:
            finished.set()

    monkeypatch.setattr(Minio, "stat_object", slow)
    monkeypatch.setattr(ArtifactStore, "_too_big", staticmethod(then_done))
    monkeypatch.setattr(storage, "INSPECT_DEADLINE_SECONDS", 0.1)
    job, attempt, other = str(uuid4()), str(uuid4()), str(uuid4())

    with log_context(job_id=job, attempt_id=attempt):
        assert ArtifactStore.inspect(RecordingStore(), "the-key") is None
        bind_log_context(job_id=other)
        answered.set()
        assert finished.wait(10)
        lines.logger.info("the caller")

    late, read, caller = lines.all()
    assert "not read within the deadline" in late["message"]
    assert "ignored: size" in read["message"]
    assert _ids(late) == _ids(read) == {"job_id": job, "attempt_id": attempt}
    assert caller["job_id"] == other


def test_a_screenshot_that_is_not_recorded_names_its_attempt(
    factory: Factory, lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the line of the storage, on its thread, and in that of the check."""
    runs = [make_run(factory) for _ in range(3)]

    class Broken(RecordingStore):
        def inspect(self, key: str) -> Any:
            ArtifactStore.inspect(self, key)
            raise RuntimeError(SECRET)

    def down(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("no storage")

    monkeypatch.setattr(Minio, "stat_object", down)

    async def scenario() -> None:
        checks = ScreenshotChecks()
        for run in runs:
            start_log_context(tenant_id=run.tenant_id, job_id=run.job_id)

            def check(stopping: Callable[[], bool], run: Run) -> None:
                run.record(factory, Broken())

            checks.start(partial(check, run=run), job_id=run.job_id)
        start_log_context()
        while checks.pending:
            await asyncio.sleep(0.01)

    asyncio.run(scenario())

    for words in ("could not be read", "could not record the screenshot"):
        found = _with(lines, words)
        assert len(found) == 3
        for run in runs:
            assert _of(run) in [_ids(line) for line in found]
    for line in lines.all():
        [run] = [run for run in runs if str(run.job_id) in line["message"]]
        assert _ids(line) == _of(run)
    assert SECRET not in lines.text


def test_a_report_of_no_known_run_adds_no_attempt(factory: Factory) -> None:
    run = make_run(factory)
    other: UUID = uuid4()
    with log_context(job_id=run.job_id):
        Run(
            run.tenant_id, run.worker_id, run.job_id, other, uuid4(), run.lease_id
        ).record(factory, RecordingStore())
        assert current_log_context() == {"job_id": run.job_id}
        run.record(factory, RecordingStore())
        assert current_log_context()["attempt_id"] == run.attempt_id


# ---------------------------------------------------------------------- real storage


def test_real_storage_errors_are_json_lines_without_a_signed_link(
    factory: Factory,
    bucket: Bucket,
    lines: Lines,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everything the clean-up thread and the storage client write."""
    run = make_run(factory)
    store = bucket.store()
    link = run.upload(store)
    run.record(factory, store)
    expire(factory, run)
    lines.logger.warning("a link: %s", link)
    signature = link.partition("?")[2].rpartition("=")[2]
    assert len(signature) == 64
    monkeypatch.setattr(retention, "_FAILURES_IN_A_ROW", 1)
    down = bucket.store(endpoint="http://127.0.0.1:9", secret_key=SECRET)
    with log_context(job_id=run.job_id):
        assert down.inspect(run.key) is None
    clean_up = CleanUpThread(factory, down, interval_seconds=0.02)
    clean_up.start()
    try:
        wait_until(lambda: bool(_with(lines, "clean-up ended early")), "a pass")
    finally:
        clean_up.stop()
        clean_up.join(30)

    assert not clean_up.is_alive()
    found = lines.all()  # each of them is JSON
    assert {"urllib3.connectionpool", storage.__name__, retention.__name__} <= {
        line["logger"] for line in found
    }
    failed = next(
        line for line in found if "could not check or delete" in line["message"]
    )
    assert run.key in failed["message"] and _ids(failed) == _of(run)
    for hidden in (SECRET, signature, "X-Amz-Signature", bucket.keys["secret_key"]):
        assert hidden not in lines.text
