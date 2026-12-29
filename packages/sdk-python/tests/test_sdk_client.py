"""Construction, authentication, request bodies and error parsing (T2-T6)."""

import logging
import traceback
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx2
import pytest
from browserfleet import (
    APIError,
    AuthenticationError,
    BrowserFleet,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    PreconditionFailedError,
    Requirements,
    ResponseError,
    ServerError,
    TransportError,
    UnprocessableError,
)
from sdk_support import (
    BASE_URL,
    JOB_ID,
    KEY,
    Script,
    accepted,
    failure,
    job,
    make_client,
    ok,
    sent_body,
)


def _create(client: BrowserFleet, **changes: Any) -> Any:
    arguments: dict[str, Any] = {"input": {"url": "https://example.com"}, **changes}
    return client.jobs.create("demo_extraction", "1.0.0", **arguments)


def test_every_call_sends_the_bearer_key() -> None:
    script = Script(ok(job()), ok(accepted(), 202))
    client = make_client(script)

    client.jobs.get(JOB_ID)
    _create(client)

    assert [request.headers["Authorization"] for request in script.requests] == [
        f"Bearer {KEY}"
    ] * 2


def _everything_visible(error: BaseException) -> str:
    """The text, the attributes and the whole traceback chain of an error."""
    return "".join(traceback.format_exception(error)) + repr(error) + repr(vars(error))


@pytest.mark.parametrize(
    "reply",
    [
        failure(401, "INVALID_API_KEY"),
        httpx2.ConnectError("refused"),
        httpx2.ReadTimeout("slow"),
    ],
)
def test_the_key_is_not_in_errors_reprs_or_logs(
    reply: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client = make_client(Script(reply), max_retries=0)

    with pytest.raises((APIError, TransportError)) as caught:
        client.jobs.get(JOB_ID)

    assert KEY not in _everything_visible(caught.value)
    assert KEY not in repr(client) + repr(client.jobs)
    assert KEY not in caplog.text
    # No httpx2 exception is chained: it carries the request and its headers.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


@pytest.mark.parametrize("key", ["", "  ", "bf_key\n", "bf key", "bf_kéy"])
def test_an_unusable_key_is_refused_without_being_quoted(key: str) -> None:
    with pytest.raises(ValueError) as caught:
        BrowserFleet(base_url=BASE_URL, api_key=key)
    if key.strip():
        assert key not in str(caught.value)


@pytest.mark.parametrize(
    "base_url",
    [
        "http://fleet.example",
        "http://10.0.0.5:8000",
        "ftp://fleet.example",
        "fleet.example",
        "https://user:pw@fleet.example",
        "https://fleet.example/?a=1",
        "https://fleet.example/#x",
        "",
    ],
)
def test_an_unsafe_or_malformed_base_url_is_refused(base_url: str) -> None:
    with pytest.raises(ValueError):
        BrowserFleet(base_url=base_url, api_key=KEY)


@pytest.mark.parametrize(
    "base_url",
    [
        "http://127.0.0.1:8000",
        "http://localhost:8000",
        "http://[::1]:8000",
        "https://fleet.example",
    ],
)
def test_https_and_loopback_http_are_accepted(base_url: str) -> None:
    BrowserFleet(base_url=base_url, api_key=KEY).close()


def test_plain_http_elsewhere_needs_an_explicit_opt_in() -> None:
    BrowserFleet(
        base_url="http://fleet.internal", api_key=KEY, allow_insecure_http=True
    ).close()


def test_loopback_http_ignores_proxy_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """A proxy would receive the key in clear text, and is not this machine."""
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    seen: list[bool] = []
    original = httpx2.Client.__init__

    def spy(self: httpx2.Client, *args: Any, **kwargs: Any) -> None:
        seen.append(kwargs["trust_env"])
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx2.Client, "__init__", spy)
    BrowserFleet(base_url="http://127.0.0.1:8000", api_key=KEY).close()
    BrowserFleet(base_url="https://fleet.example", api_key=KEY).close()

    assert seen == [False, True]


def test_a_path_prefix_in_the_base_url_is_kept() -> None:
    script = Script(ok(job()))
    make_client(script, base_url="https://fleet.example/fleet/").jobs.get(JOB_ID)
    assert script.calls() == [f"GET /fleet/api/v1/jobs/{JOB_ID}"]


def test_create_sends_exactly_what_the_api_requires() -> None:
    script = Script(ok(accepted(), 202))

    result = make_client(script).jobs.create(
        "demo_extraction", "1.0.0", input={"url": "https://example.com"}
    )

    [request] = script.requests
    assert f"{request.method} {request.url.path}" == "POST /api/v1/jobs"
    assert request.headers["Content-Type"] == "application/json"
    assert sent_body(request) == {
        "workflow": {"name": "demo_extraction", "version": "1.0.0"},
        "execution": {},
        "requirements": {},
        "input": {"url": "https://example.com"},
        "retry_policy": {},
    }
    assert result.id == JOB_ID
    assert result.status == "QUEUED"
    assert result.version == 1


def test_create_sends_the_given_settings_unchanged() -> None:
    script = Script(ok(accepted(), 202))

    make_client(script).jobs.create(
        "demo_extraction",
        "1.0.0",
        input={"url": "https://example.com", "note": "é"},
        execution={"mode": "headless", "session": {"mode": "ephemeral"}},
        requirements=Requirements(
            platforms=["linux"],
            worker_pool="blue",
            pool_labels={"tier": "gold"},
            regions=["eu-west"],
        ),
        retry_policy={"max_attempts": 2},
        artifacts={"screenshots": "always"},
    )

    body = sent_body(script.requests[0])
    assert body["execution"] == {"mode": "headless", "session": {"mode": "ephemeral"}}
    assert body["requirements"] == {
        "platforms": ["linux"],
        "worker_pool": "blue",
        "pool_labels": {"tier": "gold"},
        "regions": ["eu-west"],
    }
    assert body["retry_policy"] == {"max_attempts": 2}
    assert body["artifacts"] == {"screenshots": "always"}
    assert body["input"]["note"] == "é"


@pytest.mark.parametrize(
    "deadline",
    [datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC), "2030-01-02T03:04:05+00:00"],
)
def test_create_sends_a_deadline(deadline: datetime | str) -> None:
    script = Script(ok(accepted(), 202))

    _create(make_client(script), deadline_at=deadline)

    body = sent_body(script.requests[0])
    assert body["deadline_at"] == "2030-01-02T03:04:05+00:00"


def test_a_deadline_without_a_time_zone_is_refused_before_anything_is_sent() -> None:
    script = Script()
    with pytest.raises(ValueError, match="time zone"):
        _create(make_client(script), deadline_at=datetime(2030, 1, 2))
    assert script.requests == []


def test_create_sends_a_priority_only_when_given() -> None:
    script = Script(ok(accepted(), 202), ok(accepted(), 202))
    client = make_client(script)

    _create(client, priority=0)
    _create(client)

    assert sent_body(script.requests[0])["priority"] == 0
    assert "priority" not in sent_body(script.requests[1])


def test_create_sends_secret_names_only_when_given() -> None:
    script = Script(ok(accepted(), 202), ok(accepted(), 202), ok(accepted(), 202))
    client = make_client(script)

    _create(client, secrets={"password": "invoice-portal"})
    _create(client, secrets={})
    _create(client)

    assert sent_body(script.requests[0])["secrets"] == {"password": "invoice-portal"}
    # An older API refuses the field, even when it is empty.
    assert "secrets" not in sent_body(script.requests[1])
    assert "secrets" not in sent_body(script.requests[2])


def test_a_value_json_cannot_carry_is_refused_before_anything_is_sent() -> None:
    script = Script()
    with pytest.raises(ValueError):
        _create(make_client(script), input={"ratio": float("nan")})
    assert script.requests == []


def test_each_create_gets_its_own_key_and_a_given_key_is_used() -> None:
    script = Script(*[ok(accepted(), 202) for _ in range(3)])
    client = make_client(script)

    _create(client)
    _create(client)
    _create(client, idempotency_key="  invoice-42  ")

    keys = [request.headers["Idempotency-Key"] for request in script.requests]
    assert UUID(keys[0]) != UUID(keys[1])
    assert keys[2] == "invoice-42"


@pytest.mark.parametrize("key", ["", "   ", "k" * 201, "clé", "a\nb"])
def test_a_key_the_api_cannot_take_is_refused(key: str) -> None:
    script = Script()
    with pytest.raises(ValueError):
        _create(make_client(script), idempotency_key=key)
    assert script.requests == []


def test_a_failed_create_says_which_key_to_try_again_with() -> None:
    script = Script(failure(422, "JOB_NOT_SENDABLE"))
    with pytest.raises(UnprocessableError) as caught:
        _create(make_client(script), idempotency_key="invoice-42")
    assert caught.value.idempotency_key == "invoice-42"


def test_cancel_and_retry_send_a_strong_etag() -> None:
    script = Script(ok(job("CANCELLED", 8), 202), ok(job("QUEUED", 9), 202))
    client = make_client(script)

    client.jobs.cancel(JOB_ID, version=7)
    client.jobs.retry(JOB_ID, version=8)

    assert script.calls() == [
        f"POST /api/v1/jobs/{JOB_ID}/cancel",
        f"POST /api/v1/jobs/{JOB_ID}/retry",
    ]
    assert [request.headers["If-Match"] for request in script.requests] == [
        '"7"',
        '"8"',
    ]
    assert [dict(request.url.params) for request in script.requests] == [{}, {}]


def test_a_retry_of_an_unknown_outcome_has_to_be_confirmed() -> None:
    script = Script(failure(409, "OUTCOME_UNKNOWN"), ok(job("QUEUED", 9), 202))
    client = make_client(script)

    with pytest.raises(ConflictError) as caught:
        client.jobs.retry(JOB_ID, version=8)
    assert caught.value.code == "OUTCOME_UNKNOWN"
    client.jobs.retry(JOB_ID, version=8, confirm_unknown_outcome=True)

    assert [dict(request.url.params) for request in script.requests] == [
        {},
        {"confirm_unknown_outcome": "true"},
    ]


@pytest.mark.parametrize("version", [0, -1, True])
def test_a_version_that_is_not_a_job_version_is_refused(version: int) -> None:
    script = Script()
    with pytest.raises(ValueError):
        make_client(script).jobs.cancel(JOB_ID, version=version)
    assert script.requests == []


def test_an_id_that_is_not_a_uuid_never_reaches_the_url() -> None:
    script = Script()
    with pytest.raises(ValueError):
        make_client(script).jobs.get("../workers")
    assert script.requests == []


@pytest.mark.parametrize(
    ("status", "code", "kind"),
    [
        (401, "INVALID_API_KEY", AuthenticationError),
        (403, "INSUFFICIENT_SCOPE", PermissionDeniedError),
        (404, "JOB_NOT_FOUND", NotFoundError),
        (409, "JOB_TERMINAL", ConflictError),
        (412, "JOB_VERSION_MISMATCH", PreconditionFailedError),
        (413, "PAYLOAD_TOO_LARGE", APIError),
        (422, "VALIDATION_ERROR", UnprocessableError),
        (500, "INTERNAL_ERROR", ServerError),
        (428, "PRECONDITION_REQUIRED", APIError),
    ],
)
def test_the_error_envelope_becomes_a_typed_error(
    status: int, code: str, kind: type[APIError]
) -> None:
    details = {"errors": [{"location": ["body", "input"], "code": "missing"}]}
    client = make_client(Script(failure(status, code, details=details)), max_retries=0)

    with pytest.raises(kind) as caught:
        client.jobs.get(JOB_ID)

    error = caught.value
    assert type(error) is kind
    assert (error.status_code, error.code, error.request_id) == (status, code, "req-1")
    assert error.message == f"message for {code}"
    assert error.details == details
    assert code in str(error)
    assert "req-1" in str(error)


@pytest.mark.parametrize(
    ("status", "content"),
    [
        (502, b"<html>Bad gateway</html>"),
        (504, b""),
        (404, b'{"detail": "no"}'),
        (400, b'{"error": "text"}'),
        (302, b""),
    ],
)
def test_a_body_that_is_not_the_envelope_still_gives_a_usable_error(
    status: int, content: bytes
) -> None:
    reply = httpx2.Response(
        status,
        content=content,
        headers={"X-Request-ID": "req-9", "Location": "https://elsewhere.example/"},
    )
    script = Script(reply)

    with pytest.raises(APIError) as caught:
        make_client(script, max_retries=0).jobs.get(JOB_ID)

    assert (caught.value.status_code, caught.value.code) == (status, None)
    assert caught.value.request_id == "req-9"
    assert str(status) in str(caught.value)
    assert len(script.requests) == 1  # a redirect is not followed


@pytest.mark.parametrize(
    "reply",
    [
        httpx2.Response(200, content=b"<html>Sign in</html>"),
        httpx2.Response(200, json={"unexpected": True}),
    ],
)
def test_a_success_that_is_not_the_api_is_a_response_error(
    reply: httpx2.Response,
) -> None:
    with pytest.raises(ResponseError) as caught:
        make_client(Script(reply)).jobs.get(JOB_ID)
    assert caught.value.status_code == 200


def test_a_failure_to_connect_says_why() -> None:
    """Nothing was sent, so the text cannot quote the request, and it is needed to
    tell a wrong address from an untrusted certificate."""
    reply = httpx2.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] self-signed")
    with pytest.raises(TransportError) as caught:
        make_client(Script(reply), max_retries=0).jobs.get(JOB_ID)
    assert "CERTIFICATE_VERIFY_FAILED" in str(caught.value)
    assert KEY not in str(caught.value)
