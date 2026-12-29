"""One JSON object per log line of the worker, with the IDs of the run it is about.

A copy of the control plane's ``browserfleet_api/structured_logs.py``, because the
worker is installed without it: the same line layout, limits, patterns and setting.
``apps/api/tests/test_log_parity.py`` compares the two, so change both.

What differs is whose text is shown. The text of an exception appears only for types
known not to quote a job's input or a page: BrowserFleet's own, except those of
``workflows``, and the operating system's. A browser error is shown as
``failure_reason`` gives it. A call that passes text of its own instead of the
exception takes that decision itself.
"""

import asyncio
import json
import logging
import math
import os
import re
import sys
import threading
import time
import traceback
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from contextvars import Context, ContextVar
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, cast
from urllib.parse import quote
from uuid import UUID

from browserfleet_worker.job_secrets import JobSecrets
from browserfleet_worker.workflows.base import failure_reason

FORMAT_ENV = "BROWSERFLEET_LOG_FORMAT"

# In the control plane's order. ``attempt_number`` and ``outcome`` are the worker's own.
FIELDS = (
    "event",
    "tenant_id",
    "user_id",
    "job_id",
    "trace_id",
    "attempt_id",
    "attempt_number",
    "worker_id",
    "execution_id",
    "dispatch_id",
    "connection_id",
    "outcome",
    "error_code",
    "duration_ms",
)

_MAX_MESSAGE = 8000
_MAX_FIELD = 200
_MAX_FRAMES = 20  # of one exception, the innermost
_MAX_EXCEPTIONS = 8  # of one chain or group
_REDACTED = "[redacted]"

# ------------------------------------------------------------------------ context

_context: ContextVar[dict[str, object] | None] = ContextVar(
    "browserfleet_worker_log_context", default=None
)
# Of the whole process, so on every line of every thread.
_worker_id: UUID | None = None
_credential_forms: tuple[str, ...] = ()


def set_worker_identity(worker_id: UUID, credential: str) -> None:
    """Name the worker on every line from now on, and keep its credential out."""
    global _worker_id, _credential_forms
    _worker_id = worker_id
    forms = {credential, json.dumps(credential)[1:-1], quote(credential, safe="")}
    _credential_forms = tuple(sorted(forms, key=len, reverse=True))


def new_log_context(**ids: object) -> Context:
    """An empty context but for these IDs, for a task that is not part of the
    current one: a job outlives the connection that brought it."""
    context = Context()
    context.run(_context.set, dict(ids))
    return context


def bind_log_context(**ids: object) -> None:
    """Add IDs to the current context; without one this does nothing.

    The dictionary is changed in place, so that the tasks sharing it see the change.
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
    text = JobSecrets.redact_open(text)  # first: a cut or changed value is not found
    for form in _credential_forms:
        text = text.replace(form, _REDACTED)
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

_PACKAGE = "browserfleet_worker/"
_WORKFLOWS = f"{_PACKAGE}workflows/"
_LOST = "from_a_lost_thread"  # on a log record; never written


def _type_name(error: BaseException) -> str:
    kind = type(error)
    if kind.__module__ == "builtins":
        return kind.__qualname__
    return f"{kind.__module__}.{kind.__qualname__}"


def _passed_through(error: BaseException, folder: str) -> bool:
    return any(
        _short_path(frame.f_code.co_filename).startswith(folder)
        for frame, _ in traceback.walk_tb(error.__traceback__)
    )


def _from_a_workflow(error: BaseException) -> bool:
    return type(error).__module__.startswith(
        "browserfleet_worker.workflows"
    ) or _passed_through(error, _WORKFLOWS)


def _related(error: BaseException) -> list[BaseException]:
    """The members of a group, the cause and the context, shown or not."""
    related: list[BaseException] = []
    if isinstance(error, BaseExceptionGroup):
        related.extend(cast(BaseExceptionGroup[BaseException], error).exceptions)
    related += [e for e in (error.__cause__, error.__context__) if e is not None]
    return related


def _behind_workflows(error: BaseException, lost: bool) -> set[int]:
    """The ids of the errors that came from a workflow, and of all that led to them.

    What led to them was often raised and caught below the workflow, so that its own
    frames do not name it. ``lost`` says that ``error`` ended a task or thread that
    nobody waited for: its frames do not name who started it, so it counts as a
    workflow's unless it passed through other code of this package.
    """
    hidden: set[int] = set()
    seen: set[int] = set()
    waiting = [(error, lost and not _passed_through(error, _PACKAGE))]
    while waiting:
        item, behind = waiting.pop()
        behind = behind or _from_a_workflow(item)
        # Seen from an error that may be shown, it is looked at again from one that
        # may not.
        if id(item) in (hidden if behind else seen):
            continue
        seen.add(id(item))
        if behind:
            hidden.add(id(item))
        waiting.extend((other, behind) for other in _related(item))
    return hidden


def _shown_text(error: BaseException, hidden: bool = False) -> str | None:
    """The text of an error whose type is known not to quote values, or None.

    None as well if it is ``hidden`` or passed through a workflow, but for a browser
    error, of which only the fixed parts are shown. By module, not by ``isinstance``:
    other libraries derive from ``OSError`` and ``ValueError`` and quote what they
    were given.
    """
    module = type(error).__module__
    if module.startswith("playwright."):
        return failure_reason(error)
    if hidden or _from_a_workflow(error):
        return None  # it may quote the job's input
    if module.startswith("browserfleet_worker."):
        return str(error)
    if module in ("builtins", "socket", "ssl") and isinstance(error, OSError):
        return str(error)
    return None


def stop_reason(error: BaseException) -> str | None:
    """Why the worker stops, or None if only the type may be shown.

    More than other lines show: a ``ValueError`` or ``RuntimeError`` that this
    package raised itself says what is wrong with a setting, and quotes no secret.
    """
    text = _shown_text(error)
    if text is None and type(error) in (ValueError, RuntimeError):
        places = _frames(error.__traceback__)
        raised_at = places[-1] if places else ""
        if raised_at.startswith(_PACKAGE) and not _from_a_workflow(error):
            text = str(error)
    return text


def _describe(error: BaseException) -> str:
    """An exception given as an argument of a log call."""
    return _shown_text(error) or _type_name(error)


def _short_path(path: str) -> str:
    path = path.replace("\\", "/")
    for root in ("/site-packages/", "/browserfleet_worker/"):
        found = path.rfind(root)
        if found >= 0:
            return path[found + (1 if root == "/browserfleet_worker/" else len(root)) :]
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


def _chain(error: BaseException, lost: bool) -> list[dict[str, object]]:
    """The exception, then its causes and the members of a group, outermost first."""
    entries: list[dict[str, object]] = []
    hidden = _behind_workflows(error, lost)
    seen: set[int] = set()
    waiting: list[BaseException] = [error]
    while waiting and len(entries) < _MAX_EXCEPTIONS:
        item = waiting.pop(0)
        if id(item) in seen:
            continue
        seen.add(id(item))
        entry: dict[str, object] = {"type": _type_name(item)}
        shown = _shown_text(item, id(item) in hidden)
        if shown is not None:
            entry["message"] = scrub(shown, 1000)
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
        # Redacted first: a value can hold one of these characters.
        text = re.split(r"[\n(<]", JobSecrets.redact_open(text), maxsplit=1)[0].strip()
    return text


def _field(value: object) -> str | int | float | bool | None:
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
    info = record.exc_info
    if isinstance(info, tuple) and info[1] is not None:
        lost = record.name == "asyncio" or record.__dict__.get(_LOST) is True
        errors = _chain(info[1], lost)
    entry: dict[str, object] = {
        "timestamp": _timestamp(record.created),
        "level": record.levelname,
        "service": service,
        "logger": record.name,
        # Redacted before the strip, which would cut the edge of a value off.
        "message": scrub(JobSecrets.redact_open(text).strip()),
    }
    context = current_log_context()
    if record.name == "asyncio":
        # It reports a lost task when it is freed, in whatever context runs then.
        context.clear()
    # What the call itself says goes before the context.
    known: Mapping[str, object] = {
        "worker_id": _worker_id,
        **context,
        **record.__dict__,
    }
    for name in FIELDS:
        value = _field(known.get(name))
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


def configure_logging(level: int) -> None:
    """Send every log line of this process through one handler.

    Calling it again only updates the level and the format. Handlers of others, such
    as a test runner's, are left alone. A bad setting raises ``ValueError``, once
    logging works, so that the caller can report it.
    """
    wanted = os.environ.get(FORMAT_ENV, "").strip().casefold() or "json"
    root = logging.getLogger()
    root.setLevel(level)
    handler = next((h for h in root.handlers if isinstance(h, _Handler)), None)
    if handler is None:
        handler = _Handler()
        root.addHandler(handler)
    handler.setFormatter(
        _TextFormatter("worker") if wanted == "text" else _JsonFormatter("worker")
    )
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
            "a thread ended on an unexpected error",
            exc_info=args.exc_value,
            extra={_LOST: True},
        )
