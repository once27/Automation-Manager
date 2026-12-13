"""Every HTTP response and request log line carries one correlation ID."""

import logging
from uuid import UUID

import pytest
from browserfleet_api.errors import (
    APIError,
    api_error_handler,
    http_exception_handler,
    unhandled_error_handler,
)
from browserfleet_api.main import app as real_app
from browserfleet_api.request_id import RequestIdMiddleware
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException


def _client() -> TestClient:
    test_app = FastAPI(
        exception_handlers={
            APIError: api_error_handler,
            StarletteHTTPException: http_exception_handler,
            Exception: unhandled_error_handler,
        }
    )
    test_app.add_middleware(RequestIdMiddleware)

    @test_app.get("/ok")
    def ok() -> dict[str, str]:
        return {}

    @test_app.get("/boom")
    def boom() -> None:
        raise RuntimeError("database password is hunter2")

    return TestClient(test_app, raise_server_exceptions=False)


def test_success_response_and_log_share_a_request_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="browserfleet_api"):
        response = _client().get(
            "/ok?token=secret-value", headers={"X-Request-ID": "client-supplied"}
        )

    request_id = response.headers["X-Request-ID"]
    assert str(UUID(request_id)) == request_id
    assert request_id in caplog.text
    assert "status=200" in caplog.text
    assert "secret-value" not in caplog.text


@pytest.mark.parametrize(("path", "status"), [("/missing", 404), ("/boom", 500)])
def test_error_body_header_and_log_use_the_same_request_id(
    caplog: pytest.LogCaptureFixture, path: str, status: int
) -> None:
    with caplog.at_level(logging.INFO, logger="browserfleet_api"):
        response = _client().get(path)

    assert response.status_code == status
    request_id = response.json()["error"]["request_id"]
    assert response.headers["X-Request-ID"] == request_id
    assert request_id in caplog.text
    assert "hunter2" not in response.text


def test_the_api_application_uses_the_middleware() -> None:
    assert RequestIdMiddleware in [item.cls for item in real_app.user_middleware]
