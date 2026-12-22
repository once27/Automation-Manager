"""Uploads that no report ever recorded are deleted too (ADR-0012)."""

import io
import logging
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from artifact_support import PNG, Bucket, bucket, put
from browserfleet_api.artifacts import retention
from browserfleet_api.artifacts.keys import (
    artifact_object_key,
    screenshot_artifact_id,
    upload_key,
)
from browserfleet_api.artifacts.retention import ArtifactCleanUp
from browserfleet_api.artifacts.storage import UPLOAD_ACCEPTED_FOR, StorageRefusedError
from browserfleet_api.db.models import Artifact, JobAttempt
from retention_support import (
    LIFETIME,
    Factory,
    artifact_ids,
    expire,
    factory,
    make_run,
    recorded_run,
)
from scheduling_support import migrated_engine
from sqlalchemy import select

__all__ = ["bucket", "factory", "migrated_engine"]


def _a_day_later(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat every upload as old enough to be given up."""
    monkeypatch.setattr(retention, "UPLOAD_KEPT_FOR", timedelta(seconds=-60))


def test_uploads_are_refused_long_before_they_are_deleted() -> None:
    assert retention.UPLOAD_KEPT_FOR >= UPLOAD_ACCEPTED_FOR + timedelta(hours=1)


def test_holding_object_of_a_recorded_screenshot_goes_at_once(
    factory: Factory, bucket: Bucket
) -> None:
    run = recorded_run(factory, bucket)
    assert bucket.names() == {run.key, upload_key(run.key)}

    ArtifactCleanUp(factory, bucket.store())()

    assert bucket.names() == {run.key}
    assert artifact_ids(factory) == {run.artifact_id}


def test_second_put_after_recording_is_cleaned_up_again(
    factory: Factory, bucket: Bucket
) -> None:
    run = make_run(factory)
    store = bucket.store()
    link = run.upload(store, PNG + b"first")
    run.record(factory, store)
    ArtifactCleanUp(factory, store)()

    assert put(link, PNG + b"second") == 200
    ArtifactCleanUp(factory, store)()

    assert bucket.names() == {run.key}
    assert bucket.read(run.key) == PNG + b"first"


def test_upload_never_reported_is_deleted_after_a_day(
    factory: Factory, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = make_run(factory)
    run.upload(bucket.store())

    ArtifactCleanUp(factory, bucket.store())()
    assert bucket.names() == {upload_key(run.key)}  # it may still be reported

    _a_day_later(monkeypatch)
    ArtifactCleanUp(factory, bucket.store())()
    assert bucket.names() == set()


def test_copy_that_was_never_recorded_is_deleted_with_its_upload(
    factory: Factory, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The API stopped, or gave up on storage, after the copy."""
    run = make_run(factory)
    store = bucket.store()
    run.upload(store)
    assert store.inspect(run.key) is not None
    ArtifactCleanUp(factory, store)()
    assert bucket.names() == {run.key, upload_key(run.key)}

    _a_day_later(monkeypatch)
    ArtifactCleanUp(factory, store)()

    assert bucket.names() == set()


def test_a_crash_between_the_copy_and_the_upload_leaves_the_marker(
    factory: Factory, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = make_run(factory)
    store = bucket.store()
    run.upload(store)
    assert store.inspect(run.key) is not None
    _a_day_later(monkeypatch)
    delete = store.delete

    class Crash(BaseException):
        pass

    def crash_after_first(key: str) -> None:
        delete(key)
        raise Crash

    monkeypatch.setattr(store, "delete", crash_after_first)
    with pytest.raises(Crash):
        ArtifactCleanUp(factory, store)()
    assert bucket.names() == {upload_key(run.key)}

    ArtifactCleanUp(factory, bucket.store())()

    assert bucket.names() == set()


def test_a_copy_that_cannot_be_deleted_keeps_its_marker(
    factory: Factory, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = make_run(factory)
    store = bucket.store()
    run.upload(store)
    assert store.inspect(run.key) is not None
    _a_day_later(monkeypatch)
    delete = store.delete

    def refuse_copy(key: str) -> None:
        if key == run.key:
            raise StorageRefusedError("AccessDenied")
        delete(key)

    monkeypatch.setattr(store, "delete", refuse_copy)
    ArtifactCleanUp(factory, store)()

    assert bucket.names() == {run.key, upload_key(run.key)}


@pytest.mark.parametrize("read", [1, 2])
def test_a_screenshot_recorded_after_a_read_keeps_its_object(
    factory: Factory,
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
    read: int,
) -> None:
    """The host sleeps for a day right after the clean-up has read the database."""
    run = make_run(factory)
    store = bucket.store()
    run.upload(store)
    clean_up = ArtifactCleanUp(factory, store)
    known = clean_up._known  # pyright: ignore[reportPrivateUsage]
    reads = 0

    def record_after(identities: Any) -> Any:
        nonlocal reads
        result = known(identities)
        reads += 1
        if reads == read:
            run.record(factory, store)
            _a_day_later(monkeypatch)
        return result

    monkeypatch.setattr(clean_up, "_known", record_after)
    clean_up()

    assert (run.key in bucket.names()) == (run.artifact_id in artifact_ids(factory))
    assert upload_key(run.key) in bucket.names()


def test_the_row_is_read_again_before_the_copy_of_an_old_upload_is_deleted(
    factory: Factory, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its report was checked in time, and is written only now."""
    run = make_run(factory)
    store = bucket.store()
    run.upload(store)
    _a_day_later(monkeypatch)
    clean_up = ArtifactCleanUp(factory, store)
    known = clean_up._known  # pyright: ignore[reportPrivateUsage]

    def record_after(identities: Any) -> Any:
        result = known(identities)
        if not artifact_ids(factory):
            run.record(factory, store)
        return result

    monkeypatch.setattr(clean_up, "_known", record_after)
    clean_up()

    assert artifact_ids(factory) == {run.artifact_id}
    assert run.key in bucket.names()


def test_unknown_attempts_and_other_keys_are_left_alone(
    factory: Factory,
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two installations may share a bucket, each with a database of its own."""
    known, stranger = make_run(factory), make_run(factory)
    foreign_attempt = uuid4()

    def key(**changes: Any) -> str:
        parts = {
            "tenant_id": known.tenant_id,
            "job_id": known.job_id,
            "attempt_id": known.attempt_id,
            "artifact_id": known.artifact_id,
        }
        return artifact_object_key(**{**parts, **changes})

    foreign = [
        # An attempt of another database, and its recorded copy.
        upload_key(
            key(
                attempt_id=foreign_attempt,
                artifact_id=screenshot_artifact_id(foreign_attempt),
            )
        ),
        key(
            attempt_id=foreign_attempt,
            artifact_id=screenshot_artifact_id(foreign_attempt),
        ),
        # Our attempt under another tenant or job.
        upload_key(key(tenant_id=stranger.tenant_id)),
        upload_key(key(job_id=stranger.job_id)),
        # Not our format.
        upload_key(key(artifact_id=uuid4())),
        upload_key(known.key) + "/more",
        "uploads/report.csv",
        "tenants/unrecorded",
        "backup.tar",
    ]
    for name in foreign:
        bucket.client.put_object(bucket.name, name, io.BytesIO(PNG), len(PNG))
    known.upload(bucket.store())
    _a_day_later(monkeypatch)
    caplog.set_level(logging.INFO, "browserfleet_api")

    clean_up = ArtifactCleanUp(factory, bucket.store())
    clean_up()
    clean_up()

    assert bucket.names() == set(foreign)
    # Said once, not every five minutes.
    assert caplog.text.count("6 object(s) under uploads/ are not") == 1


def test_leftovers_are_handled_page_by_page(
    factory: Factory, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retention, "_PAGE", 2)
    _a_day_later(monkeypatch)
    recorded = [recorded_run(factory, bucket) for _ in range(3)]
    for _ in range(2):
        make_run(factory).upload(bucket.store())

    ArtifactCleanUp(factory, bucket.store())()

    assert bucket.names() == {run.key for run in recorded}


def test_a_key_that_may_not_list_still_deletes_expired_artifacts(
    factory: Factory,
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    run = recorded_run(factory, bucket)
    expire(factory, run)
    store = bucket.store()

    def denied() -> Any:
        raise StorageRefusedError("AccessDenied")
        yield

    monkeypatch.setattr(store, "uploads", denied)
    ArtifactCleanUp(factory, store)()

    assert artifact_ids(factory) == set()
    assert bucket.names() == {upload_key(run.key)}
    assert "AccessDenied" in caplog.text


def test_old_report_records_nothing_once_the_upload_is_deleted(
    factory: Factory, bucket: Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = make_run(factory)
    run.upload(bucket.store())
    _a_day_later(monkeypatch)
    ArtifactCleanUp(factory, bucket.store())()

    run.record(factory, bucket.store())

    with factory() as session:
        assert session.scalars(select(Artifact)).all() == []
        assert session.get_one(JobAttempt, run.attempt_id).status == "SUCCEEDED"
    assert put(bucket.store().upload_url(run.key, expires=LIFETIME), PNG) == 200
