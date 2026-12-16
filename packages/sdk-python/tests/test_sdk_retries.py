"""The retry table, one case per row (T4, T7-T9)."""

from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from browserfleet import (
    BrowserFleet,
    ConflictError,
    PreconditionFailedError,
    ResponseError,
    ServerError,
    TransportError,
    _clock,
)
from sdk_support import (
    JOB_ID,
    Reply,
    Script,
    accepted,
    failure,
    job,
    make_client,
    ok,
)

LOST = httpx2.ReadTimeout("the response was lost")
UNSENT = httpx2.ConnectError("refused")


@pytest.fixture(autouse=True)
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """No test waits in real time: record what would have been slept."""
    recorded: list[float] = []
    monkeypatch.setattr(_clock, "sleep", recorded.append)
    return recorded


def _get(client: BrowserFleet) -> Any:
    return client.jobs.get(JOB_ID)


def _create(client: BrowserFleet) -> Any:
    return client.jobs.create("demo_extraction", "1.0.0", input={})


def _cancel(client: BrowserFleet) -> Any:
    return client.jobs.cancel(JOB_ID, version=1)


def _retry(client: BrowserFleet) -> Any:
    return client.jobs.retry(JOB_ID, version=1)


Call = Callable[[BrowserFleet], Any]
SAFE_CALLS: list[tuple[Call, Reply]] = [
    (_get, ok(job())),
    (_create, ok(accepted(), 202)),
    (_cancel, ok(job("CANCELLED", 2), 202)),
]
TRANSIENT: list[Reply] = [
    UNSENT,
    LOST,
    httpx2.RemoteProtocolError("closed"),
    failure(429, "RATE_LIMITED"),
    failure(500, "INTERNAL_ERROR"),
    failure(502, "HTTP_502"),
    failure(503, "HTTP_503"),
    failure(504, "HTTP_504"),
]


@pytest.mark.parametrize(("call", "success"), SAFE_CALLS)
@pytest.mark.parametrize("transient", TRANSIENT)
def test_reads_keyed_submissions_and_cancels_are_retried(
    call: Call, success: Reply, transient: Reply, sleeps: list[float]
) -> None:
    script = Script(transient, transient, success)

    call(make_client(script))

    assert len(script.requests) == 3
    assert len(sleeps) == 2


@pytest.mark.parametrize(("call", "success"), SAFE_CALLS)
def test_a_retried_request_is_byte_for_byte_the_same(
    call: Call, success: Reply
) -> None:
    script = Script(LOST, success)

    call(make_client(script))

    first, second = script.requests
    assert first.content == second.content
    for header in ("Idempotency-Key", "If-Match", "Authorization"):
        assert first.headers.get(header) == second.headers.get(header)


@pytest.mark.parametrize(
    "reply",
    [
        failure(400, "INVALID_IF_MATCH"),
        failure(401, "INVALID_API_KEY"),
        failure(404, "JOB_NOT_FOUND"),
        failure(409, "IDEMPOTENCY_KEY_REUSED"),
        failure(422, "VALIDATION_ERROR"),
        failure(501, "HTTP_501"),
        failure(503, "ARTIFACT_STORAGE_UNAVAILABLE"),
    ],
)
@pytest.mark.parametrize("call", [_get, _create, _cancel])
def test_an_answer_that_will_not_change_is_not_retried(
    call: Call, reply: Reply
) -> None:
    script = Script(reply)
    with pytest.raises(Exception):  # noqa: B017
        call(make_client(script))
    assert len(script.requests) == 1


def test_retries_stop_at_max_retries_and_back_off(sleeps: list[float]) -> None:
    script = Script(*[failure(503, "HTTP_503")] * 6)

    with pytest.raises(ServerError):
        _get(make_client(script, max_retries=5))

    assert len(script.requests) == 6
    for number, slept in enumerate(sleeps):
        ceiling = min(0.5 * 2**number, 8.0)
        assert ceiling / 2 <= slept <= ceiling


@pytest.mark.parametrize(
    ("header", "low", "high"),
    [("7", 7.0, 7.0), ("3600", 30.0, 30.0), ("soon", 0.25, 0.5)],
)
def test_retry_after_is_honoured_up_to_a_cap(
    header: str, low: float, high: float, sleeps: list[float]
) -> None:
    script = Script(
        failure(429, "RATE_LIMITED", headers={"Retry-After": header}), ok(job())
    )
    _get(make_client(script))
    assert low <= sleeps[0] <= high


def test_a_retry_after_date_too_large_to_parse_is_ignored() -> None:
    header = "Mon, 01 Jan 2030 99999999999999999999:00:00 GMT"
    script = Script(failure(503, "HTTP_503", headers={"Retry-After": header}))

    with pytest.raises(ServerError) as caught:
        _create(make_client(script, max_retries=0))

    assert caught.value.retry_after is None
    assert caught.value.idempotency_key
    assert caught.value.outcome_unknown


@pytest.mark.parametrize("call", [_get, _create, _cancel, _retry])
def test_max_retries_zero_sends_once(call: Call) -> None:
    script = Script(UNSENT)
    with pytest.raises(TransportError):
        call(make_client(script, max_retries=0))
    assert len(script.requests) == 1


@pytest.mark.parametrize(
    "provably_not_done", [UNSENT, httpx2.ConnectTimeout("t"), failure(429, "RATE")]
)
def test_job_retry_is_repeated_when_nothing_can_have_happened(
    provably_not_done: Reply,
) -> None:
    script = Script(provably_not_done, ok(job("QUEUED", 2), 202))
    _retry(make_client(script))
    assert len(script.requests) == 2


@pytest.mark.parametrize(
    "unclear", [LOST, failure(500, "INTERNAL_ERROR"), failure(503, "HTTP_503")]
)
def test_job_retry_is_not_repeated_after_an_unclear_outcome(unclear: Reply) -> None:
    script = Script(unclear)
    with pytest.raises((TransportError, ServerError)) as caught:
        _retry(make_client(script))
    assert len(script.requests) == 1
    assert caught.value.outcome_unknown


def test_a_write_that_never_left_has_a_known_outcome() -> None:
    with pytest.raises(TransportError) as caught:
        _create(make_client(Script(UNSENT), max_retries=0))
    assert not caught.value.outcome_unknown
    with pytest.raises(TransportError) as caught:
        _create(make_client(Script(LOST), max_retries=0))
    assert caught.value.outcome_unknown
    assert caught.value.idempotency_key


@pytest.mark.parametrize("status", ["CANCELLED", "CANCEL_REQUESTED"])
@pytest.mark.parametrize("unclear", [LOST, failure(502, "HTTP_502")])
def test_cancel_reads_the_job_when_its_own_lost_attempt_moved_the_version(
    unclear: Reply, status: str
) -> None:
    script = Script(
        unclear, failure(412, "JOB_VERSION_MISMATCH"), ok(job(status, version=2))
    )

    result = _cancel(make_client(script))

    assert result.status == status
    assert [call.split()[0] for call in script.calls()] == ["POST", "POST", "GET"]


def test_cancel_reports_the_conflict_if_someone_else_changed_the_job() -> None:
    script = Script(
        LOST, failure(412, "JOB_VERSION_MISMATCH"), ok(job("SUCCEEDED", version=5))
    )
    with pytest.raises(PreconditionFailedError) as caught:
        _cancel(make_client(script))
    assert caught.value.outcome_unknown


def test_cancel_does_not_read_after_a_plain_version_conflict() -> None:
    script = Script(UNSENT, failure(412, "JOB_VERSION_MISMATCH"))
    with pytest.raises(PreconditionFailedError):
        _cancel(make_client(script))
    assert len(script.requests) == 2


def test_cancel_without_a_version_reads_first_and_follows_the_job() -> None:
    script = Script(
        ok(job("QUEUED", 1)),
        failure(412, "JOB_VERSION_MISMATCH"),
        ok(job("RUNNING", 3)),
        ok(job("CANCEL_REQUESTED", 4), 202),
    )

    result = make_client(script).jobs.cancel(JOB_ID)

    assert result.status == "CANCEL_REQUESTED"
    posts = [r for r in script.requests if r.method == "POST"]
    assert [r.headers["If-Match"] for r in posts] == ['"1"', '"3"']


def test_cancel_without_a_version_gives_up_after_three_tries() -> None:
    conflict = failure(412, "JOB_VERSION_MISMATCH")
    script = Script(*[ok(job()), conflict] * 3)

    with pytest.raises(PreconditionFailedError):
        make_client(script).jobs.cancel(JOB_ID)

    assert len(script.requests) == 6


def test_a_caller_reusing_a_key_is_told_and_not_retried() -> None:
    script = Script(failure(409, "IDEMPOTENCY_KEY_REUSED"))
    with pytest.raises(ConflictError) as caught:
        make_client(script).jobs.create(
            "demo_extraction", "1.0.0", input={}, idempotency_key="k"
        )
    assert caught.value.code == "IDEMPOTENCY_KEY_REUSED"
    assert len(script.requests) == 1


@pytest.mark.parametrize("call", [_create, _cancel, _retry])
def test_a_write_answered_by_something_unreadable_may_have_happened(
    call: Call,
) -> None:
    script = Script(httpx2.Response(202, content=b"<html>proxy</html>"))
    with pytest.raises(ResponseError) as caught:
        call(make_client(script))
    assert caught.value.outcome_unknown


def test_an_unreadable_answer_to_a_read_changed_nothing() -> None:
    script = Script(httpx2.Response(200, content=b"<html>proxy</html>"))
    with pytest.raises(ResponseError) as caught:
        _get(make_client(script))
    assert not caught.value.outcome_unknown


def test_cancel_stays_unclear_when_the_job_cannot_be_read_back() -> None:
    script = Script(
        LOST,
        failure(412, "JOB_VERSION_MISMATCH"),
        *[failure(503, "HTTP_503")] * 3,
    )
    with pytest.raises(ServerError) as caught:
        _cancel(make_client(script))
    assert caught.value.outcome_unknown
