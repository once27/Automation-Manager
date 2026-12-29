"""S3-compatible object storage for job artifacts.

Workers and clients move bytes with short-lived signed URLs. A worker uploads to a
holding key. The API copies that upload to the artifact's own key, which no link can
write to, and reads the copy to record its size and checksum, within a total
deadline (ADR-0012).
"""

import hashlib
import logging
import os
import re
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, wait
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import NoReturn
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError

import urllib3
from minio import Minio
from minio.commonconfig import REPLACE, CopySource
from minio.error import InvalidResponseError, MinioException, S3Error, ServerError

from browserfleet_api.artifacts.keys import (
    SESSION_UPLOAD_PREFIX,
    UPLOAD_PREFIX,
    upload_key,
)
from browserfleet_api.artifacts.kinds import KindRules
from browserfleet_api.structured_logs import current_log_context, start_log_context

logger = logging.getLogger(__name__)

MAX_ARTIFACT_BYTES = 10 * 1024 * 1024
INSPECT_DEADLINE_SECONDS = 30.0
# Of one receive. A request that reaches it is sent once more.
READ_TIMEOUT_SECONDS = 10.0
# An older upload is not recorded. The clean-up deletes unrecorded uploads twice as
# old (``retention.UPLOAD_KEPT_FOR``), so the two do not meet unless a check stands
# still for that long.
UPLOAD_ACCEPTED_FOR = timedelta(hours=12)
_READ_BYTES = 64 * 1024
_DEFAULT_REGION = "us-east-1"
_REGION = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_S3_CODE = re.compile(r"[A-Za-z0-9]{1,64}")
_DEFAULT_BUCKET = "browserfleet-artifacts"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_PUBLIC_ENDPOINT_ENV = "BROWSERFLEET_ARTIFACT_PUBLIC_ENDPOINT"
_REGION_ENV = "BROWSERFLEET_ARTIFACT_REGION"
_STORAGE_ERRORS = (
    MinioException,
    urllib3.exceptions.HTTPError,
    OSError,
    ValueError,
    ParseError,  # a success answer that is not XML, as from a proxy
)


@dataclass(frozen=True, slots=True)
class StoredObject:
    size_bytes: int
    checksum: str
    bucket: str | None = None


@dataclass(frozen=True, slots=True)
class Upload:
    """An object under the holding prefix."""

    key: str
    last_modified: datetime


class StorageUnavailableError(Exception):
    """Storage did not answer, or not as storage does."""


class StorageRefusedError(Exception):
    """Storage answered and refused this one request."""


class UploadRefusedError(Exception):
    """An upload that is not recorded, now or later. The text is safe to log."""


class ChecksumMismatchError(UploadRefusedError):
    """What was uploaded is not what the worker declared."""

    def __init__(self) -> None:
        super().__init__("what was stored is not what the worker declared")


class BucketMissingError(Exception):
    """There is no such bucket (yet: it is created on first use)."""


def _describe(error: Exception) -> str:
    """What failed, without a word of the answer, an address or a key.

    Their own messages quote the body of the answer, which may be a proxy's page,
    or the address of the request. The S3 code comes out of the body too, so only
    what looks like one is repeated.
    """
    details: list[str] = []
    status: object = None
    if isinstance(error, S3Error):
        status = error.response.status
        if error.code is not None and _S3_CODE.fullmatch(error.code):
            details.append(error.code)
    elif isinstance(error, ServerError):
        status = error.status_code
    elif isinstance(error, InvalidResponseError):
        status = getattr(error, "_code", None)  # it has no public name
    elif isinstance(error, urllib3.exceptions.MaxRetryError) and error.reason:
        details.append(type(error.reason).__name__)
    if status is not None:
        details.append(f"status {status}")
    name = type(error).__name__
    return f"{name} ({', '.join(details)})" if details else name


def _raise_storage_error(error: Exception) -> NoReturn:
    if isinstance(error, S3Error):
        if error.code == "NoSuchBucket":
            raise BucketMissingError(_describe(error)) from error
        # 501: this storage does not have the request at all.
        if error.response.status < 500 or error.response.status == 501:
            raise StorageRefusedError(_describe(error)) from error
    elif isinstance(error, ValueError):  # the key itself is not a possible one
        raise StorageRefusedError(_describe(error)) from error
    raise StorageUnavailableError(_describe(error)) from error


class _NotInTimeError(Exception):
    """Storage took longer than the caller waits."""


def _by_deadline[T](read: Callable[[threading.Event], T], seconds: float) -> T:
    """The result of ``read``. At the deadline it is told to stop, and this raises
    ``_NotInTimeError``.

    The client's timeouts apply to each receive, so a server that keeps sending a little
    would pass them all: the read runs on its own thread, and the caller stops waiting.
    """
    outcome: Future[T] = Future()
    abandoned = threading.Event()
    ids = current_log_context()

    def run() -> None:
        # Its own copy: the caller goes on to other work after the deadline.
        start_log_context(**ids)
        try:
            outcome.set_result(read(abandoned))
        except BaseException as error:  # noqa: BLE001
            outcome.set_exception(error)

    # A daemon, so that storage that never finishes cannot hold up an exit.
    threading.Thread(target=run, name="artifact-read", daemon=True).start()
    if not wait([outcome], timeout=seconds).done:
        abandoned.set()
        raise _NotInTimeError
    return outcome.result()


def _client(endpoint: str, access_key: str, secret_key: str, region: str) -> Minio:
    parts = urlsplit(endpoint)
    if (
        parts.scheme not in ("http", "https")
        or not parts.netloc
        or parts.path.strip("/")
        # In the text, not the parts: an empty query and some spaces are lost there.
        or any(char in "?#" or char.isspace() for char in endpoint)
    ):
        raise RuntimeError("artifact endpoints must look like http(s)://host:port")
    return Minio(
        parts.netloc,
        access_key=access_key,
        secret_key=secret_key,
        secure=parts.scheme == "https",
        region=region,  # always set, so signing never needs a network call
        http_client=urllib3.PoolManager(
            timeout=urllib3.Timeout(connect=3, read=READ_TIMEOUT_SECONDS),
            # Storage does not get to say how long the API sleeps.
            retries=urllib3.Retry(
                total=1, backoff_factor=0.2, respect_retry_after_header=False
            ),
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
        public_endpoint: str | None = None,
        region: str = _DEFAULT_REGION,
    ) -> None:
        self.bucket = bucket
        self._internal = _client(endpoint, access_key, secret_key, region)
        # Workers and clients may reach the same storage under other host names. A
        # signature covers the host, so each needs links signed for its own.
        self._for_workers = _client(worker_endpoint, access_key, secret_key, region)
        self._for_clients = _client(
            public_endpoint or endpoint, access_key, secret_key, region
        )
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
            except _STORAGE_ERRORS as error:
                logger.warning("artifact storage unavailable: %s", _describe(error))
                return False
            self._bucket_ready = True
        return True

    def upload_url(self, key: str, *, expires: timedelta) -> str:
        """A signed URL to PUT the upload for ``key``; computed locally.

        It writes to the holding key, not to ``key``: it can be used again until it
        expires, and must not be able to change what ``inspect`` has recorded.
        """
        return self._for_workers.presigned_put_object(
            self.bucket, upload_key(key), expires=expires
        )

    def download_url(self, key: str, *, expires: timedelta) -> str:
        """A signed URL to GET one object, for clients; computed locally."""
        return self._for_clients.presigned_get_object(self.bucket, key, expires=expires)

    def worker_download_url(self, key: str, *, expires: timedelta) -> str:
        """A signed URL to GET one object, for workers; computed locally."""
        return self._for_workers.presigned_get_object(self.bucket, key, expires=expires)

    def read(self, key: str, *, max_bytes: int, deadline_seconds: float) -> bytes:
        """The whole of one object of at most ``max_bytes``, held in memory.

        Raises ``UploadRefusedError`` if it is not there or larger, and
        ``StorageUnavailableError`` if asking again later may help.
        """

        def get(abandoned: threading.Event) -> bytes:
            try:
                response = self._internal.get_object(self.bucket, key)
                try:
                    data = bytearray()
                    while chunk := response.read1(_READ_BYTES):
                        if abandoned.is_set():
                            raise _NotInTimeError
                        data += chunk
                        if len(data) > max_bytes:
                            raise UploadRefusedError("it is larger than the limit")
                    return bytes(data)
                finally:
                    response.close()
                    response.release_conn()
            except _STORAGE_ERRORS as error:
                try:
                    _raise_storage_error(error)
                except (StorageRefusedError, BucketMissingError) as refused:
                    raise UploadRefusedError(str(refused)) from error

        try:
            return _by_deadline(get, deadline_seconds)
        except _NotInTimeError:
            raise StorageUnavailableError("not read within the deadline") from None

    def inspect(self, key: str) -> StoredObject | None:
        """Put the upload for ``key`` in place; return its size and SHA-256.

        ``None`` if it is absent, too big, too old, replaced while it was copied, or
        not read within the deadline. Both values are of the copy at ``key``. No link
        can write there, and a copy that storage carries out late (the client sends
        a request again after a timeout) writes the same bytes or nothing.
        """
        try:
            return _by_deadline(
                lambda abandoned: self._read(key, abandoned), INSPECT_DEADLINE_SECONDS
            )
        except _NotInTimeError:
            logger.warning("artifact %s not read within the deadline", key)
            return None

    def take(
        self, key: str, rules: KindRules, *, size_bytes: int, checksum: str | None
    ) -> StoredObject:
        """Put the upload for ``key`` in place if it is the file that was declared.

        Unlike ``inspect`` it may run twice at once, also in two processes: a worker
        that got no answer asks again. So nothing is copied to ``key``, where a recorded
        artifact may be by now, before its bytes were read and found to be the declared
        ones, and only the version that was read is copied.

        Raises ``UploadRefusedError`` if it is not to be recorded, and
        ``StorageUnavailableError`` if asking again later may help.
        """
        try:
            return _by_deadline(
                lambda abandoned: self._take(
                    key, rules, size_bytes, checksum, abandoned
                ),
                rules.deadline_seconds,
            )
        except _NotInTimeError:
            raise StorageUnavailableError("not read within the deadline") from None

    def _take(
        self,
        key: str,
        rules: KindRules,
        size_bytes: int,
        checksum: str | None,
        abandoned: threading.Event,
    ) -> StoredObject:
        held = upload_key(key)
        try:
            upload = self._internal.stat_object(self.bucket, held)
            if upload.size is None or upload.size > rules.max_bytes:
                raise UploadRefusedError(f"its size is {upload.size}")
            modified = upload.last_modified
            if modified is None or datetime.now(UTC) - modified > UPLOAD_ACCEPTED_FOR:
                raise UploadRefusedError("it was uploaded too long ago")
            if upload.size != size_bytes:
                raise ChecksumMismatchError
            read, etag = self._digest(held, rules, abandoned)
            if read != checksum:
                raise ChecksumMismatchError
            self._internal.copy_object(
                self.bucket,
                key,
                CopySource(self.bucket, held, match_etag=etag),
                metadata={
                    "Content-Type": rules.content_type,
                    # Saved, never shown as a page of the storage's address.
                    "Content-Disposition": "attachment",
                },
                metadata_directive=REPLACE,
            )
            # Storage that ignores the condition may have copied a later upload.
            copied, _ = self._digest(key, rules, abandoned)
        except _STORAGE_ERRORS as error:
            try:
                _raise_storage_error(error)
            except (StorageRefusedError, BucketMissingError) as refused:
                raise UploadRefusedError(str(refused)) from error
        if copied != checksum:
            raise ChecksumMismatchError
        return StoredObject(size_bytes, copied, self.bucket)

    def _digest(
        self, key: str, rules: KindRules, abandoned: threading.Event
    ) -> tuple[str, str]:
        """The checksum of an object, and the ETag of the bytes it was made from."""
        digest = hashlib.sha256()
        may_be_kept = rules.content_check()
        size = 0
        response = self._internal.get_object(self.bucket, key)
        try:
            etag = response.headers.get("ETag", "").strip('"')
            while True:
                chunk = response.read1(_READ_BYTES)
                if abandoned.is_set():
                    raise _NotInTimeError  # nobody waits for it any more
                digest.update(chunk)
                size += len(chunk)
                if size > rules.max_bytes:
                    raise UploadRefusedError(f"it has more than {rules.max_bytes} bytes")
                if not may_be_kept(chunk, not chunk):
                    raise UploadRefusedError("its content is not of its kind")
                if not chunk:
                    return f"sha256:{digest.hexdigest()}", etag
        finally:
            response.close()
            response.release_conn()

    def _read(self, key: str, abandoned: threading.Event) -> StoredObject | None:
        try:
            held = upload_key(key)
            upload = self._internal.stat_object(self.bucket, held)
            if self._too_big(key, upload.size):
                return None
            modified = upload.last_modified
            if modified is None or datetime.now(UTC) - modified > UPLOAD_ACCEPTED_FOR:
                logger.warning("artifact %s ignored: uploaded at %s", key, modified)
                return None
            if abandoned.is_set():
                return None
            self._internal.copy_object(
                self.bucket,
                key,
                # Only of what was just measured. A copy that timed out may still be
                # carried out after the next one was recorded, and must not bring in
                # a later upload then.
                CopySource(self.bucket, held, match_etag=upload.etag),
                # The uploader chose the headers; only these are served.
                metadata={"Content-Type": "image/png"},
                metadata_directive=REPLACE,
            )
            # Storage that ignores the condition may have copied a later upload.
            size = self._internal.stat_object(self.bucket, key).size
            if size is None or self._too_big(key, size) or abandoned.is_set():
                return None
            response = self._internal.get_object(self.bucket, key)
            try:
                digest = hashlib.sha256()
                # read1 returns what has arrived, so an abandoned read stops soon.
                while chunk := response.read1(_READ_BYTES):
                    if abandoned.is_set():
                        return None
                    digest.update(chunk)
            finally:
                response.close()
                response.release_conn()
        except _STORAGE_ERRORS as error:
            logger.warning("artifact %s could not be read: %s", key, _describe(error))
            return None
        return StoredObject(
            size_bytes=size,
            checksum=f"sha256:{digest.hexdigest()}",
            bucket=self.bucket,
        )

    @staticmethod
    def _too_big(key: str, size: int | None) -> bool:
        if size is not None and size <= MAX_ARTIFACT_BYTES:
            return False
        logger.warning("artifact %s ignored: size %s", key, size)
        return True

    def delete(self, key: str) -> None:
        """Delete one object; one that is not there counts as deleted.

        Raises one of the three errors above.
        """
        try:
            self._internal.remove_object(self.bucket, key)
        except _STORAGE_ERRORS as error:
            _raise_storage_error(error)

    def holds(self, key: str) -> bool:
        """Whether the object is in this bucket. Also false if there is no bucket.

        Raises ``StorageRefusedError`` or ``StorageUnavailableError``.
        """
        try:
            self._internal.stat_object(self.bucket, key)
        except S3Error as error:
            if error.code == "NoSuchKey":
                return False
            _raise_storage_error(error)
        except _STORAGE_ERRORS as error:
            _raise_storage_error(error)
        return True

    def check_bucket(self) -> None:
        """Ask for the bucket itself: does storage answer at all?

        Raises one of the three errors above.
        """
        try:
            exists = self._internal.bucket_exists(self.bucket)
        except _STORAGE_ERRORS as error:
            _raise_storage_error(error)
        if not exists:
            raise BucketMissingError("NoSuchBucket")

    def uploads(self) -> Iterator[Upload]:
        """Everything under the holding prefix, read page by page.

        Raises one of the three errors above, also part of the way through.
        """
        return self._listed(UPLOAD_PREFIX)

    def session_uploads(self) -> Iterator[Upload]:
        """``uploads`` of session states only."""
        return self._listed(SESSION_UPLOAD_PREFIX)

    def _listed(self, prefix: str) -> Iterator[Upload]:
        try:
            for item in self._internal.list_objects(
                self.bucket, prefix=prefix, recursive=True
            ):
                if item.object_name is not None and item.last_modified is not None:
                    yield Upload(item.object_name, item.last_modified)
        except _STORAGE_ERRORS as error:
            _raise_storage_error(error)

    def keeps_old_versions(self) -> bool:
        """Whether a deleted object may stay readable by its version id.

        Also while versioning is suspended: the versions made before that remain.
        Raises one of the three errors above.
        """
        try:
            return self._internal.get_bucket_versioning(self.bucket).status is not None
        except _STORAGE_ERRORS as error:
            _raise_storage_error(error)


def _public_endpoint() -> str | None:
    """Where clients reach storage. A download link is a secret, so it needs TLS."""
    endpoint = os.environ.get(_PUBLIC_ENDPOINT_ENV, "").strip()
    if not endpoint:
        return None
    parts = urlsplit(endpoint)
    if parts.scheme == "http" and (parts.hostname or "") not in _LOOPBACK_HOSTS:
        raise RuntimeError(
            f"{_PUBLIC_ENDPOINT_ENV} must use https unless the host is this machine: "
            "anyone who can read a download link can fetch the file"
        )
    return endpoint


def _region() -> str:
    region = os.environ.get(_REGION_ENV, "").strip() or _DEFAULT_REGION
    if _REGION.fullmatch(region) is None:
        raise RuntimeError(f"{_REGION_ENV} is not a region name such as eu-west-1")
    return region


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
        worker_endpoint=os.environ.get(
            "BROWSERFLEET_ARTIFACT_WORKER_ENDPOINT", ""
        ).strip()
        or endpoint,
        access_key=access_key,
        secret_key=secret_key,
        bucket=os.environ.get("BROWSERFLEET_ARTIFACT_BUCKET", "").strip()
        or _DEFAULT_BUCKET,
        public_endpoint=_public_endpoint(),
        region=_region(),
    )
