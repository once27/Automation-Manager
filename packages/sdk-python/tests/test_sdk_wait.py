"""``jobs.wait`` against a fake clock (T11)."""

from typing import Any

import httpx2
import pytest
from browserfleet import (
    AuthenticationError,
    JobStatus,
    NotFoundError,
    PermissionDeniedError,
    ResponseError,
    TransportError,
    WaitTimeoutError,
    _clock,
)
from sdk_support import JOB_ID, Script, failure, job, make_client, ok


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(_clock, "monotonic", fake.monotonic)
    monkeypatch.setattr(_clock, "sleep", fake.sleep)
    return fake


@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"])
def test_wait_returns_each_final_state_without_raising(status: str) -> None:
    script = Script(ok(job("QUEUED")), ok(job("RUNNING")), ok(job(status)))

    result = make_client(script).jobs.wait(JOB_ID)

    assert result.status == status
    assert [call.split()[0] for call in script.calls()] == ["GET"] * 3


def test_wait_polls_slower_up_to_five_seconds(clock: Clock) -> None:
    script = Script(*[ok(job("RUNNING"))] * 8, ok(job("SUCCEEDED")))

    make_client(script).jobs.wait(JOB_ID)

    assert clock.slept[0] == 1.0
    assert clock.slept == sorted(clock.slept)
    assert clock.slept[-1] == 5.0
    assert max(clock.slept) == 5.0


def _forever(reply: Any) -> Script:
    return Script(*[reply] * 1000)


@pytest.mark.parametrize("status", ["QUEUED", "CANCEL_REQUESTED", "A_LATER_STATE"])
def test_wait_gives_up_at_the_deadline_and_cancels_nothing(
    status: str, clock: Clock
) -> None:
    script = _forever(ok(job(status, scheduling_reason="NO_ELIGIBLE_WORKER")))

    with pytest.raises(WaitTimeoutError) as caught:
        make_client(script).jobs.wait(JOB_ID, timeout=20)

    assert clock.now == 1020.0
    assert {request.method for request in script.requests} == {"GET"}
    assert caught.value.job is not None
    assert caught.value.job.status == status
    assert caught.value.last_error is None
    assert status in str(caught.value)
    assert "NO_ELIGIBLE_WORKER" in str(caught.value)


def test_wait_polls_through_failures_that_may_pass() -> None:
    script = Script(
        httpx2.ConnectError("down"),
        httpx2.ReadTimeout("slow"),
        failure(503, "HTTP_503"),
        failure(429, "RATE_LIMITED", headers={"Retry-After": "9"}),
        ok(job(JobStatus.SUCCEEDED)),
    )

    result = make_client(script).jobs.wait(JOB_ID)

    assert result.status == "SUCCEEDED"
    assert len(script.requests) == 5


def test_wait_honours_retry_after(clock: Clock) -> None:
    script = Script(
        failure(429, "RATE_LIMITED", headers={"Retry-After": "9"}),
        ok(job("SUCCEEDED")),
    )
    make_client(script).jobs.wait(JOB_ID)
    assert clock.slept == [9.0]


def test_a_timeout_during_an_outage_carries_the_last_job_and_error() -> None:
    script = Script(ok(job("RUNNING")), *[httpx2.ConnectError("down")] * 100)

    with pytest.raises(WaitTimeoutError) as caught:
        make_client(script).jobs.wait(JOB_ID, timeout=10)

    assert caught.value.job is not None
    assert caught.value.job.status == "RUNNING"
    assert isinstance(caught.value.last_error, TransportError)


def test_a_timeout_before_any_answer_has_no_job() -> None:
    script = _forever(httpx2.ConnectError("down"))
    with pytest.raises(WaitTimeoutError) as caught:
        make_client(script).jobs.wait(JOB_ID, timeout=3)
    assert caught.value.job is None


@pytest.mark.parametrize(
    ("reply", "kind"),
    [
        (failure(401, "INVALID_API_KEY"), AuthenticationError),
        (failure(403, "INSUFFICIENT_SCOPE"), PermissionDeniedError),
        (failure(404, "JOB_NOT_FOUND"), NotFoundError),
        (httpx2.Response(200, content=b"<html>"), ResponseError),
    ],
)
def test_wait_raises_at_once_what_will_not_change(
    reply: httpx2.Response, kind: type[Exception]
) -> None:
    script = Script(reply)
    with pytest.raises(kind):
        make_client(script).jobs.wait(JOB_ID)
    assert len(script.requests) == 1


def test_a_poll_is_not_allowed_to_run_far_past_the_deadline() -> None:
    timeouts: list[float] = []

    def record(request: httpx2.Request) -> httpx2.Response:
        timeouts.append(request.extensions["timeout"]["read"])
        return ok(job("RUNNING"))

    with pytest.raises(WaitTimeoutError):
        make_client(Script(*[record] * 100)).jobs.wait(JOB_ID, timeout=8)

    assert timeouts[0] == 8.0
    assert timeouts[-1] == 1.0


@pytest.mark.parametrize(
    "arguments",
    [
        {"timeout": 0},
        {"timeout": float("inf")},
        {"timeout": float("nan")},
        {"poll_interval": 0},
    ],
)
def test_there_is_no_endless_or_busy_wait(arguments: dict[str, float]) -> None:
    script = Script()
    with pytest.raises(ValueError):
        make_client(script).jobs.wait(JOB_ID, **arguments)
    assert script.requests == []
