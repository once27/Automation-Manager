"""Bucket creation must tolerate another caller creating the bucket first."""

import hashlib
import socket
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from email.utils import format_datetime

import pytest
import urllib3
from browserfleet_api.artifacts import storage
from browserfleet_api.artifacts.storage import (
    ArtifactStore,
    StorageUnavailableError,
    StoredObject,
)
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


_COPIED = (
    b"<CopyObjectResult><ETag>test</ETag>"
    b"<LastModified>2026-12-14T00:00:00.000Z</LastModified></CopyObjectResult>"
)


def _headers(length: int, status: str = "200 OK", extra: str = "") -> bytes:
    # A fresh upload: an old one is not recorded.
    now = format_datetime(datetime.now(UTC), usegmt=True)
    return (
        f"HTTP/1.1 {status}\r\nContent-Length: {length}\r\n{extra}"
        'Content-Type: image/png\r\nETag: "test"\r\n'
        f"Last-Modified: {now}\r\n\r\n"
    ).encode()


Answer = Callable[[socket.socket, bool], None]


@pytest.fixture
def fake_storage() -> Iterator[Callable[..., ArtifactStore]]:
    """A store whose server answers each read as the test says, and copies."""
    listeners: list[socket.socket] = []
    over = threading.Event()

    def start(answer: Answer, copied: bytes = _COPIED) -> ArtifactStore:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(20)
        listeners.append(listener)

        def handle(connection: socket.socket) -> None:
            with connection:
                try:
                    while request := connection.recv(65536):
                        if request.startswith(b"PUT"):
                            connection.sendall(_headers(len(copied)) + copied)
                            continue
                        answer(connection, request.startswith(b"HEAD"))
                except OSError:
                    pass

        def accept() -> None:
            while not over.is_set():
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                threading.Thread(target=handle, args=(connection,), daemon=True).start()

        threading.Thread(target=accept, daemon=True).start()
        endpoint = f"http://127.0.0.1:{listener.getsockname()[1]}"
        return ArtifactStore(
            endpoint=endpoint,
            worker_endpoint=endpoint,
            access_key="access",
            secret_key="secret-key",
            bucket="artifacts",
        )

    yield start
    over.set()
    for listener in listeners:
        listener.close()


def _timed_inspect(store: ArtifactStore) -> tuple[StoredObject | None, float]:
    started = time.monotonic()
    result = store.inspect("key")
    return result, time.monotonic() - started


def test_inspect_reports_size_and_checksum(
    fake_storage: Callable[[Answer], ArtifactStore],
) -> None:
    def answer(connection: socket.socket, head: bool) -> None:
        connection.sendall(_headers(5) + (b"" if head else b"image"))

    result, _ = _timed_inspect(fake_storage(answer))

    digest = hashlib.sha256(b"image").hexdigest()
    assert result == StoredObject(5, f"sha256:{digest}", "artifacts")


def test_inspect_refuses_a_body_cut_short(
    fake_storage: Callable[[Answer], ArtifactStore],
) -> None:
    def answer(connection: socket.socket, head: bool) -> None:
        connection.sendall(_headers(5) + (b"" if head else b"im"))
        if not head:
            connection.shutdown(socket.SHUT_RDWR)

    result, _ = _timed_inspect(fake_storage(answer))

    assert result is None


@pytest.mark.parametrize("stalls", ["headers", "body"])
def test_inspect_gives_up_at_its_deadline(
    fake_storage: Callable[[Answer], ArtifactStore],
    monkeypatch: pytest.MonkeyPatch,
    stalls: str,
) -> None:
    """A trickling body passes every per-read timeout, so only a total one ends it."""
    monkeypatch.setattr(storage, "INSPECT_DEADLINE_SECONDS", 1.0, raising=False)

    def answer(connection: socket.socket, head: bool) -> None:
        if stalls == "headers":
            time.sleep(8)
            return
        connection.sendall(_headers(20))
        if not head:
            for _ in range(20):
                time.sleep(0.3)
                connection.sendall(b"x")

    earlier = set(threading.enumerate())
    result, seconds = _timed_inspect(fake_storage(answer))

    assert result is None
    assert seconds < 3
    if stalls == "body":
        # The abandoned read ends too, long before the body would.
        reads = [
            t
            for t in threading.enumerate()
            if t.name == "artifact-read" and t not in earlier
        ]
        for read in reads:
            read.join(timeout=2)
        assert not any(read.is_alive() for read in reads)


def test_inspect_does_not_wait_as_long_as_storage_asks(
    fake_storage: Callable[[Answer], ArtifactStore],
) -> None:
    def answer(connection: socket.socket, head: bool) -> None:
        connection.sendall(_headers(0, "503 Service Unavailable", "Retry-After: 8\r\n"))

    result, seconds = _timed_inspect(fake_storage(answer))

    assert result is None
    assert seconds < 4


_PAGE_OF_A_PROXY = b"<html><p>sign in<br></html>"


def test_an_answer_to_the_copy_that_is_not_xml_records_nothing(
    fake_storage: Callable[..., ArtifactStore],
    caplog: pytest.LogCaptureFixture,
) -> None:
    def answer(connection: socket.socket, head: bool) -> None:
        connection.sendall(_headers(5) + (b"" if head else b"image"))

    result, _ = _timed_inspect(fake_storage(answer, copied=_PAGE_OF_A_PROXY))

    assert result is None
    assert "ParseError" in caplog.text


def test_a_listing_that_is_not_xml_is_storage_unavailable(
    fake_storage: Callable[..., ArtifactStore],
) -> None:
    def answer(connection: socket.socket, head: bool) -> None:
        connection.sendall(_headers(len(_PAGE_OF_A_PROXY)) + _PAGE_OF_A_PROXY)

    with pytest.raises(StorageUnavailableError):
        list(fake_storage(answer).uploads())
