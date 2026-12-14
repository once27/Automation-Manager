"""S3-compatible object storage for job artifacts.

Workers and clients move bytes with short-lived signed URLs. The API reads an
uploaded object only to record its size and checksum.
"""

import hashlib
import logging
import os
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit

import urllib3
from minio import Minio
from minio.error import MinioException, S3Error

logger = logging.getLogger(__name__)

MAX_ARTIFACT_BYTES = 10 * 1024 * 1024
_REGION = "us-east-1"  # set explicitly so signing never needs a network call
_DEFAULT_BUCKET = "browserfleet-artifacts"
_STORAGE_ERRORS = (MinioException, urllib3.exceptions.HTTPError, OSError, ValueError)


@dataclass(frozen=True, slots=True)
class StoredObject:
    size_bytes: int
    checksum: str


def _client(endpoint: str, access_key: str, secret_key: str) -> Minio:
    parts = urlsplit(endpoint)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.path.strip("/"):
        raise RuntimeError("artifact endpoints must look like http(s)://host:port")
    return Minio(
        parts.netloc,
        access_key=access_key,
        secret_key=secret_key,
        secure=parts.scheme == "https",
        region=_REGION,
        http_client=urllib3.PoolManager(
            timeout=urllib3.Timeout(connect=3, read=10),
            retries=urllib3.Retry(total=1, backoff_factor=0.2),
        ),
    )


class ArtifactStore:
    def __init__(
        self,
        *,
        endpoint: str,
        worker_endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
    ) -> None:
        self.bucket = bucket
        self._internal = _client(endpoint, access_key, secret_key)
        # Workers may reach the same storage under another host name.
        self._for_workers = _client(worker_endpoint, access_key, secret_key)
        self._bucket_ready = False

    def ensure_bucket(self) -> bool:
        """Create the bucket if needed. Uses the network: call with no locks held."""
        if not self._bucket_ready:
            try:
                if not self._internal.bucket_exists(self.bucket):
                    try:
                        self._internal.make_bucket(self.bucket)
                    except S3Error as error:
                        # Another caller created it after the check above.
                        if error.code != "BucketAlreadyOwnedByYou":
                            raise
            except _STORAGE_ERRORS:
                logger.warning("artifact storage unavailable", exc_info=True)
                return False
            self._bucket_ready = True
        return True

    def upload_url(self, key: str, *, expires: timedelta) -> str:
        """A signed URL to PUT one object; computed locally."""
        return self._for_workers.presigned_put_object(self.bucket, key, expires=expires)

    def download_url(self, key: str, *, expires: timedelta) -> str:
        return self._internal.presigned_get_object(self.bucket, key, expires=expires)

    def inspect(self, key: str) -> StoredObject | None:
        """Size and SHA-256 of an uploaded object; ``None`` if absent or too big."""
        try:
            size = self._internal.stat_object(self.bucket, key).size
            if size is None or size > MAX_ARTIFACT_BYTES:
                logger.warning("artifact %s ignored: size %s", key, size)
                return None
            response = self._internal.get_object(self.bucket, key)
            try:
                digest = hashlib.sha256(response.read()).hexdigest()
            finally:
                response.close()
                response.release_conn()
        except _STORAGE_ERRORS:
            logger.warning("artifact %s could not be read", key, exc_info=True)
            return None
        return StoredObject(size_bytes=size, checksum=f"sha256:{digest}")


def load_artifact_store() -> ArtifactStore | None:
    """Build the store from the environment; artifacts are off when unset."""
    endpoint = os.environ.get("BROWSERFLEET_ARTIFACT_ENDPOINT", "").strip()
    if not endpoint:
        return None
    access_key = os.environ.get("BROWSERFLEET_ARTIFACT_ACCESS_KEY", "")
    secret_key = os.environ.get("BROWSERFLEET_ARTIFACT_SECRET_KEY", "")
    if not access_key or not secret_key:
        raise RuntimeError(
            "BROWSERFLEET_ARTIFACT_ENDPOINT is set; the access and secret keys must be too"
        )
    return ArtifactStore(
        endpoint=endpoint,
        worker_endpoint=os.environ.get("BROWSERFLEET_ARTIFACT_WORKER_ENDPOINT", "").strip()
        or endpoint,
        access_key=access_key,
        secret_key=secret_key,
        bucket=os.environ.get("BROWSERFLEET_ARTIFACT_BUCKET", "").strip() or _DEFAULT_BUCKET,
    )
