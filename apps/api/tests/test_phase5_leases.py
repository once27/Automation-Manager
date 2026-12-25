# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 5 slice 2: leases, the grant before a run, expiry, renewal and acknowledgements.

Run against PostgreSQL, through the real WebSocket route and the real services.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from browserfleet_api.audit.log import SYSTEM
from browserfleet_api.db.models import (
    Job,
    JobAttempt,
    JobEvent,
    Tenant,
    Worker,
    WorkerCredential,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs.leases import (
    job_lease_seconds,
    renew_running_leases,
    requeue_delay,
)
from browserfleet_api.jobs.service import (
    GrantDecision,
    expire_dispatch,
    record_job_rejected,
)
from browserfleet_api.process_signals import install_stop_handlers
from browserfleet_api.scheduler import main as scheduler_main
from browserfleet_api.scheduler.dispatch import Outcome
from browserfleet_api.scheduler.expiry import expire_dispatches
from browserfleet_api.workers import service as worker_service
from browserfleet_api.workers.protocol import (
    HeartbeatPayload,
    JobAcceptedPayload,
    RegistrationPayload,
    WorkflowRef,
)
from browserfleet_api.workers.service import (
    WORKER_LEASE_DURATION_SECONDS,
    WorkerAuthenticationError,
    WorkerConnectionError,
    WorkerPrincipal,
    authenticate_worker,
    expire_worker_leases,
    mark_worker_draining,
    record_heartbeat,
    record_worker_job_accepted,
    register_worker,
    set_worker_enabled,
)
from browserfleet_api.workflow_locks import FAMILY_LOCK_NAMESPACE
from fastapi.testclient import TestClient
from scheduling_support import (
    assign,
    credential_of,
    full_capabilities,
    run_dispatch_pass,
)
from sqlalchemy import Engine, String, func, select, text, update
from sqlalchemy import cast as cast_sql
from sqlalchemy.orm import Session
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    API_ROOT,
    AUTH,
    FEATURES,
    WORKER_AUTH,
    WORKER_CREDENTIAL,
    Seed,
    _assign,
    _dispatch,
    _envelope,
    _lease,
    _lock_waiters,
    _next_dispatch,
    _register,
    _wait_until,
    api_client,
    make_schedulable,
    migrated_engine,
    seed,
)


def NOW() -> str:
    return datetime.now(UTC).isoformat()


def _job(engine: Engine, job_id: UUID) -> Job:
    with Session(engine) as session:
        return session.get_one(Job, job_id)


def _attempts(engine: Engine, job_id: UUID) -> list[JobAttempt]:
    with Session(engine) as session:
        return list(
            session.scalars(
                select(JobAttempt)
                .where(JobAttempt.job_id == job_id)
                .order_by(JobAttempt.attempt_number)
            )
        )


def _events(engine: Engine, job_id: UUID) -> list[str]:
    with Session(engine) as session:
        return list(
            session.scalars(
                select(JobEvent.event_type)
                .where(JobEvent.job_id == job_id)
                .order_by(JobEvent.created_at, JobEvent.id)
            )
        )


def _send(websocket: Any, seed: Seed, message_type: str, payload: dict[str, Any]) -> str:
    text_message = _envelope(seed.worker_id, message_type, payload)
    websocket.send_text(text_message)
    return cast(str, json.loads(text_message)["message_id"])


def _answer(websocket: Any, message_type: str) -> dict[str, Any]:
    """The next server message, which must be of this type."""
    message = websocket.receive_json()
    assert message["message_type"] == message_type, message
    return message["payload"]


def _accept(
    websocket: Any, seed: Seed, dispatch: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Send job.accepted and return the execution and the server's answer."""
    execution = {**_lease(dispatch), "execution_id": str(uuid4())}
    _send(websocket, seed, "job.accepted", execution)
    return execution, _answer(websocket, "job.lease.renew")


def _expire_lease(engine: Engine, job_id: UUID, *, seconds: int = 5) -> None:
    with Session(engine) as session:
        for attempt in session.scalars(
            select(JobAttempt).where(JobAttempt.job_id == job_id)
        ):
            attempt.lease_expires_at = datetime.now(UTC) - timedelta(seconds=seconds)
        session.commit()


def _delivered(
    api_client: TestClient, websocket: Any, engine: Engine, job_id: UUID
) -> dict[str, Any]:
    """Dispatch the job, and wait until the delivery is recorded.

    The consumer stamps ``delivered_at`` after the send, so the frame can arrive
    first. Only a stamped dispatch counts against the job when it expires: a test
    that expires one and reads the count must not run ahead of the stamp.
    """
    dispatch = _dispatch(api_client, websocket, job_id)
    dispatch_id = UUID(dispatch["dispatch_id"])
    _wait_until(
        engine,
        lambda session: (
            session.scalars(
                select(JobAttempt).where(JobAttempt.dispatch_id == dispatch_id)
            )
            .one()
            .delivered_at
            is not None
        ),
    )
    return dispatch


# ---------------------------------------------------------------- the lease itself


def test_dispatch_stores_the_lease_the_worker_is_told_about(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)

    # The consumer stamps the delivery after the send, so it may come a moment later.
    _wait_until(
        migrated_engine,
        lambda session: (
            session.scalars(select(JobAttempt)).one().delivered_at is not None
        ),
    )
    [attempt] = _attempts(migrated_engine, seed.job_id)
    sent = datetime.fromisoformat(dispatch["lease_expires_at"])
    assert attempt.lease_expires_at == sent
    assert attempt.status == "DISPATCHED"
    remaining = (sent - datetime.now(UTC)).total_seconds()
    assert 50 < remaining <= 60


def test_dispatch_to_a_worker_with_no_socket_is_not_a_delivery(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    make_schedulable(migrated_engine, seed.worker_id)

    _assign(api_client, seed.job_id)

    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert attempt.lease_expires_at is not None
    assert attempt.delivered_at is None


def test_lease_length_is_configurable_and_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BROWSERFLEET_JOB_LEASE_SECONDS", raising=False)
    assert job_lease_seconds() == 60
    monkeypatch.setenv("BROWSERFLEET_JOB_LEASE_SECONDS", "45")
    assert job_lease_seconds() == 45
    for bad in ("0", "29", "3601", "soon", "-5"):
        monkeypatch.setenv("BROWSERFLEET_JOB_LEASE_SECONDS", bad)
        with pytest.raises(ValueError, match="BROWSERFLEET_JOB_LEASE_SECONDS"):
            job_lease_seconds()


def test_a_configured_lease_is_used_by_dispatch(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BROWSERFLEET_JOB_LEASE_SECONDS", "300")
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)

    remaining = (
        datetime.fromisoformat(dispatch["lease_expires_at"]) - datetime.now(UTC)
    ).total_seconds()
    assert 290 < remaining <= 300


def test_requeue_delay_doubles_from_two_seconds_up_to_a_minute() -> None:
    delays = [requeue_delay(n).total_seconds() for n in range(1, 9)]
    assert delays == [2, 4, 8, 16, 32, 60, 60, 60]
    assert requeue_delay(0).total_seconds() == 2
    assert requeue_delay(10**6).total_seconds() == 60


# ------------------------------------------------------------------------- the grant


def test_accept_grants_the_run_and_makes_the_job_running(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution, answer = _accept(websocket, seed, dispatch)

        assert answer["granted"] is True
        assert answer["lease_id"] == dispatch["lease_id"]
        assert answer["dispatch_id"] == dispatch["dispatch_id"]
        granted_until = datetime.fromisoformat(answer["lease_expires_at"])
        assert granted_until > datetime.now(UTC) + timedelta(seconds=50)

        job = _job(migrated_engine, seed.job_id)
        [attempt] = _attempts(migrated_engine, seed.job_id)
        assert job.status == "RUNNING"
        assert job.started_at is not None
        assert attempt.status == "RUNNING"
        assert str(attempt.execution_id) == execution["execution_id"]
        assert attempt.lease_expires_at == granted_until
        assert attempt.started_at is None  # only job.started says it began
        assert _events(migrated_engine, seed.job_id) == [
            "job.dispatched",
            "job.accepted",
            "job.started",
        ]


def test_a_repeated_accept_is_granted_again_without_changing_anything(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution, first = _accept(websocket, seed, dispatch)
        version = _job(migrated_engine, seed.job_id).version
        _send(websocket, seed, "job.accepted", execution)
        second = _answer(websocket, "job.lease.renew")

    assert second["granted"] is True
    assert second["lease_expires_at"] == first["lease_expires_at"]
    assert _job(migrated_engine, seed.job_id).version == version
    assert _events(migrated_engine, seed.job_id).count("job.started") == 1


def _stale_lease(engine: Engine, seed: Seed, dispatch: dict[str, Any]) -> dict[str, Any]:
    return {**dispatch, "lease_id": str(uuid4())}


def _lease_ran_out(engine: Engine, seed: Seed, dispatch: dict[str, Any]) -> dict[str, Any]:
    _expire_lease(engine, seed.job_id)
    return dispatch


def _tenant_suspended(
    engine: Engine, seed: Seed, dispatch: dict[str, Any]
) -> dict[str, Any]:
    with Session(engine) as session:
        job = session.get_one(Job, seed.job_id)
        session.get_one(Tenant, job.tenant_id).status = "suspended"
        session.commit()
    return dispatch


def _workflow_disabled(
    engine: Engine, seed: Seed, dispatch: dict[str, Any]
) -> dict[str, Any]:
    with Session(engine) as session:
        for model in (Workflow, WorkflowFamily):
            for row in session.scalars(select(model)):
                row.enabled = False
        session.commit()
    return dispatch


def _worker_disabled(
    engine: Engine, seed: Seed, dispatch: dict[str, Any]
) -> dict[str, Any]:
    with Session(engine) as session:
        session.get_one(Worker, seed.worker_id).status = "DISABLED"
        session.commit()
    return dispatch


@pytest.mark.parametrize(
    "spoil",
    [_stale_lease, _lease_ran_out, _tenant_suspended, _workflow_disabled, _worker_disabled],
)
def test_accept_on_a_stale_lease_is_refused(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    spoil: Callable[[Engine, Seed, dict[str, Any]], dict[str, Any]],
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        before = _job(migrated_engine, seed.job_id)
        offered = spoil(migrated_engine, seed, dispatch)
        _, answer = _accept(websocket, seed, offered)

    assert answer["granted"] is False
    assert answer["lease_expires_at"] is None
    after = _job(migrated_engine, seed.job_id)
    assert after.status == "DISPATCHED"
    assert after.version == before.version
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert attempt.status == "DISPATCHED"
    assert attempt.execution_id is None


def test_accept_after_the_dispatch_was_requeued_is_refused(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _expire_lease(migrated_engine, seed.job_id)
        assert expire_dispatches(create_session_factory(migrated_engine)) == 1
        _, answer = _accept(websocket, seed, dispatch)

    assert answer["granted"] is False
    assert _job(migrated_engine, seed.job_id).status == "QUEUED"


def test_accept_of_a_cancel_requested_job_cancels_it_without_a_run(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        version = _job(migrated_engine, seed.job_id).version
        cancel = api_client.post(
            f"/api/v1/jobs/{seed.job_id}/cancel",
            headers={**AUTH, "If-Match": f'"{version}"'},
        )
        assert cancel.json()["status"] == "CANCEL_REQUESTED"
        _, answer = _accept(websocket, seed, dispatch)

    assert answer["granted"] is False
    job = _job(migrated_engine, seed.job_id)
    assert job.status == "CANCELLED"
    assert job.current_lease_id is None
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert attempt.status == "CANCELLED"
    assert attempt.error_code == "CANCELLED_BEFORE_START"


def test_another_tenants_worker_cannot_be_granted_the_job(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        # Same job and lease, but the report arrives under a worker of no one's.
        with Session(migrated_engine) as session:
            job = session.get_one(Job, seed.job_id)
            session.add(
                Worker(
                    tenant_id=job.tenant_id,
                    name="other",
                    platform="linux",
                    environment="docker",
                    max_concurrency=1,
                )
            )
            session.commit()
    # Direct call as the other worker (a connection would need its credential).
    from browserfleet_api.jobs.service import record_job_accepted

    with create_session_factory(migrated_engine).begin() as session:
        other = session.scalars(select(Worker).where(Worker.name == "other")).one()
        decision = record_job_accepted(
            session,
            tenant_id=other.tenant_id,
            worker_id=other.id,
            credential_id=credential_of(session, other.id),
            job_id=seed.job_id,
            dispatch_id=UUID(dispatch["dispatch_id"]),
            lease_id=UUID(dispatch["lease_id"]),
            execution_id=uuid4(),
        )
    assert not decision.granted
    assert _job(migrated_engine, seed.job_id).status == "DISPATCHED"


# ------------------------------------------------------------ rejection after a grant


def test_rejection_after_the_grant_requeues_the_job(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """The grant reached the worker late, or not at all, and the worker gave up."""
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _accept(websocket, seed, dispatch)
        assert _job(migrated_engine, seed.job_id).status == "RUNNING"
        message_id = _send(
            websocket,
            seed,
            "job.rejected",
            {**_lease(dispatch), "reason": "no grant within 10 seconds"},
        )
        ack = _answer(websocket, "job.report.ack")

    assert ack["message_id"] == message_id
    job = _job(migrated_engine, seed.job_id)
    assert job.status == "QUEUED"
    assert job.assigned_worker_id is None and job.current_lease_id is None
    assert job.dispatch_failures == 0
    assert job.available_at is not None
    assert job.started_at is None  # the grant set it; the job never ran
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert attempt.status == "REJECTED"


def test_rejection_after_the_run_began_is_ignored(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution, _ = _accept(websocket, seed, dispatch)
        _send(websocket, seed, "job.started", {**execution, "started_at": NOW()})
        _wait_until(
            migrated_engine,
            lambda session: session.scalars(select(JobAttempt)).one().started_at
            is not None,
        )
        _send(websocket, seed, "job.rejected", {**_lease(dispatch), "reason": "late"})
        _answer(websocket, "job.report.ack")  # dealt with, and changed nothing

    assert _job(migrated_engine, seed.job_id).status == "RUNNING"


def test_rejected_dispatch_waits_before_redispatch(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    waits: list[float] = []
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        for _ in range(4):
            dispatch = _dispatch(api_client, websocket, seed.job_id)
            _send(websocket, seed, "job.rejected", {**_lease(dispatch), "reason": "full"})
            _answer(websocket, "job.report.ack")
            job = _job(migrated_engine, seed.job_id)
            [*_, last] = _attempts(migrated_engine, seed.job_id)
            assert job.available_at is not None and last.finished_at is not None
            waits.append(round((job.available_at - last.finished_at).total_seconds()))

    assert waits == [2, 4, 8, 16]
    assert _job(migrated_engine, seed.job_id).dispatch_failures == 0


def test_refusals_never_exhaust_a_job(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        for _ in range(8):
            dispatch = _dispatch(api_client, websocket, seed.job_id)
            _send(websocket, seed, "job.rejected", {**_lease(dispatch), "reason": "full"})
            _answer(websocket, "job.report.ack")

    job = _job(migrated_engine, seed.job_id)
    assert job.status == "QUEUED" and job.dispatch_failures == 0
    assert job.attempt_count == 8


def test_rejection_of_a_cancel_requested_job_cancels_it(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        version = _job(migrated_engine, seed.job_id).version
        api_client.post(
            f"/api/v1/jobs/{seed.job_id}/cancel",
            headers={**AUTH, "If-Match": f'"{version}"'},
        )
        _send(websocket, seed, "job.rejected", {**_lease(dispatch), "reason": "full"})
        _answer(websocket, "job.report.ack")

    assert _job(migrated_engine, seed.job_id).status == "CANCELLED"


def test_rejection_of_a_granted_job_with_a_cancel_request_clears_started_at(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _accept(websocket, seed, dispatch)
        version = _job(migrated_engine, seed.job_id).version
        api_client.post(
            f"/api/v1/jobs/{seed.job_id}/cancel",
            headers={**AUTH, "If-Match": f'"{version}"'},
        )
        assert _job(migrated_engine, seed.job_id).status == "CANCEL_REQUESTED"
        _send(websocket, seed, "job.rejected", {**_lease(dispatch), "reason": "no grant"})
        _answer(websocket, "job.report.ack")

    job = _job(migrated_engine, seed.job_id)
    assert job.status == "CANCELLED"
    assert job.started_at is None  # the grant set it; the job never ran


# ------------------------------------------------------------------------------ expiry


def _expire(engine: Engine) -> int:
    return expire_dispatches(create_session_factory(engine))


def test_unaccepted_dispatch_is_requeued_after_expiry(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        _delivered(api_client, websocket, migrated_engine, seed.job_id)

    assert _expire(migrated_engine) == 0  # the lease has not run out
    assert _job(migrated_engine, seed.job_id).status == "DISPATCHED"

    _expire_lease(migrated_engine, seed.job_id)
    assert _expire(migrated_engine) == 1

    job = _job(migrated_engine, seed.job_id)
    assert job.status == "QUEUED"
    assert job.assigned_worker_id is None and job.current_lease_id is None
    assert job.dispatch_failures == 1  # it had been delivered
    assert job.available_at is not None
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert attempt.status == "EXPIRED"
    assert attempt.error_code == "DISPATCH_EXPIRED"
    assert _events(migrated_engine, seed.job_id)[-1] == "job.dispatch_expired"
    assert _expire(migrated_engine) == 0  # nothing left to do


def test_a_dispatch_that_never_reached_a_socket_does_not_count(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    make_schedulable(migrated_engine, seed.worker_id)
    _assign(api_client, seed.job_id)
    _expire_lease(migrated_engine, seed.job_id)

    assert _expire(migrated_engine) == 1

    job = _job(migrated_engine, seed.job_id)
    assert job.status == "QUEUED" and job.dispatch_failures == 0


def test_expired_dispatch_can_be_dispatched_again_as_a_new_attempt(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        _dispatch(api_client, websocket, seed.job_id)
        _expire_lease(migrated_engine, seed.job_id)
        _expire(migrated_engine)
        assert _dispatch(api_client, websocket, seed.job_id)["attempt_number"] == 2


def test_a_job_lost_five_times_in_a_row_fails(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        for round_ in range(5):
            _delivered(api_client, websocket, migrated_engine, seed.job_id)
            _expire_lease(migrated_engine, seed.job_id)
            assert _expire(migrated_engine) == 1
            expected = "FAILED" if round_ == 4 else "QUEUED"
            assert _job(migrated_engine, seed.job_id).status == expected

    job = _job(migrated_engine, seed.job_id)
    assert job.dispatch_failures == 5
    assert job.finished_at is not None and job.available_at is None
    last = _attempts(migrated_engine, seed.job_id)[-1]
    assert last.error_code == "DISPATCH_EXHAUSTED"
    assert _events(migrated_engine, seed.job_id)[-2:] == [
        "job.dispatch_expired",
        "job.failed",
    ]


def test_a_grant_clears_the_count_of_lost_dispatches(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        for _ in range(3):
            _delivered(api_client, websocket, migrated_engine, seed.job_id)
            _expire_lease(migrated_engine, seed.job_id)
            _expire(migrated_engine)
        assert _job(migrated_engine, seed.job_id).dispatch_failures == 3
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _accept(websocket, seed, dispatch)

    assert _job(migrated_engine, seed.job_id).dispatch_failures == 0


def test_manual_retry_starts_the_count_again(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        for _ in range(5):
            _delivered(api_client, websocket, migrated_engine, seed.job_id)
            _expire_lease(migrated_engine, seed.job_id)
            _expire(migrated_engine)
    version = _job(migrated_engine, seed.job_id).version

    retried = api_client.post(
        f"/api/v1/jobs/{seed.job_id}/retry",
        headers={**AUTH, "If-Match": f'"{version}"'},
    )

    assert retried.status_code == 202, retried.text
    job = _job(migrated_engine, seed.job_id)
    assert job.status == "QUEUED"
    assert job.dispatch_failures == 0 and job.available_at is None


def test_expiry_leaves_a_granted_run_alone_whatever_its_lease(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution, _ = _accept(websocket, seed, dispatch)
        _expire_lease(migrated_engine, seed.job_id)

        assert _expire(migrated_engine) == 0
        assert _job(migrated_engine, seed.job_id).status == "RUNNING"

        # A late report is still taken while the lease is the job's current one.
        completed: dict[str, Any] = {
            **execution,
            "started_at": NOW(),
            "finished_at": NOW(),
            "duration_ms": 1,
            "result": {},
        }
        _send(websocket, seed, "job.completed", completed)
        _answer(websocket, "job.report.ack")

    assert _job(migrated_engine, seed.job_id).status == "SUCCEEDED"


def test_expiry_cancels_a_cancel_requested_dispatch_that_never_ran(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        _dispatch(api_client, websocket, seed.job_id)
        version = _job(migrated_engine, seed.job_id).version
        api_client.post(
            f"/api/v1/jobs/{seed.job_id}/cancel",
            headers={**AUTH, "If-Match": f'"{version}"'},
        )
    _expire_lease(migrated_engine, seed.job_id)

    assert _expire(migrated_engine) == 1

    assert _job(migrated_engine, seed.job_id).status == "CANCELLED"
    assert _attempts(migrated_engine, seed.job_id)[0].status == "CANCELLED"


def test_a_cancel_requested_granted_run_is_left_for_phase_6(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _accept(websocket, seed, dispatch)
        version = _job(migrated_engine, seed.job_id).version
        api_client.post(
            f"/api/v1/jobs/{seed.job_id}/cancel",
            headers={**AUTH, "If-Match": f'"{version}"'},
        )
        _expire_lease(migrated_engine, seed.job_id)

        assert _expire(migrated_engine) == 0

    assert _job(migrated_engine, seed.job_id).status == "CANCEL_REQUESTED"


def test_a_dispatch_made_before_leases_were_stored_is_never_expired(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        _dispatch(api_client, websocket, seed.job_id)
    with Session(migrated_engine) as session:
        session.scalars(select(JobAttempt)).one().lease_expires_at = None
        session.commit()

    assert _expire(migrated_engine) == 0
    assert _job(migrated_engine, seed.job_id).status == "DISPATCHED"


def test_a_worker_that_does_not_know_leases_can_finish_a_job_it_already_had(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """An upgrade while an old worker runs a job: the job still ends, and the
    worker is sent nothing it would stop on."""
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
    with Session(migrated_engine) as session:
        session.scalars(select(JobAttempt)).one().lease_expires_at = None
        session.get_one(Worker, seed.worker_id).capabilities = {}
        session.commit()

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id, features=[])
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        _send(websocket, seed, "job.accepted", execution)
        _send(websocket, seed, "job.started", {**execution, "started_at": NOW()})
        _send(
            websocket,
            seed,
            "job.completed",
            {
                **execution,
                "started_at": NOW(),
                "finished_at": NOW(),
                "duration_ms": 1,
                "result": {},
            },
        )
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Job, seed.job_id).status == "SUCCEEDED",
        )
        # The first thing it is sent is this drain, so nothing came before it.
        response = api_client.post(
            f"/api/v1/workers/{seed.worker_id}/drain", headers=_operator(migrated_engine)
        )
        assert response.status_code == 200, response.text
        assert websocket.receive_json()["message_type"] == "worker.drain"


def _operator(engine: Engine) -> dict[str, str]:
    import hashlib

    from browserfleet_api.db.models import ApiKey

    key = "bf_test_operator_key_00001"
    with Session(engine) as session:
        tenant_id = session.scalars(select(Tenant.id)).one()
        session.add(
            ApiKey(
                tenant_id=tenant_id,
                name="operator",
                key_prefix=key[:16],
                secret_hash=hashlib.sha256(key.encode()).hexdigest(),
                scopes=["worker:read", "worker:write"],
            )
        )
        session.commit()
    return {"Authorization": f"Bearer {key}"}


def test_worker_without_the_lease_feature_gets_no_jobs(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id, features=[])
        factory = create_session_factory(migrated_engine)
        assert run_dispatch_pass(factory) == 0
        assert assign(factory, seed.job_id, seed.worker_id) is Outcome.WORKER_UNFIT

    job = _job(migrated_engine, seed.job_id)
    assert job.status == "QUEUED"
    assert job.scheduling_reason == "NO_WORKER_ONLINE"
    with Session(migrated_engine) as session:
        capabilities = session.get_one(Worker, seed.worker_id).capabilities
    assert capabilities["features"] == []


def test_registration_records_the_features_and_workflows_a_worker_offers(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(
            websocket,
            seed.worker_id,
            workflows=[{"name": "demo_extraction", "version": "1.0.0"}],
        )

    with Session(migrated_engine) as session:
        capabilities = session.get_one(Worker, seed.worker_id).capabilities
    assert capabilities["features"] == sorted(FEATURES)
    assert capabilities["workflows"] == [{"name": "demo_extraction", "version": "1.0.0"}]
    assert capabilities["browsers"] == ["chromium"]


# ------------------------------------------------------------------ expiry racing a grant


def _backend_pid(session: Session) -> int:
    return cast(int, session.execute(text("SELECT pg_backend_pid()")).scalar_one())


def test_expiry_and_accept_race(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """An accept that holds the job decides: the expiry behind it does nothing.

    What protects the race is the status recheck under the lock: the accept makes the
    attempt ``RUNNING``, and expiry only takes ``DISPATCHED`` ones. The lease test in
    the same query is defence in depth; a ``DISPATCHED`` attempt's lease never changes
    except through the grant, which also changes its status.
    """
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _expire_lease(migrated_engine, seed.job_id)

        results: list[int] = []
        with Session(migrated_engine) as accepting:
            accepting.execute(
                select(Job).where(Job.id == seed.job_id).with_for_update()
            )
            blocker = _backend_pid(accepting)
            expiry = threading.Thread(
                target=lambda: results.append(_expire(migrated_engine)), daemon=True
            )
            expiry.start()
            deadline = time.monotonic() + 5
            while _lock_waiters(migrated_engine, blocker) < 1:
                assert time.monotonic() < deadline, "the expiry never reached the lock"
                time.sleep(0.02)
            # The accept wins: it renews the lease and the attempt becomes RUNNING.
            attempt = accepting.scalars(
                select(JobAttempt).where(JobAttempt.job_id == seed.job_id)
            ).one()
            attempt.status = "RUNNING"
            attempt.lease_expires_at = datetime.now(UTC) + timedelta(seconds=60)
            accepting.execute(
                text("UPDATE jobs SET status = 'RUNNING' WHERE id = :id"),
                {"id": seed.job_id},
            )
            accepting.commit()
        expiry.join(10)
        assert not expiry.is_alive()

    assert results == [0]
    assert _job(migrated_engine, seed.job_id).status == "RUNNING"
    assert _attempts(migrated_engine, seed.job_id)[0].status == "RUNNING"
    assert dispatch["job_id"] == str(seed.job_id)


def test_expiry_wins_when_it_holds_the_job_first(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _expire_lease(migrated_engine, seed.job_id)
        assert _expire(migrated_engine) == 1
        _, answer = _accept(websocket, seed, dispatch)

    assert answer["granted"] is False
    assert _job(migrated_engine, seed.job_id).status == "QUEUED"


# ------------------------------------------------------------------------------ renewal


def _heartbeat(websocket: Any, seed: Seed, lease_ids: list[str]) -> None:
    _send(
        websocket,
        seed,
        "worker.heartbeat",
        {
            "status": "BUSY",
            "free_concurrency": 0,
            "active_lease_ids": lease_ids,
            "resource_usage": {"cpu": 0.5},
        },
    )


def _lease_ends(engine: Engine, job_id: UUID) -> datetime:
    [*_, attempt] = _attempts(engine, job_id)
    assert attempt.lease_expires_at is not None
    return attempt.lease_expires_at


def _second_job(engine: Engine, seed: Seed) -> UUID:
    with Session(engine) as session:
        first = session.get_one(Job, seed.job_id)
        second = Job(
            tenant_id=first.tenant_id,
            workflow_id=first.workflow_id,
            workflow_version="1.0.0",
            input_payload={},
        )
        session.add(second)
        session.commit()
        return second.id


def test_heartbeat_renews_listed_job_leases_only(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    second_id = _second_job(migrated_engine, seed)
    soon = datetime.now(UTC) + timedelta(seconds=5)
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        first = _dispatch(api_client, websocket, seed.job_id)
        _accept(websocket, seed, first)
        second = _dispatch(api_client, websocket, second_id)
        _accept(websocket, seed, second)
        with Session(migrated_engine) as session:
            for attempt in session.scalars(select(JobAttempt)):
                attempt.lease_expires_at = soon
            session.commit()

        _heartbeat(websocket, seed, [first["lease_id"]])
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Worker, seed.worker_id).resource_usage
            == {"cpu": 0.5},
        )

    assert _lease_ends(migrated_engine, seed.job_id) > soon + timedelta(seconds=40)
    assert _lease_ends(migrated_engine, second_id) == soon


def test_heartbeat_does_not_renew_what_was_never_granted_or_is_not_the_workers(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    soon = datetime.now(UTC) + timedelta(seconds=5)
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)  # DISPATCHED only
        with Session(migrated_engine) as session:
            session.scalars(select(JobAttempt)).one().lease_expires_at = soon
            session.commit()

        _heartbeat(websocket, seed, [dispatch["lease_id"], str(uuid4())])
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Worker, seed.worker_id).resource_usage
            == {"cpu": 0.5},
        )

    # A worker that never answered the dispatch cannot hold it open by heartbeating.
    assert _lease_ends(migrated_engine, seed.job_id) == soon


def test_heartbeat_does_not_renew_the_lease_of_another_worker(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    soon = datetime.now(UTC) + timedelta(seconds=5)
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _accept(websocket, seed, dispatch)
        with Session(migrated_engine) as session:
            job = session.get_one(Job, seed.job_id)
            other = Worker(
                tenant_id=job.tenant_id,
                name="other",
                platform="linux",
                environment="docker",
                max_concurrency=1,
            )
            session.add(other)
            session.scalars(select(JobAttempt)).one().lease_expires_at = soon
            session.commit()
            other_id = other.id
            tenant_id = job.tenant_id
    with Session(migrated_engine) as session, session.begin():
        renewed = renew_running_leases(
            session,
            tenant_id=tenant_id,
            worker_id=other_id,
            lease_ids=[UUID(dispatch["lease_id"])],
        )

    assert renewed == 0
    assert _lease_ends(migrated_engine, seed.job_id) == soon


def test_heartbeat_renewal_does_not_deadlock_with_a_report_being_applied(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """A report holds an attempt row and needs the worker row's key-share lock.

    The heartbeat holds the worker row and renews the same attempt. With a FOR
    UPDATE lock on the worker the two wait for each other for ever.
    """
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _accept(websocket, seed, dispatch)

        with Session(migrated_engine) as report:
            report.execute(
                select(JobAttempt).where(JobAttempt.job_id == seed.job_id).with_for_update()
            )
            blocker = _backend_pid(report)
            _heartbeat(websocket, seed, [dispatch["lease_id"]])
            deadline = time.monotonic() + 5
            while _lock_waiters(migrated_engine, blocker) < 1:
                assert time.monotonic() < deadline, "the heartbeat never reached the lock"
                time.sleep(0.02)
            # What the foreign key check of a job update asks of the worker row.
            report.execute(
                text("SELECT id FROM workers WHERE id = :id FOR KEY SHARE"),
                {"id": seed.worker_id},
            )
            report.commit()
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Worker, seed.worker_id).resource_usage
            == {"cpu": 0.5},
        )


REGISTRATION = RegistrationPayload(
    worker_name="linux-01",
    platform="linux",
    environment="docker",
    worker_version="0.1.0",
    features=FEATURES,
)
# Long enough that a lease short by the wait cannot be taken for a slow machine.
WAIT_SECONDS = 2.0
TOLERANCE = timedelta(seconds=0.5)


def _granted_run(client: TestClient, seed: Seed) -> tuple[UUID, UUID]:
    """``(lease_id, execution_id)`` of a granted run; the socket is closed again."""
    with client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(client, websocket, seed.job_id)
        execution, answer = _accept(websocket, seed, dispatch)
        assert answer["granted"] is True
        websocket.close()
    return UUID(dispatch["lease_id"]), UUID(execution["execution_id"])


def _principal(engine: Engine) -> WorkerPrincipal:
    return authenticate_worker(create_session_factory(engine), WORKER_CREDENTIAL)


def _run_behind_lock(
    engine: Engine, locked: Any, work: Callable[[], object]
) -> datetime:
    """Make ``work`` wait for a row; return the database time the row was let go."""
    failures: list[BaseException] = []

    def run() -> None:
        try:
            work()
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    waiting = threading.Thread(target=run, daemon=True)
    with Session(engine) as holder:
        holder.execute(locked)
        blocker = _backend_pid(holder)
        waiting.start()
        _wait_until(engine, lambda _: _lock_waiters(engine, blocker) == 1)
        time.sleep(WAIT_SECONDS)
        database_time = holder.scalar(text("SELECT clock_timestamp()"))
        holder.commit()
    waiting.join(10)
    assert not waiting.is_alive()
    assert failures == []
    assert isinstance(database_time, datetime)
    return database_time


@pytest.mark.parametrize("message", ["heartbeat", "registration"])
def test_leases_are_full_length_after_a_wait_for_the_worker_row(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, message: str
) -> None:
    """The time is taken once the row is held: a wait must not shorten the leases."""
    lease_id, execution_id = _granted_run(api_client, seed)
    factory = create_session_factory(migrated_engine)
    principal = _principal(migrated_engine)
    connection_id = register_worker(factory, principal, REGISTRATION).connection_id

    def work() -> object:
        if message == "heartbeat":
            return record_heartbeat(
                factory,
                principal,
                connection_id,
                HeartbeatPayload(
                    status="BUSY", free_concurrency=0, active_lease_ids=[lease_id]
                ),
            )
        return register_worker(
            factory,
            principal,
            REGISTRATION.model_copy(update={"active_execution_ids": [execution_id]}),
        )

    database_time = _run_behind_lock(
        migrated_engine,
        select(Worker).where(Worker.id == seed.worker_id).with_for_update(),
        work,
    )

    with Session(migrated_engine) as session:
        worker = session.get_one(Worker, seed.worker_id)
        assert worker.last_heartbeat_at is not None
        assert worker.lease_expires_at is not None
        assert worker.last_heartbeat_at >= database_time - TOLERANCE
        assert worker.lease_expires_at >= database_time - TOLERANCE + timedelta(
            seconds=WORKER_LEASE_DURATION_SECONDS
        )
    assert _lease_ends(migrated_engine, seed.job_id) >= (
        database_time - TOLERANCE + timedelta(seconds=job_lease_seconds())
    )


def test_job_lease_is_full_length_after_a_wait_for_the_attempt_row(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """The other row a renewal waits for, let go here without having been changed."""
    lease_id, _ = _granted_run(api_client, seed)
    factory = create_session_factory(migrated_engine)
    principal = _principal(migrated_engine)

    def work() -> None:
        with factory.begin() as session:
            renewed = renew_running_leases(
                session,
                tenant_id=principal.tenant_id,
                worker_id=principal.worker_id,
                lease_ids=[lease_id],
            )
        assert renewed == 1

    database_time = _run_behind_lock(
        migrated_engine,
        select(JobAttempt).where(JobAttempt.lease_id == lease_id).with_for_update(),
        work,
    )

    assert _lease_ends(migrated_engine, seed.job_id) >= (
        database_time - TOLERANCE + timedelta(seconds=job_lease_seconds())
    )


@pytest.mark.parametrize(
    "path", ["authentication", "registration", "heartbeat", "drain"]
)
def test_the_worker_row_is_locked_before_its_credential(
    seed: Seed, migrated_engine: Engine, path: str
) -> None:
    """One order on every path: a reconnect and the old socket must not deadlock."""
    factory = create_session_factory(migrated_engine)
    principal = _principal(migrated_engine)
    connection_id = register_worker(factory, principal, REGISTRATION).connection_id
    heartbeat = HeartbeatPayload(status="ONLINE", free_concurrency=1)
    work: dict[str, Callable[[], object]] = {
        "authentication": lambda: authenticate_worker(factory, WORKER_CREDENTIAL),
        "registration": lambda: register_worker(factory, principal, REGISTRATION),
        "heartbeat": lambda: record_heartbeat(
            factory, principal, connection_id, heartbeat
        ),
        "drain": lambda: mark_worker_draining(factory, principal, connection_id),
    }

    def credential_is_free() -> None:
        with Session(migrated_engine) as session:
            session.execute(
                select(WorkerCredential.id)
                .where(WorkerCredential.worker_id == seed.worker_id)
                .with_for_update(nowait=True)
            ).one()

    failures = _behind_the_worker_row(
        migrated_engine, seed, work[path], lambda _: credential_is_free()
    )

    assert failures == []


@pytest.mark.parametrize("change", ["revoked", "expired", "suspended", "disabled"])
def test_a_credential_that_stops_working_during_the_wait_is_refused(
    seed: Seed, migrated_engine: Engine, change: str
) -> None:
    """Authentication finds the worker without a lock, so it must check again."""
    factory = create_session_factory(migrated_engine)
    past = datetime.now(UTC) - timedelta(minutes=1)

    def stop_working(holder: Session) -> None:
        credential = update(WorkerCredential).where(
            WorkerCredential.worker_id == seed.worker_id
        )
        holder.execute(
            {
                "revoked": credential.values(revoked_at=func.now()),
                "expired": credential.values(expires_at=past),
                "suspended": update(Tenant).values(status="suspended"),
                "disabled": update(Worker)
                .where(Worker.id == seed.worker_id)
                .values(status="DISABLED"),
            }[change]
        )

    failures = _behind_the_worker_row(
        migrated_engine,
        seed,
        lambda: authenticate_worker(factory, WORKER_CREDENTIAL),
        stop_working,
    )

    assert [type(failure) for failure in failures] == [WorkerAuthenticationError]
    with Session(migrated_engine) as session:
        assert session.scalars(select(WorkerCredential.last_used_at)).one() is None


def _behind_the_worker_row(
    engine: Engine,
    seed: Seed,
    work: Callable[[], object],
    meanwhile: Callable[[Session], None],
) -> list[BaseException]:
    """Run ``meanwhile`` while ``work`` waits for the worker row; what ``work`` raised.

    ``meanwhile`` gets the session that holds the row, which then commits.
    """
    failures: list[BaseException] = []

    def run() -> None:
        try:
            work()
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    waiting = threading.Thread(target=run, daemon=True)
    with Session(engine) as holder:
        holder.execute(select(Worker).where(Worker.id == seed.worker_id).with_for_update())
        blocker = _backend_pid(holder)
        waiting.start()
        _wait_until(engine, lambda _: _lock_waiters(engine, blocker) == 1)
        meanwhile(holder)
        holder.commit()
    waiting.join(10)
    assert not waiting.is_alive()
    return failures


def _row_to_hold(seed: Seed, row: str) -> Any:
    """Lock one row the grant or the placement needs, and let it go unchanged later."""
    if row == "family lock":
        return select(
            func.pg_advisory_xact_lock(
                FAMILY_LOCK_NAMESPACE, func.hashtext(cast_sql(WorkflowFamily.id, String))
            )
        )
    return {
        "job": select(Job).where(Job.id == seed.job_id),
        "attempt": select(JobAttempt).where(JobAttempt.job_id == seed.job_id),
        "workflow": select(Workflow),
        "worker": select(Worker).where(Worker.id == seed.worker_id),
    }[row].with_for_update()


def _placed(engine: Engine, seed: Seed) -> JobAcceptedPayload:
    """Place the seeded job on the worker: the accept that the worker would send."""
    make_schedulable(engine, seed.worker_id)
    factory = create_session_factory(engine)
    assert assign(factory, seed.job_id, seed.worker_id) is Outcome.PLACED
    attempt = _attempts(engine, seed.job_id)[0]
    assert attempt.dispatch_id is not None and attempt.lease_id is not None
    return JobAcceptedPayload(
        job_id=seed.job_id,
        dispatch_id=attempt.dispatch_id,
        lease_id=attempt.lease_id,
        execution_id=uuid4(),
    )


def _accept_behind_lock(
    engine: Engine, seed: Seed, row: str, *, lease_left: timedelta | None = None
) -> tuple[GrantDecision, datetime]:
    """Accept a placed job while ``row`` is held: the answer, and when it was let go."""
    payload = _placed(engine, seed)
    factory = create_session_factory(engine)
    principal = _principal(engine)
    if lease_left is not None:
        with Session(engine) as session:
            session.execute(
                update(JobAttempt)
                .where(JobAttempt.dispatch_id == payload.dispatch_id)
                .values(lease_expires_at=func.clock_timestamp() + lease_left)
            )
            session.commit()
    decisions: list[GrantDecision] = []
    database_time = _run_behind_lock(
        engine,
        _row_to_hold(seed, row),
        lambda: decisions.append(
            record_worker_job_accepted(factory, principal, payload)
        ),
    )
    return decisions[0], database_time


@pytest.mark.parametrize("row", ["job", "attempt", "workflow"])
def test_a_granted_lease_is_full_length_after_a_wait(
    seed: Seed, migrated_engine: Engine, row: str
) -> None:
    """A run whose lease runs out is declared lost: a wait must not shorten it."""
    decision, database_time = _accept_behind_lock(migrated_engine, seed, row)

    assert decision.granted
    lease_ends = _lease_ends(migrated_engine, seed.job_id)
    assert lease_ends >= (
        database_time - TOLERANCE + timedelta(seconds=job_lease_seconds())
    )
    assert decision.lease_expires_at == lease_ends  # what the worker is told
    started_at = _job(migrated_engine, seed.job_id).started_at
    assert started_at is not None and started_at >= database_time - TOLERANCE


@pytest.mark.parametrize("row", ["job", "attempt", "workflow"])
def test_a_dispatch_that_ran_out_during_the_wait_is_not_granted(
    seed: Seed, migrated_engine: Engine, row: str
) -> None:
    decision, _ = _accept_behind_lock(
        migrated_engine, seed, row, lease_left=timedelta(seconds=WAIT_SECONDS / 2)
    )

    assert not decision.granted
    assert decision.reason == "the lease has run out"
    assert _job(migrated_engine, seed.job_id).status == "DISPATCHED"
    assert _attempts(migrated_engine, seed.job_id)[0].status == "DISPATCHED"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("disable", "the worker is disabled"),
        ("suspend", "the tenant is not active"),
        ("nothing", "granted"),
    ],
)
def test_a_disable_or_suspension_during_the_wait_is_seen(
    seed: Seed, migrated_engine: Engine, change: str, reason: str
) -> None:
    """It commits while the accept waits for the workflow, the last lock it takes."""
    payload = _placed(migrated_engine, seed)
    factory = create_session_factory(migrated_engine)
    principal = _principal(migrated_engine)
    decisions: list[GrantDecision] = []
    accepting = threading.Thread(
        target=lambda: decisions.append(
            record_worker_job_accepted(factory, principal, payload)
        ),
        daemon=True,
    )
    with Session(migrated_engine) as holder:
        holder.execute(_row_to_hold(seed, "workflow"))
        blocker = _backend_pid(holder)
        accepting.start()
        _wait_until(
            migrated_engine, lambda _: _lock_waiters(migrated_engine, blocker) == 1
        )
        if change == "disable":
            set_worker_enabled(
                factory,
                tenant_id=principal.tenant_id,
                worker_id=seed.worker_id,
                enabled=False,
                actor=SYSTEM,
            )
        elif change == "suspend":
            with factory.begin() as session:
                session.get_one(Tenant, principal.tenant_id).status = "suspended"
        holder.commit()
    accepting.join(10)
    assert not accepting.is_alive()

    granted = change == "nothing"
    assert [(each.granted, each.reason) for each in decisions] == [(granted, reason)]
    status = "RUNNING" if granted else "DISPATCHED"
    assert _job(migrated_engine, seed.job_id).status == status
    attempt = _attempts(migrated_engine, seed.job_id)[0]
    assert attempt.status == status
    assert attempt.execution_id == (payload.execution_id if granted else None)
    assert ("job.accepted" in _events(migrated_engine, seed.job_id)) is granted


@pytest.mark.parametrize("row", ["family lock", "workflow", "worker"])
def test_a_dispatch_lease_is_full_length_after_a_wait(
    seed: Seed, migrated_engine: Engine, row: str
) -> None:
    make_schedulable(migrated_engine, seed.worker_id)
    factory = create_session_factory(migrated_engine)
    outcomes: list[Outcome] = []

    database_time = _run_behind_lock(
        migrated_engine,
        _row_to_hold(seed, row),
        lambda: outcomes.append(assign(factory, seed.job_id, seed.worker_id)),
    )

    assert outcomes == [Outcome.PLACED]
    assert _lease_ends(migrated_engine, seed.job_id) >= (
        database_time - TOLERANCE + timedelta(seconds=job_lease_seconds())
    )
    with Session(migrated_engine) as session:
        assigned_at = session.get_one(Worker, seed.worker_id).last_assigned_at
    assert assigned_at is not None and assigned_at >= database_time - TOLERANCE


def test_a_worker_whose_lease_ran_out_during_the_wait_gets_no_job(
    seed: Seed, migrated_engine: Engine
) -> None:
    make_schedulable(migrated_engine, seed.worker_id)
    with Session(migrated_engine) as session:
        session.execute(
            update(Worker)
            .where(Worker.id == seed.worker_id)
            .values(
                lease_expires_at=func.clock_timestamp()
                + timedelta(seconds=WAIT_SECONDS / 2)
            )
        )
        session.commit()
    factory = create_session_factory(migrated_engine)
    outcomes: list[Outcome] = []

    _run_behind_lock(
        migrated_engine,
        _row_to_hold(seed, "worker"),
        lambda: outcomes.append(assign(factory, seed.job_id, seed.worker_id)),
    )

    assert outcomes == [Outcome.WORKER_UNFIT]
    assert _job(migrated_engine, seed.job_id).status == "QUEUED"


@pytest.mark.parametrize("row", ["job", "attempt"])
@pytest.mark.parametrize("put_back_by", ["rejection", "expiry"])
def test_the_requeue_delay_is_full_length_after_a_wait(
    seed: Seed, migrated_engine: Engine, put_back_by: str, row: str
) -> None:
    make_schedulable(migrated_engine, seed.worker_id)
    factory = create_session_factory(migrated_engine)
    assert assign(factory, seed.job_id, seed.worker_id) is Outcome.PLACED
    attempt = _attempts(migrated_engine, seed.job_id)[0]
    dispatch_id, lease_id = attempt.dispatch_id, attempt.lease_id
    assert dispatch_id is not None and lease_id is not None
    if put_back_by == "expiry":
        _expire_lease(migrated_engine, seed.job_id)

    def work() -> None:
        with factory.begin() as session:
            if put_back_by == "expiry":
                done = expire_dispatch(
                    session,
                    tenant_id=attempt.tenant_id,
                    job_id=seed.job_id,
                    attempt_id=attempt.id,
                )
            else:
                done = record_job_rejected(
                    session,
                    tenant_id=attempt.tenant_id,
                    worker_id=seed.worker_id,
                    job_id=seed.job_id,
                    dispatch_id=dispatch_id,
                    lease_id=lease_id,
                    reason="busy",
                )
        assert done

    database_time = _run_behind_lock(migrated_engine, _row_to_hold(seed, row), work)

    job = _job(migrated_engine, seed.job_id)
    assert job.status == "QUEUED"
    assert job.available_at is not None
    assert job.available_at >= database_time - TOLERANCE + requeue_delay(1)


# ------------------------------------------------- an API host whose clock is wrong

SKEW = timedelta(minutes=10)
# (clock error of the API that hears the worker, of the API that sweeps)
CLOCK_ERRORS = [
    pytest.param(-SKEW, timedelta(0), id="slow-writer"),
    pytest.param(SKEW, timedelta(0), id="fast-writer"),
    pytest.param(timedelta(0), -SKEW, id="slow-sweeper"),
    pytest.param(timedelta(0), SKEW, id="fast-sweeper"),
    pytest.param(-SKEW, -SKEW, id="both-slow"),
    pytest.param(SKEW, SKEW, id="both-fast"),
]


def _set_host_clock(
    monkeypatch: pytest.MonkeyPatch, module: Any, error: timedelta
) -> None:
    """Make ``datetime.now`` in one module wrong by ``error``, as on a bad host."""

    class HostClock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime.now(tz) + error

    monkeypatch.setattr(module, "datetime", HostClock)


def _connect_and_beat(engine: Engine) -> None:
    factory = create_session_factory(engine)
    principal = _principal(engine)
    capabilities = full_capabilities()
    registered = register_worker(
        factory,
        principal,
        REGISTRATION.model_copy(
            update={
                "capabilities": capabilities,
                "workflows": [WorkflowRef(name="demo_extraction", version="1.0.0")],
            }
        ),
    )
    record_heartbeat(
        factory,
        principal,
        registered.connection_id,
        HeartbeatPayload(status="ONLINE", free_concurrency=2),
    )


def _silence(engine: Engine, worker_id: UUID) -> None:
    """Let the worker lease's length, and a second more, pass without a heartbeat."""
    passed = timedelta(seconds=WORKER_LEASE_DURATION_SECONDS + 1)
    with Session(engine) as session:
        session.execute(
            update(Worker)
            .where(Worker.id == worker_id)
            .values(
                lease_expires_at=Worker.lease_expires_at - passed,
                last_heartbeat_at=Worker.last_heartbeat_at - passed,
            )
        )
        session.commit()


@pytest.mark.parametrize(("writer", "sweeper"), CLOCK_ERRORS)
def test_a_healthy_worker_gets_jobs_whatever_the_api_hosts_clocks_say(
    seed: Seed,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    writer: timedelta,
    sweeper: timedelta,
) -> None:
    factory = create_session_factory(migrated_engine)
    _set_host_clock(monkeypatch, worker_service, writer)
    _connect_and_beat(migrated_engine)

    _set_host_clock(monkeypatch, worker_service, sweeper)
    assert expire_worker_leases(factory) == 0
    assert run_dispatch_pass(factory) == 1


@pytest.mark.parametrize(("writer", "sweeper"), CLOCK_ERRORS)
def test_a_silent_worker_gets_no_jobs_whatever_the_api_hosts_clocks_say(
    seed: Seed,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    writer: timedelta,
    sweeper: timedelta,
) -> None:
    factory = create_session_factory(migrated_engine)
    _set_host_clock(monkeypatch, worker_service, writer)
    _connect_and_beat(migrated_engine)
    _silence(migrated_engine, seed.worker_id)

    # Before any sweep: the scheduler judges the lease itself.
    placed = run_dispatch_pass(factory)
    _set_host_clock(monkeypatch, worker_service, sweeper)
    swept = expire_worker_leases(factory)

    assert (placed, swept) == (0, 1)
    with Session(migrated_engine) as session:
        assert session.get_one(Worker, seed.worker_id).status == "OFFLINE"


def test_a_heartbeat_over_the_workers_capacity_says_why_it_was_refused(
    migrated_engine: Engine, seed: Seed, caplog: pytest.LogCaptureFixture
) -> None:
    factory = create_session_factory(migrated_engine)
    principal = _principal(migrated_engine)
    connection_id = register_worker(factory, principal, REGISTRATION).connection_id
    payload = HeartbeatPayload(
        status="ONLINE", free_concurrency=3, resource_usage={"note": "from-the-worker"}
    )

    with pytest.raises(WorkerConnectionError):
        record_heartbeat(factory, principal, connection_id, payload)

    [record] = [r for r in caplog.records if "refused a heartbeat" in r.message]
    assert record.levelname == "WARNING"
    assert str(seed.worker_id) in record.message
    assert "3 free job slots" in record.message
    assert "at most 2" in record.message
    assert "from-the-worker" not in caplog.text


@pytest.mark.parametrize("current", ["another", "none"])
def test_a_heartbeat_from_a_replaced_connection_says_why_it_was_refused(
    migrated_engine: Engine,
    seed: Seed,
    caplog: pytest.LogCaptureFixture,
    current: str,
) -> None:
    factory = create_session_factory(migrated_engine)
    principal = _principal(migrated_engine)
    old = register_worker(factory, principal, REGISTRATION).connection_id
    if current == "another":
        now_current = str(register_worker(factory, principal, REGISTRATION).connection_id)
    else:
        now_current = "None"
        with Session(migrated_engine) as session, session.begin():
            session.get_one(Worker, seed.worker_id).connection_id = None

    with pytest.raises(WorkerConnectionError):
        record_heartbeat(
            factory, principal, old, HeartbeatPayload(status="ONLINE", free_concurrency=1)
        )

    [record] = [r for r in caplog.records if "refused a heartbeat" in r.message]
    assert record.levelname == "WARNING"
    assert str(seed.worker_id) in record.message
    assert f"connection {old}" in record.message
    assert f"current connection is {now_current}" in record.message


def test_dispatch_still_waits_for_a_heartbeat_that_holds_the_worker(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """The heartbeat's lock is weaker than a drain's, but dispatch queues behind it."""
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        responses: list[Outcome] = []
        factory = create_session_factory(migrated_engine)
        dispatching = threading.Thread(
            target=lambda: responses.append(
                assign(factory, seed.job_id, seed.worker_id)
            ),
            daemon=True,
        )
        with Session(migrated_engine) as heartbeat:
            heartbeat.execute(
                select(Worker)
                .where(Worker.id == seed.worker_id)
                .with_for_update(key_share=True)
            )
            blocker = _backend_pid(heartbeat)
            dispatching.start()
            deadline = time.monotonic() + 5
            while _lock_waiters(migrated_engine, blocker) < 1:
                assert time.monotonic() < deadline, "the dispatch never reached the lock"
                time.sleep(0.02)
            assert responses == []
            heartbeat.commit()
        dispatching.join(10)
        assert not dispatching.is_alive()
        _next_dispatch(websocket)

    assert responses == [Outcome.PLACED]


def test_reconnect_reattaches_running_leases_before_eligibility(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution, _ = _accept(websocket, seed, dispatch)
    _expire_lease(migrated_engine, seed.job_id, seconds=120)

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(
            websocket,
            seed.worker_id,
            active_execution_ids=[execution["execution_id"]],
        )
        # Registered means eligible, and by then the lease is back.
        assert _lease_ends(migrated_engine, seed.job_id) > datetime.now(UTC)

    assert _job(migrated_engine, seed.job_id).status == "RUNNING"


def test_reconnect_never_revives_a_dispatch_that_was_already_requeued(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        _expire_lease(migrated_engine, seed.job_id)
        _expire(migrated_engine)

    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(
            websocket, seed.worker_id, active_execution_ids=[execution["execution_id"]]
        )

    job = _job(migrated_engine, seed.job_id)
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert job.status == "QUEUED" and attempt.status == "EXPIRED"


# ------------------------------------------------------------------------ acknowledgements


def _outcome(message_type: str, execution: dict[str, Any]) -> dict[str, Any]:
    if message_type == "job.completed":
        return {
            **execution,
            "started_at": NOW(),
            "finished_at": NOW(),
            "duration_ms": 1,
            "result": {},
        }
    if message_type == "job.failed":
        return {
            **execution,
            "started_at": NOW(),
            "finished_at": NOW(),
            "error_code": "WORKFLOW_ERROR",
            "error_message": "boom",
        }
    return {**_lease(execution), "reason": "full"}


@pytest.mark.parametrize("message_type", ["job.completed", "job.failed", "job.rejected"])
def test_reports_are_acknowledged_only_after_they_are_applied(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, message_type: str
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution, _ = _accept(websocket, seed, dispatch)
        message_id = _send(websocket, seed, message_type, _outcome(message_type, execution))
        ack = _answer(websocket, "job.report.ack")

        assert ack == {"message_id": message_id, "job_id": str(seed.job_id)}
        # Already committed when the ack arrives.
        assert _job(migrated_engine, seed.job_id).status != "RUNNING"


def test_a_report_that_changes_nothing_is_acknowledged_too(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution, _ = _accept(websocket, seed, dispatch)
        completed = _outcome("job.completed", execution)
        first = _send(websocket, seed, "job.completed", completed)
        second = _send(websocket, seed, "job.completed", completed)
        stale = _send(
            websocket, seed, "job.failed", _outcome("job.failed", {**execution, "lease_id": str(uuid4())})
        )
        acks = [_answer(websocket, "job.report.ack")["message_id"] for _ in range(3)]

    assert acks == [first, second, stale]
    assert _job(migrated_engine, seed.job_id).status == "SUCCEEDED"


def test_advisory_messages_are_not_acknowledged(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution, _ = _accept(websocket, seed, dispatch)
        _send(websocket, seed, "job.started", {**execution, "started_at": NOW()})
        _send(
            websocket,
            seed,
            "job.progress",
            {"job_id": dispatch["job_id"], "execution_id": execution["execution_id"], "percent": 5},
        )
        _heartbeat(websocket, seed, [dispatch["lease_id"]])
        response = api_client.post(
            f"/api/v1/workers/{seed.worker_id}/drain", headers=_operator(migrated_engine)
        )
        assert response.status_code == 200
        # Nothing was sent for the three messages above: the drain is first.
        assert websocket.receive_json()["message_type"] == "worker.drain"


def test_a_worker_that_did_not_ask_for_acknowledgements_gets_none(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id, features=["job.lease"])
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        execution, _ = _accept(websocket, seed, dispatch)
        _send(websocket, seed, "job.completed", _outcome("job.completed", execution))
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Job, seed.job_id).status == "SUCCEEDED",
        )
        response = api_client.post(
            f"/api/v1/workers/{seed.worker_id}/drain", headers=_operator(migrated_engine)
        )
        assert response.status_code == 200
        assert websocket.receive_json()["message_type"] == "worker.drain"


# ------------------------------------------------------------------- the scheduler process


def test_scheduler_loop_expires_dispatches_and_stops_when_asked(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        _dispatch(api_client, websocket, seed.job_id)
    _expire_lease(migrated_engine, seed.job_id)
    stop = threading.Event()
    loop = threading.Thread(
        target=scheduler_main.run,
        args=(create_session_factory(migrated_engine), stop),
        kwargs={"interval": 0.05},
        daemon=True,
    )
    loop.start()
    try:
        _wait_until(
            migrated_engine,
            lambda session: session.get_one(Job, seed.job_id).status == "QUEUED",
        )
    finally:
        stop.set()
        loop.join(5)
    assert not loop.is_alive()


def test_scheduler_loop_survives_a_failed_pass(caplog: pytest.LogCaptureFixture) -> None:
    calls: list[int] = []
    stop = threading.Event()

    def step(_: object) -> int:
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("database briefly unavailable")
        stop.set()
        return 0

    scheduler_main.run(cast(Any, object()), stop, interval=0.01, step=step)

    assert len(calls) == 2
    assert "scheduler pass failed" in caplog.text


def test_scheduler_stops_on_sigterm() -> None:
    """The handler itself. On Windows a child cannot be sent SIGTERM, only Ctrl+Break."""
    stop = threading.Event()
    restore = install_stop_handlers(stop.set)
    try:
        signal.raise_signal(signal.SIGTERM)
        assert stop.wait(2)
    finally:
        restore()


def test_scheduler_process_stops_cleanly_on_sigterm(
    migrated_engine: Engine, seed: Seed
) -> None:
    """Start the real process against a real schema, stop it, check its exit."""
    with Session(migrated_engine) as session:
        search_path = cast(str, session.execute(text("SHOW search_path")).scalar_one())
    env = {
        **os.environ,
        "BROWSERFLEET_DATABASE_URL": os.environ["BROWSERFLEET_TEST_DATABASE_URL"],
        "PGOPTIONS": f"-csearch_path={search_path.replace(' ', '')}",
        "BROWSERFLEET_SCHEDULER_POLL_SECONDS": "0.1",
    }
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0  # type: ignore[attr-defined]
    process = subprocess.Popen(
        [sys.executable, "-m", "browserfleet_api.scheduler"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        creationflags=flags,
        cwd=API_ROOT,
    )
    try:
        assert process.stdout is not None
        deadline = time.monotonic() + 30
        started = ""
        while "scheduler started" not in started:
            assert time.monotonic() < deadline, f"did not start: {started}"
            line = process.stdout.readline()
            assert line, f"exited early: {started}"
            started += line
        if sys.platform == "win32":
            process.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
        else:
            process.terminate()
        output, _ = process.communicate(timeout=15)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()

    assert process.returncode == 0, output
    assert "scheduler stopped" in output


def test_scheduler_refuses_to_start_with_a_bad_lease_setting(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("BROWSERFLEET_JOB_LEASE_SECONDS", "soon")

    assert scheduler_main.main() == 2
    assert "BROWSERFLEET_JOB_LEASE_SECONDS" in caplog.text
