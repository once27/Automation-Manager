# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""The log format: one JSON object per line, the right IDs, and no secrets.

No database: ``test_phase9_log_correlation.py`` has the tests that need one.
"""

import asyncio
import gc
import io
import json
import logging
import socket
import sys
import threading
import time
from collections.abc import AsyncGenerator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from uuid import UUID, uuid4

import psycopg
import pytest
from browserfleet_api.broker.transport import BrokerUnavailable
from browserfleet_api.db.session import create_engine
from browserfleet_api.errors import APIError
from browserfleet_api.request_id import RequestIdMiddleware
from browserfleet_api.structured_logs import (
    FORMAT_ENV,
    bind_log_context,
    configure_logging,
    hide_connection_text,
    log_context,
    scrub,
    start_log_context,
)
from fastapi import Depends, FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from log_support import (
    CREDENTIAL,
    KEY,
    SECRET,
    Lines,
    clean_logging,  # noqa: F401  (fixture)
    lines,  # noqa: F401  (fixture)
    real_server,
)
from pydantic import BaseModel, ValidationError

# ------------------------------------------------------------------------- format


def test_a_line_is_one_json_object_with_the_fixed_fields(lines: Lines) -> None:
    job_id = uuid4()
    lines.logger.info(
        "job %s placed",
        job_id,
        extra={
            "event": "job.dispatched",
            "job_id": job_id,
            "input": SECRET,
            "version": 2,
        },
    )

    line = lines.one()
    assert time.strptime(line.pop("timestamp"), "%Y-%m-%dT%H:%M:%S.%fZ")
    assert line == {
        "level": "INFO",
        "service": "api",
        "logger": lines.logger.name,
        "message": f"job {job_id} placed",
        "event": "job.dispatched",
        "job_id": str(job_id),
        "version": 2,
    }


def test_a_value_cannot_start_a_new_line(
    lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    forged = 'x\n{"level":"INFO"}\r\u2028\x1b[2Jé'
    lines.logger.info("path=%s", forged, extra={"route": forged})
    assert lines.text.count("\n") == 1
    assert lines.one()["message"] == f"path={forged}"

    monkeypatch.setenv(FORMAT_ENV, "text")
    configure_logging("api")
    lines.logger.info("path=%s", forged, extra={"route": forged})
    text = lines.text.splitlines()[-1]
    assert "INFO api" in text and "route=x" in text
    assert "\x1b" not in lines.text and text.isascii()
    assert lines.text.count("\n") == 2


def test_long_values_are_cut(lines: Lines) -> None:
    lines.logger.info("a " * 50_000, extra={"route": "b" * 5000})
    assert len(lines.text) < 10_000


class _Unprintable:
    def __str__(self) -> str:
        raise RuntimeError(SECRET)


def test_a_bad_log_call_still_gives_one_line(lines: Lines) -> None:
    lines.without_pytest()
    lines.logger.info("%d jobs", SECRET)
    lines.logger.info("one %s", *[SECRET, SECRET])
    lines.logger.info("%s", _Unprintable())
    lines.logger.info("fine", extra={"version": float("nan"), "job_id": object()})

    *bad, fine = lines.all()
    assert len(bad) == 3
    assert all("could not be written" in line["message"] for line in bad)
    assert all(line["level"] == "ERROR" for line in bad)
    assert "version" not in fine and "job_id" not in fine
    assert SECRET not in lines.text


def test_a_broken_stream_does_not_reach_the_caller(
    lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Closed(io.StringIO):
        def write(self, _text: str) -> int:
            raise OSError("closed")

    monkeypatch.setattr(sys, "stderr", Closed())
    lines.logger.info("lost")
    monkeypatch.setattr(sys, "stderr", None)
    lines.logger.info("lost")


def test_configuring_twice_changes_nothing_else(lines: Lines) -> None:
    root = logging.getLogger()
    before = list(root.handlers)
    configure_logging("scheduler")
    assert root.handlers == before

    logging.getLogger("browserfleet_api.jobs").info("once")
    logging.getLogger("uvicorn.error").info("served")
    logging.getLogger("uvicorn.access").info("GET /x?token=%s", SECRET)
    logging.getLogger("sqlalchemy.engine").info("SELECT")
    assert [line["message"] for line in lines.all()] == ["once", "served"]
    assert {line["service"] for line in lines.all()} == {"scheduler"}


@pytest.fixture
def quiet_server_before() -> Iterator[None]:
    """What an in-process uvicorn with ``log_level="warning"`` leaves behind."""
    logger = logging.getLogger("uvicorn.error")
    level = logger.level
    logger.setLevel(logging.WARNING)
    yield
    logger.setLevel(level)


def test_a_server_of_an_earlier_test_does_not_silence_uvicorn(
    quiet_server_before: None, lines: Lines
) -> None:
    logging.getLogger("uvicorn.error").info("served")
    assert lines.one()["message"] == "served"


def test_an_unknown_format_is_refused_without_repeating_it(
    lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(FORMAT_ENV, SECRET)
    with pytest.raises(
        ValueError, match=f"{FORMAT_ENV} must be json or text"
    ) as raised:
        configure_logging("api")
    assert SECRET not in str(raised.value)
    lines.logger.error("not started")  # logging works all the same
    assert lines.one()["message"] == "not started"


# ------------------------------------------------------------------------ secrets


@pytest.mark.parametrize(
    "text",
    [
        f"key {KEY} was used",
        f"worker credential {CREDENTIAL}",
        f"/api/v1/jobs/{KEY}",
        f"Authorization: Bearer {SECRET}",
        f"Bearer {SECRET}",
        f"bearer {SECRET}-and-more",
        f"Authorization: Worker {SECRET}",
        f"Basic dXNlcjp{SECRET}=",
        f"headers=[(b'authorization', b'Token {SECRET}'), (b'cookie', b'{SECRET}')]",
        f"Cookie: a=b; session={SECRET}",
        f"Set-Cookie: session={SECRET}; HttpOnly",
        f"postgresql+psycopg://user:{SECRET}@db:5432/x",
        f"postgresql+psycopg://us@er:a@b:{SECRET}@db:5432/x",
        f"amqp://user:{SECRET}/more@broker/",
        f"http://s3/bucket/key.png?X-Amz-Credential=a&X-Amz-Signature={SECRET}",
        f'1.2.3.4:5 - "WebSocket /connect?token={SECRET}" [accepted]',
        f"host=db password={SECRET} user=x",
        f'{{"password": "{SECRET} two words", "n": 1}}',
        f'{{\\"password\\": \\"{SECRET}\\"}}',
        f"secret_key='{SECRET}'",
        f"(x.Error) boom\n[SQL: INSERT INTO jobs]\n[parameters: {{'i': '{SECRET}'}}]",
        f"boom\nDETAIL:  Failing row contains ({SECRET}).",
        f'boom\nCONTEXT:  JSON data, line 1: {{"p": "{SECRET}',
    ],
)
def test_secrets_are_removed(lines: Lines, text: str) -> None:
    lines.logger.warning(text.replace("%", "%%"))
    lines.logger.warning("got %s", text)
    lines.logger.warning("got %r", text)
    lines.logger.warning("got", extra={"route": text})
    assert len(lines.all()) == 4
    assert SECRET not in lines.text


def test_ordinary_text_is_kept() -> None:
    worker = uuid4()
    for text in (
        f"refused the run of job {uuid4()} to worker {worker}: the lease has run out",
        "Worker or lease does not match assigned job.",
        "metrics exporter listening on 127.0.0.1 port 9464 (plain HTTP, token required)",
        "A bearer API key is required.",
        "Uvicorn running on http://127.0.0.1:8000 (Press CTRL+C to quit)",
        'Connection attempt to "amqp://user@broker:5672/" failed: ConnectionError',
        "Set BROWSERFLEET_RABBITMQ_URL to the RabbitMQ address (amqps://...).",
        "BROWSERFLEET_METRICS_TOKEN_FILE cannot be read.",
    ):
        assert scrub(text) == text


def test_a_secret_at_the_cut_is_not_half_shown() -> None:
    for padding in range(7_900, 8_100):
        assert "zqsec" not in scrub("a" * padding + f" amqp://u:{SECRET}@h")
    for padding in range(31_950, 32_010):
        assert "zqsec" not in scrub("a " * (padding // 2) + f"amqp://u:{SECRET}@h")


@pytest.mark.parametrize(
    "unit",
    ["a", "?", "://a:", "password", "password=", '"', "cookie ", "Bearer ", "(", " "],
)
def test_hostile_text_does_not_hold_up_the_process(unit: str) -> None:
    started = time.perf_counter()
    scrub(unit * (64_000 // len(unit)))
    assert time.perf_counter() - started < 1


# --------------------------------------------------------------------- exceptions


class _Model(BaseModel):
    count: int


def _raised(error: BaseException) -> BaseException:
    try:
        raise error
    except BaseException as caught:  # noqa: BLE001
        return caught


def _validation_error() -> BaseException:
    try:
        _Model.model_validate({"count": SECRET})
    except ValidationError as error:
        return error
    raise AssertionError


class _LibraryError(ConnectionError):
    """What aiormq does: a type of ours to look at, with a text that is not safe."""


@pytest.mark.parametrize(
    "error",
    [
        ValueError(SECRET),
        KeyError(SECRET),
        RuntimeError(SECRET),
        _LibraryError(SECRET),
        psycopg.DataError(SECRET),
        _validation_error(),
    ],
    ids=lambda error: type(error).__name__,
)
def test_the_text_of_other_errors_is_not_shown(
    lines: Lines, error: BaseException
) -> None:
    error = _raised(error)
    error.add_note(SECRET)
    lines.logger.error("failed", exc_info=error)
    lines.logger.error("failed: %s", error)
    lines.logger.error("failed: %r", [error, {"e": (error, [[[error]]])}])
    lines.logger.error(error)

    first, second, *_ = lines.all()
    assert first["exception"][0]["type"].endswith(type(error).__name__)
    assert "message" not in first["exception"][0]
    assert type(error).__name__ in second["message"]
    assert SECRET not in lines.text


def test_the_text_of_known_errors_is_shown(lines: Lines) -> None:
    for error, text in (
        (BrokerUnavailable("ConnectionError"), "ConnectionError"),
        (APIError(status_code=404, code="X", message="No such job."), "No such job."),
        (FileNotFoundError(2, "No such file", "cert.pem"), "cert.pem"),
        (psycopg.OperationalError("connection refused"), "connection refused"),
    ):
        lines.logger.error("failed: %s", error, exc_info=_raised(error))
        line = lines.all()[-1]
        assert text in line["message"]
        assert text in line["exception"][0]["message"]
        assert "test_phase9_logging.py" in line["exception"][0]["frames"][0]


def test_a_connection_error_can_be_hidden(lines: Lines) -> None:
    hide_connection_text()
    lines.logger.error("%s", psycopg.OperationalError(f"no host {SECRET}"))
    assert lines.one()["message"] == "psycopg.OperationalError"


def test_exception_chains_are_bounded(lines: Lines) -> None:
    def deep(levels: int) -> None:
        if levels == 0:
            raise ValueError(SECRET)
        deep(levels - 1)

    last: BaseException = OSError()
    try:
        deep(200)
    except ValueError as error:
        last = error
    for _ in range(50):
        following = RuntimeError(SECRET)
        following.__cause__ = last
        last = following
    lines.logger.error("deep", exc_info=last)

    first, second = _raised(ValueError(SECRET)), _raised(KeyError(SECRET))
    first.__cause__, second.__cause__ = second, first
    lines.logger.error("a loop", exc_info=first)

    group = ExceptionGroup(
        "g", [OSError("disk"), *(ValueError(SECRET) for _ in range(99))]
    )
    lines.logger.error("a group", exc_info=group)

    chain, loop, members = lines.all()
    assert len(chain["exception"]) == 8
    assert [item["type"] for item in loop["exception"]] == ["ValueError", "KeyError"]
    assert len(members["exception"]) == 8
    assert "disk" in lines.text
    assert len(lines.text) < 30_000
    assert SECRET not in lines.text


def test_a_suppressed_cause_is_not_shown(lines: Lines) -> None:
    try:
        try:
            raise OSError(SECRET)
        except OSError:
            raise BrokerUnavailable("gone") from None
    except BrokerUnavailable as error:
        lines.logger.error("failed", exc_info=error)
    assert len(lines.one()["exception"]) == 1
    assert SECRET not in lines.text


def test_asyncio_errors_show_no_values(lines: Lines) -> None:
    logger = logging.getLogger("asyncio")
    handler = lines.logger.handlers[0]
    logger.addHandler(handler)
    logger.propagate = False

    def fail(_value: str) -> None:
        raise ValueError(SECRET)

    async def scenario() -> None:
        async def broken() -> None:
            fail("")

        loop = asyncio.get_running_loop()
        task = asyncio.create_task(broken())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        del task
        loop.call_soon(fail, SECRET)
        await asyncio.sleep(0.01)

    try:
        asyncio.run(scenario())
    finally:
        logger.removeHandler(handler)
        logger.propagate = True

    messages = {line["message"] for line in lines.all()}
    assert "Task exception was never retrieved" in messages
    assert any(message.startswith("Exception in callback") for message in messages)
    assert all(line["exception"][0]["type"] == "ValueError" for line in lines.all())
    assert SECRET not in lines.text


def test_an_asyncio_line_has_no_ids(lines: Lines) -> None:
    """asyncio writes it when the task is freed, in whatever context runs then."""
    logger = logging.getLogger("asyncio")
    handler = lines.logger.handlers[0]
    logger.addHandler(handler)
    logger.propagate = False

    async def fail() -> None:
        raise ValueError("x")

    async def first() -> None:
        start_log_context(tenant_id="tenant-a", request_id="a")
        task = asyncio.create_task(fail())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        # Only the garbage collector can free it now.
        cycle: list[object] = [task]
        cycle.append(cycle)

    async def second() -> None:
        start_log_context(tenant_id="tenant-b", request_id="b")
        gc.collect()

    async def scenario() -> None:
        await asyncio.create_task(first())
        await asyncio.create_task(second())

    gc.disable()
    try:
        asyncio.run(scenario())
    finally:
        gc.enable()
        logger.removeHandler(handler)
        logger.propagate = True

    line = lines.one()
    assert line["message"] == "Task exception was never retrieved"
    assert line["exception"][0]["type"] == "ValueError"
    assert "tenant_id" not in line
    assert "request_id" not in line


STARTUP = """Traceback (most recent call last):
  File "C:\\x\\.venv\\Lib\\site-packages\\sqlalchemy\\engine\\base.py", line 5, in execute
    cursor.execute("zqsecret")
    ^^^^^^^^^^^^^^
{cause}

The above exception was the direct cause of the following exception:

Traceback (most recent call last):
  File "C:\\x\\.venv\\Lib\\site-packages\\starlette\\routing.py", line 7, in lifespan
    async with self
  File "C:\\x\\apps\\api\\browserfleet_api\\main.py", line 9, in lifespan
    verify()
{error}
"""


def test_a_failed_start_reported_as_text_shows_no_values(lines: Lines) -> None:
    refused = (
        "sqlalchemy.exc.IntegrityError: (psycopg.errors.CheckViolation) zqsecret\n"
        "DETAIL:  Failing row contains (zqsecret).\n[SQL: INSERT]\n"
        "[parameters: {'x': 'zqsecret'}]"
    )
    ours = "browserfleet_api.db.schema_version.SchemaVersionError: run the migrations"
    lines.logger.error(STARTUP.format(cause=refused, error=ours))
    lines.logger.error(
        STARTUP.format(
            cause="psycopg.OperationalError: connection refused\nby the host",
            error="ValueError: BROWSERFLEET_X must be a number",
        )
    )
    lines.logger.error(
        STARTUP.format(cause=ours, error="ValueError: zqsecret").replace(
            "browserfleet_api\\main.py", "site-packages\\other.py"
        )
    )

    first, second, third = lines.all()
    assert first["message"].endswith("SchemaVersionError: run the migrations")
    assert first["exception"][0]["frames"][-1] == "browserfleet_api/main.py:9 lifespan"
    assert first["exception"][1]["type"] == "sqlalchemy.exc.IntegrityError"
    assert second["message"] == "ValueError: BROWSERFLEET_X must be a number"
    assert second["exception"][1]["message"] == "connection refused\nby the host"
    assert third["message"] == "ValueError: see exception"
    assert SECRET not in lines.text


def test_a_path_that_quotes_a_traceback_is_still_logged(lines: Lines) -> None:
    lines.logger.info("path=%r", "/Traceback (most recent call last):")
    assert "path='/Traceback" in lines.one()["message"]


@pytest.mark.parametrize(
    "url",
    [
        "notaurl-zqsecret",
        "nosuch://u:zqsecret@h/d",
        "postgresql+psycopg://u:p@h:zqsecret/d",
        "postgresql+psycopg://u:ab@cd:zqsecret@h:5432/d",
        "postgresql+psycopg://u:ab@zqsecret@h/d",
        "postgresql://u:zqsecret@h/d",  # another driver, not installed
        "sqlite:///zqsecret",
        "postgresql+psycopg://u:zqsecret@/d?host=h1&host=h2&port=1&port=2",
        "postgresql+psycopg://u:zqsecret@/d?host=h1,h2,h3&port=1,2",
        "postgresql+psycopg://u:zqsecret@/d?host=h1:1:2&host=h2:1:2",
        "postgresql+psycopg://u:p@/d?port=zqsecret",
        "postgresql+psycopg://u:p@h/d?plugin=zqsecret",
    ],
)
def test_a_bad_database_url_is_refused_without_its_text(url: str) -> None:
    with pytest.raises(ValueError, match="BROWSERFLEET_DATABASE_URL") as raised:
        create_engine(url)
    assert "percent-encoded" in str(raised.value)
    assert "postgresql+psycopg://" in str(raised.value)
    assert SECRET not in str(raised.value)
    assert raised.value.__context__ is None or raised.value.__suppress_context__


def test_a_usable_database_url_is_accepted(lines: Lines) -> None:
    for url in (
        "postgresql+psycopg://us@er:p%40w@h:5432/d",
        "postgresql+psycopg://u:a/b?c@h/d",
        "postgresql+psycopg://u:p@h/d?options=-csearch_path%3Da",
        "postgresql+psycopg://us@er@h/d",
        "postgresql+psycopg://u:p@h/a@b",
        "postgresql+psycopg://u:p@h/d?application_name=a@b",
        "postgresql+psycopg://u:p@[::1]:5432/d",
        "postgresql+psycopg://u:p@/d?host=/var/run/postgresql",
        "postgresql+psycopg://u:p@/d?host=h1:5432&host=h2:5432",
        "postgresql+psycopg://u:p@/d?host=h1,h2&port=1,2",
        "postgresql+psycopg:///d",
    ):
        engine = create_engine(url)
        assert engine.hide_parameters
        engine.dispose()
    with pytest.raises(TypeError):  # a mistake in the code is not a bad URL
        create_engine("postgresql+psycopg://h/d", engine_options={"no_such": 1})


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        # A password "ab@zqsecret/x" and the like, read as host "zqsecret". The rest
        # could be a database or an option with an "@", so the URL is accepted.
        ("u:ab@zqsecret/x@127.0.0.1/d", False),
        ("u:ab@zqsecret?x@127.0.0.1/d", False),
        ("u:ab@zqsecret/x?y@127.0.0.1/d", False),
        ("u:ab@zqsecret:1?x@127.0.0.1/d", False),
        ("us@er:p%40w@db.example/d", True),
        ("us@er@db.example/d", True),
        ("u:a/b?c@db.example/d?application_name=x", True),
        ("db.example/d", True),
    ],
)
def test_a_host_name_that_may_be_part_of_a_password_is_not_shown(
    lines: Lines, url: str, shown: bool
) -> None:
    engine = create_engine(f"postgresql+psycopg://{url}")
    host = engine.url.host
    engine.dispose()
    # What psycopg says when the name was found and the connection failed.
    error = psycopg.OperationalError(f'connection to server at "{host}" failed')
    lines.logger.error("not connected: %s", error, exc_info=error)
    failed_start = f"psycopg.OperationalError: {error}"
    lines.logger.error(STARTUP.format(cause=failed_start, error="ValueError: x"))
    assert (str(host) in lines.text) == shown
    assert "psycopg.OperationalError" in lines.text


# ------------------------------------------------------------------------ context


def test_context_does_not_leak(lines: Lines) -> None:
    bind_log_context(job_id="lost")  # no context: nowhere to put it
    lines.logger.info("none")
    with log_context(job_id="a"):
        with log_context(attempt_id="b"):
            bind_log_context(worker_id="c")
            lines.logger.info("inner")
        lines.logger.info("outer")
        lines.logger.info("own", extra={"job_id": "d"})
    lines.logger.info("after")

    none, inner, outer, own, after = lines.all()
    assert "job_id" not in none and "job_id" not in after
    assert (inner["job_id"], inner["attempt_id"], inner["worker_id"]) == ("a", "b", "c")
    assert outer["job_id"] == "a"
    assert "attempt_id" not in outer and "worker_id" not in outer
    assert own["job_id"] == "d"


def test_threads_and_tasks_keep_their_own_ids(lines: Lines) -> None:
    def work(number: int) -> None:
        with log_context(job_id=f"job-{number}", tenant_id=f"tenant-{number % 3}"):
            for _ in range(20):
                lines.logger.info("%d", number)

    async def task(number: int) -> None:
        start_log_context(job_id=f"job-{number}", tenant_id=f"tenant-{number % 3}")
        for _ in range(20):
            await asyncio.sleep(0)
            await asyncio.to_thread(lines.logger.info, "%d", number)

    async def tasks() -> None:
        await asyncio.gather(*(task(number) for number in range(20)))

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(work, range(20)))
    asyncio.run(tasks())

    found = lines.all()
    assert len(found) == 800
    for line in found:
        number = int(line["message"])
        assert line["job_id"] == f"job-{number}"
        assert line["tenant_id"] == f"tenant-{number % 3}"


def test_concurrent_requests_keep_their_own_ids(
    lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)

    def authenticate(request: Request) -> None:  # in another thread, as the real one
        bind_log_context(tenant_id=request.headers["tenant"])

    @app.get("/jobs/{job_id}", dependencies=[Depends(authenticate)])
    def read(job_id: str) -> None:
        time.sleep(0.005)
        lines.logger.info("in the route of %s", job_id)

    client = TestClient(app)

    def ask(number: int) -> tuple[str, str, str]:
        job_id = str(UUID(int=number))
        reply = client.get(
            f"/jobs/{job_id}?token={SECRET}", headers={"tenant": f"tenant-{number}"}
        )
        return reply.headers["X-Request-ID"], job_id, f"tenant-{number}"

    request_logger = logging.getLogger("browserfleet_api.request_id")
    monkeypatch.setattr(request_logger, "handlers", lines.logger.handlers)
    monkeypatch.setattr(request_logger, "propagate", False)
    with ThreadPoolExecutor(8) as pool:
        asked = {reply[0]: reply[1:] for reply in pool.map(ask, range(60))}

    found = lines.all()
    assert len(found) == 120
    for line in found:
        job_id, tenant = asked[line["request_id"]]
        assert line["tenant_id"] == tenant
        assert job_id in line["message"]
        if line["logger"] == "browserfleet_api.request_id":
            assert line["job_id"] == job_id
            assert line["route"] == "/jobs/{job_id}"
            assert line["status_code"] == 200
            assert line["duration_ms"] >= 5
            assert line["client_address"] == "testclient"
    assert SECRET not in lines.text


GARBAGE = b"\x01garbage\r\n\r\n"


def _exchange(port: int, path: str, size: int, *, together: bool) -> None:
    """One POST, then something that is not HTTP, on one connection."""
    head = f"POST {path} HTTP/1.1\r\nHost: a\r\nContent-Length: {size}\r\n\r\n"
    request = head.encode() + b"a" * size
    with (
        suppress(ConnectionError),  # closed with some of our bytes unread
        socket.create_connection(("127.0.0.1", port), timeout=10) as client,
    ):
        client.sendall(request + GARBAGE if together else request)
        reply = client.recv(65536)
        while b"end of reply" not in reply and (more := client.recv(65536)):
            reply += more
        if not together:
            client.sendall(GARBAGE)
        while client.recv(65536):
            pass


@pytest.mark.parametrize("together", [False, True], ids=["later", "pipelined"])
@pytest.mark.parametrize("size", [10, 300_000], ids=["small", "big"])
def test_a_line_about_a_connection_has_no_request_ids(
    lines: Lines, size: int, together: bool
) -> None:
    """On a real server: its own lines can be written in the context of a request."""
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)

    async def chunks(number: int) -> AsyncGenerator[str]:
        for _ in range(3):
            await asyncio.sleep(0.005)
            lines.logger.info("chunk of %d", number)
            yield "chunk"
        if number % 3 == 2:
            raise RuntimeError(SECRET)
        yield "end of reply"

    @app.post("/{kind}/{number}")
    async def handle(kind: str, number: int, request: Request) -> StreamingResponse:
        bind_log_context(tenant_id=f"tenant-{number}")
        await request.body()
        if kind == "raise":
            raise RuntimeError(SECRET)
        return StreamingResponse(chunks(number))

    def ask(number: int) -> None:
        kind = "raise" if number % 3 == 1 else "stream"
        _exchange(port, f"/{kind}/{number}", size, together=together)

    with real_server(app) as port, ThreadPoolExecutor(6) as pool:
        list(pool.map(ask, range(18)))

    found = lines.all()
    requests = {
        line["request_id"]: line["message"].split("path='/")[1].split("'")[0]
        for line in found
        if line["logger"] == "browserfleet_api.request_id"
    }
    assert len(requests) == 18
    invalid = [line for line in found if "Invalid HTTP request" in line["message"]]
    # A connection whose request raised may be closed before the garbage is read.
    assert len(invalid) >= 6
    for line in invalid:
        assert not {"request_id", "tenant_id"} & set(line)
    crashes = [line for line in found if line["level"] == "ERROR"]
    told = [line for line in found if line["message"].startswith("chunk of")]
    assert len(told) == 3 * 12
    for line in crashes + told:
        number = requests[line["request_id"]].split("/")[1]
        assert line["tenant_id"] == f"tenant-{number}"
        assert line["message"] in (
            "Exception in ASGI application",
            f"chunk of {number}",
        )
    crashed = {requests[line["request_id"]] for line in crashes}
    assert len(crashes) == len(crashed) == 12
    assert SECRET not in json.dumps(found)


def test_only_ids_are_taken_from_a_path(
    lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)

    @app.get("/workers/{worker_id}")
    def read(worker_id: str) -> None: ...

    request_logger = logging.getLogger("browserfleet_api.request_id")
    monkeypatch.setattr(request_logger, "handlers", lines.logger.handlers)
    monkeypatch.setattr(request_logger, "propagate", False)
    client = TestClient(app)
    client.get(f"/workers/{KEY}")
    client.get("/nowhere")
    first, second = lines.all()
    assert "worker_id" not in first
    assert "route" not in second and second["status_code"] == 404
    assert SECRET not in lines.text


def test_uncaught_errors_are_logged_without_their_text(
    lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "excepthook", sys.__excepthook__)
    monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)
    configure_logging("api")

    def fail() -> None:
        raise ValueError(SECRET)

    thread = threading.Thread(target=fail)
    thread.start()
    thread.join()
    error = _raised(ValueError(SECRET))
    sys.excepthook(type(error), error, error.__traceback__)

    assert [line["level"] for line in lines.all()] == ["ERROR", "CRITICAL"]
    assert SECRET not in lines.text
