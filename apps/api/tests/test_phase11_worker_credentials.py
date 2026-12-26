# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slice 1c: listing, rotating and revoking worker credentials.

The socket tests run the real publisher loop and consumer against the in-memory broker;
``test_end_to_end.py`` revokes a credential with RabbitMQ and the shipped worker.
"""

import asyncio
import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from broker_support import FakeBroker, FakeDelivery
from browserfleet_api.api_keys.service import (
    CallerInactiveError,
    CallerKindError,
    revoke_key,
)
from browserfleet_api.audit.log import SYSTEM, Actor
from browserfleet_api.broker.consumer import DeliveryHandler
from browserfleet_api.broker.messages import ControlMessage, classify, parse_message
from browserfleet_api.db.models import (
    ApiKey,
    Job,
    JobAttempt,
    OutboxEvent,
    Tenant,
    User,
    Worker,
    WorkerCredential,
    Workflow,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs.service import GrantDecision
from browserfleet_api.scheduler.dispatch import Outcome
from browserfleet_api.workers import credentials_router, disabling
from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.credentials import (
    revoke_all_credentials,
    revoke_credential,
    rotate_credential,
)
from browserfleet_api.workers.protocol import HeartbeatPayload, JobAcceptedPayload
from browserfleet_api.workers.service import (
    WorkerAuthenticationError,
    WorkerConnectionError,
    WorkerPrincipal,
    authenticate_worker,
    record_heartbeat,
    record_worker_job_accepted,
    register_worker,
)
from database_support import (  # noqa: F401  (fixtures)
    ALEMBIC_INI,
    fresh_migrated_engine,
    migrated_engine,
)
from fastapi.testclient import TestClient
from log_support import Lines, clean_logging, lines  # noqa: F401  (fixtures)
from scheduling_support import assign
from sqlalchemy import Engine, inspect, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    WORKER_CREDENTIAL,
    Seed,
    _assign,
    _envelope,
    _lease,
    _register,
    make_schedulable,
    seed,
)
from test_phase5_delivery import (
    _drain_publisher,
    _FlakySessions,
    _settled,
    _wait,
    api_process,
)
from test_phase5_leases import (
    REGISTRATION,
    _accept,
    _answer,
    _behind_the_worker_row,
    _send,
)
from test_phase6_cancellation import CANCEL_FEATURES
from test_phase6_loss import _until_closed
from test_phase11_api_keys import (
    UNKNOWN,
    _start,
    add_key,
    call,
    refused,
    soon,
)
from test_phase11_audit import (  # noqa: F401  (fixtures)
    MARK,
    SLUG,
    World,
    _add_tenant,
    _wait_for_blocked,
    _world,
    world,
)

OPERATOR = Actor("cli", label="a@b")
REVISION = "e4b1d7a90c36"
OLD_INDEX = "uq_worker_credentials_active_worker"
NEW_INDEX = "uq_worker_credentials_current_worker"


@dataclass(frozen=True, slots=True)
class Credential:
    id: UUID
    secret: str


def add_credential(engine: Engine, worker_id: UUID, **values: Any) -> Credential:
    """A credential made behind the API's back."""
    raw = f"bfw_{uuid4().hex}"
    with Session(engine) as session, session.begin():
        row = WorkerCredential(
            tenant_id=session.get_one(Worker, worker_id).tenant_id,
            worker_id=worker_id,
            key_prefix=raw[:16],
            secret_hash=hashlib.sha256(raw.encode()).hexdigest(),
            **values,
        )
        session.add(row)
        session.flush()
        return Credential(row.id, raw)


def new_worker(world: World, **values: Any) -> tuple[UUID, Credential]:
    worker_id = world.worker(**values)
    return worker_id, add_credential(world.engine, worker_id)


def path(worker_id: object, rest: str = "") -> str:
    return f"/workers/{worker_id}/credentials{rest}"


def rotate(world: World, worker_id: UUID, overlap: int) -> Credential:
    body = {"overlap_seconds": overlap}
    answer = world.http("POST", path(worker_id, "/rotate"), 201, json=body)
    assert answer.headers["Cache-Control"] == "no-store"
    found = answer.json()
    return Credential(UUID(found["worker_credential"]["id"]), found["secret"])


def works(engine: Engine, credential: Credential) -> bool:
    """Whether a worker could connect with it."""
    try:
        principal = authenticate_worker(
            create_session_factory(engine), credential.secret
        )
    except WorkerAuthenticationError:
        return False
    assert principal.credential_id == credential.id
    return True


def stored(engine: Engine, credential: Credential) -> WorkerCredential:
    with Session(engine) as session:
        return session.get_one(WorkerCredential, credential.id)


def everything(engine: Engine) -> list[Any]:
    """Every credential, outbox row and audit row; not when a credential was used."""
    found: list[Any] = []
    with engine.connect() as connection:
        for table, but in (
            ("worker_credentials", "last_used_at"),
            ("workers", ""),
            ("outbox_events", ""),
            ("audit_logs", ""),
        ):
            query = f"SELECT to_jsonb(t) - '{but}' FROM {table} t ORDER BY id"
            found += connection.execute(text(query)).scalars()
    return found


def _outbox(engine: Engine) -> list[tuple[str, UUID, dict[str, Any]]]:
    with Session(engine) as session:
        return [
            (row.event_type, row.aggregate_id, row.payload)
            for row in session.scalars(select(OutboxEvent))
        ]


# ------------------------------------------------------------------- rotate and list


def test_both_credentials_work_during_the_overlap(world: World) -> None:
    worker_id, old = new_worker(world)
    before = datetime.now(UTC)
    new = rotate(world, worker_id, 3600)
    after = datetime.now(UTC)
    ends = stored(world.engine, old).expires_at
    hour = timedelta(hours=1)
    assert ends is not None and before + hour <= ends <= after + hour
    assert works(world.engine, old) and works(world.engine, new)
    assert _outbox(world.engine) == []  # nobody has to be cut off

    page = world.http("GET", path(worker_id), 200).json()
    assert (page["limit"], page["offset"]) == (100, 0)
    first, second = page["items"]
    assert set(first) == {
        "id",
        "key_prefix",
        "status",
        "created_at",
        "last_used_at",
        "expires_at",
        "revoked_at",
    }
    assert (first["id"], first["key_prefix"]) == (str(old.id), old.secret[:16])
    assert (first["status"], first["revoked_at"]) == ("active", None)
    assert first["expires_at"].endswith("Z") and first["last_used_at"].endswith("Z")
    assert (second["id"], second["status"]) == (str(new.id), "active")
    assert second["expires_at"] is None

    with Session(world.engine) as session, session.begin():
        row = session.get_one(WorkerCredential, old.id)
        row.expires_at = soon(seconds=-1)
    assert not works(world.engine, old) and works(world.engine, new)
    items = world.http("GET", path(worker_id), 200).json()["items"]
    assert [item["status"] for item in items] == ["expired", "active"]
    page = world.http("GET", path(worker_id, "?limit=1&offset=1"), 200).json()
    assert [item["id"] for item in page["items"]] == [str(new.id)]


def test_no_overlap_revokes_every_earlier_credential(world: World) -> None:
    worker_id, first = new_worker(world)
    second = rotate(world, worker_id, 600)
    third = rotate(world, worker_id, 0)
    assert [works(world.engine, each) for each in (first, second, third)] == [
        False,
        False,
        True,
    ]
    assert stored(world.engine, first).revoked_at is not None
    ids = {"tenant_id": str(world.tenant_id), "worker_id": str(worker_id)}
    assert _outbox(world.engine) == [("worker.credential_revoked", worker_id, ids)]


def test_a_rotation_can_be_repeated_after_a_lost_answer(world: World) -> None:
    worker_id, used = new_worker(world)
    lost = rotate(world, worker_id, 3600)
    ends = stored(world.engine, used).expires_at
    new = rotate(world, worker_id, 7200)
    assert all(works(world.engine, each) for each in (used, lost, new))
    # Repeating never gives the one in use more time, and none is left without an end.
    assert stored(world.engine, used).expires_at == ends
    assert stored(world.engine, lost).expires_at is not None
    assert stored(world.engine, new).expires_at is None


def test_an_overlap_never_prolongs_a_credential(world: World) -> None:
    worker_id = world.worker()
    ends = soon(minutes=1)
    old = add_credential(world.engine, worker_id, expires_at=ends)
    rotate(world, worker_id, 604800)
    assert stored(world.engine, old).expires_at == ends


@pytest.mark.parametrize("status", ["DISABLED", "DRAINING", "ONLINE", "OFFLINE"])
def test_rotation_works_in_every_state_of_the_worker(world: World, status: str) -> None:
    worker_id, old = new_worker(world, status=status)
    new = rotate(world, worker_id, 0)
    assert not works(world.engine, old)
    # A disabled worker stays cut off until somebody enables it.
    assert works(world.engine, new) == (status != "DISABLED")
    with Session(world.engine) as session:
        assert session.get_one(Worker, worker_id).status == status


def test_a_worker_with_no_credential_left_gets_a_new_one(world: World) -> None:
    worker_id, old = new_worker(world)
    world.http("POST", path(worker_id, f"/{old.id}/revoke"), 204)
    revoked = stored(world.engine, old).revoked_at
    new = rotate(world, worker_id, 60)
    assert works(world.engine, new) and not works(world.engine, old)
    assert stored(world.engine, old).revoked_at == revoked


@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        {"overlap_seconds": None},
        {"overlap_seconds": -1},
        {"overlap_seconds": 604801},
        {"overlap_seconds": 1.5},
        {"overlap_seconds": True},
        {"overlap_seconds": MARK},
        {"overlap_seconds": 0, "expires_at": None},
        {"overlap_seconds": 0, "extra": MARK},
    ],
)
def test_a_bad_rotation_is_refused_without_an_echo(world: World, body: Any) -> None:
    worker_id, _ = new_worker(world)
    before = everything(world.engine)
    answer = world.http("POST", path(worker_id, "/rotate"), 422, json=body)
    assert answer.json()["error"]["code"] == "VALIDATION_ERROR"
    assert MARK not in answer.text
    assert everything(world.engine) == before


# ---------------------------------------------------------------------------- revoke


def test_revoking_ends_one_credential_and_repeating_changes_nothing(
    world: World,
) -> None:
    worker_id, old = new_worker(world)
    new = rotate(world, worker_id, 3600)
    revoke = path(worker_id, f"/{old.id}/revoke")
    world.http("POST", revoke, 204)
    assert not works(world.engine, old) and works(world.engine, new)
    before = everything(world.engine)
    world.http("POST", revoke, 204)
    assert everything(world.engine) == before
    assert [row.action for row in world.rows()] == [
        "worker_credential.rotated",
        "worker_credential.revoked",
    ]
    assert len(_outbox(world.engine)) == 1


def test_an_expired_credential_can_be_revoked(world: World) -> None:
    worker_id = world.worker()
    old = add_credential(world.engine, worker_id, expires_at=soon(seconds=-1))
    world.http("POST", path(worker_id, f"/{old.id}/revoke"), 204)
    assert stored(world.engine, old).revoked_at is not None


def test_another_workers_credential_looks_unknown(world: World) -> None:
    """Of the same tenant. ``test_phase11_tenant_isolation.py`` has other tenants."""
    worker_id, own = new_worker(world)
    _, other = new_worker(world)
    for credential_id in (other.id, UNKNOWN):
        refused(
            world,
            None,
            f"/workers/{worker_id}/credentials/{credential_id}/revoke",
            404,
            "WORKER_CREDENTIAL_NOT_FOUND",
        )
    assert works(world.engine, own) and works(world.engine, other)


def test_errors_come_in_the_documented_order(world: World) -> None:
    worker_id, own = new_worker(world)
    now = datetime.now(UTC)
    small = add_key(world, "worker:read", "worker:write", last_used_at=now)
    maker = add_key(world, "worker:provision", last_used_at=now)
    bad = {"overlap_seconds": -1}
    good = {"overlap_seconds": 0}

    def code(
        key: Any, rest: str, status: int, body: Any, worker: Any = worker_id
    ) -> str:
        answer = call(world, key, "POST", path(worker, rest), status, json=body)
        return answer.json()["error"]["code"]

    nobody = world.client.post(f"/api/v1{path(worker_id, '/rotate')}", json=bad)
    assert nobody.status_code == 401
    # worker:write can disable a worker, not take over its identity.
    assert code(small, "/rotate", 403, bad) == "INSUFFICIENT_SCOPE"
    assert code(small, f"/{own.id}/revoke", 403, None) == "INSUFFICIENT_SCOPE"
    assert code(maker, "/rotate", 422, bad, UNKNOWN) == "VALIDATION_ERROR"
    assert code(maker, "/x/revoke", 422, None) == "VALIDATION_ERROR"
    assert code(maker, "/rotate", 404, good, UNKNOWN) == "WORKER_NOT_FOUND"
    assert code(maker, f"/{own.id}/revoke", 404, None, UNKNOWN) == "WORKER_NOT_FOUND"
    # Reading takes worker:read, and nothing here has changed anything.
    call(world, maker, "GET", path(worker_id), 403)
    call(world, small, "GET", path(worker_id), 200)
    call(world, small, "GET", path(UNKNOWN), 404)
    assert world.rows() == [] and works(world.engine, own)


# ----------------------------------------------------------------------------- races


CHANGES = ("rotate", "revoke", "register")


def _change(change: str, worker_id: UUID, own: Credential) -> tuple[str, Any]:
    return {
        "rotate": (path(worker_id, "/rotate"), {"overlap_seconds": 60}),
        "revoke": (path(worker_id, f"/{own.id}/revoke"), None),
        "register": (
            "/workers/register",
            {
                "worker_name": "w",
                "platform": "linux",
                "environment": "docker",
                "max_concurrency": 1,
            },
        ),
    }[change]


def _post(world: World, key: Any, where: str, body: Any) -> tuple[int, str]:
    answer = world.client.post(
        f"/api/v1{where}", headers={"Authorization": f"Bearer {key.secret}"}, json=body
    )
    code = answer.json()["error"]["code"] if answer.status_code >= 400 else ""
    return answer.status_code, code


@pytest.mark.parametrize("change", CHANGES)
def test_a_key_revoked_meanwhile_changes_nothing(world: World, change: str) -> None:
    worker_id, own = new_worker(world)
    # Used a moment ago, so that authentication writes nothing and does not wait.
    caller = add_key(world, "worker:provision", last_used_at=datetime.now(UTC))
    before = everything(world.engine)
    answers: list[tuple[int, str]] = []
    where, body = _change(change, worker_id, own)
    with world.factory() as session:
        operator = Actor("cli", label="a@b")
        revoke_key(session, operator, tenant_id=world.tenant_id, key_id=caller.id)
        thread = _start(lambda: answers.append(_post(world, caller, where, body)))
        _wait_for_blocked(world.engine, 1)
        session.commit()
    thread.join(15)
    assert answers == [(401, "INVALID_API_KEY")]
    [row] = world.rows()
    assert row.action == "api_key.revoked"
    assert len(everything(world.engine)) == len(before) + 1


@pytest.mark.parametrize("ended", ["revoked", "expired", "suspended"])
@pytest.mark.parametrize("change", ["rotate", "revoke"])
def test_a_key_that_ends_while_the_worker_is_locked_changes_nothing(
    world: World, change: str, ended: str
) -> None:
    worker_id, own = new_worker(world)
    caller = add_key(world, "worker:provision", last_used_at=datetime.now(UTC))
    before = everything(world.engine)
    answers: list[tuple[int, str]] = []
    where, body = _change(change, worker_id, own)
    with world.factory() as holder:
        holder.execute(
            select(Worker.id).where(Worker.id == worker_id).with_for_update()
        )
        thread = _start(lambda: answers.append(_post(world, caller, where, body)))
        _wait_for_blocked(world.engine, 1)
        with world.factory.begin() as session:  # does not wait for the change
            key = update(ApiKey).where(ApiKey.id == caller.id)
            session.execute(
                {
                    "revoked": key.values(revoked_at=datetime.now(UTC)),
                    "expired": key.values(expires_at=soon(seconds=-1)),
                    "suspended": update(Tenant)
                    .where(Tenant.id == world.tenant_id)
                    .values(status="suspended"),
                }[ended]
            )
        holder.rollback()
    thread.join(15)
    assert answers == [(401, "INVALID_API_KEY")]
    assert everything(world.engine) == before


def test_a_rotation_before_the_keys_revocation_names_its_maker(world: World) -> None:
    """So an operator who then reads the log finds every credential it was given."""
    worker_id, _ = new_worker(world)
    caller = add_key(world, "worker:provision")
    done: list[bool] = []

    def revoke() -> None:
        with world.factory.begin() as session:
            revoke_key(session, OPERATOR, tenant_id=world.tenant_id, key_id=caller.id)
        done.append(True)

    with world.factory() as session:
        issued = rotate_credential(
            session,
            Actor("api_key", api_key_id=caller.id),
            tenant_id=world.tenant_id,
            worker_id=worker_id,
            overlap_seconds=0,
        )
        thread = _start(revoke)
        _wait_for_blocked(world.engine, 1)
        session.commit()
    thread.join(15)
    assert done == [True]
    first, second = world.rows()
    assert (first.action, first.actor_api_key_id) == (
        "worker_credential.rotated",
        caller.id,
    )
    assert first.metadata_json["new_credential_id"] == str(issued.credential.id)
    assert second.action == "api_key.revoked"


def test_two_rotations_at_once_leave_one_credential_without_an_end(
    world: World,
) -> None:
    worker_id, _ = new_worker(world)
    made: list[Credential] = []
    with world.factory() as holder:
        holder.execute(
            select(Worker.id).where(Worker.id == worker_id).with_for_update()
        )
        threads: list[threading.Thread] = []
        for count in (1, 2):
            threads.append(_start(lambda: made.append(rotate(world, worker_id, 3600))))
            _wait_for_blocked(world.engine, count)
        holder.rollback()
    for thread in threads:
        thread.join(15)
    assert len(made) == 2 and all(works(world.engine, each) for each in made)
    items = world.http("GET", path(worker_id), 200).json()["items"]
    assert [item["expires_at"] is None for item in items] == [False, False, True]


WORK = ("rotate", "revoke", "revoke all")


def _work(name: str, engine: Engine, seed: Seed) -> Callable[[], object]:
    """A change as another process makes it: nothing is told to a socket here."""
    factory = create_session_factory(engine)
    with factory() as session:
        found = session.scalars(
            select(WorkerCredential)
            .where(WorkerCredential.worker_id == seed.worker_id)
            .order_by(WorkerCredential.created_at)
        ).first()
    assert found is not None
    ids = {"tenant_id": found.tenant_id, "worker_id": seed.worker_id}

    def work() -> object:
        with factory.begin() as session:
            if name == "revoke":
                return revoke_credential(
                    session, OPERATOR, credential_id=found.id, **ids
                )
            if name == "revoke all":
                return revoke_all_credentials(session, OPERATOR, **ids)
            return rotate_credential(session, OPERATOR, overlap_seconds=0, **ids)

    return work


@pytest.mark.parametrize("name", WORK)
def test_the_worker_row_is_locked_before_its_credentials(
    seed: Seed, migrated_engine: Engine, name: str
) -> None:
    """The order of a connecting worker and of a heartbeat (ADR-0008)."""

    def credential_is_free(_: Session) -> None:
        with Session(migrated_engine) as session:
            session.execute(
                select(WorkerCredential.id).with_for_update(nowait=True)
            ).one()

    failures = _behind_the_worker_row(
        migrated_engine, seed, _work(name, migrated_engine, seed), credential_is_free
    )
    assert failures == []


@pytest.mark.parametrize("path_", ["registration", "heartbeat"])
def test_a_worker_that_waits_for_a_revocation_is_refused(
    seed: Seed, migrated_engine: Engine, path_: str
) -> None:
    factory = create_session_factory(migrated_engine)
    principal = authenticate_worker(factory, WORKER_CREDENTIAL)
    connection_id = register_worker(factory, principal, REGISTRATION).connection_id
    beat = HeartbeatPayload(status="ONLINE", free_concurrency=1)
    failures: list[BaseException] = []

    def speak() -> None:
        try:
            if path_ == "registration":
                register_worker(factory, principal, REGISTRATION)
            else:
                record_heartbeat(factory, principal, connection_id, beat)
        except WorkerAuthenticationError as error:
            failures.append(error)

    with factory() as session:
        revoke_all_credentials(
            session, OPERATOR, tenant_id=principal.tenant_id, worker_id=seed.worker_id
        )
        thread = _start(speak)
        _wait_for_blocked(migrated_engine, 1)
        session.commit()
    thread.join(15)
    assert len(failures) == 1


def test_no_deadlock_between_a_worker_and_its_operators(
    seed: Seed, migrated_engine: Engine
) -> None:
    factory = create_session_factory(migrated_engine)
    secret = [WORKER_CREDENTIAL]
    stop = time.monotonic() + 4
    failures: list[BaseException] = []
    counts: dict[str, int] = dict.fromkeys(("connect", "beat", "rotate", "revoke"), 0)
    beat = HeartbeatPayload(status="ONLINE", free_concurrency=1)
    with Session(migrated_engine) as session:
        tenant_id = session.get_one(Worker, seed.worker_id).tenant_id
    ids = {"tenant_id": tenant_id, "worker_id": seed.worker_id}

    def connect() -> WorkerPrincipal:
        return authenticate_worker(factory, secret[0])

    def heartbeat() -> None:
        principal = connect()
        connection = register_worker(factory, principal, REGISTRATION).connection_id
        for _ in range(3):
            record_heartbeat(factory, principal, connection, beat)
            counts["beat"] += 1

    def replace() -> None:
        with factory.begin() as session:
            issued = rotate_credential(session, OPERATOR, overlap_seconds=60, **ids)
        secret[0] = issued.secret

    def revoke_oldest() -> None:
        with factory.begin() as session:
            unrevoked = session.scalars(
                select(WorkerCredential.id)
                .where(WorkerCredential.revoked_at.is_(None))
                .order_by(WorkerCredential.created_at)
            ).all()
        # Enough are left for a worker to connect and send heartbeats in between.
        if len(unrevoked) <= 6:
            return
        with factory.begin() as session:
            revoke_credential(session, OPERATOR, credential_id=unrevoked[0], **ids)
        counts["revoke"] += 1

    def repeat(name: str, work: Callable[[], object]) -> None:
        while time.monotonic() < stop:
            try:
                work()
                if name in ("connect", "rotate"):
                    counts[name] += 1
            except (WorkerAuthenticationError, WorkerConnectionError):
                pass  # it was revoked, or another connection took over
            except BaseException as error:  # noqa: BLE001
                failures.append(error)
                return

    threads = [
        _start(lambda name=name, work=work: repeat(name, work))  # type: ignore[misc]
        for name, work in (
            ("connect", connect),
            ("socket", heartbeat),
            ("rotate", replace),
            ("revoke", revoke_oldest),
        )
    ]
    for thread in threads:
        thread.join(20)
    assert failures == []
    assert min(counts.values()) > 3, counts


# --------------------------------------------------------------------- the live socket


@contextmanager
def process(
    engine: Engine, broker: FakeBroker, **options: Any
) -> Generator[TestClient]:
    with api_process(engine, broker, **options) as client:
        cast(Any, client.app).include_router(credentials_router.router)
        yield client


def connect(client: TestClient, secret: str = WORKER_CREDENTIAL) -> Any:
    return client.websocket_connect(
        "/api/v1/workers/connect", headers={"Authorization": f"Worker {secret}"}
    )


def seeded(engine: Engine, seed: Seed) -> Credential:
    with Session(engine) as session:
        found = session.scalars(
            select(WorkerCredential.id).where(
                WorkerCredential.worker_id == seed.worker_id
            )
        ).one()
    return Credential(found, WORKER_CREDENTIAL)


def provisioner(engine: Engine) -> dict[str, str]:
    raw = f"bf_{uuid4().hex}"
    with Session(engine) as session, session.begin():
        session.add(
            ApiKey(
                tenant_id=session.scalars(select(Tenant.id)).one(),
                name="provisioner",
                key_prefix=raw[:16],
                secret_hash=hashlib.sha256(raw.encode()).hexdigest(),
                scopes=["worker:provision"],
            )
        )
    return {"Authorization": f"Bearer {raw}"}


def beat(websocket: Any, seed: Seed) -> None:
    payload = {"status": "ONLINE", "free_concurrency": 1}
    websocket.send_text(_envelope(seed.worker_id, "worker.heartbeat", payload))


def is_open(websocket: Any, seed: Seed) -> None:
    """The next thing the server says is the answer to this, so it has not closed."""
    stray = {name: str(uuid4()) for name in ("job_id", "dispatch_id", "lease_id")}
    sent = _send(websocket, seed, "job.rejected", {**stray, "reason": "marker"})
    assert _answer(websocket, "job.report.ack")["message_id"] == sent


@pytest.mark.parametrize("change", ["revoke", "rotate"])
@pytest.mark.parametrize("way", ["here", "elsewhere"])
def test_revoking_closes_the_live_socket(
    migrated_engine: Engine, seed: Seed, change: str, way: str
) -> None:
    """After a ``job.cancel`` for each run, whichever process holds the socket."""
    broker = FakeBroker()
    own = seeded(migrated_engine, seed)
    auth = provisioner(migrated_engine)
    # Without a publisher only the process that got the request can know.
    with (
        process(migrated_engine, broker, publish=way == "elsewhere") as other,
        process(migrated_engine, broker, publish=False) as holding,
        connect(holding) as websocket,
    ):
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        dispatch = _dispatched(holding, websocket, seed, broker, migrated_engine)
        asked = other if way == "elsewhere" else holding
        where, body = {
            "revoke": (f"/{own.id}/revoke", None),
            "rotate": ("/rotate", {"overlap_seconds": 0}),
        }[change]
        answer = asked.post(
            f"/api/v1{path(seed.worker_id, where)}", headers=auth, json=body
        )
        assert answer.is_success, answer.text
        messages = _until_closed(websocket)
    assert [message["message_type"] for message in messages] == ["job.cancel"]
    assert messages[0]["payload"] == {
        **_lease(dispatch),
        "reason": "credential_revoked",
    }
    with Session(migrated_engine) as session:
        # Its lease ends the job: nobody can report about it now.
        assert session.get_one(Job, seed.job_id).status == "RUNNING"
        assert session.get_one(Worker, seed.worker_id).connection_id is None


def _sent(
    client: TestClient, websocket: Any, seed: Seed, broker: FakeBroker, engine: Engine
) -> dict[str, Any]:
    """Have the seeded job sent to the worker, which has not accepted it yet."""
    _wait(lambda: any(queue.keys for queue in broker.queues), "the binding")
    _assign(client, seed.job_id)
    _drain_publisher(engine, broker)
    return _answer(websocket, "job.dispatch")


def _dispatched(
    client: TestClient, websocket: Any, seed: Seed, broker: FakeBroker, engine: Engine
) -> dict[str, Any]:
    """Have the seeded job granted, also where no publisher runs."""
    dispatch = _sent(client, websocket, seed, broker, engine)
    _, answer = _accept(websocket, seed, dispatch)
    assert answer["granted"] is True
    return dispatch


def test_a_socket_on_a_credential_that_works_is_left_alone(
    migrated_engine: Engine, seed: Seed
) -> None:
    broker = FakeBroker()
    auth = provisioner(migrated_engine)
    old = seeded(migrated_engine, seed)
    base = f"/api/v1{path(seed.worker_id)}"
    with process(migrated_engine, broker) as client:
        with connect(client) as websocket:
            _register(websocket, seed.worker_id)
            made = client.post(
                f"{base}/rotate", headers=auth, json={"overlap_seconds": 3600}
            ).json()
            beat(websocket, seed)
            is_open(websocket, seed)  # still inside the overlap
        with connect(client, made["secret"]) as websocket:
            _register(websocket, seed.worker_id)
            _wait(lambda: any(queue.keys for queue in broker.queues), "the binding")
            assert client.post(f"{base}/{old.id}/revoke", headers=auth).is_success
            _wait(lambda: _settled(broker, 1), "the broker's message to settle")
            beat(websocket, seed)
            is_open(websocket, seed)
        kinds = [json.loads(body)["kind"] for _, _, body, _ in broker.published]
        assert kinds == ["credential_revoked"]


def test_only_the_socket_that_was_checked_is_closed(
    migrated_engine: Engine, seed: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker comes back with its new credential between the check and the close."""
    factory = create_session_factory(migrated_engine)
    _work("rotate", migrated_engine, seed)()
    with factory() as session:
        rows = session.scalars(
            select(WorkerCredential).order_by(WorkerCredential.created_at)
        ).all()
        tenant_id, (old, new) = rows[0].tenant_id, (row.id for row in rows)
    closed: list[str] = []

    async def scenario() -> None:
        registry = WorkerConnectionRegistry()

        async def send(_: str) -> None: ...

        async def hold(name: str, credential_id: UUID) -> None:
            await registry.register(
                worker_id=seed.worker_id,
                connection_id=uuid4(),
                credential_id=credential_id,
                send=send,
                disconnect=lambda: closed.append(name),
            )

        async def reconnect(*_: Any, **__: Any) -> None:
            await hold("new", new)

        async def check() -> None:
            await disabling.disconnect_ended_credential(
                registry, factory, tenant_id=tenant_id, worker_id=seed.worker_id
            )

        await hold("old", old)
        with monkeypatch.context() as patch:
            patch.setattr(disabling, "_stop_runs", reconnect)
            await check()
        assert closed == []
        await check()  # the one held now is on a credential that works
        assert closed == []
        await hold("old", old)
        await check()
        assert closed == ["old"]

    asyncio.run(scenario())


def test_the_socket_is_closed_even_if_the_runs_cannot_be_read(
    migrated_engine: Engine, seed: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object, **__: object) -> list[object]:
        raise ConnectionError("the database went away")

    monkeypatch.setattr(disabling, "find_runs_to_stop", broken)
    own, auth = seeded(migrated_engine, seed), provisioner(migrated_engine)
    with (
        process(migrated_engine, FakeBroker(), publish=False) as client,
        connect(client) as websocket,
    ):
        _register(websocket, seed.worker_id)
        where = f"/api/v1{path(seed.worker_id, f'/{own.id}/revoke')}"
        assert client.post(where, headers=auth).status_code == 204
        assert _until_closed(websocket) == []


@pytest.mark.parametrize("ended", ["revoked", "expired"])
def test_no_job_is_sent_to_a_socket_whose_credential_has_ended(
    migrated_engine: Engine, seed: Seed, ended: str, caplog: pytest.LogCaptureFixture
) -> None:
    broker = FakeBroker()
    caplog.set_level(logging.INFO, logger="browserfleet_api.broker.consumer")
    with (
        process(migrated_engine, broker, publish=False) as client,
        connect(client) as websocket,
    ):
        _register(websocket, seed.worker_id)
        _wait(lambda: any(queue.keys for queue in broker.queues), "the binding")
        _assign(client, seed.job_id)
        # Behind the back of the outbox: the close is on its way, or never comes.
        with Session(migrated_engine) as session, session.begin():
            session.execute(
                update(WorkerCredential).values(
                    {"revoked_at": datetime.now(UTC)}
                    if ended == "revoked"
                    else {"expires_at": soon(seconds=-1)}
                )
            )
        _drain_publisher(migrated_engine, broker)
        _wait(lambda: _settled(broker, 1), "the dispatch to settle")
        is_open(websocket, seed)
    assert "the credential of the connection has ended" in caplog.text
    with Session(migrated_engine) as session:
        # As for any dispatch that nobody answers, its lease puts the job back.
        attempt = session.scalars(select(JobAttempt)).one()
        assert (attempt.status, attempt.delivered_at) == ("DISPATCHED", None)
        assert attempt.lease_expires_at is not None


def _end(engine: Engine, ended: str, credential_id: UUID | None = None) -> None:
    """End credentials, or disable the worker, behind the back of the socket."""
    now = datetime.now(UTC)
    change: Any
    if ended == "disabled":
        change = update(Worker).values(status="DISABLED")
    else:
        change = update(WorkerCredential).values(
            {"revoked_at": now} if ended == "revoked" else {"expires_at": now}
        )
        if credential_id is not None:
            change = change.where(WorkerCredential.id == credential_id)
    with Session(engine) as session, session.begin():
        session.execute(change)


@pytest.mark.parametrize("ended", ["revoked", "expired"])
def test_no_run_is_granted_once_the_credential_has_ended(
    migrated_engine: Engine, seed: Seed, ended: str, caplog: pytest.LogCaptureFixture
) -> None:
    """It ended after the job was sent and before the worker's accept arrived."""
    broker = FakeBroker()
    caplog.set_level(logging.INFO, logger="browserfleet_api.workers.service")
    with (
        process(migrated_engine, broker, publish=False) as client,
        connect(client) as websocket,
    ):
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        dispatch = _sent(client, websocket, seed, broker, migrated_engine)
        _end(migrated_engine, ended)
        _, answer = _accept(websocket, seed, dispatch)
    assert (answer["granted"], answer["lease_expires_at"]) == (False, None)
    assert "the worker's credential has ended" in caplog.text
    with Session(migrated_engine) as session:
        assert session.get_one(Job, seed.job_id).status == "DISPATCHED"
        # Its lease puts the job back, as for a disabled worker.
        attempt = session.scalars(select(JobAttempt)).one()
        assert (attempt.status, attempt.execution_id) == ("DISPATCHED", None)


@pytest.mark.parametrize("ended", ["revoked", "expired"])
def test_a_run_is_granted_on_the_newer_credential(
    migrated_engine: Engine, seed: Seed, ended: str
) -> None:
    """Only the credential of this connection counts, not the worker's others."""
    broker = FakeBroker()
    old = seeded(migrated_engine, seed)
    with create_session_factory(migrated_engine).begin() as session:
        new = rotate_credential(
            session,
            OPERATOR,
            tenant_id=session.get_one(Worker, seed.worker_id).tenant_id,
            worker_id=seed.worker_id,
            overlap_seconds=3600,
        )
    with (
        process(migrated_engine, broker, publish=False) as client,
        connect(client, new.secret) as websocket,
    ):
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        dispatch = _sent(client, websocket, seed, broker, migrated_engine)
        _end(migrated_engine, ended, old.id)
        _, answer = _accept(websocket, seed, dispatch)
    assert answer["granted"] is True
    with Session(migrated_engine) as session:
        assert session.get_one(Job, seed.job_id).status == "RUNNING"


@pytest.mark.parametrize("ended", ["disabled", "revoked", "expired"])
def test_a_repeated_accept_of_a_granted_run_gets_the_same_answer(
    migrated_engine: Engine, seed: Seed, ended: str
) -> None:
    """The run was granted before: a repeat changes nothing, whatever ended since."""
    broker = FakeBroker()
    with (
        process(migrated_engine, broker, publish=False) as client,
        connect(client) as websocket,
    ):
        _register(websocket, seed.worker_id, features=CANCEL_FEATURES)
        dispatch = _sent(client, websocket, seed, broker, migrated_engine)
        execution, first = _accept(websocket, seed, dispatch)
        assert first["granted"] is True
        _end(migrated_engine, ended)
        _send(websocket, seed, "job.accepted", execution)
        assert _answer(websocket, "job.lease.renew") == first


def test_a_credential_that_ends_while_the_accept_waits_gets_no_run(
    migrated_engine: Engine, seed: Seed
) -> None:
    make_schedulable(migrated_engine, seed.worker_id)
    factory = create_session_factory(migrated_engine)
    principal = authenticate_worker(factory, WORKER_CREDENTIAL)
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
    decisions: list[GrantDecision] = []
    with factory() as holder:
        # The last lock that the grant takes.
        holder.execute(select(Workflow).with_for_update())
        thread = _start(
            lambda: decisions.append(
                record_worker_job_accepted(factory, principal, payload)
            )
        )
        _wait_for_blocked(migrated_engine, 1)
        _work("revoke all", migrated_engine, seed)()
        holder.commit()
    thread.join(15)
    assert [(each.granted, each.reason) for each in decisions] == [
        (False, "the worker's credential has ended")
    ]


def test_reports_sent_before_the_close_are_recorded(
    migrated_engine: Engine, seed: Seed
) -> None:
    """And with nothing to deliver the revocation, the next heartbeat ends the socket."""
    broker = FakeBroker()
    with (
        process(migrated_engine, broker, publish=False) as client,
        connect(client) as websocket,
    ):
        _register(websocket, seed.worker_id)
        dispatch = _dispatched(client, websocket, seed, broker, migrated_engine)
        with Session(migrated_engine) as session:
            execution_id = session.scalars(select(JobAttempt.execution_id)).one()
        _work("revoke all", migrated_engine, seed)()

        now = datetime.now(UTC).isoformat()
        report = {
            **_lease(dispatch),
            "execution_id": str(execution_id),
            "started_at": now,
            "finished_at": now,
            "duration_ms": 1,
            "result": {"title": "done"},
        }
        sent = _send(websocket, seed, "job.completed", report)
        assert _answer(websocket, "job.report.ack")["message_id"] == sent
        beat(websocket, seed)
        assert _until_closed(websocket) == []
    with Session(migrated_engine) as session:
        assert session.get_one(Job, seed.job_id).status == "SUCCEEDED"


def test_a_database_error_does_not_lose_the_message(
    migrated_engine: Engine, seed: Seed
) -> None:
    own = seeded(migrated_engine, seed)
    _work("revoke all", migrated_engine, seed)()
    with Session(migrated_engine) as session:
        tenant_id = session.get_one(Worker, seed.worker_id).tenant_id
    [(event_type, worker_id, payload)] = _outbox(migrated_engine)
    body = classify(
        row_id=uuid4(),
        aggregate_type="worker",
        aggregate_id=worker_id,
        event_type=event_type,
        payload=payload,
    )
    assert (body.target, body.routing_key, body.kind) == (
        "dispatch",
        str(worker_id),
        "control",
    )
    ids = {"tenant_id": str(tenant_id), "worker_id": str(worker_id)}
    assert json.loads(body.body) == {"kind": "credential_revoked", **ids}
    assert parse_message(body.body) == ControlMessage(
        "credential_revoked", tenant_id, worker_id
    )
    closed: list[bool] = []

    async def scenario() -> list[str | None]:
        registry = WorkerConnectionRegistry()
        await registry.register(
            worker_id=worker_id,
            connection_id=uuid4(),
            credential_id=own.id,
            send=lambda _: asyncio.sleep(0),
            disconnect=lambda: closed.append(True),
        )
        handler = DeliveryHandler(
            session_factory=cast(
                Any, _FlakySessions(create_session_factory(migrated_engine))
            ),
            registry=registry,
            store=lambda: None,
            transient_retry=0,
        )
        outcomes: list[str | None] = []

        class Queue:
            broker = FakeBroker()

            def deliver(self, _: bytes) -> None:
                """Redelivered below."""

        for _ in range(2):
            delivery = FakeDelivery(cast(Any, Queue()), body.body)
            await handler.handle(delivery)
            outcomes.append(delivery.outcome)
        return outcomes

    assert asyncio.run(scenario()) == ["requeue", "ack"]
    assert closed == [True]


@pytest.mark.parametrize("change", ["rotate", "revoke"])
def test_an_error_after_the_commit_does_not_fail_the_request(
    world: World, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The caller would lose the only copy of the secret."""

    async def broken(*_: object, **__: object) -> None:
        raise OperationalError("SELECT 1", {}, Exception("server closed"))

    monkeypatch.setattr(credentials_router, "disconnect_ended_credential", broken)
    worker_id, own = new_worker(world)
    if change == "rotate":
        assert works(world.engine, rotate(world, worker_id, 0))
    else:
        world.http("POST", path(worker_id, f"/{own.id}/revoke"), 204)
    assert not works(world.engine, own)


# ------------------------------------------------------------------ secrets stay secret


def test_only_the_rotate_answer_holds_a_secret(world: World, lines: Lines) -> None:
    worker_id, first = new_worker(world)
    made = [first, rotate(world, worker_id, 60), rotate(world, worker_id, 0)]
    printed = world.cli(
        "rotate-worker-credential",
        "--worker-id",
        str(worker_id),
        "--overlap-hours",
        "1",
    )
    made.append(Credential(UUID(printed.split()[3]), printed.split()[-1]))
    assert works(world.engine, made[-1])
    world.http("POST", path(worker_id, f"/{made[2].id}/revoke"), 204)
    refusal = world.http(
        "POST", path(worker_id, "/rotate"), 422, json={"overlap_seconds": first.secret}
    )
    shown = [
        refusal.text,
        world.http("GET", path(worker_id), 200).text,
        world.http("GET", f"/workers/{worker_id}", 200).text,
        world.http("GET", "/audit-logs", 200).text,
        world.cli("list-worker-credentials", "--worker-id", str(worker_id)),
        world.cli("list-audit-log"),
    ]
    with world.engine.connect() as connection:
        for table in ("audit_logs", "outbox_events"):
            rows = connection.execute(text(f"SELECT t::text FROM {table} t")).scalars()
            shown.append("\n".join(rows))
        rows = connection.execute(text("SELECT t::text FROM worker_credentials t"))
        table = "\n".join(rows.scalars())
    logged = lines.text
    assert "worker_credential.rotated" in logged
    for credential in made:
        digest = hashlib.sha256(credential.secret.encode()).hexdigest()
        assert digest in table and credential.secret not in table
        for each in (*shown, logged):
            assert digest not in each and credential.secret[16:] not in each
        for quiet in (*shown[-2:], logged):
            assert credential.secret[:16] not in quiet


def test_a_secret_is_shown_only_after_the_commit(
    fresh_migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(fresh_migrated_engine, monkeypatch)
    worker_id, own = new_worker(world)
    with fresh_migrated_engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION refuse_commit() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN RAISE EXCEPTION 'refused'; END $$"
            )
        )
        # Runs at the commit, after everything else has succeeded.
        connection.execute(
            text(
                "CREATE CONSTRAINT TRIGGER refuse_commit AFTER INSERT ON audit_logs "
                "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
                "EXECUTE FUNCTION refuse_commit()"
            )
        )
    before = everything(world.engine)
    body = {"overlap_seconds": 0}
    answer = world.http("POST", path(worker_id, "/rotate"), 500, json=body)
    assert "bfw_" not in answer.text
    world.http("POST", path(worker_id, f"/{own.id}/revoke"), 500)
    printed: list[str] = []

    def keep(*values: object, **_: object) -> None:
        printed.append(str(values))

    monkeypatch.setattr("builtins.print", keep)
    worker = ("--worker-id", str(worker_id))
    for name, *arguments in (
        ("rotate-worker-credential", *worker, "--now"),
        ("revoke-worker-credential", *worker, "--all"),
        ("revoke-worker-credential", *worker, "--credential-id", str(own.id)),
    ):
        with pytest.raises(Exception, match="refused"):
            world.cli(name, *arguments)
    assert printed == [] and everything(world.engine) == before


def test_an_actor_without_a_key_is_not_taken_for_the_cli(world: World) -> None:
    worker_id, _ = new_worker(world)
    before = everything(world.engine)
    with pytest.raises(CallerInactiveError), world.factory.begin() as session:
        rotate_credential(
            session,
            Actor("api_key"),
            tenant_id=world.tenant_id,
            worker_id=worker_id,
            overlap_seconds=0,
        )
    assert everything(world.engine) == before


@pytest.mark.parametrize("kind", ["a person", "the system"])
@pytest.mark.parametrize("change", ["rotate", "revoke", "revoke all"])
def test_only_a_key_or_the_cli_changes_credentials(
    world: World, change: str, kind: str
) -> None:
    worker_id, _ = new_worker(world)
    with world.factory.begin() as session:
        person = User(tenant_id=world.tenant_id, role="admin")
        session.add(person)
        session.flush()
        actor = SYSTEM if kind == "the system" else Actor("user", user_id=person.id)
        found = select(WorkerCredential.id).where(
            WorkerCredential.worker_id == worker_id
        )
        credential_id = session.scalars(found).one()
    before = everything(world.engine)
    ids = {"tenant_id": world.tenant_id, "worker_id": worker_id}
    with pytest.raises(CallerKindError), world.factory.begin() as session:
        if change == "rotate":
            rotate_credential(session, actor, overlap_seconds=0, **ids)
        elif change == "revoke":
            revoke_credential(session, actor, credential_id=credential_id, **ids)
        else:
            revoke_all_credentials(session, actor, **ids)
    assert everything(world.engine) == before


# --------------------------------------------------------------------------------- CLI


def test_the_cli_lists_rotates_and_revokes(world: World) -> None:
    worker_id, first = new_worker(world)
    worker = ("--worker-id", str(worker_id))
    before = datetime.now(UTC)
    printed = world.cli("rotate-worker-credential", *worker, "--overlap-hours", "24")
    second = Credential(UUID(printed.split()[3]), printed.split()[-1])
    assert "Earlier credentials: work for at most 24 more hour(s)\n" in printed
    ends = stored(world.engine, first).expires_at
    assert ends is not None and ends >= before + timedelta(hours=24)
    assert works(world.engine, first) and works(world.engine, second)

    shown = world.cli("list-worker-credentials", *worker).splitlines()
    assert len(shown) == 2
    assert shown[0].startswith(f"{first.id}  {first.secret[:16]}  active  created 2")
    assert shown[0].endswith(ends.strftime("expires %Y-%m-%dT%H:%M:%SZ"))
    assert shown[1].endswith("expires never")

    # The one that has to go may be another one than the operator named.
    revoke = ("revoke-worker-credential", *worker)
    answer = world.cli(*revoke, "--credential-id", str(second.id)).splitlines()
    assert answer[0].startswith(f"Worker credential {second.id} revoked. A connection")
    assert len(answer) == 2
    assert f"{first.id} ({first.secret[:16]}) of this worker still works" in answer[1]
    assert ends.strftime(" until %Y-%m-%dT%H:%M:%SZ") in answer[1]
    assert "--all" in answer[1]
    again = world.cli(*revoke, "--credential-id", str(second.id)).splitlines()
    assert again[0] == f"Worker credential {second.id} was already revoked"
    assert again[1:] == answer[1:]

    assert world.cli(*revoke, "--all").startswith(
        f"1 credential(s) of worker {worker_id} revoked."
    )
    assert not works(world.engine, first)
    assert world.cli(*revoke, "--all").startswith("0 credential(s)")
    assert "  revoked 2" in world.cli("list-worker-credentials", *worker)
    assert len(_outbox(world.engine)) == 2

    printed = world.cli("rotate-worker-credential", *worker, "--now")
    third = Credential(UUID(printed.split()[3]), printed.split()[-1])
    assert "Earlier credentials: revoked." in printed
    assert works(world.engine, third)


def test_the_cli_on_a_suspended_tenant(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Its credentials work again when it is resumed, so they can be ended before."""
    worker_id, own = new_worker(world)
    with world.factory.begin() as session:
        session.get_one(Tenant, world.tenant_id).status = "suspended"
    worker = ("--worker-id", str(worker_id))
    assert str(own.id) in world.cli("list-worker-credentials", *worker)
    assert world.cli("rotate-worker-credential", *worker, "--now", code=1) == ""
    assert "not active" in capsys.readouterr().err
    assert world.cli("revoke-worker-credential", *worker, "--all").startswith("1 ")
    with world.factory.begin() as session:
        session.get_one(Tenant, world.tenant_id).status = "active"
    assert not works(world.engine, own)


def test_cli_mistakes(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    worker_id, own = new_worker(world)
    _, other = new_worker(world)
    foreign_tenant, _, _ = _add_tenant(world.factory, "other")
    with world.factory.begin() as session:
        foreign = Worker(
            tenant_id=foreign_tenant,
            name="w",
            platform="linux",
            environment="docker",
            max_concurrency=1,
        )
        session.add(foreign)
    before = everything(world.engine)
    worker = ("--worker-id", str(worker_id))
    one = ("--credential-id", str(own.id))
    for (name, *arguments), slug, words in (
        (("list-worker-credentials", *worker), "missing", "does not exist"),
        (("list-worker-credentials", "--worker-id", UNKNOWN), SLUG, "not found"),
        (
            ("rotate-worker-credential", "--worker-id", str(foreign.id), "--now"),
            SLUG,
            "not found",
        ),
        (
            ("revoke-worker-credential", "--worker-id", str(foreign.id), "--all"),
            SLUG,
            "not found",
        ),
        (
            ("revoke-worker-credential", *worker, "--credential-id", str(other.id)),
            SLUG,
            "not found",
        ),
    ):
        assert world.cli(name, *arguments, slug=slug, code=1) == ""
        assert words in capsys.readouterr().err
    for name, *arguments in (
        ("rotate-worker-credential", *worker),  # the overlap has to be said
        ("rotate-worker-credential", *worker, "--now", "--overlap-hours", "1"),
        ("rotate-worker-credential", *worker, "--overlap-hours", "0"),
        ("rotate-worker-credential", *worker, "--overlap-hours", "169"),
        ("revoke-worker-credential", *worker),
        ("revoke-worker-credential", *worker, *one, "--all"),
        ("revoke-worker-credential", *one),
        ("list-worker-credentials", "--worker-id", "x"),
    ):
        with pytest.raises(SystemExit):
            world.cli(name, *arguments)
    assert everything(world.engine) == before


# --------------------------------------------------------------------------- migration


def test_a_worker_has_at_most_one_credential_without_an_end(world: World) -> None:
    worker_id, _ = new_worker(world)
    add_credential(world.engine, worker_id, expires_at=soon(hours=1))
    add_credential(world.engine, worker_id, revoked_at=datetime.now(UTC))
    with pytest.raises(IntegrityError, match=NEW_INDEX):
        add_credential(world.engine, worker_id)


def test_the_migration_and_the_model_make_the_same_index(
    fresh_migrated_engine: Engine,
) -> None:
    """The drift check does not compare the condition of an index."""
    definition = text(
        "SELECT indexdef FROM pg_indexes "
        "WHERE schemaname = current_schema() AND indexname = :name"
    )
    [index] = [
        index
        for index in cast(Any, WorkerCredential.__table__).indexes
        if index.name == NEW_INDEX
    ]
    with fresh_migrated_engine.begin() as connection:
        migrated = connection.execute(definition, {"name": NEW_INDEX}).scalar_one()
        assert "(revoked_at IS NULL) AND (expires_at IS NULL)" in migrated
        connection.execute(text(f"DROP INDEX {NEW_INDEX}"))
        index.create(connection)
        made = connection.execute(definition, {"name": NEW_INDEX}).scalar_one()
    assert made == migrated


def test_the_migration_goes_down_and_up_with_credentials(
    fresh_migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Down only once no worker is in an overlap, and nothing works that did not."""
    world = _world(fresh_migrated_engine, monkeypatch)
    rotated, old = new_worker(world)
    new = rotate(world, rotated, 3600)
    plain, alone = new_worker(world)
    # Its current one was revoked during the overlap: one is left, with an end.
    left_id, left = new_worker(world)
    gone = rotate(world, left_id, 3600)
    world.http("POST", path(left_id, f"/{gone.id}/revoke"), 204)
    config = Config(str(ALEMBIC_INI))

    @contextmanager
    def migrating() -> Generator[Any]:
        with fresh_migrated_engine.connect() as connection:
            schema = connection.execute(text("SELECT current_schema()")).scalar_one()
            config.attributes.update(connection=connection, version_table_schema=schema)
            # A later revision builds an index outside a transaction.
            connection.commit()
            yield connection
            connection.commit()

    def indexes(connection: Any) -> set[str | None]:
        found = inspect(connection).get_indexes("worker_credentials")
        return {index["name"] for index in found} & {OLD_INDEX, NEW_INDEX}

    scripts = ScriptDirectory.from_config(config)
    assert len(scripts.get_heads()) == 1
    revision = scripts.get_revision(REVISION)
    assert revision is not None and isinstance(revision.down_revision, str)
    before = everything(world.engine)
    with (
        pytest.raises(RuntimeError, match=r"^1 worker\(s\) have more than one"),
        migrating(),
    ):
        command.downgrade(config, revision.down_revision)
    assert everything(world.engine) == before
    with migrating() as connection:
        assert indexes(connection) == {NEW_INDEX}

    ended = soon(seconds=-1)
    with Session(world.engine) as session, session.begin():
        session.get_one(WorkerCredential, old.id).expires_at = ended
    with migrating() as connection:
        command.downgrade(config, revision.down_revision)
        assert indexes(connection) == {OLD_INDEX}
    assert stored(world.engine, old).revoked_at == ended
    assert stored(world.engine, left).revoked_at is None
    for credential, expected in (
        (old, False),
        (new, True),
        (alone, True),
        (left, True),
        (gone, False),
    ):
        assert works(world.engine, credential) == expected
    with migrating() as connection:
        command.upgrade(config, "head")
        command.check(config)
        assert indexes(connection) == {NEW_INDEX}
    # A credential from before the migration can be rotated.
    assert works(world.engine, rotate(world, plain, 60)) and works(world.engine, alone)


@pytest.mark.parametrize("way", ["down", "up"])
def test_the_migration_does_not_deadlock_with_a_connecting_worker(
    fresh_migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """A worker that connects reads its credential, then updates the row."""
    engine = fresh_migrated_engine
    _, credential = new_worker(_world(engine, monkeypatch))
    config = Config(str(ALEMBIC_INI))
    revision = ScriptDirectory.from_config(config).get_revision(REVISION)
    assert revision is not None and isinstance(revision.down_revision, str)
    below = revision.down_revision
    failures: list[BaseException] = []

    def migrate(to: str) -> None:
        try:
            with engine.connect() as connection:
                schema = connection.execute(text("SELECT current_schema()"))
                config.attributes.update(
                    connection=connection, version_table_schema=schema.scalar_one()
                )
                move = command.downgrade if to == below else command.upgrade
                move(config, to)
                connection.commit()
        except BaseException as error:  # noqa: BLE001
            failures.append(error)

    if way == "up":
        migrate(below)
    with Session(engine) as worker:
        row = worker.get_one(WorkerCredential, credential.id)
        thread = _start(lambda: migrate(below if way == "down" else REVISION))
        _wait_for_blocked(engine, 1)
        row.last_used_at = datetime.now(UTC)
        worker.commit()
    thread.join(30)
    assert failures == [] and not thread.is_alive()
    assert works(engine, credential)
