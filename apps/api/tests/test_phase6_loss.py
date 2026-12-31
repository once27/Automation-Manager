# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 6 slice 2: a lost worker's runs are ended, and what is not known says so.

Run against PostgreSQL through the real routes, publisher loop and consumer, with
the in-memory broker. The liveness rows are written by hand: the fixtures' API has
no liveness task, so without them the loss pass declares nothing.
"""

import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from browserfleet_api.audit.log import SYSTEM
from browserfleet_api.db.models import (
    ApiInstance,
    Artifact,
    Job,
    JobAttempt,
    JobEvent,
    OutboxEvent,
    Tenant,
    Worker,
    Workflow,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs.categories import ErrorCategory, categorize
from browserfleet_api.jobs.leases import renew_running_leases
from browserfleet_api.jobs.service import (
    fail_undispatchable,
    record_job_completed,
    record_job_progress,
    record_run_lost,
)
from browserfleet_api.liveness import record_alive
from browserfleet_api.scheduler.loss import LossPass
from browserfleet_api.workers import disabling
from browserfleet_api.workers.protocol import JobCompletedPayload
from browserfleet_api.workers.service import (
    WorkerPrincipal,
    find_lost_runs_held,
    find_runs_to_stop,
    record_worker_job_completed,
    set_worker_enabled,
)
from database_support import fresh_migrated_engine  # noqa: F401  (fixture)
from fastapi.testclient import TestClient
from scheduling_support import make_tenant, make_worker, run_dispatch_pass
from sqlalchemy import Engine, delete, event, func, select, update
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    AUTH,
    FEATURES,
    Seed,
    _dispatch,
    _FakeStore,
    _lease,
    _lock_waiters,
    _race_for_job_and_attempt,
    _register,
    _report,
    _wait_until,
    api_client,
    migrated_engine,
    seed,
)
from test_phase5_leases import (
    _accept,
    _answer,
    _attempts,
    _expire_lease,
    _job,
    _operator,
    _send,
)
from test_phase6_cancellation import (
    CANCEL_FEATURES,
    _beat,
    _cancel,
    _connect,
    _nothing_more,
    _run,
)

REPOSITORY_ROOT = Path(__file__).parents[3]


def _alive(
    engine: Engine,
    *,
    since: float = 120,
    seen: float = 0,
    instance_id: UUID | None = None,
) -> UUID:
    """One API process, alive for ``since`` seconds and last seen ``seen`` ago."""
    instance = instance_id or uuid4()
    with Session(engine) as session, session.begin():
        session.execute(delete(ApiInstance).where(ApiInstance.instance_id == instance))
        session.add(
            ApiInstance(
                instance_id=instance,
                alive_since=func.now() - timedelta(seconds=since),
                last_seen_at=func.now() - timedelta(seconds=seen),
            )
        )
    return instance


def _lose(engine: Engine) -> int:
    return LossPass()(create_session_factory(engine))


def _silent(engine: Engine, job_id: UUID) -> None:
    """Its lease has run out, and an API has been there to renew it all along."""
    _expire_lease(engine, job_id)
    _alive(engine)


def _error_codes(client: TestClient, job_id: UUID) -> list[tuple[str, str | None]]:
    items = client.get(f"/api/v1/jobs/{job_id}/events", headers=AUTH).json()["items"]
    return [(item["event_type"], item["payload"].get("error_code")) for item in items]


def _granted(client: TestClient, engine: Engine, seed: Seed) -> dict[str, Any]:
    """A granted run whose socket is closed again: the worker has gone silent."""
    with _connect(client) as websocket:
        _, execution = _run(client, websocket, seed)
        websocket.close()
    return execution


# ------------------------------------------------------------------------- the pass


def test_silent_worker_is_lost_after_its_lease(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _granted(api_client, migrated_engine, seed)
    _alive(migrated_engine)

    assert _lose(migrated_engine) == 0  # still inside its lease
    assert _job(migrated_engine, seed.job_id).status == "RUNNING"

    _silent(migrated_engine, seed.job_id)
    assert _lose(migrated_engine) == 1

    job = _job(migrated_engine, seed.job_id)
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (job.status, attempt.status) == ("FAILED", "LOST")
    assert attempt.error_code == "WORKER_LOST"
    assert attempt.error_message
    assert job.current_lease_id is None
    assert job.assigned_worker_id == seed.worker_id
    assert job.finished_at is not None and attempt.finished_at == job.finished_at
    assert job.dispatch_failures == 0
    with Session(migrated_engine) as session:
        event = session.scalars(
            select(JobEvent).where(
                JobEvent.job_id == seed.job_id, JobEvent.event_type == "job.failed"
            )
        ).one()
        assert (event.source, event.attempt_id) == ("scheduler", attempt.id)
        assert event.payload["error_code"] == "WORKER_LOST"


def test_a_healthy_worker_is_never_lost(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _alive(migrated_engine)
    with _connect(api_client) as websocket:
        dispatch, _ = _run(api_client, websocket, seed)
        for beat in range(3):
            _expire_lease(migrated_engine, seed.job_id)
            _beat(
                websocket,
                migrated_engine,
                seed,
                0.1 * (beat + 1),
                [dispatch["lease_id"]],
            )
            assert _lose(migrated_engine) == 0

    assert _job(migrated_engine, seed.job_id).status == "RUNNING"


def test_lost_attempt_is_marked_outcome_unknown(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _granted(api_client, migrated_engine, seed)
    _silent(migrated_engine, seed.job_id)
    _lose(migrated_engine)

    response = api_client.get(f"/api/v1/jobs/{seed.job_id}/attempts", headers=AUTH)

    [attempt] = response.json()["items"]
    assert (attempt["status"], attempt["outcome_unknown"]) == ("LOST", True)


def test_granted_but_never_started_is_lost(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """``job.started`` is advisory: without it the run may still have happened."""
    _granted(api_client, migrated_engine, seed)
    assert _attempts(migrated_engine, seed.job_id)[0].started_at is None

    _silent(migrated_engine, seed.job_id)

    assert _lose(migrated_engine) == 1
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (attempt.status, attempt.outcome_unknown) == ("LOST", True)


def test_lost_job_with_a_cancel_request_is_cancelled(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with _connect(api_client) as websocket:
        _run(api_client, websocket, seed)
        _cancel(api_client, migrated_engine, seed.job_id)
        websocket.close()
    _silent(migrated_engine, seed.job_id)

    assert _lose(migrated_engine) == 1

    job = _job(migrated_engine, seed.job_id)
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (job.status, attempt.status) == ("CANCELLED", "LOST")
    assert (attempt.error_code, attempt.outcome_unknown) == ("WORKER_LOST", True)
    assert _error_codes(api_client, seed.job_id)[-1] == (
        "job.cancelled",
        "WORKER_LOST",
    )


def test_suspended_tenants_silent_job_is_lost(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _granted(api_client, migrated_engine, seed)
    with Session(migrated_engine) as session, session.begin():
        session.execute(update(Tenant).values(status="suspended"))
    _silent(migrated_engine, seed.job_id)

    assert _lose(migrated_engine) == 1
    assert _job(migrated_engine, seed.job_id).status == "FAILED"


def test_a_lost_job_is_not_requeued(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    factory = create_session_factory(migrated_engine)
    _granted(api_client, migrated_engine, seed)
    _silent(migrated_engine, seed.job_id)
    _lose(migrated_engine)
    with Session(migrated_engine) as session, session.begin():
        make_worker(session, session.scalars(select(Tenant)).one())

    assert run_dispatch_pass(factory) == 0

    assert _job(migrated_engine, seed.job_id).status == "FAILED"
    assert len(_attempts(migrated_engine, seed.job_id)) == 1
    with Session(migrated_engine) as session:
        dispatched = session.scalars(
            select(OutboxEvent).where(OutboxEvent.event_type == "job.dispatched")
        ).all()
        assert len(dispatched) == 1


def test_attempt_without_a_lease_is_never_lost(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _granted(api_client, migrated_engine, seed)
    with Session(migrated_engine) as session, session.begin():
        session.execute(update(JobAttempt).values(lease_expires_at=None))
    _alive(migrated_engine)

    assert _lose(migrated_engine) == 0
    assert _job(migrated_engine, seed.job_id).status == "RUNNING"


def test_a_stale_running_attempt_is_closed(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _granted(api_client, migrated_engine, seed)
    with Session(migrated_engine) as session, session.begin():
        session.execute(update(Job).values(current_lease_id=uuid4()))
    before = _job(migrated_engine, seed.job_id)
    _silent(migrated_engine, seed.job_id)

    assert _lose(migrated_engine) == 1

    job = _job(migrated_engine, seed.job_id)
    assert (job.status, job.version) == ("RUNNING", before.version)
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (attempt.status, attempt.outcome_unknown) == ("LOST", True)


# ------------------------------------------------------------------------ the guard


@pytest.mark.parametrize(
    "instances",
    [
        [],
        [{"since": 30}],
        [{"since": 600, "seen": 20}],  # stopped writing
    ],
    ids=["no API", "just started", "gone"],
)
def test_no_loss_until_an_api_has_been_alive_60s(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    instances: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    factory = create_session_factory(migrated_engine)
    _granted(api_client, migrated_engine, seed)
    _expire_lease(migrated_engine, seed.job_id)
    for instance in instances:
        _alive(migrated_engine, **instance)
    loss = LossPass()

    assert (loss(factory), loss(factory)) == (0, 0)

    # Nor by the step itself, which asks again once it holds the job.
    lose = _lost(migrated_engine, seed)
    with factory.begin() as session:
        assert lose(session) is False
    assert _job(migrated_engine, seed.job_id).status == "RUNNING"
    # Said once, not every second.
    assert caplog.text.count("no API process has been alive") == 1
    _alive(migrated_engine, since=61)
    assert loss(factory) == 1


def test_one_old_api_process_is_enough(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _granted(api_client, migrated_engine, seed)
    _silent(migrated_engine, seed.job_id)
    _alive(migrated_engine, since=1)

    assert _lose(migrated_engine) == 1


def _instance(engine: Engine, instance_id: UUID) -> tuple[float, float]:
    """How many seconds ago the row's process started, and was last seen."""
    with Session(engine) as session:
        row = session.execute(
            select(
                func.extract("epoch", func.now() - ApiInstance.alive_since),
                func.extract("epoch", func.now() - ApiInstance.last_seen_at),
            ).where(ApiInstance.instance_id == instance_id)
        ).one()
    return float(row[0]), float(row[1])


def test_liveness_restarts_after_a_gap(migrated_engine: Engine) -> None:
    factory = create_session_factory(migrated_engine)
    instance = uuid4()

    record_alive(factory, instance)
    assert max(_instance(migrated_engine, instance)) < 5

    _alive(migrated_engine, since=120, seen=10, instance_id=instance)
    record_alive(factory, instance)
    since, seen = _instance(migrated_engine, instance)
    assert since > 119 and seen < 5

    _alive(migrated_engine, since=120, seen=20, instance_id=instance)
    record_alive(factory, instance)
    assert max(_instance(migrated_engine, instance)) < 5


def test_liveness_forgets_processes_unseen_for_a_day(migrated_engine: Engine) -> None:
    factory = create_session_factory(migrated_engine)
    old = _alive(migrated_engine, since=200_000, seen=90_000)
    recent = _alive(migrated_engine, since=200_000, seen=80_000)
    mine = uuid4()

    record_alive(factory, mine)

    with Session(migrated_engine) as session:
        kept = set(session.scalars(select(ApiInstance.instance_id)))
    assert kept == {recent, mine}
    assert old not in kept


def test_control_plane_outage_does_not_fail_the_fleet(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    factory = create_session_factory(migrated_engine)
    with _connect(api_client) as websocket:
        dispatch, _ = _run(api_client, websocket, seed)
        # An outage longer than the lease: the row is as old as the last write.
        process = _alive(migrated_engine, since=600, seen=90)
        _expire_lease(migrated_engine, seed.job_id)
        assert _lose(migrated_engine) == 0

        record_alive(factory, process)  # the API is back, and starts counting again
        assert _lose(migrated_engine) == 0

        _beat(websocket, migrated_engine, seed, 0.1, [dispatch["lease_id"]])
        _alive(migrated_engine, since=61, instance_id=process)
        assert _lose(migrated_engine) == 0

    assert _job(migrated_engine, seed.job_id).status == "RUNNING"


# ---------------------------------------------------------------------------- races


def _backend(session: Session) -> int:
    return cast(
        int, session.connection().exec_driver_sql("SELECT pg_backend_pid()").scalar()
    )


def _tenant_id(engine: Engine, job_id: UUID) -> UUID:
    return _job(engine, job_id).tenant_id


def _renew(engine: Engine, seed: Seed, lease_id: str) -> Callable[[Session], int]:
    tenant_id = _tenant_id(engine, seed.job_id)
    return lambda session: renew_running_leases(
        session,
        tenant_id=tenant_id,
        worker_id=seed.worker_id,
        lease_ids=[UUID(lease_id)],
    )


def _lost(engine: Engine, seed: Seed) -> Callable[[Session], bool]:
    [attempt] = _attempts(engine, seed.job_id)
    return lambda session: record_run_lost(
        session,
        tenant_id=attempt.tenant_id,
        job_id=seed.job_id,
        attempt_id=attempt.id,
    )


def _race(
    engine: Engine,
    leader: Callable[[Session], Any],
    follower: Callable[[Session], Any],
) -> tuple[Any, Any]:
    """Run ``leader`` uncommitted, make ``follower`` wait for it, then commit."""
    factory = create_session_factory(engine)
    outcome: list[Any] = []

    def follow() -> None:
        try:
            with factory.begin() as session:
                outcome.append(follower(session))
        except Exception as error:  # noqa: BLE001
            outcome.append(type(error).__name__)

    with factory() as holder:
        holder.begin()
        first = leader(holder)
        pid = _backend(holder)
        waiting = threading.Thread(target=follow)
        waiting.start()
        _wait_until(engine, lambda _: _lock_waiters(engine, pid) == 1)
        assert outcome == []
        holder.commit()
    waiting.join(10)
    [second] = outcome
    return first, second


@pytest.mark.parametrize("first", ["renewal", "loss"])
def test_renewal_and_loss_race(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, first: str
) -> None:
    """Renewed or lost, never both."""
    execution = _granted(api_client, migrated_engine, seed)
    _silent(migrated_engine, seed.job_id)
    renew = _renew(migrated_engine, seed, execution["lease_id"])
    lose = _lost(migrated_engine, seed)

    leader, follower = (renew, lose) if first == "renewal" else (lose, renew)
    outcome = _race(migrated_engine, leader, follower)

    expected = ("RUNNING", "RUNNING") if first == "renewal" else ("FAILED", "LOST")
    assert outcome == ((1, False) if first == "renewal" else (True, 0))
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (_job(migrated_engine, seed.job_id).status, attempt.status) == expected


def test_loss_is_recorded_once(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """Two schedulers find the same run."""
    _granted(api_client, migrated_engine, seed)
    _silent(migrated_engine, seed.job_id)
    lose = _lost(migrated_engine, seed)

    assert _race(migrated_engine, lose, lose) == (True, False)

    assert _lose(migrated_engine) == 0
    events = [event for event, _ in _error_codes(api_client, seed.job_id)]
    assert events.count("job.failed") == 1


@pytest.mark.parametrize("first", ["report", "loss"])
def test_report_and_loss_race(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, first: str
) -> None:
    """The job lock decides. A report that lost the race is kept on the attempt."""
    execution = _granted(api_client, migrated_engine, seed)
    _silent(migrated_engine, seed.job_id)
    lose = _lost(migrated_engine, seed)
    tenant_id = _tenant_id(migrated_engine, seed.job_id)
    now = datetime.now(UTC)

    def complete(session: Session) -> bool:
        record_job_completed(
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
        return True

    leader, follower = (complete, lose) if first == "report" else (lose, complete)
    outcome = _race(migrated_engine, leader, follower)

    [attempt] = _attempts(migrated_engine, seed.job_id)
    job = _job(migrated_engine, seed.job_id)
    if first == "report":
        assert outcome == (True, False)
        assert (job.status, attempt.status) == ("SUCCEEDED", "SUCCEEDED")
    else:
        assert outcome == (True, True)
        assert (job.status, attempt.status) == ("FAILED", "SUCCEEDED")
        assert job.result_payload is None
        assert attempt.result_payload == {"ok": True}


# ------------------------------------------------------------- what clients can see


def test_events_show_server_error_codes(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with Session(migrated_engine) as session, session.begin():
        fail_undispatchable(session, job=session.get_one(Job, seed.job_id))

    assert _error_codes(api_client, seed.job_id)[-1] == (
        "job.failed",
        "JOB_NOT_DISPATCHABLE",
    )


def test_every_error_code_has_a_category() -> None:
    """Every code the API and the worker write; a new one must be added."""
    written = re.compile(
        r"(?:error_code\W{1,4}|error=\(\s*|failure = \(\s*|_CODE = |_CANCELLED = \()"
        r'"([A-Z]+(?:_[A-Z]+)+)"'
    )
    sources = [
        REPOSITORY_ROOT / "apps/api/browserfleet_api/jobs/service.py",
        REPOSITORY_ROOT / "workers/agent/browserfleet_worker/client.py",
        REPOSITORY_ROOT
        / "workers/agent/browserfleet_worker/agent/execution_manager.py",
    ]
    codes = {
        code for path in sources for code in written.findall(path.read_text("utf-8"))
    }

    assert {
        "DISPATCH_EXHAUSTED",
        "JOB_NOT_DISPATCHABLE",
        "WORKER_LOST",
        "WORKFLOW_ERROR",
        "RESULT_TOO_LARGE",
        "WORKFLOW_NOT_APPROVED",
    } <= codes
    assert [code for code in codes if categorize(code) is ErrorCategory.UNKNOWN] == []
    assert categorize("SOMETHING_A_WORKFLOW_MADE_UP") is ErrorCategory.UNKNOWN
    assert categorize(None) is ErrorCategory.UNKNOWN


# ------------------------------------------------------------- the worker returns


def _lose_a_run(api_client: TestClient, engine: Engine, seed: Seed) -> dict[str, Any]:
    execution = _granted(api_client, engine, seed)
    _silent(engine, seed.job_id)
    assert _lose(engine) == 1
    return execution


def _stop(execution: dict[str, Any]) -> dict[str, Any]:
    return {
        **{key: execution[key] for key in ("job_id", "dispatch_id", "lease_id")},
        "reason": "lease_lost",
    }


def test_returning_worker_is_told_to_stop_a_lost_job(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    execution = _lose_a_run(api_client, migrated_engine, seed)

    with _connect(api_client) as websocket:
        _register(
            websocket,
            seed.worker_id,
            features=CANCEL_FEATURES,
            active_execution_ids=[execution["execution_id"]],
        )
        assert _answer(websocket, "job.cancel") == _stop(execution)


def test_stop_is_repeated(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """A lost message is sent again at each heartbeat that lists the run."""
    execution = _lose_a_run(api_client, migrated_engine, seed)

    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        for cpu in (0.1, 0.2):
            _beat(websocket, migrated_engine, seed, cpu, [execution["lease_id"]])
            assert _answer(websocket, "job.cancel") == _stop(execution)


def test_returning_worker_keeps_a_job_not_yet_declared_lost(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    execution = _granted(api_client, migrated_engine, seed)
    _silent(migrated_engine, seed.job_id)

    with _connect(api_client) as websocket:
        _register(
            websocket,
            seed.worker_id,
            features=CANCEL_FEATURES,
            active_execution_ids=[execution["execution_id"]],
        )
        assert _lose(migrated_engine) == 0
        _nothing_more(websocket, seed)

    assert _job(migrated_engine, seed.job_id).status == "RUNNING"


def test_worker_without_cancel_is_sent_nothing(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    execution = _lose_a_run(api_client, migrated_engine, seed)

    with _connect(api_client) as websocket:
        _register(
            websocket,
            seed.worker_id,
            features=FEATURES,
            active_execution_ids=[execution["execution_id"]],
        )
        _send(
            websocket,
            seed,
            "worker.heartbeat",
            {
                "status": "BUSY",
                "active_lease_ids": [execution["lease_id"]],
                "free_concurrency": 1,
            },
        )
        _nothing_more(websocket, seed)


def test_stop_lookup_is_tenant_scoped(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    execution = _lose_a_run(api_client, migrated_engine, seed)
    factory = create_session_factory(migrated_engine)
    with Session(migrated_engine) as session, session.begin():
        mine = session.scalars(select(Tenant)).one()
        other = make_tenant(session)
        neighbour = make_worker(session, mine)
        stranger = make_worker(session, other)
        principals = [
            WorkerPrincipal(mine.id, neighbour.id, uuid4()),
            WorkerPrincipal(other.id, stranger.id, uuid4()),
            WorkerPrincipal(other.id, seed.worker_id, uuid4()),
        ]
        owner = WorkerPrincipal(mine.id, seed.worker_id, uuid4())
    leases = [UUID(execution["lease_id"])]

    assert [
        find_lost_runs_held(factory, principal, lease_ids=leases)
        for principal in principals
    ] == [[], [], []]
    assert len(find_lost_runs_held(factory, owner, lease_ids=leases)) == 1


def test_stop_lookup_reads_the_lost_runs_index(fresh_migrated_engine: Engine) -> None:
    """It runs after every busy heartbeat, so it must not scan all attempts."""
    # A schema of its own: statistics left by other tests' rows change the plan.
    migrated_engine = fresh_migrated_engine
    emitted: list[tuple[str, dict[str, Any]]] = []

    def keep(*args: Any) -> None:
        emitted.append((args[2], args[3]))

    event.listen(migrated_engine, "before_cursor_execute", keep)
    try:
        find_lost_runs_held(
            create_session_factory(migrated_engine),
            WorkerPrincipal(uuid4(), uuid4(), uuid4()),
            lease_ids=[uuid4()],
            execution_ids=[uuid4()],
        )
    finally:
        event.remove(migrated_engine, "before_cursor_execute", keep)
    [(statement, parameters)] = [item for item in emitted if "job_attempts" in item[0]]

    with migrated_engine.connect() as connection:
        # The tables are empty, where a scan would otherwise be cheapest.
        connection.exec_driver_sql("SET LOCAL enable_seqscan = off")
        plan = connection.exec_driver_sql(f"EXPLAIN {statement}", parameters)
        assert "ix_job_attempts_lost" in "\n".join(plan.scalars())


# ----------------------------------------------------------------------- late reports


def _late(
    message_type: str, execution: dict[str, Any], **changes: Any
) -> dict[str, Any]:
    report = {**_report(message_type, execution), **changes}
    if message_type == "job.completed":
        report["result"] = {"confirmation": "A-17"}
    return report


def _deliver(
    client: TestClient, seed: Seed, message_type: str, *reports: dict[str, Any]
) -> None:
    """Reconnect and send what was held, each one acknowledged."""
    with _connect(client) as websocket:
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        for report in reports:
            _send(websocket, seed, message_type, report)
            _answer(websocket, "job.report.ack")


def _cancelled_report(
    execution: dict[str, Any], *, workflow_started: bool
) -> dict[str, Any]:
    return {
        **execution,
        "finished_at": datetime.now(UTC).isoformat(),
        "workflow_started": workflow_started,
    }


@pytest.mark.parametrize(
    ("message_type", "changes", "status", "error_code", "unknown"),
    [
        ("job.completed", {}, "SUCCEEDED", None, False),
        (
            "job.failed",
            {"error_code": "WORKFLOW_ERROR"},
            "FAILED",
            "WORKFLOW_ERROR",
            False,
        ),
        (
            "job.cancelled",
            {"workflow_started": True},
            "CANCELLED",
            "CANCELLED_DURING_RUN",
            True,
        ),
        (
            "job.cancelled",
            {"workflow_started": False},
            "CANCELLED",
            "CANCELLED_BEFORE_START",
            False,
        ),
        ("job.rejected", {}, "REJECTED", "DISPATCH_REJECTED", False),
    ],
    ids=["completed", "failed", "stopped", "stopped-before", "rejected"],
)
def test_late_result_is_recorded_on_the_lost_attempt(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    message_type: str,
    changes: dict[str, Any],
    status: str,
    error_code: str | None,
    unknown: bool,
) -> None:
    execution = _lose_a_run(api_client, migrated_engine, seed)
    before = _job(migrated_engine, seed.job_id)
    report = (
        _cancelled_report(execution, **changes)
        if message_type == "job.cancelled"
        else _late(message_type, execution, **changes)
    )

    _deliver(api_client, seed, message_type, report)

    job = _job(migrated_engine, seed.job_id)
    assert (job.status, job.version, job.result_payload) == (
        "FAILED",
        before.version,
        None,
    )
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (attempt.status, attempt.error_code, attempt.outcome_unknown) == (
        status,
        error_code,
        unknown,
    )
    assert attempt.finished_at is not None
    listed = api_client.get(f"/api/v1/jobs/{seed.job_id}/attempts", headers=AUTH)
    assert listed.json()["items"][0]["result"] == report.get("result")
    assert _error_codes(api_client, seed.job_id)[-1] == ("job.late_result", None)
    events = api_client.get(f"/api/v1/jobs/{seed.job_id}/events", headers=AUTH)
    assert events.json()["items"][-1]["payload"] == {}


def test_late_report_is_applied_once(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    execution = _lose_a_run(api_client, migrated_engine, seed)
    report = _late("job.completed", execution)

    _deliver(api_client, seed, "job.completed", report, report)
    _deliver(
        api_client,
        seed,
        "job.failed",
        _late("job.failed", execution, error_code="WORKFLOW_ERROR"),
    )

    assert _attempts(migrated_engine, seed.job_id)[0].status == "SUCCEEDED"
    events = [event for event, _ in _error_codes(api_client, seed.job_id)]
    assert events.count("job.late_result") == 1


def test_a_late_rejection_of_a_run_that_began_is_ignored(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    execution = _lose_a_run(api_client, migrated_engine, seed)
    with Session(migrated_engine) as session, session.begin():
        session.execute(update(JobAttempt).values(started_at=func.now()))

    _deliver(api_client, seed, "job.rejected", _late("job.rejected", execution))

    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (attempt.status, attempt.outcome_unknown) == ("LOST", True)


def test_late_report_after_a_retry_touches_only_the_old_attempt(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    execution = _lose_a_run(api_client, migrated_engine, seed)
    retried = api_client.post(
        f"/api/v1/jobs/{seed.job_id}/retry?confirm_unknown_outcome=true",
        headers={**AUTH, "If-Match": f'"{_job(migrated_engine, seed.job_id).version}"'},
    )
    assert retried.status_code == 202, retried.text

    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _accept(websocket, seed, dispatch)
        _send(websocket, seed, "job.completed", _late("job.completed", execution))
        _answer(websocket, "job.report.ack")

    job = _job(migrated_engine, seed.job_id)
    assert (job.status, job.result_payload) == ("RUNNING", None)
    first, second = _attempts(migrated_engine, seed.job_id)
    assert (first.status, second.status) == ("SUCCEEDED", "RUNNING")
    assert str(job.current_lease_id) == dispatch["lease_id"]


@pytest.mark.parametrize(
    "wrong", ["worker", "tenant", "dispatch_id", "lease_id", "execution_id"]
)
def test_late_report_from_another_worker_or_tenant_is_ignored(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, wrong: str
) -> None:
    execution = _lose_a_run(api_client, migrated_engine, seed)
    factory = create_session_factory(migrated_engine)
    with Session(migrated_engine) as session, session.begin():
        mine = session.scalars(select(Tenant)).one()
        principal = WorkerPrincipal(mine.id, seed.worker_id, uuid4())
        if wrong == "worker":
            principal = WorkerPrincipal(mine.id, make_worker(session, mine).id, uuid4())
        elif wrong == "tenant":
            principal = WorkerPrincipal(
                make_tenant(session).id, seed.worker_id, uuid4()
            )
    report = _late("job.completed", execution)
    if wrong in report:
        report[wrong] = str(uuid4())
    payload = JobCompletedPayload.model_validate(report)

    assert record_worker_job_completed(factory, principal, payload) is False

    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (attempt.status, attempt.result_payload) == ("LOST", None)


def test_a_late_report_keeps_its_screenshot(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    cast(Any, api_client.app).state.artifact_store = _FakeStore()
    with _connect(api_client) as websocket:
        dispatch, execution = _run(api_client, websocket, seed)
        websocket.close()
    _silent(migrated_engine, seed.job_id)
    assert _lose(migrated_engine) == 1
    offered = dispatch["screenshot_upload"]["artifact_id"]

    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        _send(
            websocket,
            seed,
            "job.completed",
            {**_late("job.completed", execution), "artifact_ids": [offered]},
        )
        _answer(websocket, "job.report.ack")
        _wait_until(
            migrated_engine,
            lambda session: session.get(Artifact, UUID(offered)) is not None,
        )


# ------------------------------------------------------------------- interrupted runs


def _failed_run(
    client: TestClient,
    engine: Engine,
    seed: Seed,
    error_code: str,
    **fields: Any,
) -> JobAttempt:
    with _connect(client) as websocket:
        _, execution = _run(client, websocket, seed)
        report = {
            **_report("job.failed", execution),
            "error_code": error_code,
            **fields,
        }
        _send(websocket, seed, "job.failed", report)
        _answer(websocket, "job.report.ack")
    [attempt] = _attempts(engine, seed.job_id)
    return attempt


INTERRUPTIONS = ["WORKER_SHUTDOWN", "JOB_TIMEOUT", "EXECUTION_ERROR"]


@pytest.mark.parametrize("error_code", INTERRUPTIONS)
def test_interrupted_run_is_outcome_unknown(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, error_code: str
) -> None:
    attempt = _failed_run(
        api_client, migrated_engine, seed, error_code, workflow_started=True
    )

    assert (attempt.error_code, attempt.outcome_unknown) == (error_code, True)


@pytest.mark.parametrize("error_code", INTERRUPTIONS)
def test_interrupted_before_the_workflow_is_known(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, error_code: str
) -> None:
    attempt = _failed_run(
        api_client, migrated_engine, seed, error_code, workflow_started=False
    )

    assert attempt.outcome_unknown is False


@pytest.mark.parametrize("error_code", INTERRUPTIONS)
def test_report_without_the_field_is_treated_as_started(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, error_code: str
) -> None:
    attempt = _failed_run(api_client, migrated_engine, seed, error_code)

    assert attempt.outcome_unknown is True


@pytest.mark.parametrize(
    "error_code", ["WORKFLOW_ERROR", "RESULT_TOO_LARGE", "SOMETHING_ELSE"]
)
def test_a_failure_the_worker_saw_through_is_known(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, error_code: str
) -> None:
    attempt = _failed_run(
        api_client, migrated_engine, seed, error_code, workflow_started=True
    )

    assert attempt.outcome_unknown is False


@pytest.mark.parametrize("workflow_started", [True, False])
def test_a_late_interrupted_report_keeps_what_it_says(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, workflow_started: bool
) -> None:
    execution = _lose_a_run(api_client, migrated_engine, seed)

    _deliver(
        api_client,
        seed,
        "job.failed",
        _late(
            "job.failed",
            execution,
            error_code="WORKER_SHUTDOWN",
            workflow_started=workflow_started,
        ),
    )

    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (attempt.status, attempt.outcome_unknown) == ("FAILED", workflow_started)


# ------------------------------------------------------------------- manual retry


def _retry(
    client: TestClient, engine: Engine, job_id: UUID, query: str = "", version: int = 0
) -> Any:
    current = version or _job(engine, job_id).version
    return client.post(
        f"/api/v1/jobs/{job_id}/retry{query}",
        headers={**AUTH, "If-Match": f'"{current}"'},
    )


CONFIRM = "?confirm_unknown_outcome=true"


def test_retry_of_an_uncertain_job_needs_confirmation(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _lose_a_run(api_client, migrated_engine, seed)
    before = _job(migrated_engine, seed.job_id)

    for query in ("", "?confirm_unknown_outcome=false"):
        refused = _retry(api_client, migrated_engine, seed.job_id, query)
        assert refused.status_code == 409, refused.text
        assert refused.json()["error"]["code"] == "OUTCOME_UNKNOWN"
    stale = _retry(api_client, migrated_engine, seed.job_id, version=before.version - 1)
    assert stale.status_code == 412
    job = _job(migrated_engine, seed.job_id)
    assert (job.status, job.version, job.max_attempts) == (
        "FAILED",
        before.version,
        before.max_attempts,
    )

    confirmed = _retry(api_client, migrated_engine, seed.job_id, CONFIRM)

    assert confirmed.status_code == 202, confirmed.text
    assert _job(migrated_engine, seed.job_id).status == "QUEUED"


def test_a_late_report_that_settles_the_outcome_lifts_the_confirmation(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    execution = _lose_a_run(api_client, migrated_engine, seed)
    _deliver(
        api_client,
        seed,
        "job.cancelled",
        _cancelled_report(execution, workflow_started=False),
    )

    assert _retry(api_client, migrated_engine, seed.job_id).status_code == 202


def test_retry_after_a_late_success_needs_confirmation(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    execution = _lose_a_run(api_client, migrated_engine, seed)
    _deliver(api_client, seed, "job.completed", _late("job.completed", execution))

    refused = _retry(api_client, migrated_engine, seed.job_id)

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "OUTCOME_UNKNOWN"
    assert _job(migrated_engine, seed.job_id).status == "FAILED"
    confirmed = _retry(api_client, migrated_engine, seed.job_id, CONFIRM)
    assert confirmed.status_code == 202, confirmed.text


def test_a_late_success_counts_also_after_a_later_run_that_failed(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    execution = _lose_a_run(api_client, migrated_engine, seed)
    assert _retry(api_client, migrated_engine, seed.job_id, CONFIRM).status_code == 202
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        second, _ = _accept(websocket, seed, dispatch)
        _send(websocket, seed, "job.completed", _late("job.completed", execution))
        _answer(websocket, "job.report.ack")
        _send(
            websocket,
            seed,
            "job.failed",
            {**_report("job.failed", second), "error_code": "SOMETHING_ELSE"},
        )
        _answer(websocket, "job.report.ack")
    assert [a.status for a in _attempts(migrated_engine, seed.job_id)] == [
        "SUCCEEDED",
        "FAILED",
    ]

    refused = _retry(api_client, migrated_engine, seed.job_id)

    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "OUTCOME_UNKNOWN"


def test_a_dispatch_that_never_ran_does_not_hide_an_unknown_outcome(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _lose_a_run(api_client, migrated_engine, seed)
    assert _retry(api_client, migrated_engine, seed.job_id, CONFIRM).status_code == 202
    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        dispatch = _dispatch(api_client, websocket, seed.job_id)
        _send(websocket, seed, "job.rejected", {**_lease(dispatch), "reason": "busy"})
        _answer(websocket, "job.report.ack")
    with Session(migrated_engine) as session, session.begin():
        session.execute(update(Job).values(status="FAILED"))  # as exhaustion would
    assert [a.status for a in _attempts(migrated_engine, seed.job_id)] == [
        "LOST",
        "REJECTED",
    ]

    refused = _retry(api_client, migrated_engine, seed.job_id)

    assert refused.json()["error"]["code"] == "OUTCOME_UNKNOWN"


def test_retry_of_a_known_failure_needs_no_confirmation(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _failed_run(
        api_client,
        migrated_engine,
        seed,
        "SOMETHING_ELSE",
        workflow_started=True,
    )

    assert _retry(api_client, migrated_engine, seed.job_id).status_code == 202


@pytest.mark.parametrize("retry_safe", [False, True])
@pytest.mark.parametrize(
    "error_code", ["WORKFLOW_ERROR", "RESULT_TOO_LARGE", "RESULT_NOT_SERIALIZABLE"]
)
def test_retry_after_the_workflow_ran_asks_unless_it_is_safe_to_repeat(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    error_code: str,
    retry_safe: bool,
) -> None:
    with Session(migrated_engine) as session, session.begin():
        session.execute(update(Workflow).values(retry_safe=retry_safe))
    _failed_run(
        api_client, migrated_engine, seed, error_code, workflow_started=True
    )
    # A retry_safe version is first repeated by itself, and then ends as this did.
    with Session(migrated_engine) as session, session.begin():
        session.execute(update(Job).values(status="FAILED"))

    answer = _retry(api_client, migrated_engine, seed.job_id)

    if retry_safe:
        assert answer.status_code == 202, answer.text
        return
    assert answer.status_code == 409, answer.text
    assert answer.json()["error"]["code"] == "OUTCOME_UNKNOWN"
    confirmed = _retry(api_client, migrated_engine, seed.job_id, CONFIRM)
    assert confirmed.status_code == 202, confirmed.text


def test_a_disabled_workflow_is_refused_before_the_outcome_is_asked_about(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _lose_a_run(api_client, migrated_engine, seed)
    with Session(migrated_engine) as session, session.begin():
        session.execute(update(Workflow).values(enabled=False))

    for query in ("", CONFIRM):
        refused = _retry(api_client, migrated_engine, seed.job_id, query)
        assert refused.json()["error"]["code"] == "WORKFLOW_DISABLED"


# ------------------------------------------------------------------ disabled workers


def _until_closed(websocket: Any) -> list[dict[str, Any]]:
    """Everything the server still says on this socket before it closes it."""
    messages: list[dict[str, Any]] = []
    with pytest.raises(WebSocketDisconnect):
        while True:
            messages.append(websocket.receive_json())
    return messages


def _stops(dispatch: dict[str, Any]) -> dict[str, Any]:
    return {**_lease(dispatch), "reason": "worker_disabled"}


def _disable(client: TestClient, engine: Engine, seed: Seed) -> None:
    response = client.post(
        f"/api/v1/workers/{seed.worker_id}/disable", headers=_operator(engine)
    )
    assert response.status_code == 204, response.text


def _set_disabled(engine: Engine, seed: Seed) -> None:
    """As another API process would: the change and its outbox row, nothing sent here."""
    with Session(engine) as session:
        tenant_id = session.get_one(Worker, seed.worker_id).tenant_id
    set_worker_enabled(
        create_session_factory(engine),
        tenant_id=tenant_id,
        worker_id=seed.worker_id,
        enabled=False,
        actor=SYSTEM,
    )


@pytest.mark.parametrize(
    "disable", ["by this process", "by another process"], ids=["route", "broker"]
)
def test_disabling_a_worker_stops_its_runs_before_closing_its_socket(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, disable: str
) -> None:
    with _connect(api_client) as websocket:
        dispatch, _ = _run(api_client, websocket, seed)

        if disable == "by this process":
            _disable(api_client, migrated_engine, seed)
        else:
            _set_disabled(migrated_engine, seed)
        messages = _until_closed(websocket)

    assert messages, "the socket was closed with nothing said"
    assert {message["message_type"] for message in messages} == {"job.cancel"}
    assert messages[0]["payload"] == _stops(dispatch)
    # The job itself is left for the lease to end it.
    assert _job(migrated_engine, seed.job_id).status == "RUNNING"


def test_disabling_a_worker_without_cancel_only_closes_its_socket(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    with _connect(api_client) as websocket:
        _run(api_client, websocket, seed, features=FEATURES)

        _disable(api_client, migrated_engine, seed)

        assert _until_closed(websocket) == []


def test_the_socket_is_closed_even_if_the_runs_cannot_be_read(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*args: object, **kwargs: object) -> list[object]:
        raise ConnectionError("the database went away")

    monkeypatch.setattr(disabling, "find_runs_to_stop", broken)
    with _connect(api_client) as websocket:
        _run(api_client, websocket, seed)

        _disable(api_client, migrated_engine, seed)

        assert _until_closed(websocket) == []


def test_runs_to_stop_are_tenant_scoped(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    factory = create_session_factory(migrated_engine)
    _granted(api_client, migrated_engine, seed)
    with Session(migrated_engine) as session, session.begin():
        mine = session.scalars(select(Tenant)).one().id
        other = make_tenant(session).id

    assert find_runs_to_stop(factory, tenant_id=other, worker_id=seed.worker_id) == []
    assert (
        len(find_runs_to_stop(factory, tenant_id=mine, worker_id=seed.worker_id)) == 1
    )


def test_progress_does_not_deadlock_with_the_loss_of_its_run(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    """The loss locks the job, then the attempt. The event's foreign keys are
    checked in the other order, so the insert must hold the job beforehand."""
    execution = _granted(api_client, migrated_engine, seed)
    _silent(migrated_engine, seed.job_id)
    factory = create_session_factory(migrated_engine)
    tenant_id = _job(migrated_engine, seed.job_id).tenant_id
    lose = _lost(migrated_engine, seed)

    def declare_lost() -> None:
        with factory.begin() as session:
            assert lose(session) is True

    def report_progress() -> None:
        with factory.begin() as session:
            record_job_progress(
                session,
                tenant_id=tenant_id,
                worker_id=seed.worker_id,
                job_id=seed.job_id,
                execution_id=UUID(execution["execution_id"]),
                percent=50,
                message=None,
            )

    raised = _race_for_job_and_attempt(
        migrated_engine, holder=declare_lost, inserter=report_progress
    )

    assert raised == {}
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (_job(migrated_engine, seed.job_id).status, attempt.status) == (
        "FAILED",
        "LOST",
    )
    # It waited for the job, which was no longer running by then.
    events = [event_type for event_type, _ in _error_codes(api_client, seed.job_id)]
    assert "job.progress" not in events
