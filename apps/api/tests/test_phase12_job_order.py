# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 12: the order of the jobs list, ``GET /api/v1/jobs?order=``.

The expected order is always worked out from the seeded rows, never from another
answer of the API: an ignored parameter would give two equal, wrong answers.
"""

from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from uuid import UUID

import pytest
from browserfleet_api.db.models import Job, Workflow
from browserfleet_api.scheduler.dispatch import Outcome
from fastapi.testclient import TestClient
from scheduling_support import (
    assign,
    full_capabilities,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
)
from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker
from test_phase5_scheduler import (  # noqa: F401  (fixtures)
    AUTH,
    _api_key,
    client,
    factory,
    migrated_engine,
)

Factory = sessionmaker[Session]

START = datetime(2026, 1, 1, tzinfo=UTC)
# Five jobs share one creation time; the others are a minute apart.
MINUTES = [0, 1, 2, 3, 3, 3, 3, 3, 4, 5, 6, 7]


class Seeded(NamedTuple):
    """Job ids oldest first, by creation time and then id."""

    jobs: list[UUID]
    second_family: UUID
    workers: list[UUID]


def _seed(factory: Factory) -> Seeded:
    """Twelve queued jobs, every third one of a second workflow family."""
    offered = [("demo_extraction", "1.0.0"), ("second_workflow", "1.0.0")]
    with factory.begin() as session:
        tenant = make_tenant(session)
        _api_key(session, tenant)
        _, first = make_workflow(session, tenant)
        family, second = make_workflow(session, tenant, name="second_workflow")
        workers = [
            make_worker(
                session,
                tenant,
                max_concurrency=20,
                capabilities=full_capabilities(offered),
            )
            for _ in range(2)
        ]
        rows: list[Job] = []
        # Inserted newest first, so the insertion order is not the default order.
        for index, minute in reversed(list(enumerate(MINUTES))):
            job = make_job(session, tenant, second if index % 3 == 0 else first)
            job.created_at = START + timedelta(minutes=minute)
            rows.append(job)
        rows.sort(key=lambda job: (job.created_at, job.id))
        return Seeded([job.id for job in rows], family.id, [w.id for w in workers])


def _listed(client: TestClient, **params: Any) -> list[UUID]:
    response = client.get("/api/v1/jobs", params=params, headers=AUTH)
    assert response.status_code == 200, response.text
    return [UUID(item["id"]) for item in response.json()["items"]]


def _family_of(session: Session, job_id: UUID) -> UUID:
    workflow_id = session.get_one(Job, job_id).workflow_id
    return session.get_one(Workflow, workflow_id).workflow_family_id


def _set_status(factory: Factory, job_ids: list[UUID], status: str) -> None:
    with factory.begin() as session:
        session.execute(update(Job).where(Job.id.in_(job_ids)).values(status=status))


def test_the_default_is_oldest_first(factory: Factory, client: TestClient) -> None:
    jobs = _seed(factory).jobs

    assert _listed(client) == jobs
    assert _listed(client, order="oldest") == jobs


def test_newest_is_the_exact_reverse(factory: Factory, client: TestClient) -> None:
    jobs = _seed(factory).jobs

    assert _listed(client, order="newest") == jobs[::-1]


# Newest first, the five jobs created together are the fifth to the ninth. Pages of
# 5, 6 and 7 end after the first, second and third of them; pages of 1 after each.
@pytest.mark.parametrize("limit", [1, 5, 6, 7])
def test_newest_pages_join_without_a_gap_or_a_repeat(
    factory: Factory, client: TestClient, limit: int
) -> None:
    jobs = _seed(factory).jobs

    pages = [
        _listed(client, order="newest", limit=limit, offset=offset)
        for offset in range(0, len(jobs), limit)
    ]

    assert [job for page in pages for job in page] == jobs[::-1]
    assert _listed(client, order="newest", limit=limit, offset=len(jobs)) == []


def test_newest_with_the_status_filter(factory: Factory, client: TestClient) -> None:
    jobs = _seed(factory).jobs
    failed, cancelled, canceled = jobs[::4], jobs[1::4], jobs[2::4]
    _set_status(factory, failed, "FAILED")
    _set_status(factory, cancelled, "CANCELLED")
    _set_status(factory, canceled, "CANCELED")

    assert _listed(client, order="newest", status="FAILED") == failed[::-1]
    # Both stored spellings, in one order.
    either = [job for job in jobs if job in cancelled or job in canceled]
    assert _listed(client, order="newest", status="CANCELLED") == either[::-1]


def test_newest_with_the_workflow_filter(factory: Factory, client: TestClient) -> None:
    seeded = _seed(factory)
    with factory() as session:
        theirs = [
            job
            for job in seeded.jobs
            if _family_of(session, job) == seeded.second_family
        ]
    assert len(theirs) == 4

    params = {"order": "newest", "workflow_id": str(seeded.second_family)}
    assert _listed(client, **params) == theirs[::-1]
    assert _listed(client, **params, limit=2, offset=1) == theirs[::-1][1:3]


def test_newest_with_the_active_worker_filter_and_all_filters_together(
    factory: Factory, client: TestClient
) -> None:
    seeded = _seed(factory)
    worker, other = seeded.workers
    held, elsewhere = seeded.jobs[:9], seeded.jobs[9:11]
    for job_id in held:
        assert assign(factory, job_id, worker) is Outcome.PLACED
    for job_id in elsewhere:
        assert assign(factory, job_id, other) is Outcome.PLACED

    params = {"order": "newest", "active_worker_id": str(worker)}
    assert _listed(client, **params) == held[::-1]
    assert _listed(client, **params, limit=3, offset=2) == held[::-1][2:5]

    with factory() as session:
        both = [job for job in held if _family_of(session, job) == seeded.second_family]
    assert len(both) >= 3
    running = both[:-1]
    _set_status(factory, [*running, *elsewhere], "RUNNING")
    params |= {"workflow_id": str(seeded.second_family), "status": "RUNNING"}
    assert _listed(client, **params) == running[::-1]


def test_another_tenants_jobs_are_not_listed(
    factory: Factory, client: TestClient
) -> None:
    jobs = _seed(factory).jobs
    with factory.begin() as session:
        stranger = make_tenant(session)
        _, workflow = make_workflow(session, stranger)
        for minutes in (-10, 3, 1000):
            job = make_job(session, stranger, workflow)
            job.created_at = START + timedelta(minutes=minutes)

    for order in ("newest", "oldest"):
        listed = _listed(client, order=order)
        assert len(listed) == len(jobs)
        assert set(listed) == set(jobs)


@pytest.mark.parametrize("value", ["NEWEST", "desc", "", "zq-sentinel-7731"])
def test_another_value_is_refused(
    factory: Factory, client: TestClient, value: str
) -> None:
    _seed(factory)

    response = client.get("/api/v1/jobs", params={"order": value}, headers=AUTH)

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "zq-sentinel-7731" not in response.text
