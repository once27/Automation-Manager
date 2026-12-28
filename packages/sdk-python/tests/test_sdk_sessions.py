"""Persistent sessions: request shapes, retries, and jobs that name one."""

import runpy
from argparse import Namespace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from browserfleet import (
    ConflictError,
    Job,
    ServerError,
    TransportError,
    _clock,
)
from sdk_support import (
    JOB_ID,
    Script,
    accepted,
    failure,
    job,
    make_client,
    ok,
    sent_body,
)

SESSION = "66666666-6666-4666-8666-666666666666"
ORIGIN = "https://portal.example.com"
EXAMPLE = Path(__file__).parents[1] / "examples" / "run_with_session.py"


@pytest.fixture(autouse=True)
def no_sleeping(monkeypatch: pytest.MonkeyPatch) -> None:
    def skip(seconds: float) -> None:
        del seconds

    monkeypatch.setattr(_clock, "sleep", skip)


def _session(**changes: Any) -> dict[str, Any]:
    return {
        "id": SESSION,
        "name": "portal",
        "browser": "chromium",
        "status": "available",
        "workflows": ["portal_export"],
        "origins": [ORIGIN],
        "worker_pool": None,
        "regions": [],
        "idle_timeout_seconds": 604800,
        "created_at": "2026-12-16T10:00:00Z",
        "expires_at": "2027-01-15T10:00:00Z",
        "idle_expires_at": "2026-12-23T10:00:00Z",
        "last_used_at": None,
        "revoked_at": None,
        "restore_failed_at": None,
        "state_version": None,
        "current_job_id": None,
        **changes,
    }


def test_create_sends_only_what_was_given() -> None:
    script = Script(ok(_session(), 201), ok(_session(), 201))
    client = make_client(script)

    made = client.sessions.create(
        "portal", workflows=["portal_export"], origins=(ORIGIN,)
    )
    client.sessions.create(
        "portal",
        workflows=["portal_export"],
        origins=[ORIGIN],
        worker_pool="office",
        regions=["eu"],
        idle_timeout_seconds=3600,
        max_lifetime_seconds=7200,
    )

    plain = {"name": "portal", "workflows": ["portal_export"], "origins": [ORIGIN]}
    assert script.calls() == ["POST /api/v1/sessions"] * 2
    assert sent_body(script.requests[0]) == plain
    assert sent_body(script.requests[1]) == {
        **plain,
        "worker_pool": "office",
        "regions": ["eu"],
        "idle_timeout_seconds": 3600,
        "max_lifetime_seconds": 7200,
    }
    assert str(made.id) == SESSION
    assert made.state_version is None
    assert made.expires_at == datetime(2027, 1, 15, 10, tzinfo=UTC)


@pytest.mark.parametrize("field", ["workflows", "origins", "regions"])
def test_one_string_is_not_taken_for_a_list(field: str) -> None:
    lists: dict[str, Any] = {"workflows": ["a"], "origins": [ORIGIN], field: "abc"}
    script = Script()

    with pytest.raises(TypeError, match=field):
        make_client(script).sessions.create("portal", **lists)

    assert script.requests == []


def test_get_list_history_reset_and_revoke() -> None:
    lease: dict[str, Any] = {
        "job_id": str(JOB_ID),
        "worker_id": "77777777-7777-4777-8777-777777777777",
        "status": "released",
        "created_at": "2026-12-16T10:00:00Z",
        "released_at": "2026-12-16T10:05:00Z",
        "outcome": "a_new_outcome",
        "not_saved_reason": None,
        "base_version": None,
        "saved_version": 1,
    }
    script = Script(
        ok(_session(status="a_new_status", a_new_field=1)),
        ok({"items": [_session()], "limit": 2, "offset": 4}),
        ok({"items": [lease], "limit": 1, "offset": 0}),
        ok(_session()),
        ok(_session(status="revoked")),
    )
    client = make_client(script)

    found = client.sessions.get(SESSION)
    listed = client.sessions.list(limit=2, offset=4)
    runs = client.sessions.history(found.id, limit=1)
    client.sessions.reset(found.id)
    revoked = client.sessions.revoke(found.id)

    assert script.calls() == [
        f"GET /api/v1/sessions/{SESSION}",
        "GET /api/v1/sessions",
        f"GET /api/v1/sessions/{SESSION}/history",
        f"POST /api/v1/sessions/{SESSION}/reset",
        f"POST /api/v1/sessions/{SESSION}/revoke",
    ]
    assert dict(script.requests[1].url.params) == {"limit": "2", "offset": "4"}
    assert dict(script.requests[2].url.params) == {"limit": "1"}
    assert [request.content for request in script.requests[3:]] == [b"", b""]
    assert found.status == "a_new_status"
    assert [item.name for item in listed.items] == ["portal"]
    assert (runs.items[0].outcome, runs.items[0].saved_version) == ("a_new_outcome", 1)
    assert revoked.status == "revoked"


def test_an_id_that_is_none_reaches_no_url() -> None:
    script = Script()
    sessions = make_client(script).sessions

    for call in (sessions.get, sessions.history, sessions.reset, sessions.revoke):
        with pytest.raises(ValueError, match="UUID"):
            call("../jobs")

    assert script.requests == []


def test_a_revocation_is_repeated_after_a_lost_answer() -> None:
    script = Script(httpx2.ReadTimeout("lost"), ok(_session(status="revoked")))

    assert make_client(script).sessions.revoke(SESSION).status == "revoked"
    assert len(script.requests) == 2


def test_a_reset_is_not_repeated_after_a_lost_answer() -> None:
    script = Script(httpx2.ReadTimeout("lost"))

    with pytest.raises(TransportError) as raised:
        make_client(script).sessions.reset(SESSION)

    assert raised.value.outcome_unknown
    assert len(script.requests) == 1


def test_a_creation_is_repeated_only_if_it_never_left() -> None:
    sent = Script(httpx2.ConnectError("refused"), ok(_session(), 201))
    make_client(sent).sessions.create("portal", workflows=["a"], origins=[ORIGIN])
    assert len(sent.requests) == 2

    lost = Script(httpx2.ReadTimeout("lost"))
    with pytest.raises(TransportError):
        make_client(lost).sessions.create("portal", workflows=["a"], origins=[ORIGIN])
    assert len(lost.requests) == 1


def test_a_server_without_sessions_is_not_asked_again() -> None:
    script = Script(failure(503, "SESSIONS_DISABLED"))

    with pytest.raises(ServerError) as raised:
        make_client(script).jobs.create(
            "portal_export",
            "1.0.0",
            input={},
            execution={"session": {"mode": "persistent", "session_id": SESSION}},
        )

    assert raised.value.code == "SESSIONS_DISABLED"
    assert len(script.requests) == 1


def test_a_job_names_its_session_and_reads_it_back() -> None:
    script = Script(ok(accepted(), 202), ok(job(session_id=SESSION)))
    client = make_client(script)

    client.jobs.create(
        "portal_export",
        "1.0.0",
        input={},
        execution={"session": {"mode": "persistent", "session_id": SESSION}},
    )
    read = client.jobs.get(JOB_ID)

    assert sent_body(script.requests[0])["execution"] == {
        "session": {"mode": "persistent", "session_id": SESSION}
    }
    assert str(read.session_id) == SESSION
    # An older server does not send it.
    assert Job.model_validate(job()).session_id is None


def test_a_name_that_is_taken_is_a_conflict() -> None:
    script = Script(failure(409, "SESSION_NAME_TAKEN"))

    with pytest.raises(ConflictError) as raised:
        make_client(script).sessions.create("portal", workflows=["a"], origins=[ORIGIN])

    assert raised.value.code == "SESSION_NAME_TAKEN"


def test_the_example_reuses_the_session_of_a_taken_name() -> None:
    example = runpy.run_path(str(EXAMPLE))
    other = _session(id=str(JOB_ID), name="other")
    script = Script(
        failure(409, "SESSION_NAME_TAKEN"),
        ok({"items": [other], "limit": 100, "offset": 0}),
        ok({"items": [_session()], "limit": 100, "offset": 1}),
    )

    found = example["open_session"](
        make_client(script), "portal", "portal_export", ORIGIN
    )

    assert str(found.id) == SESSION
    assert dict(script.requests[2].url.params) == {"limit": "100", "offset": "1"}


def test_the_example_waits_for_the_new_state_before_it_names_the_version(
    capsys: pytest.CaptureFixture[str],
) -> None:
    example = runpy.run_path(str(EXAMPLE))
    held = _session(status="in_use", current_job_id=str(JOB_ID))
    script = Script(
        ok(_session(), 201),
        ok(accepted(), 202),
        ok(job("SUCCEEDED", session_id=SESSION)),
        ok(held),
        ok(_session(state_version=1)),
    )
    arguments = Namespace(
        session="portal",
        workflow="portal_export",
        version="1.0.0",
        url=ORIGIN,
        origin=ORIGIN,
        timeout=5,
    )

    assert example["run"](make_client(script), arguments) == 0

    assert capsys.readouterr().out.splitlines()[-1] == "Saved state version: 1"
