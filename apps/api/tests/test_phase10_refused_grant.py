# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 10: a run that was granted but cannot be given its session never started.

Through the real worker socket. This API has no session keys, so it refuses.
"""

from datetime import UTC, datetime, timedelta

from browserfleet_api.db.models import BrowserSession, Job, SessionLease
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    FEATURES,
    WORKER_AUTH,
    Seed,
    _dispatch,
    _register,
    api_client,
    migrated_engine,
    seed,
)
from test_phase5_leases import _accept, _answer, _attempts, _job, _send


def test_a_grant_that_cannot_give_the_session_puts_the_job_back(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session:
        job = session.get_one(Job, seed.job_id)
        browser_session = BrowserSession(
            tenant_id=job.tenant_id,
            name="login",
            browser="chromium",
            session_mode="persistent",
            expires_at=datetime.now(UTC) + timedelta(days=30),
            allowed_workflows=["demo_extraction"],
            allowed_origins=["https://example.com"],
        )
        session.add(browser_session)
        session.flush()
        job.session_id = browser_session.id
        job.execution_config = {"session": {"mode": "persistent"}}
        session.commit()

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(
            websocket,
            seed.worker_id,
            features=[*FEATURES, "session.state", "job.context"],
        )
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution, answer = _accept(websocket, seed, dispatch)
        assert answer["granted"] is False
        assert answer["lease_expires_at"] is None and "session" not in answer
        # Saved before the answer was sent.
        job = _job(migrated_engine, seed.job_id)
        assert (job.status, job.current_lease_id, job.started_at) == (
            "QUEUED",
            None,
            None,
        )
        assert job.assigned_worker_id is None and job.dispatch_failures == 0
        [attempt] = _attempts(migrated_engine, seed.job_id)
        assert (attempt.status, attempt.error_code) == (
            "REJECTED",
            "DISPATCH_REJECTED",
        )
        # A worker that hands it back as well changes nothing.
        _send(
            websocket,
            seed,
            "job.rejected",
            {
                **{k: execution[k] for k in ("job_id", "dispatch_id", "lease_id")},
                "reason": "no grant",
            },
        )
        _answer(websocket, "job.report.ack")

    assert _job(migrated_engine, seed.job_id).status == "QUEUED"
    with Session(migrated_engine) as session:
        lease = session.scalars(select(SessionLease)).one()
        assert (lease.status, lease.outcome) == ("released", "run_failed")
        row = session.scalars(select(BrowserSession)).one()
        assert row.restore_failed_at is None
