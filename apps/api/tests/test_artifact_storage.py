"""Bucket creation must tolerate another caller creating the bucket first."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import urllib3
from browserfleet_api.artifacts.storage import ArtifactStore
from minio import Minio
from minio.error import S3Error


def _s3_error(code: str) -> S3Error:
    return S3Error(urllib3.HTTPResponse(status=409), code, code, None, None, None)


def _store() -> ArtifactStore:
    return ArtifactStore(
        endpoint="http://storage.test:9000",
        worker_endpoint="http://storage.test:9000",
        access_key="access",
        secret_key="secret-key",
        bucket="artifacts",
    )


def test_concurrent_creation_of_a_missing_bucket_succeeds_for_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    both_saw_it_missing = threading.Barrier(2, timeout=5)
    first_creation = threading.Lock()

    def missing(client: Minio, bucket_name: str) -> bool:
        both_saw_it_missing.wait()
        return False

    def create(client: Minio, bucket_name: str) -> None:
        if not first_creation.acquire(blocking=False):
            raise _s3_error("BucketAlreadyOwnedByYou")

    monkeypatch.setattr(Minio, "bucket_exists", missing)
    monkeypatch.setattr(Minio, "make_bucket", create)
    store = _store()

    with ThreadPoolExecutor(2) as pool:
        calls = [pool.submit(store.ensure_bucket) for _ in range(2)]
        results = [call.result() for call in calls]

    assert results == [True, True]


@pytest.mark.parametrize("code", ["AccessDenied", "BucketAlreadyExists"])
def test_other_creation_errors_still_report_storage_unavailable(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    def missing(client: Minio, bucket_name: str) -> bool:
        return False

    def refuse(client: Minio, bucket_name: str) -> None:
        raise _s3_error(code)

    monkeypatch.setattr(Minio, "bucket_exists", missing)
    monkeypatch.setattr(Minio, "make_bucket", refuse)

    assert _store().ensure_bucket() is False
