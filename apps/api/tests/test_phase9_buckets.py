"""Clean-up deletes an artifact only from the bucket that holds it (ADR-0012)."""

import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from artifact_support import Bucket, bucket
from browserfleet_api.artifacts import retention
from browserfleet_api.artifacts.retention import ArtifactCleanUp
from browserfleet_api.artifacts.storage import (
    ArtifactStore,
    StorageUnavailableError,
    Upload,
)
from browserfleet_api.db.models import Artifact
from retention_support import (
    Factory,
    RecordingStore,
    Run,
    artifact_ids,
    expire,
    factory,
    make_run,
    recorded_run,
)
from scheduling_support import migrated_engine
from sqlalchemy import Engine, event, select, update

__all__ = ["bucket", "factory", "migrated_engine"]


@pytest.fixture
def wrong(bucket: Bucket) -> Iterator[ArtifactStore]:
    """A store with a mistyped bucket name, which the first dispatch has created."""
    store = bucket.store(bucket=f"bftest-{uuid4().hex}")
    assert store.ensure_bucket()
    yield store
    bucket.client.remove_bucket(store.bucket)


def _set_bucket(factory: Factory, run: Run, name: str | None) -> None:
    with factory.begin() as session:
        session.execute(
            update(Artifact).where(Artifact.id == run.artifact_id).values(bucket=name)
        )


def _bucket_of(factory: Factory, run: Run) -> str | None:
    with factory() as session:
        return session.scalars(
            select(Artifact.bucket).where(Artifact.id == run.artifact_id)
        ).one()


def _expired(factory: Factory, bucket: Bucket, hours: int = 1) -> Run:
    run = recorded_run(factory, bucket)
    expire(factory, run, ago=timedelta(hours=hours))
    return run


def test_a_wrong_bucket_that_was_created_does_not_lose_the_rows(
    factory: Factory,
    bucket: Bucket,
    wrong: ArtifactStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    run = _expired(factory, bucket)

    clean_up = ArtifactCleanUp(factory, wrong)
    clean_up()
    clean_up()

    assert artifact_ids(factory) == {run.artifact_id}
    assert run.key in bucket.names()
    assert caplog.text.count("in another bucket") == 1  # not every five minutes
    assert bucket.name in caplog.text

    ArtifactCleanUp(factory, bucket.store())()  # the name is corrected

    assert artifact_ids(factory) == set()
    assert run.key not in bucket.names()


def test_the_bucket_is_recorded_with_the_artifact(
    factory: Factory, bucket: Bucket
) -> None:
    assert _bucket_of(factory, recorded_run(factory, bucket)) == bucket.name


@pytest.mark.parametrize("named", [True, False])
def test_artifacts_that_are_kept_do_not_hold_up_the_ones_behind(
    factory: Factory,
    bucket: Bucket,
    wrong: ArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
    named: bool,
) -> None:
    monkeypatch.setattr(retention, "_PAGE", 2)
    kept = [_expired(factory, bucket, hours=9 - index) for index in range(5)]
    for run in kept:
        _set_bucket(factory, run, bucket.name if named else None)
    behind = make_run(factory)
    behind.upload(wrong)
    behind.record(factory, wrong)
    expire(factory, behind)

    # Its upload goes in the same pass, so that the bucket can be removed.
    monkeypatch.setattr(retention, "UPLOAD_KEPT_FOR", timedelta(seconds=-60))
    ArtifactCleanUp(factory, wrong)()

    assert artifact_ids(factory) == {run.artifact_id for run in kept}
    assert {run.key for run in kept} <= bucket.names()


def test_an_artifact_with_no_bucket_is_deleted_where_it_is_found(
    factory: Factory,
    bucket: Bucket,
    wrong: ArtifactStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Recorded before the bucket was."""
    run = _expired(factory, bucket)
    _set_bucket(factory, run, None)

    clean_up = ArtifactCleanUp(factory, wrong)
    clean_up()
    clean_up()

    assert artifact_ids(factory) == {run.artifact_id}
    assert _bucket_of(factory, run) is None
    assert run.key in bucket.names()
    assert caplog.text.count("were not found in the bucket") == 1

    ArtifactCleanUp(factory, bucket.store())()

    assert artifact_ids(factory) == set()
    assert run.key not in bucket.names()


def test_an_artifact_with_no_bucket_is_kept_while_the_bucket_is_missing(
    factory: Factory, bucket: Bucket
) -> None:
    run = _expired(factory, bucket)
    _set_bucket(factory, run, None)

    ArtifactCleanUp(factory, bucket.store(bucket=f"bftest-{uuid4().hex}"))()

    assert artifact_ids(factory) == {run.artifact_id}


def test_a_crash_before_the_row_of_an_artifact_with_no_bucket_is_finished(
    factory: Factory, bucket: Bucket, migrated_engine: Engine
) -> None:
    """Its object is gone by then, so nothing else says where it was."""
    run = _expired(factory, bucket)
    _set_bucket(factory, run, None)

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


def test_a_lookup_that_fails_keeps_the_row_and_goes_on(
    factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    runs = [make_run(factory) for _ in range(5)]
    for index, run in enumerate(runs):
        run.record(factory, RecordingStore())
        expire(factory, run, ago=timedelta(hours=9 - index))
    for run in runs[:4]:
        _set_bucket(factory, run, None)

    class Failing(RecordingStore):
        def keeps_old_versions(self) -> bool:
            return False

        def check_bucket(self) -> None:
            pass

        def uploads(self) -> Any:
            return iter(list[Upload]())

        def holds(self, key: str) -> bool:
            raise StorageUnavailableError("500 InternalError")

        def delete(self, key: str) -> None:
            assert key == runs[4].key

    ArtifactCleanUp(factory, Failing())()

    assert artifact_ids(factory) == {run.artifact_id for run in runs[:4]}
    assert "4 object(s) could not be" in caplog.text
    # A failure is not a missing object.
    assert "were not found in the bucket" not in caplog.text
    assert [r for r in caplog.records if r.levelno > logging.WARNING] == []
