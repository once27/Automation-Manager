"""Helpers for tests that need a job placed on a worker (the route is gone, ADR-0008).

``run_dispatch_pass`` is the scheduler's own pass. ``assign`` places one job through
the same selection and the same locked placement as the pass does, without touching
the other queued jobs, for tests that follow one job through its life.
"""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from browserfleet_api.db.models import (
    Job,
    Tenant,
    Worker,
    WorkerCredential,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.scheduler.dispatch import (
    Outcome,
    _load_candidates,  # pyright: ignore[reportPrivateUsage]
    _load_workers,  # pyright: ignore[reportPrivateUsage]
    _needs_of,  # pyright: ignore[reportPrivateUsage]
    attempt_placement,
    run_dispatch_pass,
)
from browserfleet_api.scheduler.eligibility import JobNeeds, match_workers
from browserfleet_api.workers.provisioning import add_credential
from database_support import migrated_engine
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

API_ROOT = Path(__file__).parents[1]
ALEMBIC_INI = API_ROOT / "alembic.ini"

FEATURES = ["job.lease", "job.report.ack"]

__all__ = [
    "FEATURES",
    "assign",
    "credential_of",
    "full_capabilities",
    "make_job",
    "make_tenant",
    "make_worker",
    "make_workflow",
    "migrated_engine",
    "run_dispatch_pass",
]


def full_capabilities(
    workflows: list[tuple[str, str]] | None = None, **extra: Any
) -> dict[str, Any]:
    """What a real worker reports: everything the scheduler reads."""
    return {
        "browsers": ["chromium"],
        "execution_modes": ["headless", "headed"],
        "session_modes": ["ephemeral", "persistent"],
        "workflow_tags": [],
        "features": FEATURES,
        "workflows": [
            {"name": name, "version": version}
            for name, version in (workflows or [("demo_extraction", "1.0.0")])
        ],
        **extra,
    }


def credential_of(session: Session, worker_id: UUID) -> UUID:
    """The credential the worker connects with, made if it has none.

    A run is granted only to a connection whose credential works.
    """
    found = session.scalar(
        select(WorkerCredential.id).where(
            WorkerCredential.worker_id == worker_id,
            WorkerCredential.revoked_at.is_(None),
            WorkerCredential.expires_at.is_(None),
        )
    )
    if found is None:
        found = add_credential(session, session.get_one(Worker, worker_id))[0].id
    return found


def make_tenant(session: Session, *, status: str = "active") -> Tenant:
    tenant = Tenant(name="Tenant", slug=f"tenant-{uuid4().hex}", status=status)
    session.add(tenant)
    session.flush()
    return tenant


def make_worker(
    session: Session,
    tenant: Tenant,
    *,
    name: str | None = None,
    status: str = "ONLINE",
    connected: bool = True,
    lease_valid: bool = True,
    max_concurrency: int = 2,
    capabilities: dict[str, Any] | None = None,
    memory_mb: int | None = 4096,
    platform: str = "linux",
    environment: str = "docker",
    last_assigned_at: datetime | None = None,
) -> Worker:
    now = datetime.now(UTC)
    resources: dict[str, Any] = {"cpu_cores": 2}
    if memory_mb is not None:
        resources["memory_mb"] = memory_mb
    worker = Worker(
        tenant_id=tenant.id,
        name=name or f"worker-{uuid4().hex[:8]}",
        platform=platform,
        environment=environment,
        status=status,
        max_concurrency=max_concurrency,
        capabilities=(
            full_capabilities() if capabilities is None else capabilities
        ),
        resource_capacity=resources,
        connection_id=uuid4() if connected else None,
        last_heartbeat_at=now,
        lease_expires_at=now + timedelta(hours=1 if lease_valid else -1),
        last_assigned_at=last_assigned_at,
    )
    session.add(worker)
    session.flush()
    return worker


def make_workflow(
    session: Session,
    tenant: Tenant,
    *,
    name: str = "demo_extraction",
    version: str = "1.0.0",
    family: WorkflowFamily | None = None,
) -> tuple[WorkflowFamily, Workflow]:
    if family is None:
        family = WorkflowFamily(tenant_id=tenant.id, name=name)
        session.add(family)
        session.flush()
    workflow = Workflow(
        tenant_id=tenant.id,
        workflow_family_id=family.id,
        name=family.name,
        version=version,
        package_ref="registry.example/demo:1.0.0",
        entrypoint="run",
        checksum="sha256:demo",
    )
    session.add(workflow)
    session.flush()
    return family, workflow


def make_job(
    session: Session,
    tenant: Tenant,
    workflow: Workflow,
    *,
    requirements: dict[str, Any] | None = None,
    execution_config: dict[str, Any] | None = None,
    input_payload: dict[str, Any] | None = None,
    priority: int = 0,
    available_at: datetime | None = None,
    artifact_policy: dict[str, Any] | None = None,
) -> Job:
    job = Job(
        tenant_id=tenant.id,
        workflow_id=workflow.id,
        workflow_version=workflow.version,
        requirements=requirements or {},
        execution_config=execution_config or {},
        input_payload=input_payload or {"url": "https://example.com"},
        artifact_policy=artifact_policy or {},
        priority=priority,
        available_at=available_at,
    )
    session.add(job)
    session.flush()
    return job


def assign(
    session_factory: sessionmaker[Session],
    job_id: UUID,
    worker_id: UUID | None = None,
    *,
    skip_backoff: bool = True,
) -> Outcome:
    """Place one job, on the given worker or the best eligible one.

    A requeued job waits out a delay before it is claimed (``available_at``). Tests
    that follow one job through several attempts do not want to wait, so by default
    the delay is cleared first; ``test_job_in_backoff_is_not_claimed`` covers it.
    """
    if skip_backoff:
        with session_factory.begin() as session:
            session.execute(
                update(Job).where(Job.id == job_id).values(available_at=None)
            )
    with session_factory() as session:
        candidate = next(
            (c for c in _load_candidates(session) if c.job_id == job_id), None
        )
        assert candidate is not None, "the job is not a queued, schedulable candidate"
        needs = _needs_of(candidate)
        assert isinstance(needs, JobNeeds), needs
        if worker_id is None:
            match = match_workers(needs, _load_workers(session).get(candidate.tenant_id, []))
            assert match.ranked, match.reason
            worker_id = match.ranked[0].id
    return attempt_placement(session_factory, candidate, needs, worker_id)
