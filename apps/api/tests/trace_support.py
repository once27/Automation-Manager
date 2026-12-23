"""Helpers for the tracing tests: a sender that keeps spans, and a small collector."""

import shutil
import ssl
import subprocess
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from browserfleet_api import tracing


@dataclass(frozen=True, slots=True)
class Span:
    name: str
    trace_id: int
    span_id: int | None
    parent_id: int | None
    started: int
    ended: int
    attributes: dict[str, Any]
    failed: bool


class Spans:
    """Takes the place of the library and of the collector."""

    def __init__(self) -> None:
        self.all: list[Span] = []

    def send(
        self,
        name: str,
        *,
        trace_id: int,
        span_id: int | None,
        parent_id: int | None,
        started: int,
        ended: int,
        attributes: Mapping[str, str | int | float | bool],
        failed: bool,
    ) -> None:
        self.all.append(
            Span(
                name,
                trace_id,
                span_id,
                parent_id,
                started,
                ended,
                dict(attributes),
                failed,
            )
        )

    def stop(self, seconds: float) -> None:
        del seconds

    def named(self, name: str) -> list[Span]:
        return [span for span in self.all if span.name == name]

    def one(self, name: str) -> Span:
        [span] = self.named(name)
        return span


@pytest.fixture
def spans() -> Iterator[Spans]:
    """Tracing is on for every job, and the spans are kept here."""
    kept = Spans()
    tracing.use_sender(kept)
    yield kept
    tracing.use_sender(None)


class Collector:
    """Accepts OTLP over HTTP and keeps what it was sent."""

    def __init__(self, cert: Path | None = None, key: Path | None = None) -> None:
        self.status = 200
        self.answer = b""
        self.location: str | None = None
        self.requests: list[tuple[str, dict[str, str], bytes]] = []
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                headers = {name.lower(): text for name, text in self.headers.items()}
                collector.requests.append((self.path, headers, body))
                self.send_response(collector.status)
                if collector.location is not None:
                    self.send_header("Location", collector.location)
                self.send_header("Content-Length", str(len(collector.answer)))
                self.end_headers()
                self.wfile.write(collector.answer)

            def do_CONNECT(self) -> None:
                """What a proxy is asked for an https address; it is refused."""
                headers = {name.lower(): text for name, text in self.headers.items()}
                collector.requests.append((self.path, headers, b""))
                self.send_error(403)

            def log_message(self, format: str, *args: Any) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port: int = self._server.server_address[1]
        scheme = "http"
        if cert is not None:
            scheme = "https"
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            self._server.socket = context.wrap_socket(
                self._server.socket, server_side=True
            )
        self.url = f"{scheme}://127.0.0.1:{self.port}/v1/traces"
        self._thread = threading.Thread(target=self._server.serve_forever)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(10)

    @property
    def raw(self) -> bytes:
        return b"".join(body for _, _, body in self.requests)

    def spans(self) -> list[tuple[str, Any]]:
        """``(service, span)`` of everything that was sent."""
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
            ExportTraceServiceRequest,
        )

        found: list[tuple[str, Any]] = []
        for _, _, body in list(self.requests):
            message: Any = ExportTraceServiceRequest.FromString(body)
            for resource in message.resource_spans:
                service = attributes_of(resource.resource)["service.name"]
                for scope in resource.scope_spans:
                    found.extend((service, span) for span in scope.spans)
        return found


def attributes_of(holder: Any) -> dict[str, Any]:
    return {
        item.key: getattr(item.value, item.value.WhichOneof("value"))
        for item in holder.attributes
    }


@pytest.fixture
def collector() -> Iterator[Collector]:
    running = Collector()
    yield running
    running.close()


@pytest.fixture
def tls_collector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Collector]:
    """A collector over https, with a certificate that the exporter trusts."""
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    openssl = shutil.which("openssl") or r"C:\Program Files\Git\usr\bin\openssl.exe"
    # A throwaway key per test: none is stored in the repository.
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-keyout", str(key), "-out", str(cert), "-subj", "/CN=collector",
         "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, capture_output=True, timeout=60,
    )  # fmt: skip
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", str(cert))
    running = Collector(cert, key)
    yield running
    running.close()
