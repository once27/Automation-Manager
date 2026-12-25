# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""A request body over the limit is refused before it is read, parsed or stored."""

import asyncio
import http.client
import json
import re
import socket
import time
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api import body_size
from browserfleet_api.body_size import (
    DEFAULT_MAX_BODY_BYTES,
    MAX_BODY_ENV,
    MAX_MAX_BODY_BYTES,
    MIN_MAX_BODY_BYTES,
    BodySizeLimitMiddleware,
    max_request_body_bytes,
)
from browserfleet_api.main import app, lifespan
from browserfleet_api.request_id import RequestIdMiddleware
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from log_support import (
    Lines,
    clean_logging,  # noqa: F401  (fixture)
    lines,  # noqa: F401  (fixture)
    real_server,
)
from starlette.types import Message, Receive, Scope, Send
from test_unstorable_input import (
    JOB,
    JOBS,
    Api,
    api,  # noqa: F401  (fixture)
    migrated_engine,  # noqa: F401  (fixture)
)

LIMIT = MIN_MAX_BODY_BYTES
MARK = "SUBMITTEDMARK"


@pytest.fixture(autouse=True)
def no_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(MAX_BODY_ENV, raising=False)


@pytest.fixture
def small_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MAX_BODY_ENV, str(LIMIT))


def _chunks(size: int, chunk: int = 60_000) -> Iterator[bytes]:
    """A body without a ``Content-Length``."""
    while size > 0:
        yield b"x" * min(size, chunk)
        size -= chunk


def _refused(response: Any, limit: int) -> None:
    assert response.status_code == 413, response.text[:300]
    error = response.json()["error"]
    assert error == {
        "code": "PAYLOAD_TOO_LARGE",
        "message": "The request payload is too large.",
        "request_id": response.headers["X-Request-ID"],
        "details": {"max_bytes": limit},
    }
    assert UUID(error["request_id"])
    assert response.headers["Connection"] == "close"


# ------------------------------------------------------------------------ setting


def test_the_setting_has_a_default_and_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    assert max_request_body_bytes() == DEFAULT_MAX_BODY_BYTES == 1024 * 1024
    monkeypatch.setenv(MAX_BODY_ENV, "  ")
    assert max_request_body_bytes() == DEFAULT_MAX_BODY_BYTES
    for good in (MIN_MAX_BODY_BYTES, MAX_MAX_BODY_BYTES):
        monkeypatch.setenv(MAX_BODY_ENV, str(good))
        assert max_request_body_bytes() == good
    for bad in (
        "0",
        "-1",
        "1MB",
        "1e6",
        str(MIN_MAX_BODY_BYTES - 1),
        str(MAX_MAX_BODY_BYTES + 1),
    ):
        monkeypatch.setenv(MAX_BODY_ENV, bad)
        with pytest.raises(ValueError, match=MAX_BODY_ENV):
            max_request_body_bytes()


def test_a_bad_setting_stops_the_start(
    clean_logging: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MAX_BODY_ENV, "unlimited")

    async def start() -> None:
        async with lifespan(FastAPI()):
            pass

    with pytest.raises(ValueError, match=MAX_BODY_ENV):
        asyncio.run(start())


# --------------------------------------------------------------- the real application


def test_the_request_id_is_given_outside_the_limit() -> None:
    assert [item.cls for item in app.user_middleware] == [
        RequestIdMiddleware,
        BodySizeLimitMiddleware,
    ]


def test_a_large_body_without_a_key_is_never_parsed(small_limit: None) -> None:
    """Before the limit the first was 401 too, once all of it had been read."""
    client = TestClient(app)
    for content in (b"x" * (LIMIT + 1), _chunks(LIMIT + 1)):
        _refused(client.post(JOBS, content=content), LIMIT)

    # At the limit nothing changed: the body is read, then the key is asked for.
    for content in (b"x" * LIMIT, _chunks(LIMIT)):
        response = client.post(JOBS, content=content)
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"


def test_the_default_limit_is_applied() -> None:
    client = TestClient(app)
    over = DEFAULT_MAX_BODY_BYTES + 1
    _refused(client.post(JOBS, content=b"x" * over), DEFAULT_MAX_BODY_BYTES)
    assert client.post(JOBS, content=b"x" * (over - 1)).status_code == 401


def test_a_declared_size_is_refused_on_every_path(small_limit: None) -> None:
    client = TestClient(app)
    for path in ("/health", "/missing", f"{JOBS}/{uuid4()}/cancel"):
        _refused(client.post(path, content=b"x" * (LIMIT + 1)), LIMIT)


def test_a_refusal_is_logged_without_the_body(
    small_limit: None, lines: Lines
) -> None:
    client = TestClient(app)
    body = MARK.encode() * (LIMIT // len(MARK) + 1)
    declared = client.post(JOBS, content=body)
    counted = client.post(JOBS, content=iter([body]))

    requests = [line for line in lines.all() if "status_code" in line]
    assert [line["status_code"] for line in requests] == [413, 413]
    assert [line["request_id"] for line in requests] == [
        declared.headers["X-Request-ID"],
        counted.headers["X-Request-ID"],
    ]
    # Refused by its declared size, a request never reaches the routes.
    assert [line.get("route") for line in requests] == [None, JOBS]
    assert MARK not in lines.text


def test_every_route_with_a_body_refuses_and_stores_nothing(
    api: Api, small_limit: None
) -> None:
    before = api.rows()
    checked = 0
    for route in app.routes:
        if not isinstance(route, APIRoute) or route.body_field is None:
            continue
        path = re.sub(r"\{[^}]+\}", str(uuid4()), route.path)
        (method,) = route.methods
        for content in (b"x" * (LIMIT + 1), _chunks(LIMIT + 1)):
            response = api.client.request(
                method, path, content=content, headers=api.headers
            )
            _refused(response, LIMIT)
        checked += 1
    assert checked >= 8
    assert api.rows() == before


def test_the_largest_job_a_worker_can_be_sent_fits_the_default(api: Api) -> None:
    """In the longest form JSON has, six bytes for each byte of the message."""
    # Printable, one character, 12 bytes when escaped.
    wide = "\U0001f600"
    names = [chr(0x1F600 + number) + wide * 99 for number in range(50)]
    requirements = {
        **{key: names for key in ("platforms", "environments", "workflow_tags")},
        "regions": names,
        "pool_labels": {name: wide * 100 for name in names},
    }
    job = json.dumps({**JOB, "input": {"text": MARK}, "requirements": requirements})

    def submit(characters: int) -> tuple[int, Any]:
        body = job.replace(MARK, "\\u0061" * characters)
        return len(body), api.client.post(JOBS, content=body, headers=api.headers)

    size, accepted = submit(59_000)
    assert accepted.status_code == 202, accepted.text
    assert 700_000 < size < DEFAULT_MAX_BODY_BYTES

    # One that no worker can be sent is still told why, not that the body is large.
    size, refused = submit(65_536)
    assert size < 800_000
    assert refused.json()["error"]["code"] == "JOB_NOT_SENDABLE"


def test_a_replay_below_the_limit_returns_the_same_job(
    api: Api, small_limit: None
) -> None:
    # What the server stores beside the input is not limited by the message.
    padded = {**JOB, "artifacts": {"note": "x" * (LIMIT - 1000)}}
    key = {"Idempotency-Key": "record-1"}
    first = api.post(JOBS, padded, key)
    assert first.status_code == 202, first.text
    rows = api.rows()

    replay = api.post(JOBS, padded, key)
    assert replay.status_code == 202
    assert replay.json()["id"] == first.json()["id"]

    too_large = {**JOB, "artifacts": {"note": "x" * LIMIT}}
    _refused(api.post(JOBS, too_large, key), LIMIT)
    other = {**JOB, "artifacts": {"note": "y"}}
    conflict = api.post(JOBS, other, key)
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert api.rows() == rows


# ---------------------------------------------------------------- the middleware alone


def _http(*headers: tuple[bytes, bytes]) -> Scope:
    return {
        "type": "http",
        "method": "POST",
        "path": "/",
        "query_string": b"",
        "headers": list(headers),
    }


def _run(app: Any, scope: Scope, receive: Receive) -> list[Message]:
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    asyncio.run(BodySizeLimitMiddleware(app)(scope, receive, send))
    return sent


def _status(sent: list[Message]) -> int:
    """The status of the one complete answer."""
    assert [message["type"] for message in sent[:1]] == ["http.response.start"]
    assert {message["type"] for message in sent[1:]} == {"http.response.body"}
    assert [message["more_body"] for message in sent[1:]] == [True, False]
    return sent[0]["status"]


async def _reads_everything(scope: Scope, receive: Receive, send: Send) -> None:
    while (await receive()).get("more_body"):
        pass
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"read"})


def test_a_false_length_does_not_get_around_the_limit(small_limit: None) -> None:
    for declared in (b"5", b"-1", b"many"):
        chunks: list[Message] = [
            {"type": "http.request", "body": b"x" * LIMIT, "more_body": True},
            {"type": "http.request", "body": b"x", "more_body": False},
        ]

        async def receive(chunks: list[Message] = chunks) -> Message:
            return chunks.pop(0)

        scope = _http((b"content-length", declared))
        assert _status(_run(_reads_everything, scope, receive)) == 413
        assert chunks == []


def test_the_answer_does_not_wait_for_a_body_that_never_ends(
    small_limit: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_size, "LINGER_SECONDS", 0.2)

    async def endless() -> Message:
        await asyncio.sleep(0)
        return {"type": "http.request", "body": b"x" * 60_000, "more_body": True}

    async def silent() -> Message:
        await asyncio.sleep(60)
        raise AssertionError("not reached")

    async def gone() -> Message:
        return {"type": "http.disconnect"}

    started = time.monotonic()
    assert _status(_run(_reads_everything, _http(), endless)) == 413
    large = _http((b"content-length", str(LIMIT + 1).encode()))
    for receive in (endless, silent, gone):
        assert _status(_run(_reads_everything, large, receive)) == 413
    assert time.monotonic() - started < 10


def test_what_the_application_does_after_a_refusal_is_not_sent(
    small_limit: None,
) -> None:
    async def body() -> Message:
        return {"type": "http.request", "body": b"x" * (LIMIT + 1), "more_body": False}

    async def answers_anyway(scope: Scope, receive: Receive, send: Send) -> None:
        for _ in range(2):  # asking again gives no more of the body
            with pytest.raises(Exception, match="413"):
                await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def fails(scope: Scope, receive: Receive, send: Send) -> None:
        with pytest.raises(Exception, match="413"):
            await receive()
        raise RuntimeError("something else")

    for application in (answers_anyway, fails):
        assert _status(_run(application, _http(), body)) == 413


def test_an_error_of_the_application_is_not_hidden(small_limit: None) -> None:
    async def fails(scope: Scope, receive: Receive, send: Send) -> None:
        await receive()
        raise RuntimeError("a real error")

    async def body() -> Message:
        return {"type": "http.request", "body": b"x", "more_body": False}

    with pytest.raises(RuntimeError, match="a real error"):
        _run(fails, _http(), body)


@pytest.mark.parametrize("kind", ["websocket", "lifespan"])
def test_other_scopes_are_passed_on_untouched(small_limit: None, kind: str) -> None:
    seen: list[Any] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen.extend([scope, receive, send])

    async def receive() -> Message:
        raise AssertionError("not called")

    async def send(message: Message) -> None:
        raise AssertionError("not called")

    scope: Scope = {
        "type": kind,
        "headers": [(b"content-length", str(LIMIT * 2).encode())],
    }
    asyncio.run(BodySizeLimitMiddleware(inner)(scope, receive, send))
    assert seen[0] is scope
    assert seen[1] is receive
    assert seen[2] is send


# --------------------------------------------------------------------- a real server


def _read_answer(connection: socket.socket) -> bytes:
    """Everything until the server closes the connection."""
    answer = b""
    while part := connection.recv(65536):
        answer += part
    return answer


def _checked(answer: bytes) -> None:
    head, _, body = answer.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 413 ")
    assert b"\r\nconnection: close" in head.lower()
    assert json.loads(body)["error"]["code"] == "PAYLOAD_TOO_LARGE"


def test_a_client_that_waits_for_permission_does_not_send_the_body(
    small_limit: None, monkeypatch: pytest.MonkeyPatch, clean_logging: None
) -> None:
    monkeypatch.setattr(body_size, "LINGER_SECONDS", 0.5)
    request = (
        f"POST {JOBS} HTTP/1.1\r\nHost: api\r\nContent-Length: 8000000\r\n"
        "Expect: 100-continue\r\n\r\n"
    )
    with (
        real_server(app) as port,
        socket.create_connection(("127.0.0.1", port), timeout=20) as connection,
    ):
        connection.sendall(request.encode())
        _checked(_read_answer(connection))


def test_a_client_that_goes_on_sending_still_gets_the_answer(
    small_limit: None, clean_logging: None
) -> None:
    size = 8_000_000
    head = f"POST {JOBS} HTTP/1.1\r\nHost: api\r\n"
    declared = f"{head}Content-Length: {size}\r\n\r\n".encode() + b"x" * size
    chunk = b"%x\r\n" % 50_000 + b"x" * 50_000 + b"\r\n"
    chunked = (
        f"{head}Transfer-Encoding: chunked\r\n\r\n".encode()
        + chunk * (size // 50_000)
        + b"0\r\n\r\n"
    )
    with real_server(app) as port:
        for request in (declared, chunked):
            address = ("127.0.0.1", port)
            with socket.create_connection(address, timeout=20) as connection:
                connection.sendall(request)  # all of it, before reading anything
                _checked(_read_answer(connection))

        # The server goes on serving.
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        client.request("GET", "/health")
        assert client.getresponse().status == 200
        client.close()
