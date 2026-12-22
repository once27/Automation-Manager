"""A tenant with runs whose screenshots are recorded, for the clean-up tests."""

import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from artifact_support import PNG, Bucket, put
from browserfleet_api.artifacts.keys import artifact_object_key, screenshot_artifact_id
from browserfleet_api.artifacts.storage import ArtifactStore, StoredObject
from browserfleet_api.db.models import Artifact, JobAttempt, Tenant
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.workers.service import WorkerPrincipal, record_uploaded_screenshot
from scheduling_support import make_job, make_tenant, make_worker, make_workflow
from sqlalchemy import Engine, func, select, update
from sqlalchemy.orm import Session, sessionmaker

LIFETIME = timedelta(minutes=5)
Factory = sessionmaker[Session]


@pytest.fixture
def factory(migrated_engine: Engine) -> Iterator[Factory]:
    yield create_session_factory(migrated_engine)


@dataclass(frozen=True, slots=True)
class Run:
    """One attempt, with what its worker would name in a report."""

    tenant_id: UUID
    worker_id: UUID
    job_id: UUID
    attempt_id: UUID
    dispatch_id: UUID
    lease_id: UUID

    @property
    def artifact_id(self) -> UUID:
        return screenshot_artifact_id(self.attempt_id)

    @property
    def key(self) -> str:
        return artifact_object_key(
            tenant_id=self.tenant_id,
            job_id=self.job_id,
            attempt_id=self.attempt_id,
            artifact_id=self.artifact_id,
        )

    def upload(self, store: ArtifactStore, data: bytes = PNG) -> str:
        link = store.upload_url(self.key, expires=LIFETIME)
        assert put(link, data) == 200
        return link

    def record(self, factory: Factory, store: ArtifactStore) -> None:
        record_uploaded_screenshot(
            factory,
            WorkerPrincipal(
                tenant_id=self.tenant_id,
                worker_id=self.worker_id,
                credential_id=uuid4(),
            ),
            store,
            job_id=self.job_id,
            dispatch_id=self.dispatch_id,
            lease_id=self.lease_id,
            artifact_ids=[self.artifact_id],
        )


class RecordingStore(ArtifactStore):
    """Storage that holds whatever is asked for, for tests of the database side."""

    def __init__(self) -> None:
        super().__init__(
            endpoint="http://storage.test:9000",
            worker_endpoint="http://storage.test:9000",
            access_key="access",
            secret_key="secret-key",
            bucket="artifacts",
        )

    def inspect(self, key: str) -> StoredObject | None:
        return StoredObject(4, "sha256:test", self.bucket)


def make_run(factory: Factory, tenant_id: UUID | None = None) -> Run:
    with factory.begin() as session:
        tenant = (
            make_tenant(session)
            if tenant_id is None
            else session.get_one(Tenant, tenant_id)
        )
        worker = make_worker(session, tenant)
        _, workflow = make_workflow(session, tenant, name=f"demo-{uuid4().hex}")
        job = make_job(session, tenant, workflow)
        attempt = JobAttempt(
            tenant_id=tenant.id,
            job_id=job.id,
            attempt_number=1,
            worker_id=worker.id,
            status="SUCCEEDED",
            dispatch_id=uuid4(),
            lease_id=uuid4(),
        )
        session.add(attempt)
        session.flush()
        return Run(
            tenant_id=tenant.id,
            worker_id=worker.id,
            job_id=job.id,
            attempt_id=attempt.id,
            dispatch_id=attempt.dispatch_id,
            lease_id=attempt.lease_id,
        )


def recorded_run(
    factory: Factory, bucket: Bucket, tenant_id: UUID | None = None
) -> Run:
    """A run whose screenshot is in storage and in the database."""
    run = make_run(factory, tenant_id)
    store = bucket.store()
    run.upload(store)
    run.record(factory, store)
    assert artifact_ids(factory) >= {run.artifact_id}
    return run


def set_policy(factory: Factory, tenant_id: UUID, days: int | None) -> None:
    with factory.begin() as session:
        session.get_one(Tenant, tenant_id).artifact_retention_days = days


def expire(factory: Factory, run: Run, ago: timedelta = timedelta(hours=1)) -> None:
    """Let the run's artifact have expired that long ago."""
    with factory.begin() as session:
        session.execute(
            update(Artifact)
            .where(Artifact.tenant_id == run.tenant_id, Artifact.id == run.artifact_id)
            .values(retention_until=func.now() - ago)
        )


def artifact_ids(factory: Factory) -> set[UUID]:
    with factory() as session:
        return set(session.scalars(select(Artifact.id)))


def kept_for(factory: Factory, run: Run) -> timedelta | None:
    """How long after it was recorded the run's artifact expires."""
    with factory() as session:
        artifact = session.get_one(Artifact, run.artifact_id)
        if artifact.retention_until is None:
            return None
        return artifact.retention_until - artifact.created_at


def wait_until(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 15
    while not condition():
        assert time.monotonic() < deadline, f"waited too long for {what}"
        time.sleep(0.02)
