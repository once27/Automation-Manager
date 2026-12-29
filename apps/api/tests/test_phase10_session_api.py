# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 10: the session API, its key commands and the check of the keys at startup.

Tenant isolation and roles are in ``test_phase11_tenant_isolation.py`` and
``test_phase11_people_routes.py``; the audit rows in ``test_phase11_audit.py``.
"""

import asyncio
import base64
import contextlib
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api import cli, main
from browserfleet_api.audit.log import SYSTEM
from browserfleet_api.db.models import (
    AuditLog,
    BrowserSession,
    Job,
    JobAttempt,
    SessionLease,
    SessionSnapshot,
)
from browserfleet_api.sessions import cleanup, leases, service
from browserfleet_api.sessions import cli as session_cli
from browserfleet_api.sessions.crypto import associated_data, new_data_key
from browserfleet_api.sessions.keys import KeyringFile, SessionKeyError
from browserfleet_worker.job_secrets import is_exact_origin
from database_support import migrated_engine  # noqa: F401  (fixture)
from fastapi import FastAPI
from log_support import clean_logging  # noqa: F401  (fixture)
from retention_support import RecordingStore, Run, make_run
from sqlalchemy import Engine, select
from test_phase11_audit import MARK, OPERATOR, World, world  # noqa: F401  (fixture)

FLOW = f"{MARK} flow"  # the name ``World.workflow`` gives a family
ORIGIN = "https://portal.example.com"
FIELDS = {
    "id",
    "name",
    "browser",
    "status",
    "workflows",
    "origins",
    "worker_pool",
    "regions",
    "idle_timeout_seconds",
    "created_at",
    "expires_at",
    "idle_expires_at",
    "last_used_at",
    "revoked_at",
    "restore_failed_at",
    "state_version",
    "current_job_id",
}
OBJECT_KEY = "sessions/zq-object-key"
WRAPPED = b"zq-wrapped-key"


def body(**changed: Any) -> dict[str, Any]:
    return {"name": "portal", "workflows": [FLOW], "origins": [ORIGIN], **changed}


def make_session(world: World, **changed: Any) -> str:
    world.workflow()
    return world.http("POST", "/sessions", 201, json=body(**changed)).json()["id"]


def row(world: World, session_id: str) -> BrowserSession:
    with world.factory() as session:
        return session.get_one(BrowserSession, UUID(session_id))


def snapshots(world: World) -> dict[str, tuple[str, bytes | None]]:
    with world.factory() as session:
        return {
            each.object_key: (each.status, each.wrapped_key)
            for each in session.scalars(select(SessionSnapshot))
        }


def add_current_state(world: World, session_id: str) -> None:
    with world.factory.begin() as session:
        browser_session = session.get_one(BrowserSession, UUID(session_id))
        browser_session.storage_ref = OBJECT_KEY
        browser_session.storage_version = "1"
        session.add(
            SessionSnapshot(
                tenant_id=world.tenant_id,
                session_id=browser_session.id,
                generation=browser_session.generation,
                version=1,
                status="current",
                object_key=OBJECT_KEY,
                key_id="k1",
                wrapped_key=WRAPPED,
                attempt_id=uuid4(),
            )
        )


def running(world: World, session_id: str) -> Run:
    """A granted run that holds the session's lease, with a pending upload."""
    run = make_run(world.factory, world.tenant_id)
    with world.factory.begin() as session:
        job = session.get_one(Job, run.job_id)
        job.session_id = UUID(session_id)
        job.status = "RUNNING"
        job.assigned_worker_id = run.worker_id
        job.current_lease_id = run.lease_id
        session.get_one(JobAttempt, run.attempt_id).status = "RUNNING"
        locked = leases.lock_session(session, world.tenant_id, UUID(session_id))
        assert locked is not None
        assert leases.take_lease(
            session,
            browser_session=locked,
            job_id=run.job_id,
            worker_id=run.worker_id,
            attempt_id=run.attempt_id,
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        session.add(
            SessionSnapshot(
                tenant_id=world.tenant_id,
                session_id=UUID(session_id),
                generation=locked.generation,
                version=2,
                object_key=f"sessions/pending-{uuid4()}",
                key_id="k1",
                wrapped_key=WRAPPED,
                attempt_id=run.attempt_id,
            )
        )
    return run


def hold_for_upload(world: World, run: Run) -> None:
    """As after ``job.completed`` with a new state: not yet checked."""
    with world.factory.begin() as session:
        snapshot = session.scalars(
            select(SessionSnapshot).where(SessionSnapshot.attempt_id == run.attempt_id)
        ).one()
        snapshot.status = "declared"
        session.get_one(Job, run.job_id).status = "SUCCEEDED"


def job_status(world: World, run: Run) -> str:
    with world.factory() as session:
        return session.get_one(Job, run.job_id).status


def lease(world: World, run: Run) -> SessionLease:
    with world.factory() as session:
        found = leases.lease_of_attempt(
            session, world.tenant_id, run.job_id, run.attempt_id
        )
        assert found is not None
        return found


def actions(world: World) -> list[str]:
    return [entry.action for entry in world.rows()]


# -------------------------------------------------------------- making and reading


def test_a_new_session_and_its_defaults(world: World) -> None:
    session_id = make_session(world, regions=["eu"])
    answer = world.http("GET", f"/sessions/{session_id}", 200).json()
    assert set(answer) == FIELDS
    assert (answer["status"], answer["browser"], answer["regions"]) == (
        "available",
        "chromium",
        ["eu"],
    )
    assert (answer["workflows"], answer["origins"]) == ([FLOW], [ORIGIN])
    assert answer["idle_timeout_seconds"] == 7 * 86400
    assert answer["state_version"] is None and answer["current_job_id"] is None
    lifetime = datetime.fromisoformat(answer["expires_at"]) - datetime.fromisoformat(
        answer["created_at"]
    )
    assert timedelta(days=30) <= lifetime < timedelta(days=30, minutes=1)
    page = world.http("GET", "/sessions", 200).json()
    assert page == {"items": [answer], "limit": 100, "offset": 0}


def test_no_answer_holds_state_keys_or_links(world: World) -> None:
    session_id = make_session(world)
    add_current_state(world, session_id)
    running(world, session_id)
    texts: list[str] = []
    for method, path in (
        ("GET", "/sessions"),
        ("GET", f"/sessions/{session_id}"),
        ("GET", f"/sessions/{session_id}/history"),
        ("POST", f"/sessions/{session_id}/reset"),
        ("POST", f"/sessions/{session_id}/revoke"),
    ):
        texts.append(world.http(method, path, 200).text)
    for text in texts:
        assert "zq-object-key" not in text and "zq-wrapped" not in text
        assert base64.b64encode(WRAPPED).decode() not in text
        assert "http://" not in text  # no link: the origin is https


@pytest.mark.parametrize(
    "changed",
    [
        {"workflows": []},
        {"workflows": [FLOW, FLOW]},
        {"origins": []},
        {"origins": [f"{ORIGIN}/"]},
        {"origins": [f"{ORIGIN}:443"]},
        {"origins": ["https://*.example.com"]},
        {"origins": [f"https://{n}.example.com" for n in range(21)]},
        {"browser": "firefox"},
        {"idle_timeout_seconds": 3599},
        {"idle_timeout_seconds": 90 * 86400 + 1},
        {"max_lifetime_seconds": 365 * 86400 + 1},
        {"name": "a\nb"},
        {"tenant_id": str(uuid4())},
    ],
)
def test_a_bad_request_makes_nothing(world: World, changed: dict[str, Any]) -> None:
    world.workflow()
    answer = world.http("POST", "/sessions", 422, json=body(**changed))
    assert answer.json()["error"]["code"] == "VALIDATION_ERROR"
    assert world.http("GET", "/sessions", 200).json()["items"] == []


def test_names_that_do_not_fit_are_refused(world: World) -> None:
    make_session(world)
    for changed, status, code in (
        ({"name": "x", "workflows": ["none such"]}, 422, "UNKNOWN_WORKFLOW"),
        ({"name": "x", "worker_pool": "none such"}, 422, "UNKNOWN_WORKER_POOL"),
        ({}, 409, "SESSION_NAME_TAKEN"),
    ):
        answer = world.http("POST", "/sessions", status, json=body(**changed))
        assert answer.json()["error"]["code"] == code
        assert "none such" not in answer.text
    assert actions(world) == ["session.created"]


def test_a_session_of_a_pool_names_it(world: World) -> None:
    world.pool("gpu")
    session_id = make_session(world, worker_pool="gpu")
    answer = world.http("GET", f"/sessions/{session_id}", 200).json()
    assert answer["worker_pool"] == "gpu"


def test_without_keys_nothing_is_made_but_one_can_still_be_revoked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = make_session(world)
    # Not monkeypatch again: it cannot see what the state holds and would delete twice.
    main.app.state.session_keys = None
    refused = world.http("POST", "/sessions", 503, json=body(name="other"))
    assert refused.json()["error"]["code"] == "SESSIONS_DISABLED"
    answer = world.http("POST", f"/sessions/{session_id}/revoke", 200).json()
    assert answer["status"] == "revoked"


@pytest.mark.parametrize(
    "origin",
    [
        "https://a.example.com",
        "http://localhost:8080",
        "https://[::1]:8443",
        "https://127.0.0.1",
        "https://127.1",
        "https://a.example.com:443",
        "http://a.example.com:80",
        "https://a.example.com:65536",
        "https://A.example.com",
        "https://a.example.com/",
        "https://user@a.example.com",
        "ftp://a.example.com",
        "https://[::ffff:1.2.3.4]",
        "a.example.com",
    ],
)
def test_the_api_takes_the_origins_that_the_worker_takes(origin: str) -> None:
    assert service.is_exact_origin(origin) == is_exact_origin(origin)


# -------------------------------------------------------------------------- revoke


def test_revoking_destroys_the_keys_and_cancels_the_run(world: World) -> None:
    session_id = make_session(world)
    add_current_state(world, session_id)
    run = running(world, session_id)

    answer = world.http("POST", f"/sessions/{session_id}/revoke", 200).json()

    assert (answer["status"], answer["state_version"]) == ("revoked", None)
    assert answer["revoked_at"] is not None
    assert row(world, session_id).generation == 2
    assert set(snapshots(world).values()) == {("discarded", None)}
    assert job_status(world, run) == "CANCEL_REQUESTED"
    # The run keeps the lease until it has ended.
    assert lease(world, run).status == "active"
    expected = ["session.created", "session.revoked", "job.cancel_requested"]
    assert actions(world) == expected

    world.http("POST", f"/sessions/{session_id}/revoke", 200)
    assert actions(world) == expected
    assert row(world, session_id).generation == 2


def test_revoking_again_cancels_a_run_that_the_first_one_missed(world: World) -> None:
    session_id = make_session(world)
    run = running(world, session_id)
    with world.factory.begin() as session:  # as if the API stopped after the commit
        service.revoke_session(
            session,
            SYSTEM,
            tenant_id=world.tenant_id,
            session_id=UUID(session_id),
        )
    world.http("POST", f"/sessions/{session_id}/revoke", 200)
    assert job_status(world, run) == "CANCEL_REQUESTED"


@pytest.mark.parametrize("action", ["revoke", "reset"])
def test_a_lease_held_for_an_upload_ends_at_once(world: World, action: str) -> None:
    """Nothing else would end it: the upload it waits for is thrown away."""
    session_id = make_session(world)
    run = running(world, session_id)
    hold_for_upload(world, run)

    world.http("POST", f"/sessions/{session_id}/{action}", 200)

    ended = lease(world, run)
    assert (ended.status, ended.outcome) == ("released", "superseded")
    assert set(snapshots(world).values()) == {("discarded", None)}
    assert job_status(world, run) == "SUCCEEDED"


# --------------------------------------------------------------------------- reset


def test_resetting_throws_the_state_away_and_lets_the_run_go_on(world: World) -> None:
    session_id = make_session(world)
    add_current_state(world, session_id)
    run = running(world, session_id)

    answer = world.http("POST", f"/sessions/{session_id}/reset", 200).json()

    assert (answer["status"], answer["state_version"]) == ("in_use", None)
    assert answer["current_job_id"] == str(run.job_id)
    assert row(world, session_id).generation == 2
    states = snapshots(world)
    assert states.pop(OBJECT_KEY) == ("discarded", None)
    # The run's own upload: left to the run, and refused when it reports it.
    assert list(states.values()) == [("pending", WRAPPED)]
    assert job_status(world, run) == "RUNNING"
    assert lease(world, run).status == "active"


def test_a_failed_restore_shows_until_a_reset(world: World) -> None:
    session_id = make_session(world)
    add_current_state(world, session_id)
    with world.factory.begin() as session:
        leases.mark_restore_failed(session, world.tenant_id, UUID(session_id))
    answer = world.http("GET", f"/sessions/{session_id}", 200).json()
    assert answer["status"] == "needs_reset"
    assert answer["restore_failed_at"] is not None

    answer = world.http("POST", f"/sessions/{session_id}/reset", 200).json()

    assert (answer["status"], answer["restore_failed_at"]) == ("available", None)
    assert row(world, session_id).restore_failed_at is None


@pytest.mark.parametrize("ended", ["revoked", "expired"])
def test_an_ended_session_cannot_be_reset(world: World, ended: str) -> None:
    session_id = make_session(world)
    if ended == "revoked":
        world.http("POST", f"/sessions/{session_id}/revoke", 200)
    else:
        with world.factory.begin() as session:
            browser_session = session.get_one(BrowserSession, UUID(session_id))
            browser_session.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    before = row(world, session_id).generation
    refused = world.http("POST", f"/sessions/{session_id}/reset", 409)
    assert refused.json()["error"]["code"] == "SESSION_UNAVAILABLE"
    assert row(world, session_id).generation == before


# ---------------------------------------------------------------- expiry, history


def test_an_idle_session_shows_as_expired_and_the_clean_up_records_it(
    world: World,
) -> None:
    session_id = make_session(world, idle_timeout_seconds=3600)
    add_current_state(world, session_id)
    with world.factory.begin() as session:
        browser_session = session.get_one(BrowserSession, UUID(session_id))
        browser_session.last_used_at = datetime.now(UTC) - timedelta(hours=2)
    answer = world.http("GET", f"/sessions/{session_id}", 200).json()
    assert (answer["status"], answer["idle_expires_at"]) == ("expired", None)
    assert answer["state_version"] is None

    cleanup.SessionCleanUp(world.factory, RecordingStore(), None)._expire_sessions()

    assert row(world, session_id).status == "expired"
    assert set(snapshots(world).values()) == {("discarded", None)}
    assert actions(world) == ["session.created", "session.expired"]


def test_the_history_lists_the_runs_newest_first(world: World) -> None:
    session_id = make_session(world)
    first = running(world, session_id)
    with world.factory.begin() as session:
        assert leases.end_lease(
            session,
            tenant_id=world.tenant_id,
            job_id=first.job_id,
            attempt_id=first.attempt_id,
            outcome=leases.LeaseOutcome.RUN_FAILED,
        )
    second = running(world, session_id)

    page = world.http("GET", f"/sessions/{session_id}/history", 200).json()

    assert [
        (item["job_id"], item["status"], item["outcome"]) for item in page["items"]
    ] == [
        (str(second.job_id), "active", None),
        (str(first.job_id), "released", "run_failed"),
    ]
    assert page["items"][0]["released_at"] is None
    older = world.http("GET", f"/sessions/{session_id}/history?offset=1", 200).json()
    assert [item["job_id"] for item in older["items"]] == [str(first.job_id)]
    world.http("GET", f"/sessions/{uuid4()}/history", 404)


# ---------------------------------------------------------------- keys and the CLI


def test_startup_refuses_a_key_file_that_lacks_a_stored_key(world: World) -> None:
    add_current_state(world, make_session(world))
    keys = KeyringFile("k1", {"k1": bytes(32)})
    # A real wrapped key: the check opens one.
    with world.factory.begin() as session:
        snapshot = session.scalars(select(SessionSnapshot)).one()
        snapshot.key_id, snapshot.wrapped_key = keys.wrap(
            new_data_key(),
            associated_data(
                tenant_id=snapshot.tenant_id,
                session_id=snapshot.session_id,
                generation=snapshot.generation,
                version=snapshot.version,
            ),
        )
    main.check_session_keys(world.factory, keys)
    with pytest.raises(SessionKeyError, match="k1"):
        main.check_session_keys(world.factory, KeyringFile("k2", {"k2": bytes(32)}))


UNUSABLE = "saved logins cannot be used"


def warnings_of_saved_logins(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == main.__name__ and record.levelno >= logging.WARNING
    ]


def test_the_api_starts_and_warns_of_saved_logins_without_a_key_file(
    world: World,
    clean_logging: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The real start of the API, with a broker that is down."""
    add_current_state(world, make_session(world))
    monkeypatch.setenv("BROWSERFLEET_RABBITMQ_URL", "amqp://u:p@127.0.0.1:1/")
    for name in (
        "BROWSERFLEET_SESSION_KEY_FILE",
        "BROWSERFLEET_ARTIFACT_ENDPOINT",
        "BROWSERFLEET_TRACES_ENDPOINT",
    ):
        monkeypatch.delenv(name, raising=False)

    def engine(_url: str) -> Engine:
        return world.engine

    monkeypatch.setattr(main, "create_engine", engine)
    monkeypatch.setattr(main, "get_database_url", lambda: "unused")
    monkeypatch.setattr(main, "load_login_settings", lambda: None)
    # It replaces the handlers, pytest's among them.
    monkeypatch.setattr(main, "configure_request_logging", lambda: None)

    async def run() -> None:
        async with main.lifespan(FastAPI()):
            pass

    asyncio.run(run())

    [warning] = warnings_of_saved_logins(caplog)
    assert warning.startswith(UNUSABLE) and "1 session(s)" in warning
    assert OBJECT_KEY not in warning


@pytest.mark.parametrize(
    "case",
    [
        "no session",
        "nothing saved",
        "revoked",
        "expired",
        "over",
        "idle",
        "destroyed",
        "needs reset",
    ],
)
def test_no_warning_without_a_saved_login_that_needs_a_key(
    world: World, caplog: pytest.LogCaptureFixture, case: str
) -> None:
    if case != "no session":
        session_id = make_session(world)
        if case != "nothing saved":
            add_current_state(world, session_id)
            main.warn_of_unusable_saved_logins(world.factory)
            assert len(warnings_of_saved_logins(caplog)) == 1
            caplog.clear()
        with world.factory.begin() as session:
            found = session.get_one(BrowserSession, UUID(session_id))
            long_ago = datetime.now(UTC) - timedelta(days=365)
            if case in ("revoked", "expired"):
                found.status = case
            elif case == "over":  # not yet swept
                found.expires_at = long_ago
            elif case == "idle":
                found.last_used_at = long_ago
            elif case == "needs reset":
                found.restore_failed_at = long_ago
            elif case == "destroyed":
                snapshot = session.scalars(select(SessionSnapshot)).one()
                snapshot.status, snapshot.wrapped_key = "discarded", None

    main.warn_of_unusable_saved_logins(world.factory)

    assert warnings_of_saved_logins(caplog) == []


def test_a_new_key_is_added_and_the_data_keys_move_to_it(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(session_cli, "create_engine", lambda _: world.engine)  # pyright: ignore[reportUnknownArgumentType, reportUnknownLambdaType]
    monkeypatch.setattr(session_cli, "get_database_url", lambda: "unused")
    path = tmp_path / "session-keys.json"
    monkeypatch.setenv("BROWSERFLEET_SESSION_KEY_FILE", str(path))
    assert cli.main(["generate-session-key"]) == 0

    session_id = make_session(world)
    add_current_state(world, session_id)
    bound = associated_data(
        tenant_id=world.tenant_id,
        session_id=UUID(session_id),
        generation=1,
        version=1,
    )
    with world.factory.begin() as session:
        snapshot = session.scalars(select(SessionSnapshot)).one()
        data_key = bytes(range(32))
        snapshot.key_id, snapshot.wrapped_key = KeyringFile.read(path).wrap(
            data_key, bound
        )

    assert cli.main(["generate-session-key"]) == 0
    document = json.loads(path.read_bytes())
    assert document["active"] == "k1" and set(document["keys"]) == {"k1", "k2"}
    assert cli.main(["generate-session-key", "--key-id", "k2"]) == 1
    assert json.loads(path.read_bytes()) == document
    path.write_text(json.dumps({**document, "active": "k2"}))
    before = len(world.rows())
    assert cli.main(["rewrap-session-keys"]) == 0
    [entry] = world.rows()[before:]
    assert (entry.tenant_id, entry.action, entry.target_type, entry.target_id) == (
        world.tenant_id,
        "session.key_rewrapped",
        "session",
        UUID(session_id),
    )
    assert (entry.actor_type, entry.actor_label) == ("cli", OPERATOR)
    assert entry.metadata_json == {"generation": 1, "version": 1}
    # Nothing is left to wrap, so nothing is recorded.
    assert cli.main(["rewrap-session-keys"]) == 0
    assert len(world.rows()) == before + 1

    with world.factory() as session:
        snapshot = session.scalars(select(SessionSnapshot)).one()
    assert snapshot.key_id == "k2" and snapshot.wrapped_key is not None
    provider = KeyringFile.read(path)
    assert provider.unwrap("k2", snapshot.wrapped_key, bound) == data_key
    printed = capsys.readouterr()
    for key in document["keys"].values():
        assert key not in printed.out and key not in printed.err


def test_a_failed_check_for_saved_logins_does_not_stop_the_start(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(_: object) -> int:
        raise RuntimeError("the database is away")

    monkeypatch.setattr(main, "count_saved_logins", fail)

    main.warn_of_unusable_saved_logins(world.factory)

    assert "could not check for saved logins" in caplog.text


def test_a_rewrap_without_its_audit_row_changes_nothing(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_cli, "create_engine", lambda _: world.engine)  # pyright: ignore[reportUnknownArgumentType, reportUnknownLambdaType]
    monkeypatch.setattr(session_cli, "get_database_url", lambda: "unused")
    path = tmp_path / "session-keys.json"
    monkeypatch.setenv("BROWSERFLEET_SESSION_KEY_FILE", str(path))
    assert cli.main(["generate-session-key"]) == 0
    session_id = make_session(world)
    add_current_state(world, session_id)
    bound = associated_data(
        tenant_id=world.tenant_id,
        session_id=UUID(session_id),
        generation=1,
        version=1,
    )
    with world.factory.begin() as session:
        snapshot = session.scalars(select(SessionSnapshot)).one()
        snapshot.key_id, snapshot.wrapped_key = KeyringFile.read(path).wrap(
            bytes(range(32)), bound
        )
        wrapped = snapshot.wrapped_key
    assert cli.main(["generate-session-key"]) == 0
    document = json.loads(path.read_bytes())
    path.write_text(json.dumps({**document, "active": "k2"}))

    def fail(*_: object, **__: object) -> None:
        raise RuntimeError("no audit row")

    monkeypatch.setattr(session_cli, "record", fail)
    with contextlib.suppress(RuntimeError):
        cli.main(["rewrap-session-keys"])

    with world.factory() as session:
        snapshot = session.scalars(select(SessionSnapshot)).one()
    assert (snapshot.key_id, snapshot.wrapped_key) == ("k1", wrapped)


def test_rewrapping_says_what_it_could_not_do(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(session_cli, "create_engine", lambda _: world.engine)  # pyright: ignore[reportUnknownArgumentType, reportUnknownLambdaType]
    monkeypatch.setattr(session_cli, "get_database_url", lambda: "unused")
    path = tmp_path / "session-keys.json"
    monkeypatch.setenv("BROWSERFLEET_SESSION_KEY_FILE", str(path))
    assert cli.main(["generate-session-key", "--key-id", "other"]) == 0
    add_current_state(world, make_session(world))  # its key "k1" is not in the file

    assert cli.main(["rewrap-session-keys"]) == 1

    assert "keep the old keys" in capsys.readouterr().err
    assert snapshots(world)[OBJECT_KEY] == ("current", WRAPPED)
    with world.factory() as session:
        assert not session.scalars(
            select(AuditLog).where(AuditLog.action == "session.key_rewrapped")
        ).all()


def test_a_broken_key_file_is_not_overwritten(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "session-keys.json"
    path.write_text("not a key file")
    assert cli.main(["generate-session-key", "--key-file", str(path)]) == 1
    assert path.read_text() == "not a key file"
    assert "nothing was changed" in capsys.readouterr().err
