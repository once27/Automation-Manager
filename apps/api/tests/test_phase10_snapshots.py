# ruff: noqa: F811
# pyright: reportUnusedImport=false, reportPrivateUsage=false
"""Phase 10: what a session run is given, which upload replaces the state, and the
clean-up. With real object storage."""

import asyncio
import base64
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from artifact_support import Bucket, bucket, put  # noqa: F401  (fixture)
from browserfleet_api.artifacts.keys import upload_key
from browserfleet_api.artifacts.storage import ArtifactStore
from browserfleet_api.db.models import (
    AuditLog,
    BrowserSession,
    Job,
    JobAttempt,
    SessionLease,
    SessionSnapshot,
)
from browserfleet_api.jobs.service import GrantDecision
from browserfleet_api.main import check_session_keys
from browserfleet_api.sessions import cleanup, leases
from browserfleet_api.sessions.crypto import associated_data, open_sealed, seal
from browserfleet_api.sessions.keys import KeyringFile, SessionKeyError
from browserfleet_api.sessions.snapshots import (
    GrantMaterial,
    check_upload,
    session_grant,
)
from browserfleet_api.workers.protocol import (
    JobAcceptedPayload,
    SessionGrant,
    SessionSave,
    SessionStateReport,
)
from browserfleet_api.workers.router import _send_lease_answer
from database_support import migrated_engine  # noqa: F401  (fixture)
from retention_support import Factory, Run, factory, make_run  # noqa: F401  (fixture)
from sqlalchemy import select, update
from starlette.websockets import WebSocket

KEYS = KeyringFile("k1", {"k1": bytes(range(32))})
STATE = b"cookie=canary-value-of-a-login"


@dataclass(frozen=True)
class Started:
    factory: Factory
    store: ArtifactStore
    run: Run
    session_id: UUID

    def grant(self) -> GrantMaterial:
        return session_grant(
            self.factory,
            self.store,
            KEYS,
            tenant_id=self.run.tenant_id,
            worker_id=self.run.worker_id,
            job_id=self.run.job_id,
            dispatch_id=self.run.dispatch_id,
            lease_id=self.run.lease_id,
        )

    def sealed(self, grant: SessionGrant, data: bytes = STATE) -> bytes:
        """What the worker would upload."""
        return seal(data, _key(grant.save), self.bound(grant, grant.save.version))

    def bound(self, grant: SessionGrant, version: int) -> bytes:
        return associated_data(
            tenant_id=grant.associated.tenant_id,
            session_id=grant.session_id,
            generation=grant.associated.generation,
            version=version,
        )

    def report(
        self, grant: SessionGrant, sealed: bytes, *, upload: bool = True
    ) -> None:
        """Upload, and apply what ``job.completed`` says about it."""
        if upload:
            assert put(grant.save.url, sealed) == 200
        with self.factory.begin() as session:
            assert leases.settle_completed_run(
                session,
                tenant_id=self.run.tenant_id,
                job_id=self.run.job_id,
                attempt_id=self.run.attempt_id,
                report=SessionStateReport(
                    saved=True,
                    version=grant.save.version,
                    size_bytes=len(sealed),
                    checksum=f"sha256:{hashlib.sha256(sealed).hexdigest()}",
                ),
            )

    def check(self) -> None:
        check_upload(
            self.factory,
            self.store,
            KEYS,
            tenant_id=self.run.tenant_id,
            job_id=self.run.job_id,
        )

    def clean_up(self) -> None:
        cleanup.SessionCleanUp(self.factory, self.store, KEYS)()

    def session(self) -> BrowserSession:
        with self.factory() as session:
            return session.get_one(BrowserSession, self.session_id)

    def leases(self) -> list[SessionLease]:
        with self.factory() as session:
            return list(
                session.scalars(select(SessionLease).order_by(SessionLease.created_at))
            )

    def snapshots(self) -> list[SessionSnapshot]:
        with self.factory() as session:
            return list(
                session.scalars(
                    select(SessionSnapshot).order_by(SessionSnapshot.created_at)
                )
            )


def _key(part: SessionSave | Any) -> bytes:
    return base64.b64decode(part.key.get_secret_value())


def _take(factory: Factory, run: Run, session_id: UUID) -> None:
    """Make the run the session's, as a placement does."""
    with factory.begin() as session:
        job = session.get_one(Job, run.job_id)
        job.session_id = session_id
        job.status = "RUNNING"
        job.assigned_worker_id = run.worker_id
        job.current_lease_id = run.lease_id
        session.get_one(JobAttempt, run.attempt_id).status = "RUNNING"
        locked = leases.lock_session(session, run.tenant_id, session_id)
        assert locked is not None
        assert leases.take_lease(
            session,
            browser_session=locked,
            job_id=run.job_id,
            worker_id=run.worker_id,
            attempt_id=run.attempt_id,
            expires_at=datetime.now(UTC) + timedelta(minutes=1),
        )


def _start(factory: Factory, store: ArtifactStore) -> Started:
    run = make_run(factory)
    with factory.begin() as session:
        browser_session = BrowserSession(
            tenant_id=run.tenant_id,
            name=f"s-{uuid4().hex}",
            browser="chromium",
            session_mode="persistent",
            expires_at=datetime.now(UTC) + timedelta(days=30),
            allowed_origins=["https://app.example.com"],
        )
        session.add(browser_session)
        session.flush()
        session_id = browser_session.id
    _take(factory, run, session_id)
    return Started(factory, store, run, session_id)


def _next_run(earlier: Started) -> Started:
    run = make_run(earlier.factory, earlier.run.tenant_id)
    _take(earlier.factory, run, earlier.session_id)
    return Started(earlier.factory, earlier.store, run, earlier.session_id)


@pytest.fixture
def started(factory: Factory, bucket: Bucket) -> Started:
    return _start(factory, bucket.store())


def _saved_once(started: Started) -> SessionGrant:
    grant = started.grant().grant
    assert grant is not None
    started.report(grant, started.sealed(grant))
    started.check()
    return grant


def test_the_second_run_is_given_what_the_first_saved(
    started: Started, bucket: Bucket
) -> None:
    first = _saved_once(started)
    assert first.restore is None
    lease = started.leases()[0]
    assert (lease.status, lease.outcome, lease.saved_version) == (
        "released",
        "saved",
        1,
    )
    [snapshot] = started.snapshots()
    assert snapshot.status == "current"
    session = started.session()
    assert (session.storage_ref, session.storage_version) == (snapshot.object_key, "1")
    # Nothing readable is stored, and the holding copy is gone.
    assert b"canary" not in bucket.read(snapshot.object_key)
    assert upload_key(snapshot.object_key) not in bucket.names()
    with started.factory() as db:
        actions = list(db.scalars(select(AuditLog.action)))
    assert sorted(actions) == ["session.state_saved", "session.used"]

    second = _next_run(started)
    grant = second.grant().grant
    assert grant is not None and grant.restore is not None
    assert (grant.restore.version, grant.save.version) == (1, 2)
    stored = bucket.read(snapshot.object_key)
    assert open_sealed(stored, _key(grant.restore), second.bound(grant, 1)) == STATE


def test_a_repeated_accept_gets_the_same_keys(started: Started) -> None:
    first, again = started.grant().grant, started.grant().grant
    assert first is not None and again is not None
    assert (_key(first.save), first.save.version) == (
        _key(again.save),
        again.save.version,
    )
    assert len(started.snapshots()) == 1


@pytest.mark.parametrize(
    "changed",
    [{"status": "revoked"}, {"expires_at": datetime(2020, 1, 1, tzinfo=UTC)}],
    ids=["revoked", "lifetime-over"],
)
def test_a_session_that_may_no_longer_be_used_is_not_given(
    started: Started, changed: dict[str, Any]
) -> None:
    with started.factory.begin() as session:
        session.execute(update(BrowserSession).values(**changed))
    material = started.grant()
    assert not material.run and material.grant is None
    assert started.snapshots() == []


def test_without_keys_the_run_does_not_begin(started: Started) -> None:
    material = session_grant(
        started.factory,
        started.store,
        None,
        tenant_id=started.run.tenant_id,
        worker_id=started.run.worker_id,
        job_id=started.run.job_id,
        dispatch_id=started.run.dispatch_id,
        lease_id=started.run.lease_id,
    )
    assert not material.run


@pytest.mark.parametrize("fault", ["changed", "foreign-key", "not-uploaded"])
def test_a_bad_upload_leaves_the_last_state(started: Started, fault: str) -> None:
    _saved_once(started)
    [good] = started.snapshots()
    second = _next_run(started)
    grant = second.grant().grant
    assert grant is not None
    sealed = second.sealed(grant)
    if fault == "changed":
        second.report(grant, sealed, upload=False)
        assert put(grant.save.url, sealed[:-1] + b"x") == 200
    elif fault == "foreign-key":
        # It is what was reported, and does not open with the version's key.
        second.report(grant, seal(STATE, bytes(32), second.bound(grant, 2)))
    else:
        second.report(grant, sealed, upload=False)
    second.check()
    assert second.leases()[-1].outcome == "refused"
    assert second.session().storage_ref == good.object_key
    assert [s.status for s in second.snapshots()] == ["current", "discarded"]


@pytest.mark.parametrize(
    "changed", [{"generation": 2}, {"status": "revoked"}], ids=["reset", "revoked"]
)
def test_a_reset_or_revocation_before_the_check_wins(
    started: Started, changed: dict[str, Any]
) -> None:
    grant = started.grant().grant
    assert grant is not None
    started.report(grant, started.sealed(grant))
    with started.factory.begin() as session:
        session.execute(update(BrowserSession).values(**changed))
    started.check()
    assert started.leases()[0].outcome == "superseded"
    assert started.session().storage_ref is None
    assert started.snapshots()[0].wrapped_key is None


def test_the_clean_up_finishes_what_a_stopped_process_left(started: Started) -> None:
    grant = started.grant().grant
    assert grant is not None
    started.report(grant, started.sealed(grant))
    started.clean_up()  # nothing checked it
    assert started.leases()[0].outcome == "saved"


def test_an_upload_not_accepted_in_time_is_given_up(started: Started) -> None:
    grant = started.grant().grant
    assert grant is not None
    started.report(grant, started.sealed(grant))
    with started.factory.begin() as session:
        session.execute(update(SessionLease).values(expires_at=datetime.now(UTC)))
    # Without keys the check is left out, so only the hold's end applies.
    cleanup.SessionCleanUp(started.factory, started.store, None)()
    assert started.leases()[0].outcome == "refused"
    assert started.session().storage_ref is None


def test_an_expired_session_loses_its_keys_and_objects(
    started: Started, bucket: Bucket
) -> None:
    _saved_once(started)
    with started.factory.begin() as session:
        session.execute(
            update(BrowserSession).values(
                last_used_at=datetime.now(UTC) - timedelta(days=8)
            )
        )
    started.clean_up()
    assert started.session().status == "expired"
    [snapshot] = started.snapshots()
    assert (snapshot.status, snapshot.wrapped_key) == ("discarded", None)
    # Kept while an upload link or a check could still name it.
    assert snapshot.object_key in bucket.names()
    with started.factory.begin() as session:
        session.execute(
            update(SessionSnapshot).values(
                created_at=datetime.now(UTC) - timedelta(hours=3)
            )
        )
    started.clean_up()
    assert started.snapshots() == []
    assert bucket.names("sessions/") == set()


class _Socket:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(text)


def test_the_grant_is_written_to_the_message_and_to_no_log(
    started: Started, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="browserfleet_api")
    material = started.grant()
    assert material.grant is not None
    key = material.grant.save.key.get_secret_value()
    accepted = JobAcceptedPayload(
        job_id=started.run.job_id,
        dispatch_id=started.run.dispatch_id,
        lease_id=started.run.lease_id,
        execution_id=uuid4(),
    )
    decision = GrantDecision(
        granted=True,
        lease_expires_at=datetime.now(UTC),
        changed=True,
        reason="granted",
    )
    socket = _Socket()

    def send(given: GrantMaterial) -> dict[str, Any]:
        asyncio.run(
            _send_lease_answer(
                cast(WebSocket, socket), uuid4(), accepted, decision, given
            )
        )
        return json.loads(socket.sent[-1])["payload"]

    assert send(material)["session"]["save"]["key"] == key
    refused = send(GrantMaterial(run=False))
    assert refused["granted"] is False and "session" not in refused
    assert refused["lease_expires_at"] is None
    assert key not in caplog.text and key not in repr(material)


def test_a_data_key_that_does_not_open_refuses_the_run_and_flags_nothing(
    started: Started, caplog: pytest.LogCaptureFixture
) -> None:
    """A key file made again under the same ID is the server's fault."""
    _saved_once(started)
    check_session_keys(started.factory, KEYS)
    later = _next_run(started)
    other = KeyringFile("k1", {"k1": bytes(32)})

    given = session_grant(
        later.factory,
        later.store,
        other,
        tenant_id=later.run.tenant_id,
        worker_id=later.run.worker_id,
        job_id=later.run.job_id,
        dispatch_id=later.run.dispatch_id,
        lease_id=later.run.lease_id,
    )

    assert not given.run and given.grant is None
    assert "cannot be opened" in caplog.text
    assert later.session().restore_failed_at is None
    assert [item.status for item in later.snapshots()] == ["current"]
    with pytest.raises(SessionKeyError, match="k1"):
        check_session_keys(later.factory, other)


def test_one_item_that_fails_does_not_stop_the_clean_up(
    started: Started, monkeypatch: pytest.MonkeyPatch
) -> None:
    _saved_once(started)
    other = _start(started.factory, started.store)
    _saved_once(other)
    with started.factory.begin() as session:
        session.execute(
            update(BrowserSession).values(expires_at=datetime.now(UTC))
        )
    real = cleanup.record

    def record(*args: Any, **values: Any) -> None:
        if values["target_id"] == started.session_id:
            raise RuntimeError("unexpected")
        real(*args, **values)

    monkeypatch.setattr(cleanup, "record", record)
    started.clean_up()

    assert started.session().status == "available"
    assert other.session().status == "expired"

    # And the same when an object is deleted.
    monkeypatch.setattr(cleanup, "record", real)
    started.clean_up()
    with started.factory.begin() as session:
        session.execute(
            update(SessionSnapshot).values(
                created_at=datetime.now(UTC) - timedelta(hours=3)
            )
        )
    stuck = next(
        item for item in started.snapshots() if item.session_id == started.session_id
    )
    delete = started.store.delete

    def delete_one(key: str) -> None:
        if key == stuck.object_key:
            raise RuntimeError("unexpected")
        delete(key)

    monkeypatch.setattr(started.store, "delete", delete_one)
    started.clean_up()

    assert [item.id for item in started.snapshots()] == [stuck.id]
