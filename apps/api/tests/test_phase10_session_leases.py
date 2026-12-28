# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""Phase 10: one lease per session, what ends it, and what a success leaves behind."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import (
    BrowserSession,
    Job,
    JobAttempt,
    SessionLease,
    SessionSnapshot,
)
from browserfleet_api.jobs.service import record_job_completed
from browserfleet_api.sessions import leases
from browserfleet_api.sessions.crypto import MAX_SEALED_BYTES
from browserfleet_api.sessions.keys import KeyringFile, unknown_key_ids
from browserfleet_api.sessions.leases import LeaseOutcome
from browserfleet_api.workers.protocol import SessionStateReport
from database_support import migrated_engine  # noqa: F401  (fixture)
from retention_support import Factory, Run, factory, make_run  # noqa: F401  (fixture)
from sqlalchemy import select

CHECKSUM = "sha256:" + "0a" * 32


def saved(**changed: Any) -> SessionStateReport:
    values: dict[str, Any] = {
        "saved": True,
        "version": 1,
        "size_bytes": 100,
        "checksum": CHECKSUM,
    }
    return SessionStateReport(**{**values, **changed})


def running(factory: Factory, **session_values: Any) -> tuple[Run, UUID]:
    """A granted run that holds the lease of a new session, with a pending upload."""
    run = make_run(factory)
    with factory.begin() as session:
        browser_session = BrowserSession(
            tenant_id=run.tenant_id,
            name=f"s-{uuid4().hex}",
            browser="chromium",
            session_mode="persistent",
            expires_at=datetime.now(UTC) + timedelta(days=30),
            **session_values,
        )
        session.add(browser_session)
        session.flush()
        job = session.get_one(Job, run.job_id)
        job.session_id = browser_session.id
        job.status = "RUNNING"
        job.assigned_worker_id = run.worker_id
        job.current_lease_id = run.lease_id
        session.get_one(JobAttempt, run.attempt_id).status = "RUNNING"
        locked = leases.lock_session(session, run.tenant_id, browser_session.id)
        assert locked is not None
        assert leases.take_lease(
            session,
            browser_session=locked,
            job_id=run.job_id,
            worker_id=run.worker_id,
            attempt_id=run.attempt_id,
            expires_at=datetime.now(UTC) + timedelta(minutes=1),
        )
        session.add(
            SessionSnapshot(
                tenant_id=run.tenant_id,
                session_id=browser_session.id,
                generation=1,
                version=1,
                object_key=f"sessions/{uuid4()}",
                key_id="k1",
                wrapped_key=b"wrapped",
                attempt_id=run.attempt_id,
            )
        )
        return run, browser_session.id


def state_of(factory: Factory) -> tuple[SessionLease, SessionSnapshot]:
    with factory() as session:
        return (
            session.scalars(select(SessionLease)).one(),
            session.scalars(select(SessionSnapshot)).one(),
        )


def settle(factory: Factory, run: Run, report: SessionStateReport | None) -> bool:
    with factory.begin() as session:
        return leases.settle_completed_run(
            session,
            tenant_id=run.tenant_id,
            job_id=run.job_id,
            attempt_id=run.attempt_id,
            report=report,
        )


def test_a_session_has_one_lease_at_a_time(factory: Factory) -> None:
    run, session_id = running(factory)
    with factory.begin() as session:
        locked = leases.lock_session(session, run.tenant_id, session_id)
        assert locked is not None
        second = leases.take_lease(
            session,
            browser_session=locked,
            job_id=run.job_id,
            worker_id=run.worker_id,
            attempt_id=uuid4(),
            expires_at=datetime.now(UTC),
        )
        assert second is None
        busy = select(Job.id).where(
            leases.active_lease_exists(Job.tenant_id, Job.session_id)
        )
        assert session.scalars(busy).all() == [run.job_id]
        # Another tenant does not find it.
        assert leases.lock_session(session, uuid4(), session_id) is None
        assert leases.active_lease(session, uuid4(), session_id) is None


@pytest.mark.parametrize(
    ("outcome", "status"),
    [(LeaseOutcome.RUN_FAILED, "released"), (LeaseOutcome.LOST, "expired")],
)
def test_ending_a_lease_discards_the_upload(
    factory: Factory, outcome: LeaseOutcome, status: str
) -> None:
    run, session_id = running(factory)
    ids: dict[str, Any] = {
        "tenant_id": run.tenant_id,
        "job_id": run.job_id,
        "attempt_id": run.attempt_id,
        "outcome": outcome,
    }
    with factory.begin() as session:
        assert leases.end_lease(session, **ids)
    lease, snapshot = state_of(factory)
    assert (lease.status, lease.outcome) == (status, outcome.value)
    assert lease.released_at is not None
    assert (snapshot.status, snapshot.wrapped_key) == ("discarded", None)
    with factory.begin() as session:  # a repeat changes nothing
        assert not leases.end_lease(session, **ids)
        assert session.get_one(BrowserSession, session_id).last_used_at is not None


def test_an_upload_holds_the_lease_until_it_is_checked(factory: Factory) -> None:
    run, _ = running(factory)
    assert settle(factory, run, saved())
    lease, snapshot = state_of(factory)
    assert (lease.status, lease.outcome) == ("active", None)
    assert (snapshot.status, snapshot.size_bytes, snapshot.checksum) == (
        "declared",
        100,
        CHECKSUM,
    )
    with factory() as session:
        found = leases.declared_snapshot_of_job(session, run.tenant_id, run.job_id)
        assert found is not None and found.id == snapshot.id
        assert leases.find_overdue_saves(session) == []
    with factory.begin() as session:
        session.get_one(SessionLease, lease.id).expires_at = datetime.now(UTC)
    with factory() as session:
        assert [item.id for item in leases.find_overdue_saves(session)] == [lease.id]


@pytest.mark.parametrize(
    ("report", "outcome", "reason"),
    [
        (None, "not_sent", None),
        (SessionStateReport(saved=False, reason="timeout"), "not_sent", "timeout"),
        (saved(version=2), "refused", None),
        (saved(size_bytes=MAX_SEALED_BYTES + 1), "refused", None),
    ],
)
def test_a_success_without_a_usable_state_ends_the_lease(
    factory: Factory,
    report: SessionStateReport | None,
    outcome: str,
    reason: str | None,
) -> None:
    run, _ = running(factory)
    assert not settle(factory, run, report)
    lease, snapshot = state_of(factory)
    assert (lease.status, lease.outcome, lease.not_saved_reason) == (
        "released",
        outcome,
        reason,
    )
    assert snapshot.status == "discarded"


@pytest.mark.parametrize(
    "changed",
    [
        {"generation": 2},
        {"status": "revoked"},
        {"expires_at": datetime(2020, 1, 1, tzinfo=UTC)},
    ],
    ids=["reset", "revoked", "lifetime-over"],
)
def test_a_state_from_before_a_reset_is_not_taken(
    factory: Factory, changed: dict[str, Any]
) -> None:
    run, session_id = running(factory)
    with factory.begin() as session:
        browser_session = session.get_one(BrowserSession, session_id)
        for name, value in changed.items():
            setattr(browser_session, name, value)
    assert not settle(factory, run, saved())
    assert state_of(factory)[0].outcome == "superseded"


def test_job_completed_settles_the_session(factory: Factory) -> None:
    run, _ = running(factory)
    now = datetime.now(UTC)
    with factory.begin() as session:
        record_job_completed(
            session,
            tenant_id=run.tenant_id,
            worker_id=run.worker_id,
            job_id=run.job_id,
            dispatch_id=run.dispatch_id,
            lease_id=run.lease_id,
            execution_id=uuid4(),
            started_at=now,
            finished_at=now,
            result={},
            duration_ms=1,
            session_state=saved(),
        )
    assert state_of(factory)[1].status == "declared"


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({}, None),
        ({"status": "revoked"}, "revoked"),
        ({"status": "expired"}, "expired"),
        ({"expires_at": timedelta()}, "expired"),
        ({"idle_timeout_seconds": 3600, "created_at": timedelta(hours=2)}, "expired"),
        (
            {
                "idle_timeout_seconds": 3600,
                "created_at": timedelta(hours=2),
                "last_used_at": timedelta(minutes=1),
            },
            None,
        ),
        ({"restore_failed_at": timedelta()}, "restore_failed"),
        # What is over is said to be over, whatever else is wrong with it.
        ({"restore_failed_at": timedelta(), "status": "revoked"}, "revoked"),
        ({"restore_failed_at": timedelta(), "expires_at": timedelta()}, "expired"),
    ],
)
def test_when_a_session_may_no_longer_be_used(
    values: dict[str, Any], reason: str | None
) -> None:
    now = datetime.now(UTC)
    row: dict[str, Any] = {
        "status": "available",
        "created_at": timedelta(),
        "idle_timeout_seconds": 604800,
        **values,
    }
    for name, value in row.items():
        if isinstance(value, timedelta):
            row[name] = now - value
    assert leases.unusable_reason(BrowserSession(**row), now) == reason


def test_a_key_that_is_named_and_missing_is_found(factory: Factory) -> None:
    running(factory)
    with factory() as session:
        assert unknown_key_ids(session, KeyringFile("k1", {"k1": bytes(32)})) == []
        assert unknown_key_ids(session, KeyringFile("k2", {"k2": bytes(32)})) == ["k1"]
