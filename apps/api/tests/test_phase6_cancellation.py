# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 6 slice 1: a cancel reaches the running worker, and what it did is recorded.

Run against PostgreSQL through the real routes, publisher loop and consumer, with
the in-memory broker. ``test_end_to_end.py`` has the same flow with RabbitMQ, the
shipped worker and Chromium.
"""

import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from broker_support import FakeBroker
from browserfleet_api.broker.consumer import cancel_applies
from browserfleet_api.broker.messages import CancelMessage, classify, parse_message
from browserfleet_api.db.models import (
    Job,
    JobAttempt,
    JobEvent,
    OutboxEvent,
    Tenant,
    Worker,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs.service import cancel_job, record_job_completed
from browserfleet_api.workers.service import WorkerPrincipal, find_cancel_requests
from fastapi.testclient import TestClient
from scheduling_support import make_tenant, make_worker, make_workflow
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    AUTH,
    FEATURES,
    WORKER_AUTH,
    Seed,
    _dispatch,
    _envelope,
    _heartbeat_applied,
    _lease,
    _lock_waiters,
    _register,
    _report,
    _wait_until,
    api_client,
    migrated_engine,
    seed,
)
from test_phase5_delivery import api_process
from test_phase5_leases import _accept, _answer, _attempts, _events, _job, _send

CANCEL_FEATURES = [*FEATURES, "job.cancel"]


def _connect(client: TestClient) -> Any:
    return client.websocket_connect("/api/v1/workers/connect", headers=WORKER_AUTH)


def _cancel(client: TestClient, engine: Engine, job_id: UUID) -> dict[str, Any]:
    response = client.post(
        f"/api/v1/jobs/{job_id}/cancel",
        headers={**AUTH, "If-Match": f'"{_job(engine, job_id).version}"'},
    )
    assert response.status_code == 202, response.text
    return response.json()


def _beat(
    websocket: Any, engine: Engine, seed: Seed, cpu: float, leases: list[str]
) -> None:
    """Send a heartbeat and wait until the API has recorded it."""
    _send(
        websocket,
        seed,
        "worker.heartbeat",
        {
            "status": "BUSY",
            "active_lease_ids": leases,
            "resource_usage": {"cpu": cpu},
            "free_concurrency": 1,
        },
    )
    _wait_until(engine, _heartbeat_applied(seed, cpu))


def _stopped(
    execution: dict[str, Any], *, workflow_started: bool = True
) -> dict[str, Any]:
    return {
        **execution,
        "finished_at": datetime.now(UTC).isoformat(),
        "workflow_started": workflow_started,
    }


def _run(
    client: TestClient,
    websocket: Any,
    seed: Seed,
    features: list[str] = CANCEL_FEATURES,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Register, take the seeded job and have its run granted."""
    _register(websocket, seed.worker_id, features=features)
    dispatch = _dispatch(client, websocket, seed.job_id)
    execution, answer = _accept(websocket, seed, dispatch)
    assert answer["granted"] is True
    return dispatch, execution


def _nothing_more(websocket: Any, seed: Seed) -> None:
    """The next thing the server says is the answer to this, so it said nothing else."""
    stray = {
        "job_id": str(uuid4()),
        "dispatch_id": str(uuid4()),
        "lease_id": str(uuid4()),
    }
    sent = _send(websocket, seed, "job.rejected", {**stray, "reason": "marker"})
    assert _answer(websocket, "job.report.ack")["message_id"] == sent


# ------------------------------------------------------------- the message goes out


def test_cancel_of_a_running_job_is_sent_to_its_worker(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with _connect(api_client) as websocket:
        dispatch, _ = _run(api_client, websocket, seed)

        body = _cancel(api_client, migrated_engine, seed.job_id)

        assert body["status"] == "CANCEL_REQUESTED"
        assert _answer(websocket, "job.cancel") == {
            **_lease(dispatch),
            "reason": "cancel_requested",
        }


def test_cancel_outbox_row_names_the_run_and_the_event_does_not(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with _connect(api_client) as websocket:
        dispatch, _ = _run(api_client, websocket, seed)
        _cancel(api_client, migrated_engine, seed.job_id)

    with Session(migrated_engine) as session:
        row = session.scalars(
            select(OutboxEvent).where(OutboxEvent.event_type == "job.cancel_requested")
        ).one()
        event = session.scalars(
            select(JobEvent).where(JobEvent.event_type == "job.cancel_requested")
        ).one()
    expected = {
        "worker_id": str(seed.worker_id),
        "dispatch_id": dispatch["dispatch_id"],
        "lease_id": dispatch["lease_id"],
    }
    assert expected.items() <= row.payload.items()
    assert set(event.payload) == {"from_status", "to_status", "version"}


def test_only_a_cancel_row_with_every_id_is_a_control_message() -> None:
    job_id, worker_id = uuid4(), uuid4()
    ids = {
        "tenant_id": str(uuid4()),
        "job_id": str(job_id),
        "worker_id": str(worker_id),
        "dispatch_id": str(uuid4()),
        "lease_id": str(uuid4()),
    }

    def outgoing(payload: dict[str, Any]) -> Any:
        return classify(
            row_id=uuid4(),
            aggregate_type="job",
            aggregate_id=job_id,
            event_type="job.cancel_requested",
            payload=payload,
        )

    sent = outgoing({**ids, "version": 4})
    assert (sent.target, sent.kind) == ("dispatch", "control")
    assert (sent.routing_key, sent.mandatory) == (str(worker_id), True)
    assert json.loads(sent.body) == {"kind": "cancel", **ids}
    message = parse_message(sent.body)
    assert isinstance(message, CancelMessage)
    assert message.job_id == job_id

    # A row written before this release has no worker to go to.
    for missing in ("worker_id", "dispatch_id", "lease_id"):
        old = outgoing({k: v for k, v in ids.items() if k != missing})
        assert (old.target, old.kind) == ("events", "event")


def test_a_draining_worker_is_still_sent_a_cancel(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with _connect(api_client) as websocket:
        _run(api_client, websocket, seed)
        with Session(migrated_engine) as session:
            session.get_one(Worker, seed.worker_id).status = "DRAINING"
            session.commit()
        _cancel(api_client, migrated_engine, seed.job_id)
        _answer(websocket, "job.cancel")


@pytest.mark.parametrize(
    "case",
    ["current", "finished", "lease-replaced", "moved", "reconnected", "old", "tenant"],
)
def test_consumer_rechecks_the_job_before_it_sends_a_cancel(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, case: str
) -> None:
    with _connect(api_client) as websocket:
        dispatch, _ = _run(api_client, websocket, seed)
        _cancel(api_client, migrated_engine, seed.job_id)
        _answer(websocket, "job.cancel")
        with Session(migrated_engine) as session:
            job = session.get_one(Job, seed.job_id)
            worker = session.get_one(Worker, seed.worker_id)
            connection_id = cast(UUID, worker.connection_id)
            tenant_id = job.tenant_id
            if case == "finished":
                job.status = "SUCCEEDED"
            elif case == "lease-replaced":
                job.current_lease_id = uuid4()
            elif case == "moved":
                job.assigned_worker_id = None
            elif case == "reconnected":
                connection_id = uuid4()
            elif case == "old":
                worker.capabilities = {"features": FEATURES}
            elif case == "tenant":
                tenant_id = uuid4()
            session.commit()

        applies = cancel_applies(
            create_session_factory(migrated_engine),
            CancelMessage(
                tenant_id=tenant_id,
                worker_id=seed.worker_id,
                **{key: UUID(value) for key, value in _lease(dispatch).items()},
            ),
            connection_id=connection_id,
        )

    assert applies is (case == "current")


# ------------------------------------------------------------------ sent once more


def test_cancel_is_resent_on_heartbeat(migrated_engine: Engine, seed: Seed) -> None:
    broker = FakeBroker()
    with (
        api_process(migrated_engine, broker, publish=False) as client,
        _connect(client) as websocket,
    ):
        dispatch, execution = _run_without_broker(client, websocket, seed, broker)
        _cancel(client, migrated_engine, seed.job_id)  # never published

        _beat(websocket, migrated_engine, seed, 0.1, [dispatch["lease_id"]])
        assert _answer(websocket, "job.cancel")["lease_id"] == dispatch["lease_id"]
        _beat(websocket, migrated_engine, seed, 0.2, [dispatch["lease_id"]])
        _answer(websocket, "job.cancel")  # until the job has ended

        _send(websocket, seed, "job.cancelled", _stopped(execution))
        _answer(websocket, "job.report.ack")
        _beat(websocket, migrated_engine, seed, 0.3, [dispatch["lease_id"]])
        _nothing_more(websocket, seed)


def _run_without_broker(
    client: TestClient, websocket: Any, seed: Seed, broker: FakeBroker
) -> tuple[dict[str, Any], dict[str, Any]]:
    """As ``_run``, publishing only the dispatch, from the test's thread."""
    from test_phase4_dispatch import _assign, _next_dispatch
    from test_phase5_delivery import _drain_publisher, _wait

    _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
    _wait(lambda: any(q.keys for q in broker.queues), "the binding")
    _assign(client, seed.job_id)
    _drain_publisher(cast(Any, client.app).state.session_factory.kw["bind"], broker)
    dispatch = _next_dispatch(websocket)
    execution, _ = _accept(websocket, seed, dispatch)
    return dispatch, execution


def test_cancel_is_resent_when_the_worker_registers_again(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    with api_process(migrated_engine, broker, publish=False) as client:
        with _connect(client) as websocket:
            dispatch, execution = _run_without_broker(client, websocket, seed, broker)
        _cancel(client, migrated_engine, seed.job_id)  # while it is away

        with _connect(client) as websocket:
            _register(
                websocket,
                seed.worker_id,
                features=CANCEL_FEATURES,
                active_execution_ids=[execution["execution_id"]],
            )
            assert _answer(websocket, "job.cancel")["lease_id"] == dispatch["lease_id"]


def test_old_worker_is_not_sent_cancel_and_its_result_is_recorded(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with _connect(api_client) as websocket:
        dispatch, execution = _run(api_client, websocket, seed, features=FEATURES)
        _cancel(api_client, migrated_engine, seed.job_id)
        _wait_until(  # the publisher and the consumer have had their turn
            migrated_engine,
            lambda session: (
                session.scalars(
                    select(OutboxEvent.status).where(
                        OutboxEvent.event_type == "job.cancel_requested"
                    )
                ).one()
                == "published"
            ),
        )
        _beat(websocket, migrated_engine, seed, 0.1, [dispatch["lease_id"]])
        _nothing_more(websocket, seed)

        _send(websocket, seed, "job.completed", _report("job.completed", execution))
        _answer(websocket, "job.report.ack")

    assert _job(migrated_engine, seed.job_id).status == "SUCCEEDED"


def test_cancel_requests_are_found_only_for_this_worker_and_tenant(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    factory = create_session_factory(migrated_engine)
    with _connect(api_client) as websocket:
        dispatch, execution = _run(api_client, websocket, seed)
        lease_ids = [UUID(dispatch["lease_id"])]
        execution_ids = [UUID(execution["execution_id"])]
        with Session(migrated_engine) as session:
            tenant_id = session.get_one(Job, seed.job_id).tenant_id
            colleague = make_worker(session, session.get_one(Tenant, tenant_id)).id
            session.commit()
        own = WorkerPrincipal(tenant_id, seed.worker_id, uuid4())

        assert find_cancel_requests(factory, own, lease_ids=lease_ids) == []
        _cancel(api_client, migrated_engine, seed.job_id)

        [by_lease] = find_cancel_requests(factory, own, lease_ids=lease_ids)
        [by_execution] = find_cancel_requests(factory, own, execution_ids=execution_ids)
        assert by_lease == by_execution
        assert str(by_lease.job_id) == dispatch["job_id"]
        assert find_cancel_requests(factory, own) == []
        assert find_cancel_requests(factory, own, lease_ids=[uuid4()]) == []
        for other in (
            WorkerPrincipal(tenant_id, colleague, uuid4()),
            WorkerPrincipal(uuid4(), seed.worker_id, uuid4()),
        ):
            assert find_cancel_requests(factory, other, lease_ids=lease_ids) == []


def test_a_heartbeat_does_not_wait_for_a_locked_job(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with _connect(api_client) as websocket:
        dispatch, _ = _run(api_client, websocket, seed)
        _cancel(api_client, migrated_engine, seed.job_id)
        _answer(websocket, "job.cancel")
        answers: list[Any] = []
        reading = threading.Thread(
            target=lambda: answers.append(_answer(websocket, "job.cancel")), daemon=True
        )
        with Session(migrated_engine) as holder:
            holder.scalars(select(Job).with_for_update()).one()
            _beat(websocket, migrated_engine, seed, 0.1, [dispatch["lease_id"]])
            reading.start()
            reading.join(5)
            answered_while_locked = len(answers)
        reading.join(5)
    assert answered_while_locked == 1


# ------------------------------------------------------------ what the worker says


@pytest.mark.parametrize("workflow_started", [True, False])
def test_a_stopped_job_is_cancelled(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, workflow_started: bool
) -> None:
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _cancel(api_client, migrated_engine, seed.job_id)
        _answer(websocket, "job.cancel")
        report = _envelope(
            seed.worker_id,
            "job.cancelled",
            _stopped(execution, workflow_started=workflow_started),
        )
        websocket.send_text(report)
        assert _answer(websocket, "job.report.ack") == {
            "message_id": json.loads(report)["message_id"],
            "job_id": str(seed.job_id),
        }
        version = _job(migrated_engine, seed.job_id).version
        websocket.send_text(report)  # sent again after a lost acknowledgement
        _answer(websocket, "job.report.ack")

    job = _job(migrated_engine, seed.job_id)
    assert (job.status, job.version) == ("CANCELLED", version)
    assert job.current_lease_id is None and job.finished_at is not None
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert attempt.status == "CANCELLED"
    assert attempt.outcome_unknown is workflow_started
    assert attempt.error_code == (
        "CANCELLED_DURING_RUN" if workflow_started else "CANCELLED_BEFORE_START"
    )
    assert attempt.finished_at is not None
    assert _events(migrated_engine, seed.job_id)[-2:] == [
        "job.cancel_requested",
        "job.cancelled",
    ]


@pytest.mark.parametrize("change", ["execution_id", "dispatch_id", "lease_id"])
def test_a_stop_report_for_another_run_changes_nothing(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, change: str
) -> None:
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _cancel(api_client, migrated_engine, seed.job_id)
        _answer(websocket, "job.cancel")
        _send(
            websocket,
            seed,
            "job.cancelled",
            _stopped({**execution, change: str(uuid4())}),
        )
        _answer(websocket, "job.report.ack")

    assert _job(migrated_engine, seed.job_id).status == "CANCEL_REQUESTED"


def test_a_stop_report_nobody_asked_for_changes_nothing(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _send(websocket, seed, "job.cancelled", _stopped(execution))
        _answer(websocket, "job.report.ack")

    assert _job(migrated_engine, seed.job_id).status == "RUNNING"


@pytest.mark.parametrize(
    ("message_type", "error_code", "expected", "unknown"),
    [
        ("job.completed", None, "SUCCEEDED", False),
        ("job.failed", "WORKFLOW_ERROR", "FAILED", False),
        # Cut short, and the report does not say the workflow had not begun.
        ("job.failed", "WORKER_SHUTDOWN", "FAILED", True),
        ("job.failed", "JOB_TIMEOUT", "TIMED_OUT", True),
    ],
)
def test_result_after_cancel_is_recorded(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    message_type: str,
    error_code: str | None,
    expected: str,
    unknown: bool,
) -> None:
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        _cancel(api_client, migrated_engine, seed.job_id)
        _answer(websocket, "job.cancel")
        report = _report(message_type, execution)
        if error_code is not None:
            report["error_code"] = error_code
        _send(websocket, seed, message_type, report)
        _answer(websocket, "job.report.ack")
        # The worker's late answer to the cancel does not undo it.
        _send(websocket, seed, "job.cancelled", _stopped(execution))
        _answer(websocket, "job.report.ack")

    job = _job(migrated_engine, seed.job_id)
    assert job.status == expected
    assert job.current_lease_id is None
    assert job.result_payload == report.get("result")
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert attempt.status == expected
    assert attempt.error_code == error_code
    assert attempt.outcome_unknown is unknown


def test_a_result_for_a_run_that_was_never_granted_is_refused(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _cancel(api_client, migrated_engine, seed.job_id)
        _answer(websocket, "job.cancel")  # the worker may be waiting for the grant
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        _send(websocket, seed, "job.completed", _report("job.completed", execution))
        _answer(websocket, "job.report.ack")
        assert _job(migrated_engine, seed.job_id).status == "CANCEL_REQUESTED"
        # What a worker really does: hand it back.
        _send(
            websocket, seed, "job.rejected", {**_lease(dispatch), "reason": "cancelled"}
        )
        _answer(websocket, "job.report.ack")

    assert _job(migrated_engine, seed.job_id).status == "CANCELLED"
    assert _attempts(migrated_engine, seed.job_id)[0].outcome_unknown is False


@pytest.mark.parametrize("error_code", ["EXECUTION_ERROR", "JOB_TIMEOUT"])
@pytest.mark.parametrize("cancelled", [True, False], ids=["cancelled", "not cancelled"])
def test_a_failure_of_a_run_that_was_never_granted(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    error_code: str,
    cancelled: bool,
) -> None:
    """Nothing ran, so a pending cancel is done; refusing it would strand the job."""
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        if cancelled:
            _cancel(api_client, migrated_engine, seed.job_id)
            _answer(websocket, "job.cancel")
        execution = {**_lease(dispatch), "execution_id": str(uuid4())}
        report = {**_report("job.failed", execution), "error_code": error_code}
        _send(websocket, seed, "job.failed", report)
        _answer(websocket, "job.report.ack")

    job = _job(migrated_engine, seed.job_id)
    [attempt] = _attempts(migrated_engine, seed.job_id)
    if cancelled:
        expected, code = "CANCELLED", "CANCELLED_BEFORE_START"
    else:
        expected = "TIMED_OUT" if error_code == "JOB_TIMEOUT" else "FAILED"
        code = error_code
    assert (job.status, attempt.status) == (expected, expected)
    assert (attempt.error_code, attempt.outcome_unknown) == (code, False)
    assert job.current_lease_id is None


# --------------------------------------------------------------------------- races


def _complete(
    engine: Engine, seed: Seed, execution: dict[str, Any]
) -> Callable[[Session], Any]:
    with Session(engine) as session:
        tenant_id = session.get_one(Job, seed.job_id).tenant_id
    now = datetime.now(UTC)
    return lambda session: record_job_completed(
        session,
        tenant_id=tenant_id,
        worker_id=seed.worker_id,
        **{key: UUID(value) for key, value in execution.items()},
        started_at=now,
        finished_at=now,
        result={"ok": True},
        duration_ms=1,
        browser_launch_ms=None,
        session_state=None,
    )


@pytest.mark.parametrize("first", ["cancel", "completion"])
def test_cancel_and_completion_race(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, first: str
) -> None:
    """Whichever takes the job first, the other waits for it and the result is kept."""
    factory = create_session_factory(migrated_engine)
    outcome: list[Any] = []
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed, features=FEATURES)
        complete = _complete(migrated_engine, seed, execution)
        job = _job(migrated_engine, seed.job_id)

        def cancel(session: Session) -> Any:
            return cancel_job(
                session,
                tenant_id=job.tenant_id,
                job_id=job.id,
                expected_version=job.version,
            )

        leader, follower = (
            (cancel, complete) if first == "cancel" else (complete, cancel)
        )

        def follow() -> None:
            try:
                with factory.begin() as session:
                    follower(session)
                outcome.append("applied")
            except Exception as error:  # noqa: BLE001
                outcome.append(type(error).__name__)

        with factory() as holder:
            holder.begin()
            leader(holder)
            pid = cast(
                int,
                holder.connection().exec_driver_sql("SELECT pg_backend_pid()").scalar(),
            )
            waiting = threading.Thread(target=follow)
            waiting.start()
            _wait_until(
                migrated_engine, lambda _: _lock_waiters(migrated_engine, pid) == 1
            )
            assert outcome == []
            holder.commit()
        waiting.join(10)

    assert outcome == (
        ["applied"] if first == "cancel" else ["JobVersionConflictError"]
    )
    done = _job(migrated_engine, seed.job_id)
    assert (done.status, done.result_payload) == ("SUCCEEDED", {"ok": True})


# ----------------------------------------------------------------------- tenancy


def test_cancel_is_tenant_scoped(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session:
        other = make_tenant(session)
        _, workflow = make_workflow(session, other)
        worker = make_worker(session, other)
        theirs = Job(
            tenant_id=other.id,
            workflow_id=workflow.id,
            workflow_version="1.0.0",
            input_payload={},
            status="RUNNING",
            assigned_worker_id=worker.id,
            current_lease_id=uuid4(),
        )
        session.add(theirs)
        session.commit()
        theirs_id, version = theirs.id, theirs.version

    response = api_client.post(
        f"/api/v1/jobs/{theirs_id}/cancel",
        headers={**AUTH, "If-Match": f'"{version}"'},
    )

    assert response.status_code == 404
    assert _job(migrated_engine, theirs_id).status == "RUNNING"
    with Session(migrated_engine) as session:
        assert session.scalars(select(OutboxEvent)).all() == []
        assert session.scalars(select(JobAttempt)).all() == []
