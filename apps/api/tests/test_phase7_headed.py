"""Phase 7: a headed job is placed only on a worker that offers headed mode."""

from uuid import UUID

import pytest
from browserfleet_api.db.models import Job
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.scheduler.eligibility import NO_COMPATIBLE_WORKER
from scheduling_support import (
    full_capabilities,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    migrated_engine,  # noqa: F401  # pyright: ignore[reportUnusedImport]
    run_dispatch_pass,
)
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

HEADED = {"mode": "headed"}


@pytest.fixture
def factory(migrated_engine: Engine) -> sessionmaker[Session]:  # noqa: F811
    return create_session_factory(migrated_engine)


def _job(factory: sessionmaker[Session], job_id: UUID) -> Job:
    with factory() as session:
        return session.get_one(Job, job_id)


def test_headed_job_is_not_placed_on_a_headless_worker(
    factory: sessionmaker[Session],
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(
            session,
            tenant,
            capabilities=full_capabilities(execution_modes=["headless"]),
        )
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(session, tenant, workflow, execution_config=HEADED).id

    assert run_dispatch_pass(factory) == 0

    job = _job(factory, job_id)
    assert job.status == "QUEUED"
    assert job.assigned_worker_id is None
    assert job.scheduling_reason == NO_COMPATIBLE_WORKER


def test_headed_job_goes_to_the_worker_that_offers_headed(
    factory: sessionmaker[Session],
) -> None:
    """The headless worker is the less loaded and listed first, and is still skipped."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(
            session,
            tenant,
            name="headless-only",
            capabilities=full_capabilities(execution_modes=["headless"]),
        )
        capable = make_worker(
            session,
            tenant,
            name="both-modes",
            environment="linux_headed",
            capabilities=full_capabilities(execution_modes=["headless", "headed"]),
        )
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(session, tenant, workflow, execution_config=HEADED).id
        capable_id = capable.id

    assert run_dispatch_pass(factory) == 1

    job = _job(factory, job_id)
    assert job.status == "DISPATCHED"
    assert job.assigned_worker_id == capable_id


def test_headless_job_may_still_run_on_a_worker_that_offers_both(
    factory: sessionmaker[Session],
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        worker = make_worker(session, tenant, environment="linux_headed")
        _, workflow = make_workflow(session, tenant)
        job_id = make_job(session, tenant, workflow).id
        worker_id = worker.id

    assert run_dispatch_pass(factory) == 1
    assert _job(factory, job_id).assigned_worker_id == worker_id
