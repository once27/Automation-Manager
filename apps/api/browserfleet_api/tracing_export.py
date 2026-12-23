"""Make spans with the OpenTelemetry library and send them to a collector.

Imported only once tracing is switched on. Spans wait in a bounded queue and are sent
by a thread of the library; what does not fit is dropped. The library's own log lines
are switched off, because they quote the address and come with every failed attempt:
one line is written when sending starts to fail and one when it works again.
"""

import logging
import threading
from collections.abc import Mapping, Sequence
from typing import Any

import requests
from google.protobuf.message import DecodeError
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceResponse,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, SpanLimits, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.id_generator import IdGenerator, RandomIdGenerator
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import (
    NonRecordingSpan,
    SpanContext,
    Status,
    StatusCode,
    TraceFlags,
    set_span_in_context,
)

from browserfleet_api.tracing import TraceSettings

logger = logging.getLogger(__name__)

QUEUE_SIZE = 2048
BATCH_SIZE = 512
SEND_EVERY_MS = 2000
SEND_TIMEOUT_SECONDS = 5


class _ChosenIds(IdGenerator):
    """Gives the next span of this thread the IDs asked for."""

    def __init__(self) -> None:
        self._random = RandomIdGenerator()
        self._chosen = threading.local()

    def choose(self, trace_id: int, span_id: int | None) -> None:
        self._chosen.trace_id = trace_id
        self._chosen.span_id = span_id

    def generate_trace_id(self) -> int:
        return self._chosen.trace_id

    def generate_span_id(self) -> int:
        span_id: int | None = self._chosen.span_id
        return self._random.generate_span_id() if span_id is None else span_id


class _Reporting(SpanExporter):
    """Says once that sending fails, and once that it works again."""

    def __init__(self, exporter: SpanExporter) -> None:
        self._exporter = exporter
        self._failing = False
        self.quiet = False

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            result = self._exporter.export(spans)
        except Exception:  # noqa: BLE001  (its text can quote the address)
            result = SpanExportResult.FAILURE
        failed = result is not SpanExportResult.SUCCESS
        if failed != self._failing and not self.quiet:
            if failed:
                logger.warning(
                    "the trace collector cannot be reached or refuses spans; "
                    "they are dropped until it accepts them"
                )
            else:
                logger.info("the trace collector accepts spans again")
        self._failing = failed
        return result

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._exporter.force_flush(timeout_millis)


def _silence_library() -> None:
    library = logging.getLogger("opentelemetry")
    library.propagate = False
    if not library.handlers:  # without one, Python prints warnings itself
        library.addHandler(logging.NullHandler())


def _refuse_loss(response: requests.Response, **_: Any) -> None:
    """Raises for the answers that the library counts as sent although spans are lost.

    It takes every status from 200 to 399 for a success, does not follow a redirect and
    does not read the answer. An error raised here is a failure that it does not retry.
    """
    if 300 <= response.status_code < 400:
        raise requests.HTTPError("redirected")
    if response.status_code == 200:
        try:
            answer = ExportTraceServiceResponse.FromString(response.content)
        except DecodeError:
            return  # not every collector answers in the format of the protocol
        if answer.partial_success.rejected_spans > 0:
            raise requests.HTTPError("spans refused")


def _keep_headers(request: requests.PreparedRequest) -> requests.PreparedRequest:
    return request


def _exporter(settings: TraceSettings) -> SpanExporter:
    headers = (
        None
        if settings.token is None
        else {"Authorization": f"Bearer {settings.token}"}
    )
    session = requests.Session()
    session.hooks["response"].append(_refuse_loss)
    # Without an auth of its own, requests puts a login from a netrc file in place of
    # our token. trust_env would stop that too, but also the proxy for https.
    session.auth = _keep_headers
    if settings.plain_http:
        # Allowed only to this machine. A proxy from the environment would carry the
        # spans and the token elsewhere, unencrypted.
        session.trust_env = False
    return OTLPSpanExporter(
        endpoint=settings.endpoint,
        headers=headers,
        timeout=SEND_TIMEOUT_SECONDS,
        session=session,
    )


class SpanSender:
    def __init__(
        self,
        service: str,
        settings: TraceSettings,
        *,
        exporter: SpanExporter | None = None,
    ) -> None:
        _silence_library()
        self._ids = _ChosenIds()
        self._exporter = _Reporting(exporter or _exporter(settings))
        self._provider = TracerProvider(
            sampler=ALWAYS_ON,  # record_span has already decided
            resource=Resource(
                {"service.namespace": "browserfleet", "service.name": service}
            ),
            shutdown_on_exit=False,
            id_generator=self._ids,
            span_limits=SpanLimits(
                max_span_attributes=32, max_span_attribute_length=200
            ),
        )
        self._provider.add_span_processor(
            BatchSpanProcessor(
                self._exporter,
                max_queue_size=QUEUE_SIZE,
                schedule_delay_millis=SEND_EVERY_MS,
                max_export_batch_size=BATCH_SIZE,
                export_timeout_millis=SEND_TIMEOUT_SECONDS * 1000,
            )
        )
        self._tracer = self._provider.get_tracer("browserfleet")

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
        context = Context()  # never what happens to be current
        if parent_id is not None:
            parent = SpanContext(
                trace_id, parent_id, True, TraceFlags(TraceFlags.SAMPLED)
            )
            context = set_span_in_context(NonRecordingSpan(parent), context)
        self._ids.choose(trace_id, span_id)
        span = self._tracer.start_span(
            name,
            context=context,
            attributes=attributes,
            start_time=started,
            record_exception=False,
            set_status_on_exception=False,
        )
        if failed:
            span.set_status(Status(StatusCode.ERROR))
        span.end(ended)

    def stop(self, seconds: float) -> None:
        """On a thread of its own: the library waits up to 30 seconds."""
        thread = threading.Thread(target=self._provider.shutdown, daemon=True)
        thread.start()
        thread.join(seconds)
        self._exporter.quiet = True  # the process may end while it still tries
