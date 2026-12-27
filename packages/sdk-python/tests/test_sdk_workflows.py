"""Workflow registry calls: request shapes and retries (T7)."""

from typing import Any

import httpx2
import pytest
from browserfleet import ConflictError, ServerError, TransportError, _clock
from sdk_support import JOB_ID, Script, failure, make_client, ok, sent_body

FAMILY = "22222222-2222-4222-8222-222222222222"


@pytest.fixture(autouse=True)
def no_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    def skip(seconds: float) -> None:
        del seconds

    monkeypatch.setattr(_clock, "sleep", skip)


def _version(version: str = "1.0.0") -> dict[str, Any]:
    return {
        "id": "33333333-3333-4333-8333-333333333333",
        "version": version,
        "package_ref": "local/demo",
        "entrypoint": "run",
        "checksum": "sha256:demo",
        "config_schema": {},
        "enabled": True,
        "created_at": "2026-12-16T10:00:00Z",
    }


def _family() -> dict[str, Any]:
    return {
        "id": FAMILY,
        "name": "demo_extraction",
        "enabled": True,
        "created_at": "2026-12-16T10:00:00Z",
    }


_FIELDS: dict[str, Any] = {
    "package_ref": "local/demo",
    "entrypoint": "run",
    "checksum": "sha256:demo",
}


def test_retry_safe_is_sent_only_when_asked_for_and_read_back() -> None:
    """An older server refuses a field it does not know, and answers without it."""
    script = Script(
        ok({**_family(), "versions": [_version()]}, 201),
        ok({**_version("1.1.0"), "retry_safe": True}, 201),
    )
    client = make_client(script)

    created = client.workflows.create("demo_extraction", "1.0.0", **_FIELDS)
    added = client.workflows.add_version(FAMILY, "1.1.0", retry_safe=True, **_FIELDS)

    first, second = (sent_body(request) for request in script.requests)
    assert "retry_safe" not in first
    assert second["retry_safe"] is True
    assert created.versions[0].retry_safe is False
    assert added.retry_safe is True


def test_result_access_is_sent_only_when_given_and_read_back() -> None:
    script = Script(
        ok({**_family(), "versions": [_version()]}, 201),
        ok({**_version("1.1.0"), "result_access": "restricted"}, 201),
    )
    client = make_client(script)

    created = client.workflows.create("demo_extraction", "1.0.0", **_FIELDS)
    added = client.workflows.add_version(
        FAMILY, "1.1.0", result_access="restricted", **_FIELDS
    )

    first, second = (sent_body(request) for request in script.requests)
    assert "result_access" not in first
    assert second["result_access"] == "restricted"
    assert created.versions[0].result_access is None  # an older server
    assert added.result_access == "restricted"


def test_create_add_version_list_and_get() -> None:
    script = Script(
        ok({**_family(), "versions": [_version()]}, 201),
        ok(_version("1.1.0"), 201),
        ok({"items": [_family()], "limit": 1, "offset": 0}),
        ok({**_family(), "versions": [_version(), _version("1.1.0")]}),
    )
    client = make_client(script)

    created = client.workflows.create("demo_extraction", "1.0.0", **_FIELDS)
    added = client.workflows.add_version(
        created.id, "1.1.0", config_schema={"type": "object"}, **_FIELDS
    )
    listed = client.workflows.list(limit=1)
    detail = client.workflows.get(created.id)

    assert script.calls() == [
        "POST /api/v1/workflows",
        f"POST /api/v1/workflows/{FAMILY}/versions",
        "GET /api/v1/workflows",
        f"GET /api/v1/workflows/{FAMILY}",
    ]
    assert sent_body(script.requests[0]) == {
        "name": "demo_extraction",
        "version": "1.0.0",
        **_FIELDS,
    }
    assert sent_body(script.requests[1]) == {
        "version": "1.1.0",
        "config_schema": {"type": "object"},
        **_FIELDS,
    }
    assert added.version == "1.1.0"
    assert [item.name for item in listed.items] == ["demo_extraction"]
    assert [item.version for item in detail.versions] == ["1.0.0", "1.1.0"]


def test_a_write_is_repeated_only_if_it_never_left() -> None:
    script = Script(
        httpx2.ConnectError("refused"), ok({**_family(), "versions": []}, 201)
    )
    make_client(script).workflows.create("demo_extraction", "1.0.0", **_FIELDS)
    assert len(script.requests) == 2


@pytest.mark.parametrize(
    ("reply", "kind"),
    [
        (httpx2.ReadTimeout("lost"), TransportError),
        (failure(503, "HTTP_503"), ServerError),
        (failure(429, "RATE_LIMITED"), Exception),
        (failure(409, "WORKFLOW_NAME_CONFLICT"), ConflictError),
    ],
)
def test_a_write_is_not_repeated_after_an_answer_or_a_loss(
    reply: Any, kind: type[Exception]
) -> None:
    for call in ("create", "add_version"):
        script = Script(reply)
        workflows = make_client(script).workflows
        with pytest.raises(kind):
            if call == "create":
                workflows.create("demo_extraction", "1.0.0", **_FIELDS)
            else:
                workflows.add_version(JOB_ID, "1.0.0", **_FIELDS)
        assert len(script.requests) == 1
