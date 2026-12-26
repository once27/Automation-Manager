# pyright: reportPrivateUsage=false
"""The worker's copy of the log format behaves as the control plane's.

The worker is installed without the control plane, so each has a module of its own.
"""

import json
import logging
import sys
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api import structured_logs as api
from browserfleet_api.tracing import trace_id_for, use_sender
from browserfleet_worker import structured_logs as worker
from trace_support import Spans

SECRET = "zqsecret"
# The worker does not know the job's status, among others.
WORKER_ONLY = {"attempt_number", "outcome"}

TEXTS = [
    "key bf_zqsecretAbCdEfGhIjKlMnOpQrStUvWxYz was used",
    "worker credential bfw_zqsecretAbCdEfGhIjKlMnOpQrStUvWxYz",
    f"Authorization: Bearer {SECRET}",
    f"Authorization: Worker {SECRET}",
    f"bearer {SECRET}-and-more",
    f"Basic dXNlcjp{SECRET}=",
    f"headers=[(b'authorization', b'Token {SECRET}'), (b'cookie', b'{SECRET}')]",
    f"Set-Cookie: session={SECRET}; HttpOnly",
    f"postgresql+psycopg://us@er:a@b:{SECRET}@db:5432/x",
    f"http://s3/bucket/key.png?X-Amz-Credential=a&X-Amz-Signature={SECRET}",
    f"host=db password={SECRET} user=x",
    f'{{\\"password\\": \\"{SECRET}\\"}}',
    f"secret_key='{SECRET} two words'",
    f"boom\nDETAIL:  Failing row contains ({SECRET}).",
    "a " * 15_995 + f"amqp://u:{SECRET}@h",
    "a" * 9_000,
    "worker connection lost; reconnecting in 1.50 seconds",
    "Uvicorn running on http://127.0.0.1:8000 (Press CTRL+C to quit)",
    "",
]


@pytest.mark.parametrize("text", TEXTS, ids=range(len(TEXTS)))
def test_the_same_text_is_cleaned_in_the_same_way(text: str) -> None:
    for limit in (200, 1000, 8000):
        cleaned = worker.scrub(text, limit)
        assert cleaned == api.scrub(text, limit)
        assert SECRET not in cleaned


def test_the_fields_and_limits_are_the_same() -> None:
    shared = [name for name in worker.FIELDS if name not in WORKER_ONLY]
    assert shared == [name for name in api.FIELDS if name in shared]
    assert set(shared) == set(worker.FIELDS) - WORKER_ONLY
    assert not WORKER_ONLY & set(api.FIELDS)
    assert "user_id" in shared
    assert worker.FORMAT_ENV == api.FORMAT_ENV
    for name in ("_MAX_MESSAGE", "_MAX_FIELD", "_MAX_FRAMES", "_MAX_EXCEPTIONS"):
        assert getattr(worker, name) == getattr(api, name)


def _raised(error: BaseException, cause: BaseException | None = None) -> Any:
    try:
        raise error from cause
    except type(error):
        return sys.exc_info()


class _Unprintable:
    def __str__(self) -> str:
        raise RuntimeError(SECRET)


IDS: dict[str, Any] = {
    "event": "test",
    "tenant_id": uuid4(),
    "user_id": uuid4(),
    "job_id": UUID(int=1),
    "attempt_id": uuid4(),
    "worker_id": uuid4(),
    "execution_id": uuid4(),
    "dispatch_id": f"token={SECRET}",
    "connection_id": None,
    "error_code": "x" * 500,
    "duration_ms": 1.5,
    "input": SECRET,
}
RECORDS: list[tuple[str, str, tuple[Any, ...], Any]] = [
    ("browserfleet.test", "job %s ended", (UUID(int=1),), None),
    ("browserfleet.test", "one %s", ("two", "three"), None),
    ("browserfleet.test", "%s", (_Unprintable(),), None),
    ("browserfleet.test", "%r", ([ValueError(SECRET), OSError("disk full")],), None),
    ("browserfleet.test", "failed: %s", (TimeoutError(),), None),
    ("browserfleet.test", "x\ny\u2028\x1b[2J", (), None),
    ("asyncio", "Task exception was never retrieved\nfuture: <x>", (), None),
    (
        "browserfleet.test",
        "failed",
        (),
        _raised(ConnectionResetError(10054, "reset"), ValueError(SECRET)),
    ),
    (
        "browserfleet.test",
        "failed",
        (),
        _raised(ExceptionGroup("g", [OSError(str(n)) for n in range(20)])),
    ),
]


@pytest.mark.parametrize("record_of", RECORDS, ids=range(len(RECORDS)))
def test_the_same_record_gives_the_same_line(
    record_of: tuple[str, str, tuple[Any, ...], Any],
) -> None:
    name, message, arguments, info = record_of
    record = logging.LogRecord(name, 30, __file__, 7, message, arguments, info)
    record.__dict__.update(IDS)

    for kind in ("_JsonFormatter", "_TextFormatter"):
        lines: list[str] = [
            getattr(module, kind)("same").format(record) for module in (api, worker)
        ]
        # A line about a line that could not be written has the time of writing it.
        if "could not be written" in lines[0]:
            lines = [line[line.index("ERROR") :] for line in lines]
        assert lines[1] == lines[0]
        assert SECRET not in lines[0]
    if "could not" not in lines[0]:
        written = api._JsonFormatter("same").format(record)
        assert list(json.loads(written))[:5] == [
            "timestamp",
            "level",
            "service",
            "logger",
            "message",
        ]


def test_a_traced_run_has_the_same_trace_id_on_both_sides() -> None:
    """The control plane works it out; the worker writes what it was sent."""
    record = logging.LogRecord("x", 20, __file__, 7, "ran", (), None)
    record.__dict__.update({name: IDS[name] for name in ("job_id", "tenant_id")})
    sent = logging.makeLogRecord(
        {**record.__dict__, "trace_id": trace_id_for(IDS["job_id"])}
    )
    use_sender(Spans())
    try:
        line = api._JsonFormatter("same").format(record)
    finally:
        use_sender(None)
    assert "trace_id" in line
    assert worker._JsonFormatter("same").format(sent) == line


@pytest.mark.parametrize("value", ["", "json", " JSON ", "text", "Text", "yaml", "1"])
def test_the_same_formats_are_accepted(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(api.FORMAT_ENV, value)
    root = logging.getLogger()
    names = (None, "browserfleet_api", "uvicorn", "uvicorn.error", "uvicorn.access")
    loggers = [logging.getLogger(name) for name in names]
    before = [(x, list(x.handlers), x.level, x.propagate) for x in loggers]
    hooks = sys.excepthook, api.threading.excepthook

    def outcome(configure: Any, argument: object) -> str:
        try:
            configure(argument)
        except ValueError as error:
            return str(error)
        return type(root.handlers[-1].formatter).__name__

    try:
        root.handlers.clear()
        expected = outcome(api.configure_logging, "api")
        root.handlers.clear()
        assert outcome(worker.configure_logging, logging.INFO) == expected
    finally:
        for logger, handlers, level, propagate in before:
            logger.handlers[:] = handlers
            logger.setLevel(level)
            logger.propagate = propagate
        sys.excepthook, api.threading.excepthook = hooks
