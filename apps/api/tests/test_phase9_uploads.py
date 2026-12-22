"""An upload link cannot change a screenshot once it is recorded (ADR-0012)."""

import hashlib
import threading
from datetime import timedelta
from typing import Any
from uuid import uuid4

import httpx2
import pytest
from artifact_support import PNG, Bucket, bucket, put
from browserfleet_api.artifacts import storage
from browserfleet_api.artifacts.keys import (
    artifact_object_key,
    parse_upload_key,
    screenshot_artifact_id,
    upload_key,
)
from minio import Minio
from minio.commonconfig import CopySource

__all__ = ["bucket"]

LIFETIME = timedelta(minutes=5)
TENANT, JOB, ATTEMPT = uuid4(), uuid4(), uuid4()
KEY = artifact_object_key(
    tenant_id=TENANT,
    job_id=JOB,
    attempt_id=ATTEMPT,
    artifact_id=screenshot_artifact_id(ATTEMPT),
)


def _sha256(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def test_second_put_does_not_change_the_recorded_screenshot(
    bucket: Bucket,
) -> None:
    store = bucket.store()
    link = store.upload_url(KEY, expires=LIFETIME)
    assert put(link, PNG + b"first") == 200
    recorded = store.inspect(KEY)
    assert recorded is not None

    put(link, PNG + b"second")

    served = httpx2.get(store.download_url(KEY, expires=LIFETIME)).content
    assert _sha256(served) == recorded.checksum == _sha256(PNG + b"first")
    assert len(served) == recorded.size_bytes


def test_second_put_before_the_report_is_the_one_recorded(
    bucket: Bucket,
) -> None:
    store = bucket.store()
    link = store.upload_url(KEY, expires=LIFETIME)
    assert [put(link, PNG + b"first"), put(link, PNG + b"second")] == [200, 200]

    recorded = store.inspect(KEY)

    assert recorded is not None and recorded.checksum == _sha256(PNG + b"second")
    assert bucket.read(KEY) == PNG + b"second"


def test_upload_replaced_during_the_check(
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = bucket.store()
    link = store.upload_url(KEY, expires=LIFETIME)
    assert put(link, PNG + b"first") == 200
    read = Minio.get_object
    replaced: list[int] = []

    def replace_then_read(client: Minio, *args: Any, **kwargs: Any) -> Any:
        replaced.append(put(link, PNG + b"replaced by the link's holder"))
        return read(client, *args, **kwargs)

    monkeypatch.setattr(Minio, "get_object", replace_then_read)
    recorded = store.inspect(KEY)
    monkeypatch.undo()

    assert replaced == [200]
    served = httpx2.get(store.download_url(KEY, expires=LIFETIME)).content
    assert recorded is not None
    assert (recorded.checksum, recorded.size_bytes) == (_sha256(served), len(served))
    assert served == PNG + b"first"


@pytest.mark.parametrize("conditional", [True, False])
def test_upload_swapped_for_a_too_large_one_is_not_recorded(
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
    conditional: bool,
) -> None:
    monkeypatch.setattr(storage, "MAX_ARTIFACT_BYTES", 100)
    store = bucket.store()
    link = store.upload_url(KEY, expires=LIFETIME)
    assert put(link, PNG) == 200
    copy = Minio.copy_object

    def swap_then_copy(client: Minio, *args: Any, **kwargs: Any) -> Any:
        assert put(link, b"x" * 101) == 200
        return copy(client, *args, **kwargs)

    monkeypatch.setattr(Minio, "copy_object", swap_then_copy)
    if not conditional:  # storage that ignores the condition on the copy

        def without_condition(bucket: str, key: str, **_: Any) -> CopySource:
            return CopySource(bucket, key)

        monkeypatch.setattr(storage, "CopySource", without_condition)

    assert store.inspect(KEY) is None
    assert (KEY in bucket.names()) == (not conditional)


def test_too_large_an_upload_is_not_copied(
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storage, "MAX_ARTIFACT_BYTES", 100)
    store = bucket.store()
    assert put(store.upload_url(KEY, expires=LIFETIME), b"x" * 101) == 200

    assert store.inspect(KEY) is None
    assert bucket.names() == {upload_key(KEY)}


def test_an_old_upload_is_not_recorded(
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The clean-up deletes it some time later, so the two can never meet."""
    store = bucket.store()
    assert put(store.upload_url(KEY, expires=LIFETIME), PNG) == 200
    monkeypatch.setattr(storage, "UPLOAD_ACCEPTED_FOR", timedelta(seconds=-60))

    assert store.inspect(KEY) is None
    assert bucket.names() == {upload_key(KEY)}


def test_missing_upload_is_not_recorded(bucket: Bucket) -> None:
    assert bucket.store().inspect(KEY) is None
    assert bucket.names() == set()


def test_check_given_up_before_the_copy_copies_nothing(
    bucket: Bucket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = bucket.store()
    assert put(store.upload_url(KEY, expires=LIFETIME), PNG) == 200
    monkeypatch.setattr(storage, "INSPECT_DEADLINE_SECONDS", 0.2)
    stat = Minio.stat_object
    released = threading.Event()

    def slow(client: Minio, *args: Any, **kwargs: Any) -> Any:
        assert released.wait(10)
        return stat(client, *args, **kwargs)

    monkeypatch.setattr(Minio, "stat_object", slow)
    earlier = set(threading.enumerate())
    assert store.inspect(KEY) is None
    released.set()
    for thread in set(threading.enumerate()) - earlier:
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert bucket.names() == {upload_key(KEY)}


def test_recorded_object_is_served_as_png(bucket: Bucket) -> None:
    store = bucket.store()
    link = store.upload_url(KEY, expires=LIFETIME)
    headers = {"Content-Type": "text/html", "Content-Disposition": "inline"}
    assert put(link, b"<script>alert(1)</script>", **headers) == 200
    assert store.inspect(KEY) is not None

    response = httpx2.get(store.download_url(KEY, expires=LIFETIME))

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert "content-disposition" not in response.headers


def test_final_key_format(bucket: Bucket) -> None:
    artifact = screenshot_artifact_id(ATTEMPT)
    assert KEY == f"tenants/{TENANT}/jobs/{JOB}/attempts/{ATTEMPT}/{artifact}"
    store = bucket.store()
    assert put(store.upload_url(KEY, expires=LIFETIME), PNG) == 200
    assert bucket.names() == {f"uploads/{KEY}"}
    assert store.inspect(KEY) is not None
    assert bucket.names() == {f"uploads/{KEY}", KEY}


def test_upload_key_is_read_back() -> None:
    parsed = parse_upload_key(upload_key(KEY))

    assert parsed is not None
    assert (parsed.tenant_id, parsed.job_id, parsed.attempt_id) == (
        TENANT,
        JOB,
        ATTEMPT,
    )
    assert parsed.artifact_id == screenshot_artifact_id(ATTEMPT)
    assert parsed.object_key == KEY


@pytest.mark.parametrize(
    "key",
    [
        KEY,
        f"uploads/{KEY}/more",
        f"uploads/{KEY.upper()}",
        f"uploads/{KEY.replace('-', '')}",
        f"uploads/{KEY}\n",
        f"uploads/uploads/{KEY}",
        "uploads/tenants/t/jobs/j/attempts/a/artifact",
        "uploads/report.csv",
        "uploads/",
        # Well formed, but not an identifier this server gives out.
        f"uploads/tenants/{TENANT}/jobs/{JOB}/attempts/{ATTEMPT}/{uuid4()}",
    ],
)
def test_other_keys_are_not_uploads(key: str) -> None:
    assert parse_upload_key(key) is None
