"""OpenTelemetry traces of jobs (ADR-0015). Off unless an endpoint is set.

One job is one trace, and its trace ID is the job ID without hyphens. The span of the
submission and the span of each attempt have IDs taken from the job ID and the
dispatch ID, so a process can name a parent that another process sends later. Nothing
is stored and no message carries a trace context.

``record_span`` is the only way to make a span. A span is made after the fact, from a
start and an end, and holds only the fields a log line may hold and the few in
``_OTHER_FIELDS``: never job input, SQL, a URL or the text of an exception.

This module does not import the OpenTelemetry packages; ``tracing_export`` does, once
tracing is switched on.
"""

import logging
import math
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import urlsplit
from uuid import UUID

from browserfleet_api.jobs.categories import KNOWN_ERROR_CODES
from browserfleet_api.structured_logs import (
    FIELDS,
    as_uuid,
    current_log_context,
    safe_field,
    set_trace_lookup,
)

logger = logging.getLogger(__name__)

ENDPOINT_ENV = "BROWSERFLEET_TRACES_ENDPOINT"
TOKEN_FILE_ENV = "BROWSERFLEET_TRACES_TOKEN_FILE"
RATIO_ENV = "BROWSERFLEET_TRACES_SAMPLE_RATIO"
# How long a stopping process waits for its last spans to be sent. Docker kills a
# container 10 seconds after asking it to stop.
STOP_SECONDS = 2.0
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

SpanName = Literal[
    "job.submit",
    "job.place",
    "job.publish",
    "job.deliver",
    "job.attempt",
    "job.cancel",
    "job.retry",
    "worker.browser_launch",
    "worker.workflow",
    "worker.screenshot",
    "worker.upload",
    "worker.browser_close",
    "worker.other",
]
# By the name a worker gives in ``job.steps``.
_WORKER_STEPS: dict[str, SpanName] = {
    "browser_launch": "worker.browser_launch",
    "workflow": "worker.workflow",
    "screenshot": "worker.screenshot",
    "upload": "worker.upload",
    "browser_close": "worker.browser_close",
}
_OTHER_STEP: SpanName = "worker.other"
_UNDER_ATTEMPT = frozenset(
    {"job.publish", "job.deliver", *_WORKER_STEPS.values(), _OTHER_STEP}
)
_OTHER_FIELDS = ("attempt_number", "attempt_status", "outcome_unknown", "ok")
SPAN_FIELDS = tuple(name for name in FIELDS if name != "trace_id") + _OTHER_FIELDS

_LOW_64 = (1 << 64) - 1
_LOW_56 = (1 << 56) - 1


# ----------------------------------------------------------------------- settings


class TraceConfigError(ValueError):
    """The trace settings are wrong or unsafe. The message holds no secret."""


@dataclass(frozen=True, slots=True)
class TraceSettings:
    endpoint: str = field(repr=False)
    token: str | None = field(default=None, repr=False)
    ratio: float = 1.0
    plain_http: bool = False  # only ever to this machine


def _endpoint(raw: str) -> tuple[str, bool]:
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        raise TraceConfigError(f"{ENDPOINT_ENV} is not a valid URL.") from None
    if parts.scheme not in ("http", "https") or not host:
        raise TraceConfigError(
            f"{ENDPOINT_ENV} must be a full https:// URL, such as "
            "https://collector.example.com/v1/traces."
        )
    if "@" in parts.netloc:
        raise TraceConfigError(
            f"{ENDPOINT_ENV} must not hold a user name or a password. Put a token in "
            f"the file {TOKEN_FILE_ENV} names."
        )
    if parts.scheme == "http" and host.casefold() not in _LOOPBACK_HOSTS:
        raise TraceConfigError(
            f"{ENDPOINT_ENV} uses http:// to a host that is not this machine, which "
            "sends the traces unencrypted. Use https://."
        )
    return raw, parts.scheme == "http"


def _token(path: str) -> str | None:
    if not path:
        return None
    try:
        token = Path(path).read_bytes().strip()
    except (OSError, ValueError):
        raise TraceConfigError(f"{TOKEN_FILE_ENV} cannot be read.") from None
    if not token or not all(33 <= byte <= 126 for byte in token):
        raise TraceConfigError(
            f"{TOKEN_FILE_ENV} must hold one token of printable ASCII, without spaces."
        )
    return token.decode("ascii")


def _ratio(raw: str) -> float:
    try:
        ratio = float(raw) if raw else 1.0
    except ValueError:
        ratio = math.nan
    if not 0 < ratio <= 1:  # also false for NaN
        raise TraceConfigError(f"{RATIO_ENV} must be above 0 and at most 1.")
    return ratio


def load_trace_settings(
    environ: Mapping[str, str] | None = None,
) -> TraceSettings | None:
    """The settings, or ``None`` when no endpoint is set: tracing is then off."""
    values = os.environ if environ is None else environ
    raw = values.get(ENDPOINT_ENV, "").strip()
    if not raw or values.get("OTEL_SDK_DISABLED", "").strip().casefold() == "true":
        return None  # the library's own switch would leave trace IDs in the logs
    endpoint, plain_http = _endpoint(raw)
    return TraceSettings(
        endpoint=endpoint,
        token=_token(values.get(TOKEN_FILE_ENV, "").strip()),
        ratio=_ratio(values.get(RATIO_ENV, "").strip()),
        plain_http=plain_http,
    )


# ---------------------------------------------------------------------------- IDs


def trace_id_for(job_id: UUID) -> str:
    return job_id.hex


def span_id_for(key: UUID) -> int:
    """The span ID that belongs to a job or to one dispatch of it.

    The lower half of a random UUID. It is never zero: its first bit is always set.
    """
    return key.int & _LOW_64


def is_sampled(job_id: UUID, ratio: float) -> bool:
    """The same answer in every process that has the same ratio.

    The library's own rule reads the lower 64 bits, two of which are fixed in a UUID,
    so it would keep nothing or far too much. The lower 56 are all random.
    """
    return (job_id.int & _LOW_56) < ratio * (1 << 56)


# ------------------------------------------------------------------------ process


class Sender(Protocol):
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
    ) -> None: ...

    def stop(self, seconds: float) -> None: ...


@dataclass(frozen=True, slots=True)
class _Tracing:
    sender: Sender
    ratio: float


_current: _Tracing | None = None
_failure_logged = False
_lock = threading.Lock()


def use_sender(sender: Sender | None, ratio: float = 1.0) -> None:
    """Switch tracing on with this sender, or off. ``start_tracing`` calls it."""
    global _current, _failure_logged
    _current = None if sender is None else _Tracing(sender, ratio)
    _failure_logged = False
    set_trace_lookup(None if sender is None else trace_id_if_traced)


def start_tracing(service: str) -> None:
    """Switch tracing on if it is configured. Raises ``ValueError`` on a bad setting.

    A collector that cannot be reached is not a bad setting: the process starts, and
    spans are dropped until it answers.
    """
    settings = load_trace_settings()
    if settings is None:
        return
    from browserfleet_api.tracing_export import SpanSender

    try:
        sender = SpanSender(service, settings)
    except ValueError:  # the library reads variables of its own
        raise TraceConfigError(
            "tracing cannot start: an OTEL_ variable has a value that cannot be used."
        ) from None
    use_sender(sender, settings.ratio)
    logger.info("tracing is on, for a share of %g of all jobs", settings.ratio)


def stop_tracing() -> None:
    """Send what is waiting, for at most ``STOP_SECONDS``. Safe to call when off."""
    with _lock:
        tracing = _current
        use_sender(None)
    if tracing is not None:
        tracing.sender.stop(STOP_SECONDS)


def is_traced(job_id: UUID) -> bool:
    """Whether spans of this job are kept. Ask before doing work only a span needs."""
    tracing = _current
    return tracing is not None and is_sampled(job_id, tracing.ratio)


def trace_id_if_traced(job_id: UUID) -> str | None:
    return trace_id_for(job_id) if is_traced(job_id) else None


def span_of_step(name: str) -> SpanName:
    """The span of a worker's step. The worker's own text is never a name."""
    return _WORKER_STEPS.get(name, _OTHER_STEP)


# -------------------------------------------------------------------------- spans


def _nanoseconds(moment: datetime | int) -> int:
    if isinstance(moment, int):
        return moment
    return round(moment.timestamp() * 1_000_000) * 1000


def _attributes(
    job_id: UUID, given: Mapping[str, object]
) -> dict[str, str | int | float | bool]:
    context = current_log_context()
    if as_uuid(context.get("job_id")) not in (None, job_id):
        context.clear()  # another job's IDs
    known: dict[str, object] = {**context, **given, "job_id": job_id}
    code = known.get("error_code")
    if code is not None and code not in KNOWN_ERROR_CODES:
        known["error_code"] = "unknown"  # a worker chose it
    found: dict[str, str | int | float | bool] = {}
    for name in SPAN_FIELDS:
        value = safe_field(known.get(name))
        if value is not None:
            found[name] = value
    return found


def record_span(
    name: SpanName,
    job_id: UUID,
    *,
    started: datetime | int,
    ended: datetime | int | None = None,
    dispatch_id: UUID | None = None,
    failed: bool = False,
    **fields: object,
) -> None:
    """Make one finished span of a job; do nothing if the job is not traced.

    Times are datetimes or nanoseconds since 1970 (``time.time_ns()``); it ends now
    unless told otherwise. The IDs of the log context are added. ``job.publish``,
    ``job.deliver`` and a worker's steps belong to the attempt ``dispatch_id`` names,
    everything else to the submission. Never raises: a trace is a help, not a part of
    the job.
    """
    global _failure_logged
    try:
        tracing = _current
        if tracing is None or not is_sampled(job_id, tracing.ratio):
            return
        root = span_id_for(job_id)
        run = None if dispatch_id is None else span_id_for(dispatch_id)
        span_id: int | None = None
        parent_id: int | None = root
        if name == "job.submit":
            span_id, parent_id = root, None
        elif name == "job.attempt":
            span_id = run
        elif name in _UNDER_ATTEMPT and run is not None:
            parent_id = run
        start = _nanoseconds(started)
        end = time.time_ns() if ended is None else _nanoseconds(ended)
        tracing.sender.send(
            name,
            trace_id=job_id.int,
            span_id=span_id,
            parent_id=parent_id,
            started=start,
            ended=max(start, end),
            attributes=_attributes(job_id, {**fields, "dispatch_id": dispatch_id}),
            failed=failed,
        )
    except Exception as error:  # noqa: BLE001
        if not _failure_logged:
            _failure_logged = True
            logger.warning(
                "a span could not be made (%s); this is said once",
                type(error).__name__,
            )
