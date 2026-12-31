# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 12: how long a job's last run took and why it failed, in list and detail."""

from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import ApiInstance, Job, JobAttempt
from browserfleet_api.jobs.last_run import read_last_runs
from browserfleet_api.jobs.service import (
    cancel_job,
    expire_dispatch,
    record_job_completed,
    record_job_failed,
    record_job_rejected,
    record_job_started,
    retry_failed_job,
)
from browserfleet_api.scheduler.deadline import time_out_overdue_jobs
from browserfleet_api.scheduler.loss import LossPass
from fastapi.testclient import TestClient
from scheduling_support import make_job, make_tenant, make_worker, make_workflow
from sqlalchemy import Engine, event, func, select, update
from sqlalchemy.orm import Session, sessionmaker
from test_phase5_scheduler import (  # noqa: F401  (fixtures)
    AUTH,
    client,
    factory,
    migrated_engine,
)
from test_phase12_worker_jobs import _current_run, _fleet, _place, _set_lease, _start

Factory = sessionmaker[Session]

# The worker's clock: far from the database's, so that a mix would show.
WORKER_START = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
FIELDS = ("last_run_duration_ms", "run_started_at", "last_error_code")
NOTHING = (None, None, None)


def _shown(client: TestClient, job_id: UUID) -> tuple[Any, Any, Any]:
    """The three fields, which the list and the detail must agree on."""
    listed = client.get("/api/v1/jobs", headers=AUTH)
    detail = client.get(f"/api/v1/jobs/{job_id}", headers=AUTH)
    assert listed.status_code == 200, listed.text
    assert detail.status_code == 200, detail.text
    [item] = [item for item in listed.json()["items"] if item["id"] == str(job_id)]
    values = tuple(item[name] for name in FIELDS)
    assert values == tuple(detail.json()[name] for name in FIELDS)
    return values[0], values[1], values[2]


def _job(factory: Factory, job_id: UUID) -> Job:
    with factory() as session:
        return session.get_one(Job, job_id)


def _begin(factory: Factory, job_id: UUID, worker_id: UUID) -> None:
    """A granted run whose worker has said when it began, on its own clock."""
    _start(factory, job_id, worker_id)
    with factory.begin() as session:
        assert record_job_started(
            session, **_current_run(session, job_id), started_at=WORKER_START
        )


def _succeed(factory: Factory, job_id: UUID, took: timedelta) -> None:
    with factory.begin() as session:
        record_job_completed(
            session,
            **_current_run(session, job_id),
            started_at=WORKER_START,
            finished_at=WORKER_START + took,
            result={},
            duration_ms=1,
        )


def _fail(
    factory: Factory, job_id: UUID, took: timedelta, code: str = "WORKFLOW_ERROR"
) -> None:
    with factory.begin() as session:
        record_job_failed(
            session,
            **_current_run(session, job_id),
            started_at=WORKER_START,
            finished_at=WORKER_START + took,
            error_code=code,
            error_message="it broke",
        )


def _retry(factory: Factory, job_id: UUID) -> None:
    with factory.begin() as session:
        job = session.get_one(Job, job_id)
        retry_failed_job(
            session,
            tenant_id=job.tenant_id,
            job_id=job_id,
            expected_version=job.version,
            confirm_unknown_outcome=True,
        )


def _cancel(factory: Factory, job_id: UUID) -> None:
    with factory.begin() as session:
        job = session.get_one(Job, job_id)
        cancel_job(
            session,
            tenant_id=job.tenant_id,
            job_id=job_id,
            expected_version=job.version,
        )


def _reject(factory: Factory, job_id: UUID) -> None:
    with factory.begin() as session:
        run = _current_run(session, job_id)
        del run["execution_id"]
        assert record_job_rejected(session, **run, reason="busy")


def _expire(factory: Factory, job_id: UUID) -> None:
    """The latest dispatch reached its worker, which never accepted it."""
    _set_lease(factory, job_id, func.now() - timedelta(seconds=1))
    with factory.begin() as session:
        attempt = session.scalars(
            select(JobAttempt).where(
                JobAttempt.job_id == job_id, JobAttempt.status == "DISPATCHED"
            )
        ).one()
        attempt.delivered_at = datetime.now(UTC)
        session.flush()
        assert expire_dispatch(
            session,
            tenant_id=attempt.tenant_id,
            job_id=job_id,
            attempt_id=attempt.id,
        )


def _pass_deadline(factory: Factory, job_id: UUID) -> None:
    with factory.begin() as session:
        session.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(deadline_at=func.now() - timedelta(seconds=1))
        )
    assert time_out_overdue_jobs(factory) == 1
    assert _job(factory, job_id).status == "TIMED_OUT"


def test_job_list_gives_the_time_of_the_last_run(
    factory: Factory, client: TestClient
) -> None:
    [worker], [job_id] = _fleet(factory, jobs=1, workers=1)
    assert _shown(client, job_id) == NOTHING
    _begin(factory, job_id, worker)

    granted_at = _job(factory, job_id).started_at
    assert granted_at is not None
    duration, started_at, code = _shown(client, job_id)
    assert (duration, code) == (None, None)
    # The database's clock, not the worker's, and written in UTC.
    assert started_at.endswith("Z")
    assert datetime.fromisoformat(started_at) == granted_at

    _succeed(factory, job_id, timedelta(seconds=41, milliseconds=500))
    assert _shown(client, job_id) == (41_500, None, None)


def test_a_failed_run_gives_its_duration_and_code(
    factory: Factory, client: TestClient
) -> None:
    [worker], [failed, timed_out] = _fleet(factory, jobs=2, workers=1)
    _begin(factory, failed, worker)
    _begin(factory, timed_out, worker)
    _fail(factory, failed, timedelta(seconds=3))
    _fail(factory, timed_out, timedelta(seconds=300), "JOB_TIMEOUT")

    assert _job(factory, timed_out).status == "TIMED_OUT"
    assert _shown(client, failed) == (3_000, None, "WORKFLOW_ERROR")
    assert _shown(client, timed_out) == (300_000, None, "JOB_TIMEOUT")


def test_a_lost_run_has_no_duration_until_its_worker_reports(
    factory: Factory, client: TestClient
) -> None:
    [worker], [job_id] = _fleet(factory, jobs=1, workers=1)
    with factory.begin() as session:
        session.add(
            ApiInstance(
                instance_id=uuid4(),
                alive_since=func.now() - timedelta(minutes=2),
                last_seen_at=func.now(),
            )
        )
    _begin(factory, job_id, worker)
    _set_lease(factory, job_id, func.now() - timedelta(seconds=1))
    assert LossPass()(factory) == 1

    with factory() as session:
        attempt = session.scalars(select(JobAttempt)).one()
        # Both times are there, from two clocks.
        assert (attempt.status, attempt.started_at) == ("LOST", WORKER_START)
        assert attempt.finished_at is not None
    assert _shown(client, job_id) == (None, None, "WORKER_LOST")

    # A late success stays on the attempt: the job is still FAILED, with no code.
    _succeed(factory, job_id, timedelta(seconds=7))
    assert _job(factory, job_id).status == "FAILED"
    assert _shown(client, job_id) == (7_000, None, None)


@pytest.mark.parametrize("hand_back", [_reject, _expire])
def test_a_dispatch_handed_back_is_not_the_last_run(
    factory: Factory, client: TestClient, hand_back: Any
) -> None:
    [worker], [job_id] = _fleet(factory, jobs=1, workers=1)
    _begin(factory, job_id, worker)
    _fail(factory, job_id, timedelta(seconds=3))
    _retry(factory, job_id)
    _place(factory, job_id, worker)
    hand_back(factory, job_id)
    assert _shown(client, job_id) == NOTHING

    _cancel(factory, job_id)

    assert _job(factory, job_id).status == "CANCELLED"
    assert _shown(client, job_id) == (3_000, None, None)


def test_a_job_that_no_worker_accepted_has_a_code_and_no_duration(
    factory: Factory, client: TestClient
) -> None:
    [worker], [job_id] = _fleet(factory, jobs=1, workers=1)
    with factory.begin() as session:
        session.execute(update(Job).values(dispatch_failures=4))
    _place(factory, job_id, worker)
    _expire(factory, job_id)

    assert _job(factory, job_id).status == "FAILED"
    assert _shown(client, job_id) == (None, None, "DISPATCH_EXHAUSTED")


def test_a_manual_retry_hides_the_old_run_until_the_new_one_ends(
    factory: Factory, client: TestClient
) -> None:
    [worker], [job_id] = _fleet(factory, jobs=1, workers=1)
    _begin(factory, job_id, worker)
    first_start = _job(factory, job_id).started_at
    assert first_start is not None
    _fail(factory, job_id, timedelta(seconds=3))

    response = client.post(
        f"/api/v1/jobs/{job_id}/retry?confirm_unknown_outcome=true",
        headers={**AUTH, "If-Match": f'"{_job(factory, job_id).version}"'},
    )
    assert response.status_code == 202, response.text
    assert tuple(response.json()[name] for name in FIELDS) == NOTHING
    # The job row keeps the old run's start.
    assert _job(factory, job_id).started_at == first_start
    assert _shown(client, job_id) == NOTHING

    _begin(factory, job_id, worker)
    duration, started_at, code = _shown(client, job_id)
    assert (duration, code) == (None, None)
    assert datetime.fromisoformat(started_at) > first_start

    _succeed(factory, job_id, timedelta(seconds=5))
    assert _shown(client, job_id) == (5_000, None, None)


def test_a_deadline_passed_while_waiting_does_not_take_the_old_runs_code(
    factory: Factory, client: TestClient
) -> None:
    [worker], [job_id] = _fleet(factory, jobs=1, workers=1)
    _begin(factory, job_id, worker)
    _fail(factory, job_id, timedelta(seconds=3))
    _retry(factory, job_id)
    _pass_deadline(factory, job_id)

    # The last run is still the old one, and its time is still true.
    assert _shown(client, job_id) == (3_000, None, None)


def test_a_dispatch_ended_by_the_deadline_gives_that_code(
    factory: Factory, client: TestClient
) -> None:
    [worker], [job_id] = _fleet(factory, jobs=1, workers=1)
    _place(factory, job_id, worker)
    _pass_deadline(factory, job_id)

    assert _shown(client, job_id) == (None, None, "DEADLINE_PASSED")


def test_a_finish_before_the_start_gives_no_duration(
    factory: Factory, client: TestClient
) -> None:
    [worker], [backwards, instant] = _fleet(factory, jobs=2, workers=1)
    _begin(factory, backwards, worker)
    _begin(factory, instant, worker)
    _succeed(factory, backwards, timedelta(milliseconds=-1))
    _succeed(factory, instant, timedelta())

    assert _shown(client, backwards) == NOTHING
    assert _shown(client, instant) == (0, None, None)


@pytest.mark.parametrize("stored", ["CANCELLED", "CANCELED"])
def test_a_job_cancelled_before_it_began_gives_nothing(
    factory: Factory, client: TestClient, stored: str
) -> None:
    [worker], [job_id] = _fleet(factory, jobs=1, workers=1)
    _place(factory, job_id, worker)
    _cancel(factory, job_id)
    _reject(factory, job_id)
    assert _job(factory, job_id).status == "CANCELLED"
    with factory.begin() as session:
        session.execute(update(Job).values(status=stored))

    assert _shown(client, job_id) == NOTHING


def test_cancelling_a_waiting_retry_answers_with_the_run_it_had(
    factory: Factory, client: TestClient
) -> None:
    [worker], [job_id] = _fleet(factory, jobs=1, workers=1, retry_safe=True)
    with factory.begin() as session:
        session.execute(update(Job).values(max_attempts=3))
    _begin(factory, job_id, worker)
    _fail(factory, job_id, timedelta(seconds=3))
    waiting = _job(factory, job_id)
    assert waiting.status == "RETRY_PENDING"
    assert _shown(client, job_id) == NOTHING

    response = client.post(
        f"/api/v1/jobs/{job_id}/cancel",
        headers={**AUTH, "If-Match": f'"{waiting.version}"'},
    )

    assert response.status_code == 202, response.text
    assert response.json()["status"] == "CANCELLED"
    assert tuple(response.json()[name] for name in FIELDS) == (3_000, None, None)


def test_another_tenants_runs_are_never_read(
    factory: Factory, client: TestClient
) -> None:
    [worker], [own] = _fleet(factory, jobs=1, workers=1)
    with factory.begin() as session:
        stranger = make_tenant(session)
        _, workflow = make_workflow(session, stranger)
        their_worker = make_worker(session, stranger).id
        theirs = make_job(session, stranger, workflow).id
    for job_id, worker_id, seconds in ((own, worker, 3), (theirs, their_worker, 9)):
        _begin(factory, job_id, worker_id)
        _fail(factory, job_id, timedelta(seconds=seconds))

    listed = client.get("/api/v1/jobs", headers=AUTH).json()["items"]
    assert [item["id"] for item in listed] == [str(own)]
    assert _shown(client, own) == (3_000, None, "WORKFLOW_ERROR")
    assert client.get(f"/api/v1/jobs/{theirs}", headers=AUTH).status_code == 404
    # Also when a caller hands over a job that is not the tenant's.
    with factory() as session:
        jobs = [session.get_one(Job, own), session.get_one(Job, theirs)]
        found = read_last_runs(session, tenant_id=jobs[0].tenant_id, jobs=jobs)
    assert list(found) == [own]


@contextmanager
def _statements(engine: Engine) -> Generator[list[str]]:
    """What the engine is sent, without the look-up of the key."""
    sent: list[str] = []

    def note(*args: Any) -> None:
        if "api_keys" not in args[2]:
            sent.append(args[2])

    event.listen(engine, "before_cursor_execute", note)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", note)


def test_a_page_costs_the_same_queries_however_many_rows_it_has(
    factory: Factory, client: TestClient, migrated_engine: Engine
) -> None:
    [worker], jobs = _fleet(factory, jobs=8, workers=1)
    *ended, _queued = jobs
    for job_id in ended:
        _begin(factory, job_id, worker)
        _fail(factory, job_id, timedelta(seconds=3))

    def page(**params: Any) -> tuple[int, list[str]]:
        with _statements(migrated_engine) as sent:
            response = client.get("/api/v1/jobs", params=params, headers=AUTH)
        assert response.status_code == 200, response.text
        return len(response.json()["items"]), sent

    one_row, for_one = page(limit=1)
    all_rows, for_all = page()
    waiting_rows, for_waiting = page(status="QUEUED")

    assert (one_row, all_rows, waiting_rows) == (1, 8, 1)
    assert len(for_all) == len(for_one)
    assert len([sql for sql in for_all if "job_attempts" in sql]) == 1
    # Nothing has ended on that page, so the runs are not asked for.
    assert not [sql for sql in for_waiting if "job_attempts" in sql]
