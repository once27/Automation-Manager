# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""``report.load_rows`` and the limit check on attempts that really ended in each way.

Each attempt is driven through the real service functions (placement, grant, report,
loss, expiry), so the test fails if the report stops seeing the event that closes an
attempt. Needs PostgreSQL (``BROWSERFLEET_TEST_DATABASE_URL``).
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import ApiInstance, Job, JobAttempt, Worker
from browserfleet_api.jobs import service
from browserfleet_api.scheduler.promotion import promote_due_retries
from checks import AttemptRow, check_limits
from report import load_rows
from scheduling_support import (
    assign,
    credential_of,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    migrated_engine,  # noqa: F401  (fixture)
)
from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session, sessionmaker


class World:
    def __init__(self, engine: Engine, *, retry_safe: bool = False) -> None:
        self.engine = engine
        self.factory = sessionmaker(engine, expire_on_commit=False)
        with self.factory.begin() as session:
            tenant = make_tenant(session)
            worker = make_worker(session, tenant, max_concurrency=1)
            _, workflow = make_workflow(session, tenant)
            workflow.retry_safe = retry_safe
            job = make_job(session, tenant, workflow)
            job.max_attempts = 3
            session.add(
                ApiInstance(
                    instance_id=uuid4(),
                    alive_since=func.now() - timedelta(seconds=300),
                    last_seen_at=func.now(),
                )
            )
        self.tenant_id, self.worker_id, self.job_id = tenant.id, worker.id, job.id

    def place(self) -> JobAttempt:
        assign(self.factory, self.job_id, self.worker_id)
        return self.attempt()

    def attempt(self) -> JobAttempt:
        with self.factory() as session:
            return session.scalars(
                select(JobAttempt)
                .where(JobAttempt.job_id == self.job_id)
                .order_by(JobAttempt.attempt_number.desc())
            ).first() or pytest.fail("no attempt")

    def ids(self, attempt: JobAttempt) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "worker_id": self.worker_id,
            "job_id": self.job_id,
            "dispatch_id": attempt.dispatch_id,
            "lease_id": attempt.lease_id,
        }

    def grant(self, attempt: JobAttempt) -> UUID:
        execution = uuid4()
        with self.factory.begin() as session:
            decision = service.record_job_accepted(
                session,
                **self.ids(attempt),
                credential_id=credential_of(session, self.worker_id),
                execution_id=execution,
            )
            assert decision.granted
            service.record_job_started(
                session, **self.ids(attempt), execution_id=execution,
                started_at=datetime.now(UTC),
            )  # fmt: skip
        return execution

    def fail(self, attempt: JobAttempt, execution: UUID) -> None:
        with self.factory.begin() as session:
            service.record_job_failed(
                session, **self.ids(attempt), execution_id=execution,
                started_at=datetime.now(UTC), finished_at=datetime.now(UTC),
                error_code="EXECUTION_ERROR", error_message="boom",
            )  # fmt: skip

    def expire_lease(self, attempt: JobAttempt) -> None:
        with self.factory.begin() as session:
            session.execute(
                update(JobAttempt)
                .where(JobAttempt.id == attempt.id)
                .values(lease_expires_at=func.now() - timedelta(seconds=5))
            )

    def rows(self) -> list[AttemptRow]:
        rows = load_rows(self.engine)[1]
        return sorted(rows, key=lambda r: r.held_from)


def complete(w: World) -> None:
    a = w.place()
    execution = w.grant(a)
    with w.factory.begin() as session:
        service.record_job_completed(
            session, **w.ids(a), execution_id=execution,
            started_at=datetime.now(UTC), finished_at=datetime.now(UTC),
            result={}, duration_ms=1,
        )  # fmt: skip


def fail(w: World) -> None:
    a = w.place()
    w.fail(a, w.grant(a))


def cancel(w: World) -> None:
    a = w.place()
    execution = w.grant(a)
    with w.factory.begin() as session:
        job = session.get_one(Job, w.job_id)
        service.cancel_job(
            session,
            tenant_id=w.tenant_id,
            job_id=w.job_id,
            expected_version=job.version,
        )
    with w.factory.begin() as session:
        service.record_job_cancelled(
            session, **w.ids(a), execution_id=execution,
            finished_at=datetime.now(UTC), workflow_started=True,
        )  # fmt: skip


def reject(w: World) -> None:
    a = w.place()
    with w.factory.begin() as session:
        service.record_job_rejected(session, **w.ids(a), reason="BUSY")


def expire(w: World) -> None:
    a = w.place()
    w.expire_lease(a)
    with w.factory.begin() as session:
        assert service.expire_dispatch(
            session, tenant_id=w.tenant_id, job_id=w.job_id, attempt_id=a.id
        )


def lose(w: World) -> None:
    a = w.place()
    w.grant(a)
    w.expire_lease(a)
    with w.factory.begin() as session:
        assert service.record_run_lost(
            session, tenant_id=w.tenant_id, job_id=w.job_id, attempt_id=a.id
        )


@pytest.mark.parametrize(
    "scenario", [complete, fail, cancel, reject, expire, lose], ids=lambda f: f.__name__
)
def test_every_ending_closes_the_slot(
    migrated_engine: Engine,
    scenario: Callable[[World], None],
) -> None:
    world = World(migrated_engine)
    scenario(world)
    (row,) = world.rows()
    assert row.held_until is not None and row.held_until >= row.held_from
    assert row.pool_id is None


def test_a_retried_attempt_is_closed_by_the_retry_event(
    migrated_engine: Engine,
) -> None:
    world = World(migrated_engine, retry_safe=True)
    first = world.place()
    world.fail(first, world.grant(first))
    with world.factory.begin() as session:
        session.execute(
            update(Job).where(Job.id == world.job_id).values(available_at=func.now())
        )
    assert promote_due_retries(world.factory) == 1
    second = world.place()
    rows = world.rows()
    assert len(rows) == 2 and second.attempt_number == 2
    assert rows[0].held_until is not None  # closed only by job.retry_scheduled
    assert rows[0].held_until <= rows[1].held_from
    with Session(migrated_engine) as session:
        now = session.scalar(select(func.now()))
        limit = session.scalar(select(Worker.max_concurrency))
    assert now is not None and limit == 1
    result = check_limits(
        rows,
        tenant_limits={world.tenant_id: 1},
        pool_limits={},
        worker_limits={world.worker_id: 1},
        now=now,
    )
    assert result.passed, result.detail


def test_load_rows_reads_nothing_from_an_empty_database(
    migrated_engine: Engine,
) -> None:
    jobs, attempts, times, *_ = load_rows(migrated_engine)
    assert not jobs and not attempts and not times
