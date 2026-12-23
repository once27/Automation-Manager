"""Give each HTTP request a correlation ID, return it and log it."""

import logging
import time
from typing import Any
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from browserfleet_api.structured_logs import (
    as_uuid,
    bind_log_context,
    configure_logging,
    start_log_context,
)

logger = logging.getLogger(__name__)


class RequestIdMiddleware:
    """Pure ASGI middleware; the ID is server-generated, never client-supplied."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            # A socket can begin in a task that copied an earlier request's IDs.
            start_log_context()
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        request_id = str(uuid4())
        # Never taken back: the server logs an unhandled error after this returns, and
        # needs the IDs. The next request starts its own.
        start_log_context(request_id=request_id)
        state: dict[str, Any] = scope.setdefault("state", {})
        state["request_id"] = request_id
        state["started_ns"] = time.time_ns()
        status = 500

        async def send_with_request_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            in_path: dict[str, Any] = scope.get("path_params") or {}
            for name in ("job_id", "worker_id"):
                found = as_uuid(in_path.get(name))
                if found is not None:
                    bind_log_context(**{name: found})
            client = scope.get("client")
            # The path only: query strings and headers can carry secrets.
            logger.info(
                "request_id=%s method=%s path=%r status=%d",
                request_id,
                scope["method"],
                scope["path"],
                status,
                extra={
                    "route": getattr(scope.get("route"), "path", None),
                    "status_code": status,
                    "duration_ms": round((time.perf_counter() - started) * 1000),
                    "client_address": client[0] if client else None,
                },
            )


def configure_request_logging() -> None:
    """Set up the API's logging. uvicorn has set up its own by now; this replaces it."""
    configure_logging("api")
