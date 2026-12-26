"""One JSON object per log line, with the IDs that tie a job's lines together.

``configure_logging`` is called once by each process. IDs come from a context
(``log_context`` and the functions beside it), so a log call does not have to name
them. Only the fields in ``FIELDS`` are written; anything else in ``extra`` is
dropped.

Nothing a client, a worker or the database supplied may be put in a log message.
What gets there anyway is handled in this order: the text of an exception is shown
only for types known not to quote values, and known patterns of secrets are removed
from every text. Database errors quote the row they refused, which is a job's input,
in several places, so their text is never used.
"""

import asyncio
import builtins
import json
import logging
import math
import os
import re
import sys
import threading
import time
import traceback
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, cast
from uuid import UUID

FORMAT_ENV = "BROWSERFLEET_LOG_FORMAT"

FIELDS = (
    "event",
    "request_id",
    "tenant_id",
    "api_key_id",
    "user_id",
    "job_id",
    "trace_id",
    "attempt_id",
    "worker_id",
    "execution_id",
    "dispatch_id",
    "connection_id",
    "outbox_id",
    "from_status",
    "to_status",
    "version",
    "error_code",
    "route",
    "status_code",
    "duration_ms",
    "client_address",
)

_MAX_MESSAGE = 8000
_MAX_FIELD = 200
_MAX_FRAMES = 20  # of one exception, the innermost
_MAX_EXCEPTIONS = 8  # of one chain or group
_REDACTED = "[redacted]"

# ------------------------------------------------------------------------ context

_context: ContextVar[dict[str, object] | None] = ContextVar(
    "browserfleet_log_context", default=None
)


def start_log_context(**ids: object) -> None:
    """Replace the context of the current task or thread with a new one."""
    _context.set(dict(ids))


def bind_log_context(**ids: object) -> None:
    """Add IDs to the current context; without one this does nothing.

    The dictionary is changed in place: a request's authentication and route run in
    other threads, which see the same dictionary but not each other's variables.
    """
    current = _context.get()
    if current is not None:
        current.update(ids)


@contextmanager
def log_context(**ids: object) -> Generator[None]:
    """Add IDs for the length of a block, then restore what was there."""
    token = _context.set({**(_context.get() or {}), **ids})
    try:
        yield
    finally:
        _context.reset(token)


def current_log_context() -> dict[str, object]:
    """A copy, which later changes do not touch."""
    return dict(_context.get() or {})


def as_uuid(value: object) -> UUID | None:
    """An ID from a path or a stored payload, only if it is one."""
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


# Set by ``tracing``, which imports this module, while traces are made.
_trace_lookup: Callable[[UUID], str | None] | None = None


def set_trace_lookup(lookup: Callable[[UUID], str | None] | None) -> None:
    """How to find the trace ID of a line that names a job; ``None``: no traces.

    Asked in one place, so no log call has to give it.
    """
    global _trace_lookup
    _trace_lookup = lookup


# ------------------------------------------------------------------------ secrets

_KEYS = re.compile(r"\bbfw?_[\w\-]{8,}")
_SCHEMES = re.compile(r"\bBearer\s+\S+|(?i:\bbearer\s+\S{8,}|\bbasic\s+[\w+/=\-]{12,})")
_HEADERS = re.compile(
    r"(?i)\b((?:proxy-)?authorization|(?:set-)?cookie)\b\\{0,4}[\"']?\s*[:=,]\s*[^\r\n]*"
)
_ASSIGNED = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|credential"
    r"|signature)([\w\-]{0,30}\\{0,4}[\"']?\s{0,5}[:=]\s{0,5})"
    r"(?:\\{0,4}\"[^\"]*\"?|\\{0,4}'[^']*'?|[^\s,;&}]+)"
)
_SQL = re.compile(r"\[(?:SQL|parameters): |(?:DETAIL|CONTEXT):\s")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _clean_token(match: re.Match[str]) -> str:
    """Remove the password of a URL, and the query string of a URL or a path."""
    text = match[0]
    start = text.find("://")
    if start >= 0:
        rest = text[start + 3 :]
        colon, at = rest.find(":"), rest.rfind("@")
        if 0 <= colon < at:
            text = f"{text[: start + 3]}{rest[: colon + 1]}{_REDACTED}{rest[at:]}"
    query = text.find("?")
    if query >= 0 and text[query + 1 :].strip("\"').,]"):
        text = f"{text[:query]}?{_REDACTED}"
    return text


def scrub(text: str, limit: int = _MAX_MESSAGE) -> str:
    """Remove what looks like a secret, then cut the text to ``limit``."""
    longest = 4 * limit
    if len(text) > longest:
        # The last word may be half a secret, which no pattern would recognise.
        text = text[:longest].rpartition(" ")[0] or "[one long word]"
    text = _HEADERS.sub(rf"\1: {_REDACTED}", text)
    text = _SCHEMES.sub(_REDACTED, text)
    text = re.sub(r"\S+", _clean_token, text)
    text = _ASSIGNED.sub(rf"\1\2{_REDACTED}", text)
    text = _KEYS.sub(_REDACTED, text)
    quoted = _SQL.search(text)
    if quoted is not None:  # what a database error says after this quotes values
        text = text[: quoted.start()]
    return text if len(text) <= limit else f"{text[:limit]}..."


# --------------------------------------------------------------------- exceptions

# Set for a database URL that may hold part of its password outside the password.
_hide_connection_text = False


def hide_connection_text(hide: bool = True) -> None:
    """Show only the type of a database connection error: it names the host."""
    global _hide_connection_text
    _hide_connection_text = hide


def _type_name(error: BaseException) -> str:
    kind = type(error)
    if kind.__module__ == "builtins":
        return kind.__qualname__
    return f"{kind.__module__}.{kind.__qualname__}"


def _is_connection_failure(error: BaseException) -> bool:
    """A psycopg error that did not come from a statement the server refused."""
    return getattr(error, "sqlstate", None) is None and any(
        kind.__module__ == "psycopg" and kind.__name__ == "OperationalError"
        for kind in type(error).__mro__
    )


def _shows_text(error: BaseException) -> bool:
    """Whether the type is known not to quote values.

    By module, not by ``isinstance``: other libraries derive from ``OSError`` and
    ``ValueError`` and quote what they were given.
    """
    module = type(error).__module__
    if module.startswith("browserfleet_api."):
        return True
    if module in ("builtins", "socket", "ssl"):
        return isinstance(error, OSError)
    if _is_connection_failure(error):
        return not _hide_connection_text
    return module == "sqlalchemy.exc" and type(error).__name__ == "TimeoutError"


def _details(error: BaseException) -> dict[str, str]:
    """What a database or storage error says without quoting a value."""
    found: dict[str, str] = {}
    module = type(error).__module__.partition(".")[0]
    source: Any = getattr(error, "orig", None) if module == "sqlalchemy" else error
    if type(source).__module__.partition(".")[0] == "psycopg":
        diagnostic = getattr(source, "diag", None)
        for name, value in (
            ("sqlstate", getattr(source, "sqlstate", None)),
            ("constraint", getattr(diagnostic, "constraint_name", None)),
            ("table", getattr(diagnostic, "table_name", None)),
        ):
            if isinstance(value, str) and value:
                found[name] = value[:_MAX_FIELD]
    elif module == "minio":
        code = getattr(error, "code", None)
        if isinstance(code, str) and re.fullmatch(r"\w{1,64}", code):
            found["code"] = code
    return found


def _describe(error: BaseException) -> str:
    """An exception given as an argument of a log call."""
    if _shows_text(error):
        return str(error) or _type_name(error)
    details = ", ".join(f"{name} {value}" for name, value in _details(error).items())
    return f"{_type_name(error)} ({details})" if details else _type_name(error)


def _short_path(path: str) -> str:
    path = path.replace("\\", "/")
    for root in ("/site-packages/", "/browserfleet_api/"):
        found = path.rfind(root)
        if found >= 0:
            return path[found + (1 if root == "/browserfleet_api/" else len(root)) :]
    return path.rpartition("/")[2]


def _frames(trace: TracebackType | None) -> list[str]:
    """Where it happened. No source text, and no values."""
    frames: list[str] = []
    for frame, line in traceback.walk_tb(trace):
        code = frame.f_code
        frames.append(f"{_short_path(code.co_filename)}:{line} {code.co_name}")
        if len(frames) > _MAX_FRAMES:
            del frames[0]
    return frames


def _chain(error: BaseException) -> list[dict[str, object]]:
    """The exception, then its causes and the members of a group, outermost first."""
    entries: list[dict[str, object]] = []
    seen: set[int] = set()
    waiting: list[BaseException] = [error]
    while waiting and len(entries) < _MAX_EXCEPTIONS:
        item = waiting.pop(0)
        if id(item) in seen:
            continue
        seen.add(id(item))
        entry: dict[str, object] = {"type": _type_name(item), **_details(item)}
        if _shows_text(item):
            entry["message"] = scrub(str(item), 1000)
        entry["frames"] = _frames(item.__traceback__)
        entries.append(entry)
        if isinstance(item, BaseExceptionGroup):
            members = cast(BaseExceptionGroup[BaseException], item).exceptions
            waiting.extend(members[:_MAX_EXCEPTIONS])
        if item.__cause__ is not None:
            waiting.append(item.__cause__)
        elif item.__context__ is not None and not item.__suppress_context__:
            waiting.append(item.__context__)
    return entries


_TRACEBACK = "Traceback (most recent call last):"
_FRAME_LINE = re.compile(r'  File "(.*)", line (\d+), in (.*)')
_ERROR_LINE = re.compile(r"([A-Za-z_][\w.]*)(?:: (.*))?")
_SAFE_NAMES = frozenset(
    name
    for name, kind in vars(builtins).items()
    if isinstance(kind, type) and issubclass(kind, OSError)
) | {"psycopg.OperationalError", "psycopg.errors.ConnectionTimeout"}


def _read_traceback(text: str) -> list[dict[str, object]]:
    """The same entries, from a traceback that arrives as text.

    uvicorn logs a failed start that way. The type is all there is to judge by, so a
    ``ValueError`` or ``RuntimeError`` is shown only when this package raised it.
    """
    entries: list[dict[str, object]] = []
    for part in text.split(_TRACEBACK)[1:]:
        frames: list[str] = []
        name = ""
        lines: list[str] = []
        ours = False
        for line in part.splitlines():
            frame = _FRAME_LINE.fullmatch(line)
            if name:
                if not line.strip():
                    break
                lines.append(line)
            elif frame is not None:
                path = _short_path(frame[1])
                ours = path.startswith("browserfleet_api/")
                frames.append(f"{path}:{frame[2]} {frame[3]}")
            elif line and not line[0].isspace():
                found = _ERROR_LINE.fullmatch(line)
                name = found[1] if found is not None else "unknown"
                lines.append((found[2] or "") if found is not None else "")
        shown = (
            name.startswith("browserfleet_api.")
            or (name in _SAFE_NAMES and not (_hide_connection_text and "." in name))
            or (ours and name in ("ValueError", "RuntimeError"))
        )
        entry: dict[str, object] = {"type": name or "unknown"}
        if shown and lines:
            entry["message"] = scrub("\n".join(lines), 1000)
        entry["frames"] = frames[-_MAX_FRAMES:]
        entries.insert(0, entry)
    return entries[:_MAX_EXCEPTIONS]


# ------------------------------------------------------------------------ messages


class _Shown:
    """Stands for an exception among the arguments, for ``%s`` and ``%r`` alike."""

    def __init__(self, error: BaseException) -> None:
        self._text = _describe(error)

    def __str__(self) -> str:
        return self._text

    __repr__ = __str__


def _safe_argument(value: Any, depth: int = 0) -> Any:
    if isinstance(value, BaseException):
        return _Shown(value)
    if isinstance(value, asyncio.Future):  # its repr holds its exception
        return type(cast(object, value)).__name__
    if isinstance(value, dict | list | tuple | set | frozenset):
        if depth == 3:
            return "..."
        if isinstance(value, dict):
            items = cast(dict[Any, Any], value).items()
            return {key: _safe_argument(item, depth + 1) for key, item in items}
        values = [_safe_argument(item, depth + 1) for item in cast(list[Any], value)]
        return tuple(values) if isinstance(value, tuple) else values
    return value


def _message(record: logging.LogRecord) -> str:
    """The message, from copies: other handlers use the same record."""
    template: Any = record.msg
    text = _describe(template) if isinstance(template, BaseException) else str(template)
    if record.args:
        text = text % _safe_argument(record.args)
    if record.name == "asyncio":
        # Its later lines and its arguments are the repr of tasks and exceptions.
        text = re.split(r"[\n(<]", text, maxsplit=1)[0].strip()
    return text


def safe_field(value: object) -> str | int | float | bool | None:
    """What a log line or a span may show of one value, or ``None``."""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        return scrub(value, _MAX_FIELD)
    if isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)):
        return value
    return None


def _timestamp(seconds: float) -> str:
    moment = datetime.fromtimestamp(seconds, UTC)
    return f"{moment:%Y-%m-%dT%H:%M:%S}.{moment.microsecond // 1000:03d}Z"


def _entry(record: logging.LogRecord, service: str) -> dict[str, object]:
    text = _message(record)
    errors: list[dict[str, object]] = []
    # The template, not the arguments: a path that holds these words is only a path.
    if _TRACEBACK in str(record.msg):
        errors = _read_traceback(text)
        first = errors[0]
        text = f"{first['type']}: {first.get('message', 'see exception')}"
    info = record.exc_info
    if isinstance(info, tuple) and info[1] is not None:
        errors = _chain(info[1])
    entry: dict[str, object] = {
        "timestamp": _timestamp(record.created),
        "level": record.levelname,
        "service": service,
        "logger": record.name,
        "message": scrub(text.strip()),
    }
    context = current_log_context()
    if record.name == "asyncio" or (
        record.name == "uvicorn.error" and not record.exc_info
    ):
        # uvicorn may read a connection's next bytes in the context of the request
        # before; only a request's own error is sure to be in its own. asyncio
        # reports a lost task when it is freed, in whatever context runs then.
        context.clear()
    # What the call itself says goes before the context.
    known: dict[str, object] = {**context, **record.__dict__, "trace_id": None}
    job_id = as_uuid(known.get("job_id"))
    if _trace_lookup is not None and job_id is not None:
        known["trace_id"] = _trace_lookup(job_id)
    for name in FIELDS:
        value = safe_field(known.get(name))
        if value is not None:
            entry[name] = value
    if errors:
        entry["exception"] = errors
    return entry


class _JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self._service = service

    def format(self, record: logging.LogRecord) -> str:
        """Always one line. A log call that cannot be written says only that."""
        try:
            return self._write(_entry(record, self._service))
        except Exception as error:  # noqa: BLE001  (logging must not fail its caller)
            return self._write(
                {
                    "timestamp": _timestamp(time.time()),
                    "level": "ERROR",
                    "service": self._service,
                    "logger": str(record.name),
                    "message": "a log line could not be written "
                    f"({type(error).__name__} at {_short_path(str(record.pathname))}:"
                    f"{record.lineno})",
                }
            )

    def _write(self, entry: dict[str, object]) -> str:
        return json.dumps(
            entry, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        )


class _TextFormatter(_JsonFormatter):
    """The same content for a person at a terminal."""

    def _write(self, entry: dict[str, object]) -> str:
        head = (entry[name] for name in ("timestamp", "level", "service", "logger"))
        parts = [f"{' '.join(str(item) for item in head)}: {entry['message']}"]
        parts += [f"{name}={entry[name]}" for name in FIELDS if name in entry]
        lines = [" ".join(parts)]
        for error in cast(list[dict[str, Any]], entry.get("exception", [])):
            details = [
                f"{name}={value}"
                for name, value in error.items()
                if name not in ("type", "message", "frames")
            ]
            text = f": {error['message']}" if "message" in error else ""
            lines.append(" ".join([f"    {error['type']}{text}", *details]))
            lines += [f"        {frame}" for frame in error["frames"]]
        return "\n".join(_printable(line) for line in lines)


def _printable(line: str) -> str:
    """No line break or terminal control code, and nothing a console cannot encode."""
    line = _CONTROL.sub(lambda match: f"\\x{ord(match[0]):02x}", line)
    return line.encode("ascii", "backslashreplace").decode("ascii")


# ------------------------------------------------------------------- configuration


class _Handler(logging.Handler):
    """Write to the standard error of the moment, and never raise."""

    def emit(self, record: logging.LogRecord) -> None:
        with suppress(Exception):  # nowhere is left to report it
            sys.stderr.write(self.format(record) + "\n")
            sys.stderr.flush()

    def handleError(self, record: logging.LogRecord) -> None:
        """The default would print the arguments and an unfiltered traceback."""


def configure_logging(service: str) -> None:
    """Send every log line of this process through one handler.

    Calling it again only updates the service name and the format. Handlers of
    others, such as a test runner's, are left alone. A bad setting raises
    ``ValueError``, once logging works, so that the caller can report it.
    """
    wanted = os.environ.get(FORMAT_ENV, "").strip().casefold() or "json"
    root = logging.getLogger()
    handler = next((h for h in root.handlers if isinstance(h, _Handler)), None)
    if handler is None:
        handler = _Handler()
        root.addHandler(handler)
    handler.setFormatter(
        _TextFormatter(service) if wanted == "text" else _JsonFormatter(service)
    )
    for name in ("browserfleet_api", "uvicorn"):
        logging.getLogger(name).setLevel(logging.INFO)
    for name in ("uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    # Its lines repeat ours and add the query string.
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False
    # Python would print these with their text.
    if sys.excepthook is sys.__excepthook__:
        sys.excepthook = _log_uncaught
    if threading.excepthook is threading.__excepthook__:
        threading.excepthook = _log_uncaught_in_thread
    if wanted not in ("json", "text"):
        raise ValueError(f"{FORMAT_ENV} must be json or text")


def _log_uncaught(
    kind: type[BaseException], error: BaseException, trace: TracebackType | None
) -> None:
    if not issubclass(kind, Exception):  # Ctrl+C
        sys.__excepthook__(kind, error, trace)
        return
    logging.getLogger(__name__).critical(
        "the process ends on an unexpected error", exc_info=(kind, error, trace)
    )


def _log_uncaught_in_thread(args: threading.ExceptHookArgs) -> None:
    if args.exc_value is not None:
        logging.getLogger(__name__).error(
            "a thread ended on an unexpected error", exc_info=args.exc_value
        )
