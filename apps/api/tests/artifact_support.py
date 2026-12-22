"""Real object storage for artifact tests: each test gets a bucket of its own."""

import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2
import pytest
from browserfleet_api.artifacts.storage import ArtifactStore
from minio import Minio

PNG = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True, slots=True)
class Bucket:
    """A bucket of one test, seen as the operator sees it."""

    name: str
    endpoint: str
    client: Minio
    keys: dict[str, str] = field(repr=False)

    def store(self, **changes: Any) -> ArtifactStore:
        return ArtifactStore(
            **{
                "endpoint": self.endpoint,
                "worker_endpoint": self.endpoint,
                "bucket": self.name,
                **self.keys,
                **changes,
            }
        )

    def names(self, prefix: str = "") -> set[str]:
        return {
            str(item.object_name)
            for item in self.client.list_objects(
                self.name, prefix=prefix, recursive=True
            )
        }

    def read(self, key: str) -> bytes:
        response = self.client.get_object(self.name, key)
        try:
            return response.read()
        finally:
            response.close()
            response.release_conn()


@pytest.fixture
def bucket() -> Iterator[Bucket]:
    endpoint = os.environ.get("BROWSERFLEET_TEST_ARTIFACT_ENDPOINT")
    if not endpoint:
        pytest.skip("set BROWSERFLEET_TEST_ARTIFACT_ENDPOINT to run the MinIO test")
    keys = {
        "access_key": os.environ["BROWSERFLEET_TEST_ARTIFACT_ACCESS_KEY"],
        "secret_key": os.environ["BROWSERFLEET_TEST_ARTIFACT_SECRET_KEY"],
    }
    parts = urlsplit(endpoint)
    client = Minio(
        parts.netloc,
        access_key=keys["access_key"],
        secret_key=keys["secret_key"],
        secure=parts.scheme == "https",
        region="us-east-1",
    )
    name = f"bftest-{uuid4().hex}"
    client.make_bucket(name)
    try:
        yield Bucket(name, endpoint, client, keys)
    finally:
        if client.bucket_exists(name):
            for item in list(
                client.list_objects(name, recursive=True, include_version=True)
            ):
                client.remove_object(
                    name, str(item.object_name), version_id=item.version_id
                )
            client.remove_bucket(name)


def put(url: str, data: bytes, **headers: str) -> int:
    """What a worker does with its link."""
    return httpx2.put(url, content=data, headers=headers).status_code
