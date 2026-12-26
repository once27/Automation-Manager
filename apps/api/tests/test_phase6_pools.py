# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 6 slice 4b, stage 1: worker pools and regions, over HTTP and the CLI.

How the scheduler uses a pool, its limit and a region is tested in
``test_phase6_pool_scheduling.py``.
"""

import hashlib
import json
import threading
from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from browserfleet_api import cli
from browserfleet_api.audit.log import SYSTEM
from browserfleet_api.db.models import (
    ApiKey,
    Job,
    JobAttempt,
    Tenant,
    Worker,
    WorkerPool,
)
from browserfleet_api.main import app
from browserfleet_api.scheduler import dispatch as scheduler_dispatch
from browserfleet_api.scheduler.dispatch import Outcome
from browserfleet_api.workers import pools_cli
from browserfleet_api.workers.pools import move_worker
from database_support import fresh_migrated_engine
from fastapi.testclient import TestClient
from scheduling_support import (
    ALEMBIC_INI,
    assign,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    migrated_engine,  # noqa: F401  (fixture)
)
from sqlalchemy import Engine, func, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from test_phase5_scheduler import (  # noqa: F401  (fixtures)
    _waiters_behind,
    factory,
)

__all__ = ["fresh_migrated_engine"]

POOLS = "/api/v1/worker-pools"
REGION_REVISION = "b91c4e7a2d60"


@pytest.fixture
def client(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> TestClient:
    """The real application, so that a route missing from it is noticed."""
    monkeypatch.setattr(app.state, "session_factory", factory, raising=False)
    return TestClient(app)  # not entered: its lifespan needs a broker


def _key(session: Session, tenant_id: UUID, *scopes: str) -> dict[str, str]:
    key = f"bf_{uuid4().hex}"
    session.add(
        ApiKey(
            tenant_id=tenant_id,
            name="operator",
            key_prefix=key[:16],
            secret_hash=hashlib.sha256(key.encode()).hexdigest(),
            scopes=list(scopes),
        )
    )
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
def operator(factory: sessionmaker[Session]) -> tuple[UUID, dict[str, str]]:
    with factory.begin() as session:
        tenant = make_tenant(session)
        return tenant.id, _key(session, tenant.id, "worker:read", "pool:write")


@pytest.fixture
def tenant_id(operator: tuple[UUID, dict[str, str]]) -> UUID:
    return operator[0]


@pytest.fixture
def auth(operator: tuple[UUID, dict[str, str]]) -> dict[str, str]:
    return operator[1]


def _worker(factory: sessionmaker[Session], tenant_id: UUID, **values: Any) -> UUID:
    with factory.begin() as session:
        worker = Worker(
            tenant_id=tenant_id,
            name="w",
            platform="linux",
            environment="docker",
            max_concurrency=1,
            **values,
        )
        session.add(worker)
        session.flush()
        return worker.id


def _create(client: TestClient, auth: dict[str, str], **body: Any) -> dict[str, Any]:
    response = client.post(
        POOLS, json={"name": "general", "max_concurrency": 4, **body}, headers=auth
    )
    assert response.status_code == 201, response.text
    return {**response.json(), "etag": response.headers["ETag"]}


def _code(response: Any) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


def _in_thread(call: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
    answers: list[Any] = []
    thread = threading.Thread(target=lambda: answers.append(call()))
    thread.start()
    return thread, answers


def _wait_behind(engine: Engine, session: Session) -> None:
    """Return once another session is really blocked by this one."""
    pid = session.execute(text("SELECT pg_backend_pid()")).scalar_one()
    _wait_behind_pid(engine, pid)


def _wait_behind_pid(engine: Engine, pid: int) -> None:
    pause = threading.Event()
    for _ in range(750):
        if _waiters_behind(engine, pid):
            return
        pause.wait(0.02)
    pytest.fail("no session is waiting behind the lock holder")


# --------------------------------------------------------------- create, read, list


def test_create_read_and_list_pools(client: TestClient, auth: dict[str, str]) -> None:
    created = client.post(
        POOLS,
        json={
            "name": "  linux-general ",
            "description": "For\neveryone",
            "labels": {"tier": "gold", "team": "data ops"},
            "max_concurrency": 4,
        },
        headers=auth,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["name"] == "linux-general"
    assert body["labels"] == {"tier": "gold", "team": "data ops"}
    assert body["description"] == "For\neveryone"
    assert body["max_concurrency"] == 4
    assert body["created_at"].endswith("Z")

    read = client.get(f"{POOLS}/{body['id']}", headers=auth)
    assert read.status_code == 200
    assert read.json() == body
    assert read.headers["ETag"] == created.headers["ETag"]

    plain = _create(client, auth, name="second")
    assert (plain["labels"], plain["description"]) == ({}, None)
    first = client.get(POOLS, params={"limit": 1}, headers=auth).json()
    assert first == {"items": [body], "limit": 1, "offset": 0}
    rest = client.get(POOLS, params={"limit": 1, "offset": 1}, headers=auth).json()
    assert [pool["name"] for pool in rest["items"]] == ["second"]
    assert client.get(POOLS, params={"limit": 1001}, headers=auth).status_code == 422


@pytest.mark.parametrize(
    "change",
    [
        {"name": "   "},
        {"name": "x" * 121},
        {"name": "a\x00b"},
        {"name": "a\nb"},
        {"description": ""},
        {"description": "x" * 1001},
        {"description": "a\x00b"},
        {"description": "\ud800"},
        {"max_concurrency": 0},
        {"max_concurrency": 2**31},
        {"max_concurrency": "5"},
        {"max_concurrency": True},
        {"max_concurrency": None},
        {"labels": None},
        {"labels": ["tier"]},
        {"labels": {"tier": 1}},
        {"labels": {"tier": None}},
        {"labels": {"tier": {"nested": "x"}}},
        {"labels": {"": "x"}},
        {"labels": {"tier": ""}},
        {"labels": {" tier": "x"}},
        {"labels": {"tier": "x "}},
        {"labels": {"ti=er": "x"}},
        {"labels": {"tier": "a\x00b"}},
        {"labels": {"ti\x00er": "x"}},
        {"labels": {"tier": "\ud800"}},
        {"labels": {"k" * 101: "x"}},
        {"labels": {"tier": "v" * 101}},
        {"labels": {f"k{number}": "x" for number in range(51)}},
        {"region": "eu"},
    ],
)
def test_invalid_pools_are_refused(
    client: TestClient, auth: dict[str, str], change: dict[str, Any]
) -> None:
    # Encoded here: the client's own encoder cannot send a lone surrogate.
    body = json.dumps({"name": "general", "max_concurrency": 4, **change})
    refused = client.post(
        POOLS, content=body, headers={**auth, "Content-Type": "application/json"}
    )
    assert _code(refused) == (422, "VALIDATION_ERROR")


def test_the_largest_labels_are_accepted(
    client: TestClient, auth: dict[str, str]
) -> None:
    labels = {f"{number:0100d}": "v" * 100 for number in range(50)}
    assert _create(client, auth, labels=labels)["labels"] == labels


def test_refused_labels_are_not_echoed(
    client: TestClient, auth: dict[str, str]
) -> None:
    refused = client.post(
        POOLS,
        json={"name": "a", "max_concurrency": 1, "labels": {"secret-key": 7}},
        headers=auth,
    )
    assert refused.status_code == 422
    assert "secret-key" not in refused.text


# -------------------------------------------------------------------------- names


def test_a_taken_name_conflicts_within_the_tenant_only(
    client: TestClient, auth: dict[str, str], factory: sessionmaker[Session]
) -> None:
    _create(client, auth)
    again = client.post(
        POOLS, json={"name": "general", "max_concurrency": 1}, headers=auth
    )
    assert _code(again) == (409, "WORKER_POOL_NAME_CONFLICT")
    with factory.begin() as session:
        other = _key(session, make_tenant(session).id, "pool:write")
    _create(client, other)


@pytest.mark.parametrize("first_commits", [True, False])
def test_two_creates_with_one_name(
    client: TestClient,
    operator: tuple[UUID, dict[str, str]],
    factory: sessionmaker[Session],
    migrated_engine: Engine,
    first_commits: bool,
) -> None:
    tenant_id, auth = operator
    with factory() as first:
        first.add(WorkerPool(tenant_id=tenant_id, name="general", max_concurrency=1))
        first.flush()
        thread, answers = _in_thread(
            lambda: client.post(
                POOLS, json={"name": "general", "max_concurrency": 2}, headers=auth
            )
        )
        _wait_behind(migrated_engine, first)
        assert answers == []
        if first_commits:
            first.commit()
        else:
            first.rollback()
    thread.join(15)

    assert [answer.status_code for answer in answers] == [409 if first_commits else 201]
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(WorkerPool)) == 1


# --------------------------------------------------------------------------- edit


def test_edit_changes_only_what_was_sent(
    client: TestClient, auth: dict[str, str]
) -> None:
    pool = _create(client, auth, description="old", labels={"a": "1", "b": "2"})
    url = f"{POOLS}/{pool['id']}"

    def edit(etag: str, **change: Any) -> Any:
        response = client.patch(url, json=change, headers={**auth, "If-Match": etag})
        assert response.status_code == 200, response.text
        assert response.headers["ETag"] != etag
        return response

    limited = edit(pool["etag"], max_concurrency=9)
    assert limited.json()["labels"] == {"a": "1", "b": "2"}
    assert limited.json()["description"] == "old"
    labelled = edit(limited.headers["ETag"], labels={"c": "3"})
    assert labelled.json()["labels"] == {"c": "3"}  # replaced, not merged
    cleared = edit(labelled.headers["ETag"], description=None, labels={})
    assert (cleared.json()["description"], cleared.json()["labels"]) == (None, {})
    assert cleared.json()["max_concurrency"] == 9
    assert client.get(url, headers=auth).json() == cleared.json()


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"name": "renamed"},
        {"labels": None},
        {"max_concurrency": None},
        {"max_concurrency": 0},
        {"labels": {"a": 1}},
    ],
)
def test_invalid_edits_are_refused(
    client: TestClient, auth: dict[str, str], change: dict[str, Any]
) -> None:
    pool = _create(client, auth)
    refused = client.patch(
        f"{POOLS}/{pool['id']}",
        json=change,
        headers={**auth, "If-Match": pool["etag"]},
    )
    assert _code(refused) == (422, "VALIDATION_ERROR")


def test_edit_needs_the_current_version(
    client: TestClient, auth: dict[str, str]
) -> None:
    pool = _create(client, auth)
    url = f"{POOLS}/{pool['id']}"

    def edit(**headers: str) -> Any:
        return client.patch(url, json={"max_concurrency": 5}, headers={**auth, **headers})

    assert _code(edit()) == (428, "PRECONDITION_REQUIRED")
    for malformed in ("*", pool["etag"].strip('"'), f"W/{pool['etag']}", '"1"'):
        assert _code(edit(**{"If-Match": malformed})) == (400, "INVALID_IF_MATCH")
    assert edit(**{"If-Match": pool["etag"]}).status_code == 200
    assert _code(edit(**{"If-Match": pool["etag"]})) == (
        412,
        "WORKER_POOL_VERSION_MISMATCH",
    )


def test_an_edit_that_waited_sees_the_other_edit(
    client: TestClient,
    auth: dict[str, str],
    factory: sessionmaker[Session],
    migrated_engine: Engine,
) -> None:
    pool = _create(client, auth)
    with factory() as first:
        row = first.get_one(WorkerPool, UUID(pool["id"]), with_for_update=True)
        row.labels = {"set": "by-the-first"}
        first.flush()
        thread, answers = _in_thread(
            lambda: client.patch(
                f"{POOLS}/{pool['id']}",
                json={"labels": {"set": "by-the-second"}},
                headers={**auth, "If-Match": pool["etag"]},
            )
        )
        _wait_behind(migrated_engine, first)
        assert answers == []
        first.commit()
    thread.join(15)

    assert [_code(answer) for answer in answers] == [
        (412, "WORKER_POOL_VERSION_MISMATCH")
    ]
    with factory() as session:
        stored = session.get_one(WorkerPool, UUID(pool["id"]))
        assert stored.labels == {"set": "by-the-first"}


# ------------------------------------------------------------- scopes and tenants


def _calls(
    client: TestClient, pool_id: str, etag: str, worker_id: UUID, auth: dict[str, str]
) -> dict[str, Any]:
    """Every pool route once."""
    return {
        "create": client.post(
            POOLS, json={"name": uuid4().hex, "max_concurrency": 1}, headers=auth
        ),
        "edit": client.patch(
            f"{POOLS}/{pool_id}",
            json={"max_concurrency": 2},
            headers={**auth, "If-Match": etag},
        ),
        "move": client.put(
            f"/api/v1/workers/{worker_id}/pool", json={"pool_id": None}, headers=auth
        ),
        "list": client.get(POOLS, headers=auth),
        "read": client.get(f"{POOLS}/{pool_id}", headers=auth),
    }


def test_scopes(
    client: TestClient,
    operator: tuple[UUID, dict[str, str]],
    factory: sessionmaker[Session],
) -> None:
    tenant_id, auth = operator
    pool = _create(client, auth)
    worker_id = _worker(factory, tenant_id)
    with factory.begin() as session:
        # Everything but pool:write, worker:write included, changes no pool.
        others = _key(
            session, tenant_id, *[s for s in cli._AVAILABLE_SCOPES if s != "pool:write"]
        )
        writer = _key(session, tenant_id, "pool:write")

    def statuses(headers: dict[str, str]) -> dict[str, int]:
        calls = _calls(client, pool["id"], pool["etag"], worker_id, headers)
        return {name: answer.status_code for name, answer in calls.items()}

    assert statuses(others) == {
        "create": 403, "edit": 403, "move": 403, "list": 200, "read": 200
    }  # fmt: skip
    assert statuses(writer) == {
        "create": 201, "edit": 200, "move": 200, "list": 403, "read": 403
    }  # fmt: skip
    assert set(statuses({}).values()) == {401}


def test_another_tenants_pool_and_worker_are_not_found(
    client: TestClient,
    operator: tuple[UUID, dict[str, str]],
    factory: sessionmaker[Session],
) -> None:
    tenant_id, auth = operator
    pool = _create(client, auth)
    worker_id = _worker(factory, tenant_id, pool_id=UUID(pool["id"]))
    with factory.begin() as session:
        stranger_tenant = make_tenant(session).id
        stranger = _key(session, stranger_tenant, "worker:read", "pool:write")
    own_worker = _worker(factory, stranger_tenant)

    calls = _calls(client, pool["id"], pool["etag"], worker_id, stranger)
    assert _code(calls["read"]) == (404, "WORKER_POOL_NOT_FOUND")
    assert _code(calls["edit"]) == (404, "WORKER_POOL_NOT_FOUND")
    assert _code(calls["move"]) == (404, "WORKER_NOT_FOUND")
    assert pool["id"] not in [item["id"] for item in calls["list"].json()["items"]]

    def move(target: UUID, pool_id: str) -> Any:
        return client.put(
            f"/api/v1/workers/{target}/pool", json={"pool_id": pool_id}, headers=stranger
        )

    foreign, unknown = move(own_worker, pool["id"]), move(own_worker, str(uuid4()))
    assert _code(foreign) == _code(unknown) == (404, "WORKER_POOL_NOT_FOUND")
    with factory() as session:
        assert session.get_one(Worker, worker_id).pool_id == UUID(pool["id"])
        assert session.get_one(Worker, own_worker).pool_id is None
        assert session.get_one(WorkerPool, UUID(pool["id"])).max_concurrency == 4


# --------------------------------------------------------------------------- move


def test_worker_responses_show_pool_and_region(
    client: TestClient,
    operator: tuple[UUID, dict[str, str]],
    factory: sessionmaker[Session],
) -> None:
    tenant_id, auth = operator
    pool = _create(client, auth)
    worker_id = _worker(factory, tenant_id, region="eu-west")
    url = f"/api/v1/workers/{worker_id}"
    assert client.get(url, headers=auth).json()["pool_id"] is None

    for pool_id in (pool["id"], pool["id"], None):  # repeating a move is harmless
        moved = client.put(f"{url}/pool", json={"pool_id": pool_id}, headers=auth)
        assert moved.status_code == 200, moved.text
        assert (moved.json()["pool_id"], moved.json()["region"]) == (pool_id, "eu-west")
        detail = client.get(url, headers=auth).json()
        del detail["placement"]  # only the worker's own route has it
        assert detail == moved.json()
        listed = client.get("/api/v1/workers", headers=auth).json()["items"]
        assert listed == [moved.json()]

    for body in ({}, {"pool_id": "general"}, {"pool_id": None, "region": "x"}):
        refused = client.put(f"{url}/pool", json=body, headers=auth)
        assert _code(refused) == (422, "VALIDATION_ERROR")


def _placeable(
    factory: sessionmaker[Session], tenant_id: UUID
) -> tuple[UUID, UUID, UUID]:
    """A pool, a connected worker outside it and a queued job it could run."""
    with factory.begin() as session:
        pool = WorkerPool(tenant_id=tenant_id, name="target", max_concurrency=1)
        session.add(pool)
        tenant = session.get_one(cli.Tenant, tenant_id)
        worker = make_worker(session, tenant)
        _, workflow = make_workflow(session, tenant)
        return pool.id, worker.id, make_job(session, tenant, workflow).id


def test_a_move_waits_for_a_placement(
    client: TestClient,
    operator: tuple[UUID, dict[str, str]],
    factory: sessionmaker[Session],
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id, auth = operator
    pool_id, worker_id, job_id = _placeable(factory, tenant_id)
    holding, release = threading.Event(), threading.Event()
    placing_pid: list[int] = []
    real = scheduler_dispatch.dispatch_queued_job

    def slow(session: Session, **kwargs: Any) -> Any:
        placing_pid.append(session.execute(text("SELECT pg_backend_pid()")).scalar_one())
        holding.set()
        assert release.wait(30)
        return real(session, **kwargs)

    monkeypatch.setattr(scheduler_dispatch, "dispatch_queued_job", slow)
    placing, outcomes = _in_thread(lambda: assign(factory, job_id, worker_id))
    assert holding.wait(15)
    moving, answers = _in_thread(
        lambda: client.put(
            f"/api/v1/workers/{worker_id}/pool",
            json={"pool_id": str(pool_id)},
            headers=auth,
        )
    )
    try:
        _wait_behind_pid(migrated_engine, placing_pid[0])
        assert answers == []
    finally:
        release.set()
        placing.join(15)
        moving.join(15)

    assert outcomes == [Outcome.PLACED]
    assert [answer.status_code for answer in answers] == [200]
    assert answers[0].json()["active_jobs"] == 1


def test_a_placement_waits_for_a_move_and_reports_do_not(
    tenant_id: UUID, factory: sessionmaker[Session], migrated_engine: Engine
) -> None:
    pool_id, worker_id, job_id = _placeable(factory, tenant_id)
    with factory() as moving:
        move_worker(moving, SYSTEM, tenant_id=tenant_id, worker_id=worker_id, pool_id=pool_id)
        with factory() as report:
            # What inserting a row that names the worker takes: not blocked.
            report.execute(
                text("SELECT 1 FROM workers WHERE id = :id FOR KEY SHARE NOWAIT"),
                {"id": worker_id},
            )
        placing, outcomes = _in_thread(lambda: assign(factory, job_id, worker_id))
        _wait_behind(migrated_engine, moving)
        assert outcomes == []
        moving.commit()
    placing.join(15)
    # The move won: the pool seen before the wait is no longer the worker's, so this
    # placement is given up and the next one takes the right pool's lock.
    assert outcomes == [Outcome.WORKER_UNFIT]
    assert assign(factory, job_id, worker_id) is Outcome.PLACED


def test_a_move_that_waited_for_another_move_still_applies(
    client: TestClient,
    operator: tuple[UUID, dict[str, str]],
    factory: sessionmaker[Session],
    migrated_engine: Engine,
) -> None:
    """Read before the lock, the worker would seem to be in the pool already."""
    tenant_id, auth = operator
    pool_id = UUID(_create(client, auth)["id"])
    worker_id = _worker(factory, tenant_id, pool_id=pool_id)
    with factory() as leaving:
        move_worker(leaving, SYSTEM, tenant_id=tenant_id, worker_id=worker_id, pool_id=None)
        thread, answers = _in_thread(
            lambda: client.put(
                f"/api/v1/workers/{worker_id}/pool",
                json={"pool_id": str(pool_id)},
                headers=auth,
            )
        )
        _wait_behind(migrated_engine, leaving)
        assert answers == []
        leaving.commit()
    thread.join(15)

    assert [answer.status_code for answer in answers] == [200]
    with factory() as session:
        assert session.get_one(Worker, worker_id).pool_id == pool_id


def test_a_move_leaves_a_running_job_alone(
    client: TestClient,
    operator: tuple[UUID, dict[str, str]],
    factory: sessionmaker[Session],
) -> None:
    tenant_id, auth = operator
    pool_id, worker_id, job_id = _placeable(factory, tenant_id)
    assert assign(factory, job_id, worker_id) is Outcome.PLACED

    def state() -> tuple[object, ...]:
        with factory() as session:
            job = session.get_one(Job, job_id)
            attempt = session.scalars(
                select(JobAttempt).where(JobAttempt.job_id == job_id)
            ).one()
            worker = session.get_one(Worker, worker_id)
            return (
                job.status, job.version, attempt.status, attempt.worker_id,
                attempt.lease_expires_at, worker.status, worker.connection_id,
                worker.lease_expires_at,
            )  # fmt: skip

    before = state()
    moved = client.put(
        f"/api/v1/workers/{worker_id}/pool",
        json={"pool_id": str(pool_id)},
        headers=auth,
    )
    assert moved.status_code == 200
    assert moved.json()["active_jobs"] == 1
    assert state() == before


# ---------------------------------------------------------------------- migration


def test_region_migration_goes_down_and_up(fresh_migrated_engine: Engine) -> None:
    """The fixture has upgraded to head and checked the models for drift.

    It has a schema of its own: the downgrade changes the shared one.
    """
    migrated_engine = fresh_migrated_engine
    config = Config(str(ALEMBIC_INI))
    with migrated_engine.connect() as connection:
        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
        config.attributes.update(connection=connection, version_table_schema=schema)

        def columns() -> set[str]:
            return {c["name"] for c in inspect(connection).get_columns("workers")}

        assert "region" in columns()
        revision = ScriptDirectory.from_config(config).get_revision(REGION_REVISION)
        assert revision is not None and isinstance(revision.down_revision, str)
        command.downgrade(config, revision.down_revision)
        assert "region" not in columns()
        connection.commit()  # a later revision builds an index outside a transaction
        command.upgrade(config, "head")
        command.check(config)
        assert "region" in columns()


@pytest.mark.parametrize(("length", "stored"), [(0, False), (100, True), (101, False)])
def test_region_length_is_checked(
    factory: sessionmaker[Session], tenant_id: UUID, length: int, stored: bool
) -> None:
    if stored:
        _worker(factory, tenant_id, region="x" * length)
        return
    with pytest.raises(IntegrityError, match="ck_workers_region_length"):
        _worker(factory, tenant_id, region="x" * length)


# ---------------------------------------------------------------------------- CLI

Run = Callable[..., tuple[int, str, str]]


@pytest.fixture
def run(
    migrated_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[Run]:
    def use_test_schema(_url: str) -> Engine:
        return migrated_engine

    for module in (cli, pools_cli):
        monkeypatch.setattr(module, "create_engine", use_test_schema)
    with factory.begin() as session:
        for slug in ("acme", "other"):
            make_tenant(session).slug = slug

    def call(name: str, *arguments: str, slug: str = "acme") -> tuple[int, str, str]:
        code = cli.main([name, "--tenant-slug", slug, *arguments])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    yield call


_PROVISION = (
    "--worker-name", "w", "--platform", "linux", "--environment", "docker",
    "--max-concurrency", "1",
)  # fmt: skip


def _only_worker(factory: sessionmaker[Session]) -> Worker:
    with factory() as session:
        return session.scalars(select(Worker)).one()


def test_cli_creates_a_pool(run: Run, factory: sessionmaker[Session]) -> None:
    create = ("create-pool", "--name", "general", "--max-concurrency", "3")
    code, out, _ = run(
        *create, "--description", "d", "--label", "tier=gold", "--label", "expr=a=b"
    )
    assert code == 0
    with factory() as session:
        pool = session.scalars(select(WorkerPool)).one()
    assert str(pool.id) in out
    assert (pool.name, pool.description, pool.max_concurrency) == ("general", "d", 3)
    assert pool.labels == {"tier": "gold", "expr": "a=b"}

    code, _, err = run(*create)
    assert (code, "already exists" in err) == (1, True)
    assert run(*create, slug="other")[0] == 0
    code, _, err = run(*create, slug="missing")
    assert (code, "does not exist" in err) == (1, True)
    code, _, err = run(*create, "--label", "a=1", "--label", "a=2")
    assert (code, "repeated" in err) == (1, True)
    for bad in ("tier", "=x", "tier=", "tier= x"):
        with pytest.raises(SystemExit):
            run(*create, "--label", bad)


def test_cli_provisions_into_a_pool_and_region(
    run: Run, factory: sessionmaker[Session]
) -> None:
    code, out, err = run("provision-worker", *_PROVISION, "--pool", "general")
    assert (code, out) == (1, "")
    assert "worker pool was not found" in err
    run("create-pool", "--name", "general", "--max-concurrency", "3", slug="other")
    assert run("provision-worker", *_PROVISION, "--pool", "general")[0] == 1
    run("create-pool", "--name", "general", "--max-concurrency", "3")
    code, out, _ = run(
        "provision-worker", *_PROVISION, "--pool", "general", "--region", "eu-west"
    )
    assert code == 0
    assert "bfw_" in out
    worker = _only_worker(factory)  # the refused ones left nothing
    assert worker.region == "eu-west"
    with factory() as session:
        pool = session.get_one(WorkerPool, worker.pool_id)
        assert pool.tenant_id == worker.tenant_id


def test_cli_moves_a_worker_and_sets_its_region(
    run: Run, factory: sessionmaker[Session]
) -> None:
    run("create-pool", "--name", "general", "--max-concurrency", "3")
    assert run("provision-worker", *_PROVISION)[0] == 0
    worker = _only_worker(factory)
    assert (worker.pool_id, worker.region) == (None, None)
    which = ("--worker-id", str(worker.id))

    assert run("set-worker-pool", *which, "--pool", "general")[0] == 0
    assert _only_worker(factory).pool_id is not None
    code, _, err = run("set-worker-pool", *which, "--pool", "missing")
    assert (code, "worker pool was not found" in err) == (1, True)
    assert _only_worker(factory).pool_id is not None
    assert run("set-worker-pool", *which, "--no-pool")[0] == 0
    assert _only_worker(factory).pool_id is None

    assert run("set-worker-region", *which, "--region", "eu-west")[0] == 0
    assert _only_worker(factory).region == "eu-west"
    assert run("set-worker-region", *which, "--clear")[0] == 0
    assert _only_worker(factory).region is None

    for name, change in (
        ("set-worker-pool", "--no-pool"),
        ("set-worker-region", "--clear"),
    ):
        code, _, err = run(name, *which, change, slug="other")
        assert (code, "worker was not found" in err) == (1, True)
        with pytest.raises(SystemExit):  # one of the two choices is required
            run(name, *which)
    with pytest.raises(SystemExit):
        run("set-worker-region", *which, "--region", "x" * 101)


def test_cli_refuses_an_inactive_tenant(
    run: Run, factory: sessionmaker[Session]
) -> None:
    assert run("provision-worker", *_PROVISION)[0] == 0
    worker = _only_worker(factory)
    with factory.begin() as session:
        session.execute(
            update(Tenant).where(Tenant.id == worker.tenant_id).values(status="suspended")
        )
    which = ("--worker-id", str(worker.id))
    for arguments in (
        ("create-pool", "--name", "general", "--max-concurrency", "3"),
        ("set-worker-pool", *which, "--no-pool"),
        ("set-worker-region", *which, "--region", "eu-west"),
    ):
        code, _, err = run(*arguments)
        assert (code, "is not active" in err) == (1, True)
    assert _only_worker(factory).region is None


@pytest.mark.parametrize(
    "arguments",
    [
        ("--max-concurrency", "2147483648"),
        ("--max-concurrency", "3", "--description", "x" * 1001),
        ("--max-concurrency", "3", "--description", " "),
        ("--max-concurrency", "3", "--description", "a\x1b[31mb"),
    ],
)
def test_cli_refuses_bad_pool_values(run: Run, arguments: tuple[str, ...]) -> None:
    with pytest.raises(SystemExit) as refused:
        run("create-pool", "--name", "general", *arguments)
    assert refused.value.code == 2


@pytest.mark.parametrize("region", ["", " ", "eu\nwest"])
def test_cli_refuses_a_bad_region(run: Run, region: str) -> None:
    with pytest.raises(SystemExit) as refused:
        run("set-worker-region", "--worker-id", str(uuid4()), "--region", region)
    assert refused.value.code == 2


@pytest.mark.parametrize("bad", ["\x00", "\x1b", "\r", "\x85", "\u202e"])
def test_a_description_has_no_control_characters(
    client: TestClient, auth: dict[str, str], bad: str
) -> None:
    body = {"name": "general", "max_concurrency": 1}
    refused = client.post(POOLS, json={**body, "description": f"a{bad}b"}, headers=auth)
    assert refused.status_code == 422
    text = "Linux\tworkers\nfor \u00e9quipe \U0001f469\u200d\U0001f4bb"
    created = client.post(POOLS, json={**body, "description": text}, headers=auth)
    assert (created.status_code, created.json()["description"]) == (201, text)


@pytest.mark.parametrize(("offset", "status"), [(2**63 - 1, 200), (2**63, 422)])
def test_pool_offset_is_bounded(
    client: TestClient, auth: dict[str, str], offset: int, status: int
) -> None:
    listed = client.get(POOLS, params={"offset": offset}, headers=auth)
    assert listed.status_code == status


def test_pool_write_is_not_a_default_scope() -> None:
    assert "pool:write" in cli._AVAILABLE_SCOPES
    assert "pool:write" not in cli._BOOTSTRAP_SCOPES
