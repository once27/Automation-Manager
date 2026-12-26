# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""Trace settings, IDs, sampling, and what a span and a log line may hold."""

import logging
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api import tracing
from browserfleet_api.jobs.categories import KNOWN_ERROR_CODES
from browserfleet_api.structured_logs import FIELDS, log_context
from browserfleet_api.tracing import (
    ENDPOINT_ENV,
    RATIO_ENV,
    SPAN_FIELDS,
    TOKEN_FILE_ENV,
    TraceConfigError,
    is_sampled,
    load_trace_settings,
    record_span,
    span_id_for,
    start_tracing,
    stop_tracing,
    trace_id_for,
)
from log_support import (
    SECRET,
    Lines,
    clean_logging,  # noqa: F401  (fixture)
    lines,  # noqa: F401  (fixture)
)
from trace_support import (
    Collector,
    Spans,
    attributes_of,
    collector,  # noqa: F401  (fixture)
    spans,  # noqa: F401  (fixture)
    tls_collector,  # noqa: F401  (fixture)
)

API_ROOT = Path(__file__).parents[1]
# ExportTraceServiceResponse with partial_success.rejected_spans = 1.
ONE_SPAN_REFUSED = b"\x0a\x02\x08\x01"


@pytest.fixture(autouse=True)
def off_afterwards(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in (ENDPOINT_ENV, TOKEN_FILE_ENV, RATIO_ENV, "OTEL_SDK_DISABLED"):
        monkeypatch.delenv(name, raising=False)
    library = logging.getLogger("opentelemetry")
    before = library.propagate, list(library.handlers)
    threads = set(threading.enumerate())
    senders: list[Any] = []
    use_sender = tracing.use_sender

    def remember(sender: Any, ratio: float = 1.0) -> None:
        senders.append(sender)
        use_sender(sender, ratio)

    monkeypatch.setattr(tracing, "use_sender", remember)
    yield
    stop_tracing()
    # After a stop that gave up, the library still tries for up to 30 seconds, and its
    # errors would be written into the log lines of a later test.
    for sender in senders:
        if (exporter := getattr(sender, "_exporter", None)) is not None:
            exporter.shutdown()
    for thread in set(threading.enumerate()) - threads:
        thread.join(20)
        assert not thread.is_alive(), f"{thread.name} is still running"
    library.propagate, library.handlers[:] = before


def _wait(condition: Any, what: str) -> None:
    ends = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < ends, f"timed out waiting for {what}"
        time.sleep(0.02)


# ----------------------------------------------------------------------- settings


def test_off_means_nothing_is_loaded() -> None:
    code = (
        "import sys, threading\n"
        "import browserfleet_api.main, browserfleet_api.scheduler.main\n"
        "import browserfleet_api.broker.main\n"
        "from browserfleet_api import tracing\n"
        "from uuid import uuid4\n"
        "tracing.start_tracing('api')\n"
        "tracing.record_span('job.submit', uuid4(), started=1)\n"
        "assert not tracing.is_traced(uuid4())\n"
        "assert not [m for m in sys.modules if m.startswith('opentelemetry')]\n"
        "assert threading.active_count() == 1\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=API_ROOT, timeout=60)


def test_settings(tmp_path: Path) -> None:
    assert load_trace_settings({}) is None
    assert load_trace_settings({ENDPOINT_ENV: "  ", RATIO_ENV: "7"}) is None
    url = "https://collector.example.com/v1/traces"
    assert load_trace_settings({ENDPOINT_ENV: url, "OTEL_SDK_DISABLED": "TRUE"}) is None
    token = tmp_path / "token"
    token.write_text("abc\n")
    found = load_trace_settings(
        {ENDPOINT_ENV: url, TOKEN_FILE_ENV: str(token), RATIO_ENV: "0.5"}
    )
    assert found is not None
    assert (found.endpoint, found.token, found.ratio) == (url, "abc", 0.5)
    assert not found.plain_http
    assert "abc" not in repr(found) and "example" not in repr(found)
    for host in ("localhost", "127.0.0.1", "[::1]"):
        local = load_trace_settings({ENDPOINT_ENV: f"http://{host}:4318/v1/traces"})
        assert local is not None and local.plain_http and local.ratio == 1


@pytest.mark.parametrize(
    ("values", "says"),
    [
        ({ENDPOINT_ENV: f"http://{SECRET}.example/v1/traces"}, "unencrypted"),
        ({ENDPOINT_ENV: f"https://u:{SECRET}@host/v1/traces"}, "user name"),
        ({ENDPOINT_ENV: f"https://{SECRET}@host/v1/traces"}, "user name"),
        ({ENDPOINT_ENV: f"http://127.0.0.1@{SECRET}/v1"}, "user name"),
        ({ENDPOINT_ENV: f"{SECRET}:4318"}, "full https:// URL"),
        ({ENDPOINT_ENV: "https:///v1/traces"}, "full https:// URL"),
        ({ENDPOINT_ENV: f"https://host:{SECRET}/"}, "not a valid URL"),
        ({RATIO_ENV: "0"}, "above 0"),
        ({RATIO_ENV: "1.1"}, "above 0"),
        ({RATIO_ENV: "nan"}, "above 0"),
        ({RATIO_ENV: SECRET}, "above 0"),
        ({TOKEN_FILE_ENV: f"/no/such/{SECRET}"}, "cannot be read"),
    ],
)
def test_a_bad_setting_is_refused_without_its_text(
    values: Mapping[str, str], says: str
) -> None:
    with pytest.raises(TraceConfigError, match=says) as raised:
        load_trace_settings({ENDPOINT_ENV: "https://host/v1/traces", **values})
    assert SECRET not in str(raised.value)


@pytest.mark.parametrize("text", ["", "two words", "caf\u00e9", "a\nb"])
def test_a_token_that_no_header_can_hold_is_refused(tmp_path: Path, text: str) -> None:
    token = tmp_path / "token"
    token.write_text(text, encoding="utf-8")
    with pytest.raises(TraceConfigError, match="one token of printable ASCII"):
        load_trace_settings(
            {ENDPOINT_ENV: "https://host/v1/traces", TOKEN_FILE_ENV: str(token)}
        )


def test_a_bad_variable_of_the_library_is_refused_without_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENDPOINT_ENV, "http://127.0.0.1:9/v1/traces")
    monkeypatch.setenv("OTEL_SPAN_EVENT_COUNT_LIMIT", SECRET)
    with pytest.raises(TraceConfigError, match="OTEL_ variable") as raised:
        start_tracing("api")
    assert SECRET not in str(raised.value)


# ---------------------------------------------------------------- IDs and sampling


def test_the_trace_id_is_the_job_id() -> None:
    job_id = UUID("6a0f5c0e-8f0b-4d56-9b1e-0123456789ab")
    assert trace_id_for(job_id) == "6a0f5c0e8f0b4d569b1e0123456789ab"
    assert f"{span_id_for(job_id):016x}" == "9b1e0123456789ab"
    assert all(span_id_for(uuid4()) for _ in range(1000))


def test_processes_choose_the_same_jobs() -> None:
    """Decided from the ID alone, so asking again elsewhere gives the same answer."""
    ids = [uuid4() for _ in range(20_000)]
    for ratio in (0.1, 0.5, 0.8):
        kept = [job_id for job_id in ids if is_sampled(job_id, ratio)]
        assert abs(len(kept) / len(ids) - ratio) < 0.03, ratio
        # A process with a larger share keeps these too.
        assert all(is_sampled(job_id, ratio + 0.1) for job_id in kept)
    assert all(is_sampled(job_id, 1.0) for job_id in ids)


def test_a_job_outside_the_share_makes_nothing(lines: Lines) -> None:
    kept = Spans()
    tracing.use_sender(kept, ratio=0.5)
    low = UUID("6a0f5c0e-8f0b-4d56-9b00-000000000001")
    high = UUID("6a0f5c0e-8f0b-4d56-9bff-000000000001")
    for job_id in (low, high):
        record_span("job.submit", job_id, started=1, ended=2)
        lines.logger.warning("a line", extra={"job_id": job_id})
    assert [span.trace_id for span in kept.all] == [low.int]
    first, second = lines.all()
    assert first["trace_id"] == low.hex
    assert "trace_id" not in second


# --------------------------------------------------------------------------- logs


def test_log_lines_of_a_traced_job_have_its_trace_id(
    lines: Lines, spans: Spans
) -> None:
    job_id = uuid4()
    lines.logger.warning("one", extra={"job_id": job_id, "trace_id": SECRET})
    with log_context(job_id=str(job_id)):
        lines.logger.warning("two")
    lines.logger.warning("three", extra={"trace_id": SECRET})
    tracing.use_sender(None)
    lines.logger.warning("four", extra={"job_id": job_id})
    one, two, three, four = lines.all()
    assert one["trace_id"] == two["trace_id"] == job_id.hex
    assert "trace_id" not in three and "trace_id" not in four


# ----------------------------------------------------------------- what a span holds


def test_only_known_attributes_are_exported(spans: Spans) -> None:
    job_id, request_id = uuid4(), str(uuid4())
    with log_context(request_id=request_id, input=SECRET):
        record_span(
            "job.attempt",
            job_id,
            started=5,
            ended=9,
            dispatch_id=uuid4(),
            attempt_number=2,
            outcome_unknown=False,
            error_code=SECRET,  # a worker may send any code
            error_message=SECRET,
            worker_id=None,
            route=f"/x?token={SECRET}",
        )
    span = spans.one("job.attempt")
    assert SECRET not in str(span)
    assert set(span.attributes) == {
        "request_id",
        "job_id",
        "dispatch_id",
        "attempt_number",
        "outcome_unknown",
        "error_code",
        "route",
    }
    assert span.attributes["job_id"] == str(job_id)
    assert span.attributes["error_code"] == "unknown"
    assert set(SPAN_FIELDS) - set(FIELDS) == {
        "attempt_number",
        "attempt_status",
        "outcome_unknown",
        "ok",
    }
    record_span("job.attempt", job_id, started=5, error_code=KNOWN_ERROR_CODES[0])
    assert spans.all[1].attributes["error_code"] == KNOWN_ERROR_CODES[0]


def test_ids_of_another_job_are_not_taken_from_the_context(spans: Spans) -> None:
    with log_context(job_id=uuid4(), worker_id=uuid4()):
        record_span("job.submit", uuid4(), started=1)
    assert set(spans.one("job.submit").attributes) == {"job_id"}


def test_a_span_never_ends_before_it_starts(spans: Spans) -> None:
    record_span("job.submit", uuid4(), started=9, ended=5)
    span = spans.one("job.submit")
    assert (span.started, span.ended) == (9, 9)


def test_a_tracing_error_never_reaches_the_caller(lines: Lines) -> None:
    class Broken(Spans):
        def send(self, name: str, **_: Any) -> None:
            raise RuntimeError(SECRET)

    tracing.use_sender(Broken())
    record_span("job.submit", uuid4(), started=1)
    record_span("job.submit", uuid4(), started=1)
    record_span("job.submit", "not an ID", started=1)  # type: ignore[arg-type]
    line = lines.one()
    assert line["level"] == "WARNING"
    assert line["message"] == (
        "a span could not be made (RuntimeError); this is said once"
    )


# --------------------------------------------------------------- the real library


def test_the_collector_gets_the_chosen_ids_and_no_more(
    collector: Collector,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    token = tmp_path / "token"
    token.write_text("the-token")
    monkeypatch.setenv(ENDPOINT_ENV, collector.url)
    monkeypatch.setenv(TOKEN_FILE_ENV, str(token))
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", f"note={SECRET}")
    monkeypatch.setenv("OTEL_SERVICE_NAME", SECRET)
    # Plain http is for this machine only: a proxy would carry it elsewhere.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    start_tracing("api")
    job_id, dispatch_id = uuid4(), uuid4()
    record_span("job.submit", job_id, started=1000, ended=2000)
    record_span("job.place", job_id, started=1, ended=2, dispatch_id=dispatch_id)
    record_span("job.publish", job_id, started=1, ended=2, dispatch_id=dispatch_id)
    record_span("job.attempt", job_id, started=1, dispatch_id=dispatch_id, failed=True)
    stop_tracing()

    [(path, headers, _)] = collector.requests
    assert path == "/v1/traces"
    assert headers["authorization"] == "Bearer the-token"
    assert SECRET.encode() not in collector.raw
    sent = {span.name: span for _, span in collector.spans()}
    assert {service for service, _ in collector.spans()} == {"api"}
    assert {span.trace_id for span in sent.values()} == {job_id.bytes}
    root, run = job_id.bytes[8:], dispatch_id.bytes[8:]
    submit, attempt = sent["job.submit"], sent["job.attempt"]
    assert (submit.span_id, submit.parent_span_id) == (root, b"")
    assert (submit.start_time_unix_nano, submit.end_time_unix_nano) == (1000, 2000)
    assert (attempt.span_id, attempt.parent_span_id) == (run, root)
    assert sent["job.place"].parent_span_id == root
    assert sent["job.publish"].parent_span_id == run
    assert len({span.span_id for span in sent.values()}) == 4
    assert attempt.status.code == 2 and not attempt.status.message
    assert submit.status.code == 0
    assert not any(span.events for span in sent.values())
    assert attributes_of(submit) == {"job_id": str(job_id)}


@pytest.fixture
def elsewhere() -> Iterator[Collector]:
    running = Collector()
    yield running
    running.close()


@pytest.mark.parametrize(
    ("status", "answer"),
    [(401, b""), (302, b""), (307, b""), (308, b""), (200, ONE_SPAN_REFUSED)],
    ids=["401", "302", "307", "308", "partial"],
)
def test_an_outage_is_logged_once(
    collector: Collector,
    elsewhere: Collector,
    monkeypatch: pytest.MonkeyPatch,
    lines: Lines,
    status: int,
    answer: bytes,
) -> None:
    from browserfleet_api import tracing_export

    monkeypatch.setattr(tracing_export, "SEND_EVERY_MS", 20)
    monkeypatch.setenv(ENDPOINT_ENV, collector.url)
    collector.status, collector.answer = status, answer
    if 300 <= status < 400:
        collector.location = elsewhere.url
    start_tracing("api")

    def send(count: int) -> None:
        for _ in range(count):
            before = len(collector.requests)
            record_span("job.submit", uuid4(), started=1)
            _wait(lambda n=before: len(collector.requests) > n, "a request")

    send(3)
    collector.status, collector.location = 200, None
    collector.answer = b"{}"  # not what the protocol asks for, but accepted
    send(2)
    stop_tracing()
    assert not elsewhere.requests  # a redirect is not followed
    assert [(line["level"], line["message"][:41]) for line in lines.all()] == [
        ("INFO", "tracing is on, for a share of 1 of all jo"),
        ("WARNING", "the trace collector cannot be reached or "),
        ("INFO", "the trace collector accepts spans again"),
    ]


def _use_netrc_and_token(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    netrc, token = folder / "netrc", folder / "token"
    netrc.write_text(f"default login nuser password {SECRET}\n")
    token.write_text("the-token")
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv(TOKEN_FILE_ENV, str(token))


def test_a_netrc_file_does_not_replace_the_token(
    tls_collector: Collector, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_netrc_and_token(monkeypatch, tmp_path)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv(ENDPOINT_ENV, tls_collector.url)
    start_tracing("api")
    record_span("job.submit", uuid4(), started=1)
    stop_tracing()
    [(_, headers, _)] = tls_collector.requests
    assert headers["authorization"] == "Bearer the-token"


def test_https_goes_through_the_proxy_of_the_environment(
    collector: Collector, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _use_netrc_and_token(monkeypatch, tmp_path)
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{collector.port}")
    monkeypatch.setenv(ENDPOINT_ENV, "https://collector.invalid/v1/traces")
    start_tracing("api")
    record_span("job.submit", uuid4(), started=1)
    stop_tracing()
    assert collector.requests
    for asked, headers, _ in collector.requests:
        assert asked == "collector.invalid:443"
        assert "authorization" not in headers  # the token is for the collector only


def test_a_stop_does_not_wait_for_a_silent_collector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with socket.socket() as silent:  # accepts, and never answers
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        monkeypatch.setenv(
            ENDPOINT_ENV, f"http://127.0.0.1:{silent.getsockname()[1]}/v1/traces"
        )
        start_tracing("api")
        started = time.monotonic()
        for _ in range(5000):  # more than the queue holds
            record_span("job.submit", uuid4(), started=1)
        assert time.monotonic() - started < 5
        started = time.monotonic()
        stop_tracing()
        assert 1.5 < time.monotonic() - started < 4
