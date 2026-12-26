# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slice 9: suspending and resuming a tenant.

The socket tests run the real publisher loop and consumer against the in-memory broker.
The last test suspends a tenant with the admin command, RabbitMQ, the shipped worker and
Chromium.
"""

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx2
import pytest
from broker_support import FakeBroker
from browserfleet_api import cli, tenants
from browserfleet_api.audit.log import SYSTEM
from browserfleet_api.broker.consumer import plan_dispatch
from browserfleet_api.broker.messages import (
    ControlMessage,
    DispatchMessage,
    classify,
    parse_message,
)
from browserfleet_api.db.models import (
    AuditLog,
    Job,
    JobAttempt,
    Tenant,
    Worker,
    WorkerCredential,
    WorkerPool,
    Workflow,
)
from browserfleet_api.db.session import create_engine, create_session_factory
from browserfleet_api.jobs.service import GrantDecision
from browserfleet_api.scheduler.dispatch import Outcome, run_dispatch_pass
from browserfleet_api.scheduler.expiry import expire_dispatches
from browserfleet_api.scheduler.promotion import promote_due_retries
from browserfleet_api.tenants import StatusChange, resume_tenant, suspend_tenant
from browserfleet_api.workers.protocol import JobAcceptedPayload
from browserfleet_api.workers.service import record_worker_job_accepted
from browserfleet_api.workflow_locks import lock_pool
from database_support import (  # noqa: F401  (fixtures)
    fresh_migrated_engine,
    migrated_engine,
)
from scheduling_support import (
    assign,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
)
from sqlalchemy import Engine, select, text, update
from sqlalchemy.orm import Session
from test_end_to_end import (  # noqa: F401  (fixtures)
    PROMPT_SECONDS,
    _RecordingEnvironment,
    _running_worker,
    _submit_job,
    _wait_for,
    api,
    chromium,
    database_url,
    demo_url,
    environment,
    max_concurrency,
    worker,
    worker_process,
)
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    Seed,
    _assign,
    _lease,
    _lock_waiters,
    _register,
    _wait_until,
    api_client,
    make_schedulable,
    seed,
)
from test_phase5_delivery import _drain_publisher, _settled, _wait
from test_phase5_leases import (
    _answer,
    _attempts,
    _backend_pid,
    _events,
    _expire_lease,
    _job,
    _principal,
)
from test_phase6_cancellation import CANCEL_FEATURES
from test_phase6_loss import _granted, _lose, _silent, _until_closed
from test_phase6_retry import _due, _make_safe
from test_phase11_api_keys import _start, add_key, call
from test_phase11_audit import (  # noqa: F401  (fixtures)
    SLUG,
    World,
    _wait_for_blocked,
    _world,
    world,
)
from test_phase11_worker_credentials import (
    _dispatched,
    _outbox,
    add_credential,
    beat,
    connect,
    is_open,
    new_worker,
    process,
    works,
)

SUSPENDED_ROW = "worker.tenant_suspended"
Change = Callable[..., StatusChange]


def _tenant_of(engine: Engine, worker_id: UUID) -> UUID:
    with Session(engine) as session:
        return session.get_one(Worker, worker_id).tenant_id


def change(engine: Engine, tenant_id: UUID, how: Change) -> StatusChange:
    """As the command does it, from a process that holds no socket."""
    with create_session_factory(engine).begin() as session:
        return how(session, SYSTEM, tenant_id=tenant_id)


def set_status(engine: Engine, tenant_id: UUID, status: str) -> None:
    """With SQL, as it had to be done before."""
    with Session(engine) as session, session.begin():
        session.execute(
            update(Tenant).where(Tenant.id == tenant_id).values(status=status)
        )


def status_of(engine: Engine, tenant_id: UUID) -> str:
    with Session(engine) as session:
        return session.scalars(
            select(Tenant.status).where(Tenant.id == tenant_id)
        ).one()


def actions(engine: Engine) -> list[str]:
    with Session(engine) as session:
        return list(
            session.scalars(select(AuditLog.action).order_by(AuditLog.created_at))
        )


# -------------------------------------------------------------------- the two commands


def test_suspend_and_resume_change_the_status(world: World) -> None:
    connected = world.worker(status="ONLINE", connection_id=uuid4())
    world.worker(status="OFFLINE")
    with world.factory.begin() as session:
        tenant = session.get_one(Tenant, world.tenant_id)
        _, workflow = make_workflow(session, tenant)
        for status in (
            "QUEUED", "RETRY_PENDING", "DISPATCHED", "RUNNING", "CANCEL_REQUESTED",
            "SUCCEEDED",
        ):  # fmt: skip
            make_job(session, tenant, workflow).status = status

    printed = world.cli("suspend-tenant")
    assert status_of(world.engine, world.tenant_id) == "suspended"
    assert f"Tenant '{SLUG}' suspended." in printed
    assert "connections being closed: 1." in printed
    assert "Running jobs: 2." in printed and "Waiting jobs: 3." in printed
    assert "as WORKER_LOST, or as CANCELLED if a cancel was already" in printed
    assert "Not every browser is told to stop" in printed
    assert "disconnected or just connecting" in printed and "job.cancel" in printed
    assert "stop that worker's process" in printed
    ids = {"tenant_id": str(world.tenant_id), "worker_id": str(connected)}
    assert _outbox(world.engine) == [(SUSPENDED_ROW, connected, ids)]
    with world.factory() as session:  # its socket sets it OFFLINE, not the command
        assert session.get_one(Worker, connected).status == "ONLINE"

    printed = world.cli("resume-tenant")
    assert status_of(world.engine, world.tenant_id) == "active"
    assert f"Tenant '{SLUG}' resumed." in printed
    assert "Waiting jobs: 3." in printed and "must be started again" in printed
    assert len(_outbox(world.engine)) == 1
    assert actions(world.engine) == ["tenant.suspended", "tenant.resumed"]


def test_a_repeated_command_changes_and_records_nothing(world: World) -> None:
    assert "is already active" in world.cli("resume-tenant")
    assert actions(world.engine) == [] and _outbox(world.engine) == []

    world.worker(status="ONLINE", connection_id=uuid4())
    world.cli("suspend-tenant")
    assert "was already suspended." in world.cli("suspend-tenant")
    assert status_of(world.engine, world.tenant_id) == "suspended"
    assert actions(world.engine) == ["tenant.suspended"]
    # The socket may still be open, so the holder is told again.
    assert [row[0] for row in _outbox(world.engine)] == [SUSPENDED_ROW] * 2


def test_command_mistakes(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    for name in ("suspend-tenant", "resume-tenant"):
        world.cli(name, slug="missing", code=1)
        assert "'missing' does not exist" in capsys.readouterr().err
        set_status(world.engine, world.tenant_id, "archived")
        world.cli(name, code=1)
        assert "'archived'" in capsys.readouterr().err
        assert status_of(world.engine, world.tenant_id) == "archived"
        with pytest.raises(SystemExit):
            cli.main([name])
    assert actions(world.engine) == [] and _outbox(world.engine) == []


def test_a_failed_audit_insert_suspends_nothing(
    fresh_migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(fresh_migrated_engine, monkeypatch)
    world.worker(status="ONLINE", connection_id=uuid4())
    with fresh_migrated_engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION refuse_audit() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN RAISE EXCEPTION 'refused'; END $$"
            )
        )
        connection.execute(
            text(
                "CREATE TRIGGER refuse_audit BEFORE INSERT ON audit_logs "
                "FOR EACH ROW EXECUTE FUNCTION refuse_audit()"
            )
        )
    with pytest.raises(Exception, match="refused"):
        world.cli("suspend-tenant")
    assert status_of(world.engine, world.tenant_id) == "active"
    assert _outbox(world.engine) == []

    set_status(world.engine, world.tenant_id, "suspended")
    with pytest.raises(Exception, match="refused"):
        world.cli("resume-tenant")
    assert status_of(world.engine, world.tenant_id) == "suspended"


def test_a_held_tenant_row_gives_a_clear_error(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert tenants.LOCK_WAIT == "10s"
    monkeypatch.setattr(tenants, "LOCK_WAIT", "200ms")
    with world.factory() as holder:
        holder.execute(
            select(Tenant.id)
            .where(Tenant.id == world.tenant_id)
            .with_for_update(key_share=True)
        )
        for name in ("suspend-tenant", "resume-tenant"):
            world.cli(name, code=1)
            assert "so nothing was changed; try again" in capsys.readouterr().err
    assert status_of(world.engine, world.tenant_id) == "active"
    assert actions(world.engine) == []


@pytest.mark.parametrize(
    ("first", "second", "changed", "recorded", "ends"),
    [
        (suspend_tenant, suspend_tenant, False, ["suspended"], "suspended"),
        (suspend_tenant, resume_tenant, True, ["suspended", "resumed"], "active"),
    ],
    ids=["suspend twice", "suspend, then resume"],
)
def test_two_suspensions_at_once_leave_one_entry(
    world: World,
    first: Change,
    second: Change,
    changed: bool,
    recorded: list[str],
    ends: str,
) -> None:
    """The second waits for the first, whichever command it is, and then sees it."""
    done: list[StatusChange] = []
    with world.factory() as holder:
        assert first(holder, SYSTEM, tenant_id=world.tenant_id).changed
        thread = _start(
            lambda: done.append(change(world.engine, world.tenant_id, second))
        )
        _wait_for_blocked(world.engine, 1)
        assert done == []
        holder.commit()
    thread.join(15)
    assert [each.changed for each in done] == [changed]
    assert status_of(world.engine, world.tenant_id) == ends
    assert actions(world.engine) == [f"tenant.{name}" for name in recorded]


def test_keys_and_credentials_come_back_except_revoked_ones(world: World) -> None:
    kept_key, lost_key = add_key(world, "job:read"), add_key(world, "job:read")
    worker_id, kept = new_worker(world)
    other_id, lost = new_worker(world)
    call(world, kept_key, "GET", "/jobs", 200)
    assert works(world.engine, kept) and works(world.engine, lost)

    world.cli("suspend-tenant")
    for key in (None, kept_key, lost_key):
        answer = call(world, key, "GET", "/jobs", 401)
        assert answer.json()["error"]["code"] == "INVALID_API_KEY"
    assert not works(world.engine, kept) and not works(world.engine, lost)
    world.cli("revoke-api-key", "--key-id", str(lost_key.id))
    world.cli("revoke-worker-credential", "--worker-id", str(other_id), "--all")

    world.cli("resume-tenant")
    call(world, kept_key, "GET", "/jobs", 200)
    call(world, lost_key, "GET", "/jobs", 401)
    assert works(world.engine, kept) and not works(world.engine, lost)
    assert worker_id != other_id


# --------------------------------------------------------------------- the live socket


def test_the_stored_row_is_a_question_about_the_socket(world: World) -> None:
    """Were it not a control row, no API process would hear of the suspension."""
    connected = world.worker(status="ONLINE", connection_id=uuid4())
    world.cli("suspend-tenant")
    [(event_type, worker_id, payload)] = _outbox(world.engine)
    body = classify(
        row_id=uuid4(),
        aggregate_type="worker",
        aggregate_id=worker_id,
        event_type=event_type,
        payload=payload,
    )
    assert (body.target, body.routing_key, body.kind, body.mandatory) == (
        "dispatch",
        str(connected),
        "control",
        True,
    )
    assert parse_message(body.body) == ControlMessage(
        "credential_revoked", world.tenant_id, connected
    )


@pytest.mark.parametrize("already", [False, True], ids=["active", "suspended by SQL"])
def test_suspending_closes_the_live_socket(
    migrated_engine: Engine, seed: Seed, already: bool
) -> None:
    """After a ``job.cancel`` for each run, in the process that holds the socket."""
    broker = FakeBroker()
    tenant_id = _tenant_of(migrated_engine, seed.worker_id)
    with (
        process(migrated_engine, broker, publish=True),
        process(migrated_engine, broker, publish=False) as holding,
        connect(holding) as websocket,
    ):
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        dispatch = _dispatched(holding, websocket, seed, broker, migrated_engine)
        if already:
            set_status(migrated_engine, tenant_id, "suspended")
        done = change(migrated_engine, tenant_id, suspend_tenant)
        assert done == StatusChange(
            not already, 1, running_jobs=1, waiting_jobs=0, ended_sessions=0
        )
        messages = _until_closed(websocket)
    assert [message["message_type"] for message in messages] == ["job.cancel"]
    assert messages[0]["payload"] == {**_lease(dispatch), "reason": "tenant_suspended"}
    with Session(migrated_engine) as session:
        # Its lease ends the job: nobody can report about it now.
        assert session.get_one(Job, seed.job_id).status == "RUNNING"
        assert session.get_one(Worker, seed.worker_id).connection_id is None


def test_another_tenants_socket_stays_open(migrated_engine: Engine, seed: Seed) -> None:
    broker = FakeBroker()
    with Session(migrated_engine) as session, session.begin():
        tenant = make_tenant(session)
        other_worker = make_worker(session, tenant, name="linux-01", connected=False).id
        _, workflow = make_workflow(session, tenant)
        other_job = make_job(session, tenant, workflow).id
    other = Seed(worker_id=other_worker, job_id=other_job)
    secret = add_credential(migrated_engine, other_worker).secret
    with (
        process(migrated_engine, broker) as client,
        connect(client) as suspended,
        connect(client, secret) as staying,
    ):
        _register(suspended, seed.worker_id)
        _register(staying, other_worker)
        _wait(
            lambda: len({key for queue in broker.queues for key in queue.keys}) == 2,
            "both bindings",
        )
        tenant_id = _tenant_of(migrated_engine, seed.worker_id)
        change(migrated_engine, tenant_id, suspend_tenant)
        assert _until_closed(suspended) == []
        beat(staying, other)
        is_open(staying, other)
        _assign(client, other_job)
        assert _answer(staying, "job.dispatch")["job_id"] == str(other_job)
    assert [row[1] for row in _outbox(migrated_engine) if row[0] == SUSPENDED_ROW] == [
        seed.worker_id
    ]


def test_without_a_publisher_the_heartbeat_closes_the_socket(
    migrated_engine: Engine, seed: Seed
) -> None:
    with (
        process(migrated_engine, FakeBroker(), publish=False) as client,
        connect(client) as websocket,
    ):
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        tenant_id = _tenant_of(migrated_engine, seed.worker_id)
        change(migrated_engine, tenant_id, suspend_tenant)
        is_open(websocket, seed)  # nobody has told this process
        beat(websocket, seed)
        assert _until_closed(websocket) == []


def test_a_late_message_after_the_resume_closes_nothing(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    tenant_id = _tenant_of(migrated_engine, seed.worker_id)
    with (
        process(migrated_engine, broker, publish=False) as client,
        connect(client) as websocket,
    ):
        _register(websocket, seed.worker_id)
        _wait(lambda: any(queue.keys for queue in broker.queues), "the binding")
        change(migrated_engine, tenant_id, suspend_tenant)
        change(migrated_engine, tenant_id, resume_tenant)
        _drain_publisher(migrated_engine, broker)
        _wait(lambda: _settled(broker, 1), "the broker's message to settle")
        beat(websocket, seed)
        is_open(websocket, seed)


def test_a_worker_registering_during_the_suspension_ends_at_its_heartbeat(
    migrated_engine: Engine, seed: Seed
) -> None:
    """It is not connected yet when the command looks, so nobody is told to close it."""
    tenant_id = _tenant_of(migrated_engine, seed.worker_id)
    with (
        process(migrated_engine, FakeBroker()) as client,
        create_session_factory(migrated_engine)() as suspending,
    ):
        done = suspend_tenant(suspending, SYSTEM, tenant_id=tenant_id)
        assert done.open_connections == 0
        with connect(client) as websocket:
            _register(websocket, seed.worker_id)
            suspending.commit()
            assert _outbox(migrated_engine) == []
            beat(websocket, seed)
            assert _until_closed(websocket) == []


# ------------------------------------------------------------------------------- jobs


@pytest.mark.parametrize("resumed", [False, True], ids=["suspended", "resumed"])
@pytest.mark.parametrize("safe", [False, True], ids=["unsafe", "retry_safe"])
def test_the_run_of_a_suspended_tenant_is_lost_or_waits_for_its_retry(
    api_client: Any, migrated_engine: Engine, seed: Seed, safe: bool, resumed: bool
) -> None:
    """Also when the tenant is active again before the lease has run out."""
    tenant_id = _tenant_of(migrated_engine, seed.worker_id)
    if safe:
        _make_safe(migrated_engine, seed.job_id)
    _granted(api_client, migrated_engine, seed)
    change(migrated_engine, tenant_id, suspend_tenant)
    if resumed:
        change(migrated_engine, tenant_id, resume_tenant)

    _silent(migrated_engine, seed.job_id)
    assert _lose(migrated_engine) == 1
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert (attempt.status, attempt.error_code) == ("LOST", "WORKER_LOST")
    assert attempt.outcome_unknown is True
    expected = "RETRY_PENDING" if safe else "FAILED"
    assert _job(migrated_engine, seed.job_id).status == expected
    if safe:
        _due(migrated_engine, seed.job_id)
        factory = create_session_factory(migrated_engine)
        assert promote_due_retries(factory) == int(resumed)


def test_waiting_jobs_are_kept_and_placed_after_the_resume(
    migrated_engine: Engine,
) -> None:
    factory = create_session_factory(migrated_engine)
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(session, tenant)
        _, workflow = make_workflow(session, tenant)
        queued = make_job(session, tenant, workflow).id
        past = datetime.now(UTC) - timedelta(seconds=5)
        retry = make_job(session, tenant, workflow, available_at=past)
        retry.status = "RETRY_PENDING"
        tenant_id, retry_id = tenant.id, retry.id

    done = change(migrated_engine, tenant_id, suspend_tenant)
    assert (done.running_jobs, done.waiting_jobs) == (0, 2)
    assert (promote_due_retries(factory), run_dispatch_pass(factory)) == (0, 0)
    assert _job(migrated_engine, queued).status == "QUEUED"
    assert _job(migrated_engine, retry_id).status == "RETRY_PENDING"

    assert change(migrated_engine, tenant_id, resume_tenant).waiting_jobs == 2
    assert (promote_due_retries(factory), run_dispatch_pass(factory)) == (1, 2)


# -------------------------------------------- a check that came before the suspension


def _suspend_while_it_waits(
    engine: Engine, tenant_id: UUID, hold: Callable[[Session], object], work: Any
) -> list[Any]:
    """Commit a suspension while ``work`` waits for what ``hold`` holds."""
    answers: list[Any] = []
    with Session(engine) as holder:
        hold(holder)
        blocker = _backend_pid(holder)
        thread = _start(lambda: answers.append(work()))
        _wait_until(engine, lambda _: _lock_waiters(engine, blocker) == 1)
        change(engine, tenant_id, suspend_tenant)
        assert answers == []
        holder.commit()
    thread.join(15)
    return answers


@pytest.mark.parametrize("row", ["workflow", "pool", "worker"])
def test_a_job_placed_during_the_suspension_never_runs(
    migrated_engine: Engine, seed: Seed, row: str
) -> None:
    """The scheduler has read the tenant already; the steps after it read it again."""
    factory = create_session_factory(migrated_engine)
    make_schedulable(migrated_engine, seed.worker_id)
    with factory.begin() as session:
        found = session.get_one(Worker, seed.worker_id)
        pool = WorkerPool(tenant_id=found.tenant_id, name="pool", max_concurrency=4)
        session.add(pool)
        session.flush()
        found.pool_id = pool.id
        tenant_id, pool_id, connection_id = (
            found.tenant_id,
            pool.id,
            found.connection_id,
        )
        credential_id = session.scalars(select(WorkerCredential.id)).one()
    assert connection_id is not None

    def hold(session: Session) -> None:
        if row == "pool":
            lock_pool(session, pool_id)
        elif row == "worker":
            session.execute(select(Worker.id).with_for_update())
        else:
            session.execute(select(Workflow.id).with_for_update())

    outcomes = _suspend_while_it_waits(
        migrated_engine,
        tenant_id,
        hold,
        lambda: assign(factory, seed.job_id, seed.worker_id),
    )
    assert outcomes == [Outcome.PLACED]
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert attempt.dispatch_id is not None and attempt.lease_id is not None
    message = DispatchMessage(
        tenant_id, seed.job_id, attempt.dispatch_id, attempt.lease_id, seed.worker_id
    )
    dropped = plan_dispatch(
        factory, message, connection_id=connection_id, credential_id=credential_id
    )
    assert dropped == "the tenant is not active"

    _expire_lease(migrated_engine, seed.job_id)
    assert expire_dispatches(factory) == 1
    job = _job(migrated_engine, seed.job_id)
    assert (job.status, job.dispatch_failures) == ("QUEUED", 0)
    with factory.begin() as session:
        session.execute(update(Job).values(available_at=None))
    assert run_dispatch_pass(factory) == 0
    assert "job.accepted" not in _events(migrated_engine, seed.job_id)
    change(migrated_engine, tenant_id, resume_tenant)
    assert run_dispatch_pass(factory) == 1


def test_a_retry_queued_during_the_suspension_is_not_placed(
    migrated_engine: Engine, seed: Seed
) -> None:
    factory = create_session_factory(migrated_engine)
    make_schedulable(migrated_engine, seed.worker_id)
    with factory.begin() as session:
        job = session.get_one(Job, seed.job_id)
        job.status = "RETRY_PENDING"
        job.available_at = datetime.now(UTC) - timedelta(seconds=5)
        tenant_id = job.tenant_id
    promoted = _suspend_while_it_waits(
        migrated_engine,
        tenant_id,
        lambda session: session.execute(select(Workflow.id).with_for_update()),
        lambda: promote_due_retries(factory),
    )
    assert promoted == [1]
    assert _job(migrated_engine, seed.job_id).status == "QUEUED"
    assert run_dispatch_pass(factory) == 0
    assert _attempts(migrated_engine, seed.job_id) == []
    change(migrated_engine, tenant_id, resume_tenant)
    assert run_dispatch_pass(factory) == 1


def test_an_open_suspension_does_not_hold_up_a_grant(
    migrated_engine: Engine, seed: Seed
) -> None:
    """A grant that waited for it after its checks would give out the run afterwards.

    It does not see the suspension, which has not happened yet, and is stopped as the
    socket closes. Fails when the tenant row is locked with ``FOR UPDATE``.
    """
    factory = create_session_factory(migrated_engine)
    make_schedulable(migrated_engine, seed.worker_id)
    assert assign(factory, seed.job_id, seed.worker_id) is Outcome.PLACED
    with factory() as session:
        attempt = session.scalars(select(JobAttempt)).one()
        assert attempt.dispatch_id is not None and attempt.lease_id is not None
        payload = JobAcceptedPayload(
            job_id=seed.job_id,
            dispatch_id=attempt.dispatch_id,
            lease_id=attempt.lease_id,
            execution_id=uuid4(),
        )
        tenant_id = attempt.tenant_id
    principal = _principal(migrated_engine)
    decisions: list[GrantDecision] = []
    with factory() as suspending:
        assert suspend_tenant(suspending, SYSTEM, tenant_id=tenant_id).changed
        thread = _start(
            lambda: decisions.append(
                record_worker_job_accepted(factory, principal, payload)
            )
        )
        thread.join(10)
        granted_meanwhile = [each.granted for each in decisions]
        suspending.commit()
    thread.join(15)
    assert granted_meanwhile == [True]


# ------------------------------------------------------------------------- end to end


def test_a_suspended_tenants_browser_stops_end_to_end(
    api: httpx2.Client,
    database_url: str,
    worker: UUID,
    environment: _RecordingEnvironment,
    demo_url: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The admin commands, RabbitMQ, the shipped worker and Chromium.

    The tenant's keys are refused meanwhile, so what happens is read from the database.
    """
    caplog.set_level(logging.INFO, logger="browserfleet_worker.client")
    ended = threading.Event()
    stop = environment.stop

    async def stop_and_tell() -> None:
        await stop()
        ended.set()

    # Called only as the worker's client ends.
    monkeypatch.setattr(environment, "stop", stop_and_tell)
    engine = create_engine(database_url)
    try:
        with Session(engine) as session:
            slug = session.scalars(select(Tenant.slug)).one()
        url = demo_url.replace("index.html", "never-loads")
        running = UUID(_submit_job(api, "demo_extraction", url)["id"])
        _wait_for(
            lambda: (
                _job(engine, running).status == "RUNNING" and environment.contexts == 1
            ),
            "the job to be running",
        )
        waiting = UUID(_submit_job(api, "demo_extraction", demo_url)["id"])

        asked = time.monotonic()
        assert cli.main(["suspend-tenant", "--tenant-slug", slug]) == 0
        _wait_for(lambda: environment.contexts_closed == 1, "the browser to close")
        # Well inside the job's own deadline, which is what ended it before.
        assert time.monotonic() - asked < PROMPT_SECONDS
        assert "tenant_suspended" in caplog.text
        assert "connections being closed: 1." in capsys.readouterr().out

        def offline() -> bool:
            with Session(engine) as session:
                return session.get_one(Worker, worker).status == "OFFLINE"

        _wait_for(offline, "the worker to be shown offline")
        assert api.get(f"/api/v1/jobs/{waiting}").status_code == 401
        # It cannot report, so the job waits for its lease to run out.
        assert _job(engine, running).status == "RUNNING"
        assert _job(engine, waiting).status == "QUEUED"
        # Refused as it reconnects, the worker ends, and has to be started again.
        _wait_for(ended.is_set, "the refused worker to end")
        environment.assert_everything_closed()

        assert cli.main(["resume-tenant", "--tenant-slug", slug]) == 0
        second = _RecordingEnvironment()
        with _running_worker(api, second, name="second-worker"):
            _wait_for(
                lambda: _job(engine, waiting).status == "SUCCEEDED",
                "the waiting job to run after the resume",
            )
        second.assert_everything_closed()
    finally:
        engine.dispose()
