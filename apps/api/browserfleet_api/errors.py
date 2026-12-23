"""Shared API error responses for control-plane requests."""

import re
from typing import Any
from uuid import uuid4

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

# What a client may read back of a name it made up. Keys and credentials are longer.
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_.-]{1,40}")
_HIDDEN_NAME = "(unknown field)"  # not a plain name, so never a client's own
_MAX_VALIDATION_ERRORS = 20


class APIError(Exception):
    """An expected API failure with a stable client-facing error code."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers


def _request_id(request: Request) -> str:
    """Reuse the ID from the middleware; apps without it still get one."""
    return getattr(request.state, "request_id", None) or str(uuid4())


async def api_error_handler(request: Request, error: APIError) -> JSONResponse:
    """Return the documented safe error envelope and correlation ID."""
    request_id = _request_id(request)
    response = JSONResponse(
        status_code=error.status_code,
        content={
            "error": {
                "code": error.code,
                "message": error.message,
                "request_id": request_id,
                "details": error.details,
            }
        },
        headers=error.headers,
    )
    response.headers["X-Request-ID"] = request_id
    return response


def _safe_location(item: dict[str, Any]) -> list[str]:
    """Where the error is. Only the name of an unknown field comes from the client."""
    location = [str(part) for part in item.get("loc", ())]
    if (
        item.get("type") == "extra_forbidden"
        and location
        and not _PLAIN_NAME.fullmatch(location[-1])
    ):
        location[-1] = _HIDDEN_NAME
    return location


async def validation_error_handler(
    request: Request, error: RequestValidationError
) -> JSONResponse:
    """Return the first validation errors without echoing any submitted values."""
    request_id = _request_id(request)
    safe_errors = [
        {
            "location": _safe_location(item),
            "code": str(item.get("type", "invalid")),
        }
        for item in error.errors()[:_MAX_VALIDATION_ERRORS]
    ]
    response = JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "The request did not match the API contract.",
                "request_id": request_id,
                "details": {"errors": safe_errors},
            }
        },
    )
    response.headers["X-Request-ID"] = request_id
    return response


async def http_exception_handler(
    request: Request, error: StarletteHTTPException
) -> JSONResponse:
    """Envelope framework HTTP failures without reflecting arbitrary details."""
    error_codes = {
        400: ("BAD_REQUEST", "The request could not be processed."),
        401: ("AUTHENTICATION_REQUIRED", "Authentication is required."),
        403: ("FORBIDDEN", "The request is not permitted."),
        404: ("NOT_FOUND", "The requested resource was not found."),
        405: ("METHOD_NOT_ALLOWED", "The method is not allowed for this resource."),
        409: ("CONFLICT", "The request conflicts with the current resource state."),
        410: ("GONE", "The requested resource is no longer available."),
        413: ("PAYLOAD_TOO_LARGE", "The request payload is too large."),
        415: ("UNSUPPORTED_MEDIA_TYPE", "The request media type is not supported."),
        429: ("RATE_LIMITED", "Too many requests were received."),
    }
    code, message = error_codes.get(
        error.status_code,
        (f"HTTP_{error.status_code}", "The request could not be completed."),
    )
    request_id = _request_id(request)
    response = JSONResponse(
        status_code=error.status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "request_id": request_id,
                "details": None,
            }
        },
        headers=error.headers,
    )
    response.headers["X-Request-ID"] = request_id
    return response


async def unhandled_error_handler(request: Request, _error: Exception) -> JSONResponse:
    """Envelope unexpected failures without exposing what went wrong."""
    request_id = _request_id(request)
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "INTERNAL_ERROR",
                "message": "An unexpected error occurred.",
                "request_id": request_id,
                "details": None,
            }
        },
        # uvicorn closes the connection after an unhandled error. Unless told, a
        # client sends its next request on it, and loses that request.
        headers={"X-Request-ID": request_id, "Connection": "close"},
    )
