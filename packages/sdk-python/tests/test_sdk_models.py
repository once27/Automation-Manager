"""What a newer server may add must not break an older client (T10)."""

from datetime import UTC, datetime

from browserfleet import Job, JobStatus
from sdk_support import JOB_ID, Script, job, make_client, ok


def test_an_unknown_state_reason_and_field_are_kept_or_ignored() -> None:
    body = job(
        "PAUSED",
        scheduling_reason="A_NEW_REASON",
        a_new_field={"anything": 1},
    )

    parsed = make_client(Script(ok(body))).jobs.get(JOB_ID)

    assert parsed.status == "PAUSED"
    assert parsed.scheduling_reason == "A_NEW_REASON"
    assert not hasattr(parsed, "a_new_field")


def test_a_job_has_a_deadline_or_none() -> None:
    assert Job.model_validate(job()).deadline_at is None
    dated = Job.model_validate(job(deadline_at="2030-01-02T03:04:05Z"))
    assert dated.deadline_at == datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_a_job_has_a_priority_zero_from_an_older_server() -> None:
    assert Job.model_validate(job()).priority == 0
    assert Job.model_validate(job(priority=-7)).priority == -7


def test_a_job_has_its_secret_names_none_from_an_older_server() -> None:
    assert Job.model_validate(job()).secrets == {}
    refs = {"password": "invoice-portal"}
    assert Job.model_validate(job(secrets=refs)).secrets == refs


def test_a_job_has_its_last_run_or_none_from_an_older_server() -> None:
    older = Job.model_validate(job("FAILED"))
    assert older.last_run_duration_ms is None
    assert older.run_started_at is None
    assert older.last_error_code is None

    ended = Job.model_validate(
        job("FAILED", last_run_duration_ms=3000, last_error_code="A_NEW_CODE")
    )
    assert (ended.last_run_duration_ms, ended.last_error_code) == (3000, "A_NEW_CODE")
    running = Job.model_validate(job("RUNNING", run_started_at="2030-01-02T03:04:05Z"))
    assert running.run_started_at == datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_the_known_states_compare_with_the_wire_strings() -> None:
    parsed = make_client(Script(ok(job("SUCCEEDED", result={"title": "x"})))).jobs.get(
        JOB_ID
    )
    assert parsed.status == JobStatus.SUCCEEDED
    assert parsed.result == {"title": "x"}
    assert parsed.input == {"url": "https://example.com"}
    assert parsed.links.self.endswith(str(JOB_ID))
    assert sorted(JobStatus) == sorted(
        [
            "QUEUED",
            "DISPATCHED",
            "RUNNING",
            "CANCEL_REQUESTED",
            "RETRY_PENDING",
            "SUCCEEDED",
            "FAILED",
            "CANCELLED",
            "TIMED_OUT",
        ]
    )


def test_a_withheld_result_is_not_taken_for_none() -> None:
    withheld = Job.model_validate(
        job("SUCCEEDED", result_withheld=True, result_access="restricted")
    )
    assert (withheld.result, withheld.result_withheld) == (None, True)
    assert withheld.result_access == "restricted"
    older = Job.model_validate(job("SUCCEEDED"))  # a server that does not say
    assert (older.result_withheld, older.result_access) == (False, None)


def test_pages_of_jobs_events_and_attempts() -> None:
    event: dict[str, object] = {
        "id": "44444444-4444-4444-8444-444444444444",
        "event_type": "job.something_new",
        "source": "api",
        "attempt_id": None,
        "payload": {},
        "created_at": "2026-12-16T10:00:00Z",
    }
    attempt = {
        "id": "55555555-5555-4555-8555-555555555555",
        "attempt_number": 1,
        "worker_id": None,
        "status": "SOMETHING_NEW",
        "started_at": None,
        "finished_at": None,
        "error_code": None,
        "error_message": None,
        "outcome_unknown": False,
    }
    script = Script(
        ok({"items": [job()], "limit": 2, "offset": 4}),
        ok({"items": [event], "limit": 100, "offset": 0}),
        ok(
            {
                "items": [attempt, {**attempt, "result": {"total": 3}}],
                "limit": 100,
                "offset": 0,
            }
        ),
    )
    client = make_client(script)

    jobs = client.jobs.list(
        status=JobStatus.FAILED, workflow_id=JOB_ID, limit=2, offset=4
    )
    events = client.jobs.events(JOB_ID)
    attempts = client.jobs.attempts(JOB_ID)

    assert dict(script.requests[0].url.params) == {
        "status": "FAILED",
        "workflow_id": str(JOB_ID),
        "limit": "2",
        "offset": "4",
    }
    assert dict(script.requests[1].url.params) == {}
    assert (jobs.limit, jobs.offset, [item.id for item in jobs.items]) == (
        2,
        4,
        [JOB_ID],
    )
    assert events.items[0].event_type == "job.something_new"
    assert attempts.items[0].status == "SOMETHING_NEW"
    # An older server does not send ``result``.
    assert [item.result for item in attempts.items] == [None, {"total": 3}]


def test_a_withheld_input_is_none() -> None:
    withheld = Job.model_validate(job("SUCCEEDED", input=None, input_withheld=True))
    assert (withheld.input, withheld.input_withheld) == (None, True)
    older = Job.model_validate(job("SUCCEEDED"))
    assert (older.input, older.input_withheld) == ({"url": "https://example.com"}, False)
