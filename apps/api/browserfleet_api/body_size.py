"""Refuse a request body that is too large, before anything reads or parses it.

FastAPI reads and parses the whole body before it checks the API key, so without this
a client with no key decides how much memory the process uses.
"""

import asyncio
import os
from contextlib import suppress

from fastapi import Request
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from browserfleet_api.errors import APIError, api_error_handler

MAX_BODY_ENV = "BROWSERFLEET_MAX_REQUEST_BODY_BYTES"
# A job must fit in one 64 KiB message to a worker. JSON may write one byte of that
# as six (``\u0061``), which with the longest ``requirements`` is under 800 KB.
DEFAULT_MAX_BODY_BYTES = 1024 * 1024
# The largest job that is written without escapes, under 190 KB, still fits.
MIN_MAX_BODY_BYTES = 256 * 1024
# Parsing blocks the event loop: 8 MB held up every other request for 0.7 seconds.
MAX_MAX_BODY_BYTES = 8 * 1024 * 1024
# How long a refused client may go on sending. Closing at once would reset the
# connection, and a client that is still sending would lose the answer.
LINGER_SECONDS = 5.0


def max_request_body_bytes() -> int:
    """The largest request body accepted. Read from the environment."""
    raw = os.environ.get(MAX_BODY_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_MAX_BODY_BYTES
    try:
        size = int(raw)
    except ValueError:
        size = 0
    if not MIN_MAX_BODY_BYTES <= size <= MAX_MAX_BODY_BYTES:
        raise ValueError(
            f"{MAX_BODY_ENV} must be a whole number of bytes from "
            f"{MIN_MAX_BODY_BYTES} to {MAX_MAX_BODY_BYTES}"
        )
    return size


class _BodyTooLarge(StarletteHTTPException):
    """Stops whoever is reading. FastAPI turns any other type into a 400."""

    def __init__(self) -> None:
        super().__init__(status_code=413)


def _declared_size(scope: Scope) -> int:
    """The ``Content-Length``, or 0 without a usable one: the body is counted too."""
    for name, value in scope["headers"]:
        if name == b"content-length":
            with suppress(ValueError):
                return int(value)
    return 0


async def _refuse(
    scope: Scope, receive: Receive, send: Send, *, limit: int, more_body: bool
) -> None:
    """Answer 413 in full, then drop what still arrives for a short while."""
    response = await api_error_handler(
        Request(scope),
        APIError(
            status_code=413,
            code="PAYLOAD_TOO_LARGE",
            message="The request payload is too large.",
            details={"max_bytes": limit},
            headers={"Connection": "close"},
        ),
    )
    await send(
        {
            "type": "http.response.start",
            "status": response.status_code,
            "headers": response.raw_headers,
        }
    )
    # The client has the whole answer now, but the server closes only after the end.
    await send(
        {"type": "http.response.body", "body": response.body, "more_body": True}
    )
    with suppress(TimeoutError):
        async with asyncio.timeout(LINGER_SECONDS):
            while more_body:
                message = await receive()
                more_body = message["type"] == "http.request" and message.get(
                    "more_body", False
                )
    await send({"type": "http.response.body", "body": b"", "more_body": False})


class BodySizeLimitMiddleware:
    """Pure ASGI middleware. It belongs inside ``RequestIdMiddleware``.

    Starlette's own ``RequestBodyLimitMiddleware`` answers in plain text, without the
    error envelope.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = max_request_body_bytes()
        if _declared_size(scope) > limit:
            await _refuse(scope, receive, send, limit=limit, more_body=True)
            return

        size = 0
        more_body = True
        started = False
        refused = False

        async def counted_receive() -> Message:
            nonlocal size, more_body, refused
            if refused:
                raise _BodyTooLarge
            message = await receive()
            if message["type"] == "http.request":
                size += len(message.get("body", b""))
                more_body = message.get("more_body", False)
                if size > limit:
                    refused = not started
                    raise _BodyTooLarge
            return message

        async def send_unless_refused(message: Message) -> None:
            nonlocal started
            if refused:
                return  # the application's own answer to the exception
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, counted_receive, send_unless_refused)
        except Exception:
            if not refused:
                raise
        if refused:
            await _refuse(scope, receive, send, limit=limit, more_body=more_body)
