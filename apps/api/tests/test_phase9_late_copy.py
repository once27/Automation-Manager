"""A copy that storage carries out late cannot change a recorded screenshot.

The API's client gives up on a request after its read timeout and sends it once
more. The first one may still be carried out, at any later time (ADR-0012).
"""

import hashlib
import http.client
import threading
from collections.abc import Iterator
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import pytest
from artifact_support import PNG, Bucket, bucket, put
from browserfleet_api.artifacts import retention, storage
from browserfleet_api.artifacts.keys import upload_key
from browserfleet_api.artifacts.retention import ArtifactCleanUp
from browserfleet_api.artifacts.storage import ArtifactStore
from browserfleet_api.db.models import Artifact
from retention_support import Factory, artifact_ids, factory, make_run
from scheduling_support import migrated_engine
from sqlalchemy import select

__all__ = ["bucket", "factory", "migrated_engine"]


class _Proxy:
    """Passes requests on to storage, and holds the first copy as the test says."""

    def __init__(self, endpoint: str) -> None:
        self.hold = ""  # "request" or "answer"
        self.copies: list[int] = []  # what storage answered, in that order
        self.reached = threading.Event()
        self.release = threading.Event()
        self.first_done = threading.Event()
        self._seen = 0
        self._lock = threading.Lock()
        target = urlsplit(endpoint).netloc
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def _pass_on(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                first = "x-amz-copy-source" in self.headers and proxy.is_first_copy()
                if first and proxy.hold == "request":
                    proxy.reached.set()
                    proxy.release.wait(30)
                status, headers, data = self._ask_storage(body)
                if "x-amz-copy-source" in self.headers:
                    proxy.copies.append(status)
                if first and proxy.hold == "answer":
                    proxy.reached.set()
                    proxy.release.wait(30)
                if first:
                    proxy.first_done.set()
                try:
                    self.send_response_only(status)
                    for name, value in headers:
                        if name.lower() not in ("connection", "transfer-encoding"):
                            self.send_header(name, value)
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # the client has given up

            def _ask_storage(
                self, body: bytes
            ) -> tuple[int, list[tuple[str, str]], bytes]:
                connection = http.client.HTTPConnection(target, timeout=10)
                try:
                    connection.putrequest(
                        self.command,
                        self.path,
                        skip_host=True,  # it is signed: sent as it came
                        skip_accept_encoding=True,
                    )
                    for name, value in self.headers.items():
                        connection.putheader(name, value)
                    connection.endheaders(body)
                    answer = connection.getresponse()
                    data = answer.read()
                    headers = answer.getheaders()
                    if answer.getheader("content-length") is None:
                        headers.append(("Content-Length", str(len(data))))
                    return answer.status, headers, data
                finally:
                    connection.close()

            do_GET = do_PUT = do_HEAD = do_DELETE = _pass_on

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever)
        self._thread.start()
        self.endpoint = f"http://127.0.0.1:{self._server.server_address[1]}"

    def is_first_copy(self) -> bool:
        with self._lock:
            self._seen += 1
            return self._seen == 1

    def close(self) -> None:
        self.release.set()
        if self.hold:
            self.first_done.wait(10)
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(10)


@pytest.fixture
def proxy(bucket: Bucket, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Proxy]:
    monkeypatch.setattr(storage, "READ_TIMEOUT_SECONDS", 1.0)
    running = _Proxy(bucket.endpoint)
    yield running
    running.close()


def _store(bucket: Bucket, proxy: _Proxy) -> ArtifactStore:
    return bucket.store(endpoint=proxy.endpoint, worker_endpoint=bucket.endpoint)


def _recorded(factory: Factory) -> list[tuple[str | None, int | None]]:
    with factory() as session:
        rows = session.execute(select(Artifact.checksum, Artifact.size_bytes))
        return [(checksum, size) for checksum, size in rows]


def _described(data: bytes) -> tuple[str, int]:
    return f"sha256:{hashlib.sha256(data).hexdigest()}", len(data)


def test_a_late_first_copy_does_not_change_the_recorded_screenshot(
    factory: Factory, bucket: Bucket, proxy: _Proxy
) -> None:
    proxy.hold = "request"
    store = _store(bucket, proxy)
    run = make_run(factory)
    link = run.upload(store, PNG + b"first")
    run.record(factory, store)
    assert proxy.reached.is_set() and proxy.copies == [200]  # the second attempt
    assert _recorded(factory) == [_described(PNG + b"first")]

    assert put(link, PNG + b"second, and longer") == 200
    proxy.release.set()
    assert proxy.first_done.wait(10)

    assert proxy.copies == [200, 412]
    assert bucket.read(run.key) == PNG + b"first"


def test_a_copy_whose_answer_was_lost_is_recorded_correctly(
    factory: Factory, bucket: Bucket, proxy: _Proxy
) -> None:
    proxy.hold = "answer"
    store = _store(bucket, proxy)
    run = make_run(factory)
    run.upload(store, PNG + b"first")

    run.record(factory, store)

    assert proxy.copies == [200, 200]
    assert _recorded(factory) == [_described(bucket.read(run.key))]


@pytest.mark.parametrize("hold", ["request", "answer"])
def test_an_upload_that_changed_before_the_second_attempt_is_not_recorded(
    factory: Factory,
    bucket: Bucket,
    proxy: _Proxy,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    hold: str,
) -> None:
    proxy.hold = hold
    store = _store(bucket, proxy)
    run = make_run(factory)
    link = run.upload(store, PNG + b"first")
    recording = threading.Thread(target=run.record, args=(factory, store))
    recording.start()
    assert proxy.reached.wait(10)
    assert put(link, PNG + b"second") == 200
    recording.join(20)
    assert not recording.is_alive()
    proxy.release.set()
    assert proxy.first_done.wait(10)

    assert proxy.copies == ([412, 412] if hold == "request" else [200, 412])
    assert artifact_ids(factory) == set()
    assert "PreconditionFailed" in caplog.text
    # The copy that did land is not listed, and its upload still marks it.
    copied = {run.key} if hold == "answer" else set[str]()
    ArtifactCleanUp(factory, store)()
    assert bucket.names() == {upload_key(run.key)} | copied

    monkeypatch.setattr(retention, "UPLOAD_KEPT_FOR", timedelta(seconds=-60))
    ArtifactCleanUp(factory, store)()

    assert bucket.names() == set()


def test_a_screenshot_recorded_twice_keeps_the_first_copy(
    factory: Factory, bucket: Bucket
) -> None:
    store = bucket.store()
    run = make_run(factory)
    link = run.upload(store, PNG + b"first")
    run.record(factory, store)
    assert put(link, PNG + b"second") == 200

    run.record(factory, store)

    assert bucket.read(run.key) == PNG + b"first"
    assert _recorded(factory) == [_described(PNG + b"first")]
