# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 12: the jobs a worker holds, ``GET /api/v1/jobs?active_worker_id=``.

The list follows the rule behind the worker's ``active_jobs``, so each state is
compared with that count, read from the workers API.
"""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from browserfleet_api.db.models import (
    ApiInstance,
    ApiKey,
    Job,
    JobAttempt,
    Tenant,
    Worker,
)
from browserfleet_api.jobs.service import (
    cancel_job,
    record_job_accepted,
    record_job_completed,
    record_job_failed,
    retry_failed_job,
)
from browserfleet_api.scheduler.dispatch import Outcome
from browserfleet_api.scheduler.loss import LossPass
from browserfleet_api.scheduler.promotion import promote_due_retries
from fastapi.testclient import TestClient
from scheduling_support import (
    assign,
    credential_of,
    full_capabilities,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
)
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker
from test_phase5_scheduler import (  # noqa: F401  (fixtures)
    AUTH,
    _api_key,
    client,
    factory,
    migrated_engine,
)

Factory = sessionmaker[Session]


def _listed(client: TestClient, worker_id: UUID | str, **params: Any) -> list[UUID]:
    """The ids in the order given, so that a job listed twice shows."""
    response = client.get(
        "/api/v1/jobs",
        params={"active_worker_id": str(worker_id), **params},
        headers=AUTH,
    )
    assert response.status_code == 200, response.text
    return [UUID(item["id"]) for item in response.json()["items"]]


def _count(client: TestClient, worker_id: UUID) -> int:
    response = client.get(f"/api/v1/workers/{worker_id}", headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()["active_jobs"]


def _place(factory: Factory, job_id: UUID, worker_id: UUID) -> None:
    assert assign(factory, job_id, worker_id) is Outcome.PLACED


def _current_run(session: Session, job_id: UUID) -> dict[str, Any]:
    """What a worker names in its reports about the job's latest attempt."""
    attempt = session.scalars(
        select(JobAttempt)
        .where(JobAttempt.job_id == job_id)
        .order_by(JobAttempt.attempt_number.desc())
        .limit(1)
    ).one()
    return {
        "tenant_id": attempt.tenant_id,
        "worker_id": attempt.worker_id,
        "job_id": job_id,
        "dispatch_id": attempt.dispatch_id,
        "lease_id": attempt.lease_id,
        "execution_id": attempt.execution_id or uuid4(),
    }


def _start(factory: Factory, job_id: UUID, worker_id: UUID) -> None:
    _place(factory, job_id, worker_id)
    with factory.begin() as session:
        assert record_job_accepted(
            session,
            **_current_run(session, job_id),
            credential_id=credential_of(session, worker_id),
        ).granted


def _fail(factory: Factory, job_id: UUID) -> None:
    now = datetime.now(UTC)
    with factory.begin() as session:
        record_job_failed(
            session,
            **_current_run(session, job_id),
            started_at=now,
            finished_at=now,
            error_code="EXECUTION_ERROR",
            error_message="it broke",
        )


def _set_lease(factory: Factory, job_id: UUID, expires_at: Any) -> None:
    with factory.begin() as session:
        session.execute(
            update(JobAttempt)
            .where(JobAttempt.job_id == job_id)
            .values(lease_expires_at=expires_at)
        )


def _state(factory: Factory, job_id: UUID) -> tuple[str, str, UUID | None]:
    """The job's status, its latest attempt's, and the worker the job row names."""
    with factory() as session:
        job = session.get_one(Job, job_id)
        status = session.scalars(
            select(JobAttempt.status)
            .where(JobAttempt.job_id == job_id)
            .order_by(JobAttempt.attempt_number.desc())
            .limit(1)
        ).one()
        return job.status, status, job.assigned_worker_id


def _fleet(
    factory: Factory, *, jobs: int, workers: int = 2, retry_safe: bool = False
) -> tuple[list[UUID], list[UUID]]:
    """Workers with room for every job, and queued jobs a minute apart, oldest first."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        _api_key(session, tenant)
        _, workflow = make_workflow(session, tenant)
        workflow.retry_safe = retry_safe
        worker_rows = [
            make_worker(session, tenant, max_concurrency=20) for _ in range(workers)
        ]
        job_rows = [make_job(session, tenant, workflow) for _ in range(jobs)]
        first = datetime.now(UTC) - timedelta(hours=1)
        for index, job in enumerate(job_rows):
            job.created_at = first + timedelta(minutes=index)
        return [row.id for row in worker_rows], [row.id for row in job_rows]


def test_lists_the_jobs_the_active_count_counts(
    factory: Factory, client: TestClient
) -> None:
    [worker, other], [dispatched, elsewhere, running, _queued] = _fleet(factory, jobs=4)
    _place(factory, dispatched, worker)
    _start(factory, elsewhere, other)
    _start(factory, running, worker)

    assert _listed(client, worker) == [dispatched, running]
    assert _count(client, worker) == 2
    assert _listed(client, other) == [elsewhere]
    assert _count(client, other) == 1


def test_only_a_live_unfinished_run_is_listed(
    factory: Factory, client: TestClient
) -> None:
    [worker], jobs = _fleet(factory, jobs=7, workers=1, retry_safe=True)
    cancelling, expired, no_lease, finished, failed, waiting, requeued = jobs
    with factory.begin() as session:
        session.execute(update(Job).where(Job.id == waiting).values(max_attempts=3))
    for job_id in jobs:
        _start(factory, job_id, worker)
    assert _listed(client, worker) == jobs
    assert _count(client, worker) == 7

    with factory.begin() as session:
        job = session.get_one(Job, cancelling)
        cancel_job(
            session,
            tenant_id=job.tenant_id,
            job_id=cancelling,
            expected_version=job.version,
        )
    _set_lease(factory, expired, func.now() - timedelta(seconds=1))
    _set_lease(factory, no_lease, None)
    now = datetime.now(UTC)
    with factory.begin() as session:
        record_job_completed(
            session,
            **_current_run(session, finished),
            started_at=now,
            finished_at=now,
            result={},
            duration_ms=1,
        )
    for job_id in (failed, waiting, requeued):
        _fail(factory, job_id)
    with factory.begin() as session:
        job = session.get_one(Job, requeued)
        retry_failed_job(
            session,
            tenant_id=job.tenant_id,
            job_id=requeued,
            expected_version=job.version,
            confirm_unknown_outcome=True,
        )

    # The job row still names the worker in every state but one: the column alone
    # would list jobs the worker no longer holds.
    assert [_state(factory, job_id) for job_id in jobs] == [
        ("CANCEL_REQUESTED", "RUNNING", worker),
        ("RUNNING", "RUNNING", worker),
        ("RUNNING", "RUNNING", worker),
        ("SUCCEEDED", "SUCCEEDED", worker),
        ("FAILED", "FAILED", worker),
        ("RETRY_PENDING", "FAILED", None),
        ("QUEUED", "FAILED", worker),
    ]
    assert _listed(client, worker) == [cancelling]
    assert _count(client, worker) == 1


def test_a_job_lost_on_one_worker_is_listed_for_the_one_that_has_it_now(
    factory: Factory, client: TestClient
) -> None:
    [lost_on, now_on], [job_id] = _fleet(factory, jobs=1, retry_safe=True)
    with factory.begin() as session:
        session.execute(update(Job).values(max_attempts=3))
        session.add(
            ApiInstance(
                instance_id=uuid4(),
                alive_since=func.now() - timedelta(minutes=2),
                last_seen_at=func.now(),
            )
        )
    _start(factory, job_id, lost_on)
    assert _listed(client, lost_on) == [job_id]

    _set_lease(factory, job_id, func.now() - timedelta(seconds=1))
    assert LossPass()(factory) == 1
    assert _state(factory, job_id) == ("RETRY_PENDING", "LOST", None)
    with factory.begin() as session:
        session.execute(update(Job).values(available_at=func.now()))
    assert promote_due_retries(factory) == 1
    _start(factory, job_id, now_on)

    assert (_listed(client, lost_on), _count(client, lost_on)) == ([], 0)
    assert (_listed(client, now_on), _count(client, now_on)) == ([job_id], 1)


def test_another_tenants_worker_looks_like_an_unknown_one(
    factory: Factory, client: TestClient
) -> None:
    [worker], [own_job] = _fleet(factory, jobs=1, workers=1)
    _start(factory, own_job, worker)
    with factory.begin() as session:
        stranger = make_tenant(session)
        _, workflow = make_workflow(session, stranger)
        theirs = make_worker(session, stranger).id
        their_job = make_job(session, stranger, workflow).id
    _start(factory, their_job, theirs)

    assert _listed(client, theirs) == []
    assert _listed(client, uuid4()) == []
    assert _listed(client, worker) == [own_job]


def test_a_malformed_worker_id_is_refused(factory: Factory, client: TestClient) -> None:
    _fleet(factory, jobs=1, workers=1)

    response = client.get(
        "/api/v1/jobs", params={"active_worker_id": "not-a-uuid"}, headers=AUTH
    )

    assert response.status_code == 422, response.text
    assert "not-a-uuid" not in response.text


def test_the_filter_combines_with_the_others_and_with_paging(
    factory: Factory, client: TestClient
) -> None:
    [worker, other], jobs = _fleet(factory, jobs=5)
    first, elsewhere, second, third, _queued = jobs
    with factory.begin() as session:
        tenant = session.scalars(select(Tenant)).one()
        family, workflow = make_workflow(session, tenant, name="second_workflow")
        family_id = family.id
        second_job = make_job(session, tenant, workflow)
        second_job.created_at = datetime.now(UTC)
        fourth = second_job.id
        # A worker is only given jobs of workflows it offers.
        offered = [("demo_extraction", "1.0.0"), ("second_workflow", "1.0.0")]
        session.execute(
            update(Worker).values(capabilities=full_capabilities(offered))
        )
    _start(factory, first, worker)
    _start(factory, elsewhere, other)
    _place(factory, second, worker)
    _start(factory, third, worker)
    _start(factory, fourth, worker)

    assert _listed(client, worker) == [first, second, third, fourth]
    assert _listed(client, worker, status="RUNNING") == [first, third, fourth]
    assert _listed(client, worker, status="QUEUED") == []
    assert _listed(client, worker, workflow_id=str(family_id)) == [fourth]
    assert _listed(client, worker, limit=2) == [first, second]
    assert _listed(client, worker, limit=2, offset=1) == [second, third]


def _key(factory: Factory, key: str, scopes: list[str]) -> dict[str, str]:
    with factory.begin() as session:
        session.add(
            ApiKey(
                tenant_id=session.scalars(select(Tenant.id)).one(),
                name=key,
                key_prefix=key[:16],
                secret_hash=hashlib.sha256(key.encode()).hexdigest(),
                scopes=scopes,
            )
        )
    return {"Authorization": f"Bearer {key}"}


def test_job_read_is_enough_and_is_needed(factory: Factory, client: TestClient) -> None:
    [worker, other], [held, elsewhere] = _fleet(factory, jobs=2)
    _start(factory, held, worker)
    _start(factory, elsewhere, other)
    reader = _key(factory, "bf_jobs_only_key_0001", ["job:read"])
    outsider = _key(factory, "bf_workers_only_0002", ["worker:read"])
    path = f"/api/v1/jobs?active_worker_id={worker}"

    allowed = client.get(path, headers=reader)
    refused = client.get(path, headers=outsider)

    assert allowed.status_code == 200, allowed.text
    assert [item["id"] for item in allowed.json()["items"]] == [str(held)]
    assert refused.status_code == 403, refused.text
