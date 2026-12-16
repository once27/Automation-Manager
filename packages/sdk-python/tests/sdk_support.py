"""A scripted stand-in for the API, shared by the SDK unit tests."""

import json
from collections.abc import Callable
from typing import Any
from uuid import UUID

import httpx2
from browserfleet import BrowserFleet

KEY = "bf_test_sdk_secret_key_000001"
BASE_URL = "https://fleet.example"
JOB_ID = UUID("11111111-1111-4111-8111-111111111111")

Reply = httpx2.Response | Exception | Callable[[httpx2.Request], httpx2.Response]


class Script:
    """Answers requests from a list, in order, and remembers what was asked."""

    def __init__(self, *replies: Reply) -> None:
        self.replies = list(replies)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        assert self.replies, f"unexpected request: {request.method} {request.url.path}"
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, httpx2.Response):
            return reply
        return reply(request)

    def calls(self) -> list[str]:
        return [f"{request.method} {request.url.path}" for request in self.requests]


def make_client(script: Script, **options: Any) -> BrowserFleet:
    options.setdefault("base_url", BASE_URL)
    options.setdefault("api_key", KEY)
    return BrowserFleet(_transport=httpx2.MockTransport(script), **options)


def sent_body(request: httpx2.Request) -> Any:
    return json.loads(request.content)


def accepted(**changes: Any) -> dict[str, Any]:
    return {
        "id": str(JOB_ID),
        "status": "QUEUED",
        "created_at": "2026-12-16T10:00:00Z",
        "version": 1,
        "links": {
            "self": f"/api/v1/jobs/{JOB_ID}",
            "events": f"/api/v1/jobs/{JOB_ID}/events",
        },
        **changes,
    }


def job(status: str = "QUEUED", version: int = 1, **changes: Any) -> dict[str, Any]:
    return {
        **accepted(status=status, version=version),
        "workflow_family_id": "22222222-2222-4222-8222-222222222222",
        "workflow_name": "demo_extraction",
        "workflow_version_id": "33333333-3333-4333-8333-333333333333",
        "workflow_version": "1.0.0",
        "attempt_count": 0,
        "max_attempts": 1,
        "updated_at": "2026-12-16T10:00:01Z",
        "scheduling_reason": None,
        "execution": {"timeout_seconds": 300},
        "requirements": {},
        "input": {"url": "https://example.com"},
        "retry_policy": {"max_attempts": 1},
        "artifacts": {},
        "result": None,
        **changes,
    }


def ok(body: Any, status: int = 200) -> httpx2.Response:
    return httpx2.Response(status, json=body)


def failure(
    status: int,
    code: str,
    *,
    details: Any = None,
    headers: dict[str, str] | None = None,
) -> httpx2.Response:
    return httpx2.Response(
        status,
        json={
            "error": {
                "code": code,
                "message": f"message for {code}",
                "request_id": "req-1",
                "details": details,
            }
        },
        headers=headers,
    )
