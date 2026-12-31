# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""A tenant's key that is refused leaves an entry, at most one per key and hour."""

import hashlib
import threading
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api import auth
from browserfleet_api.db.models import ApiKey, AuditLog, Tenant
from database_support import (  # noqa: F401  (fixtures)
    fresh_migrated_engine,
    migrated_engine,
)
from log_support import Lines, clean_logging, lines  # noqa: F401  (fixtures)
from sqlalchemy import Engine, func, text, update
from test_phase11_audit import URL, World, _world

REFUSED = "api_key.refused"


@pytest.fixture
def world(migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> World:
    return _world(migrated_engine, monkeypatch)


def _key(world: World, **values: Any) -> tuple[str, UUID]:
    raw = f"bf_{uuid4().hex}"
    with world.factory.begin() as session:
        key = ApiKey(
            tenant_id=world.tenant_id,
            name="refused",
            key_prefix=raw[:16],
            secret_hash=hashlib.sha256(raw.encode()).hexdigest(),
            scopes=["audit:read"],
            **values,
        )
        session.add(key)
        session.flush()
        return raw, key.id


def _revoked(world: World) -> tuple[str, UUID]:
    return _key(world, revoked_at=func.now())


def _expired(world: World) -> tuple[str, UUID]:
    return _key(world, expires_at=func.now() - timedelta(seconds=1))


def _suspended(world: World) -> tuple[str, UUID]:
    made = _key(world)
    with world.factory.begin() as session:
        session.execute(update(Tenant).values(status="suspended"))
    return made


def _refused(world: World, raw: str) -> dict[str, Any]:
    answer = world.client.get(URL, headers={"Authorization": f"Bearer {raw}"})
    assert answer.status_code == 401, answer.text
    return answer.json()["error"]


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (_revoked, "revoked"),
        (_expired, "expired"),
        (_suspended, "tenant_inactive"),
    ],
)
def test_a_refused_key_of_a_tenant_is_recorded_once(
    world: World,
    lines: Lines,
    make: Callable[[World], tuple[str, UUID]],
    reason: str,
) -> None:
    raw, key_id = make(world)

    answers = [_refused(world, raw) for _ in range(3)]

    # The caller learns no more than with a key that nobody has.
    unknown = _refused(world, "bf_nobody_has_this_key_0000")
    assert [(a["code"], a["message"]) for a in answers] == 3 * [
        (unknown["code"], unknown["message"])
    ]
    [row] = world.rows()
    assert (row.tenant_id, row.action) == (world.tenant_id, REFUSED)
    assert (row.target_type, row.target_id) == ("api_key", key_id)
    assert (row.actor_type, row.actor_api_key_id) == ("api_key", key_id)
    assert row.metadata_json == {"reason": reason}
    assert row.request_id is not None and row.actor_label is None
    assert lines.text.count("audit entry") == 1
    assert raw not in lines.text and raw[:16] not in str(row.__dict__)


def test_the_next_hour_has_its_own_entry(world: World) -> None:
    raw, key_id = _revoked(world)
    other, other_id = _revoked(world)
    _refused(world, raw)
    _refused(world, other)  # each key has its own hour
    assert [row.target_id for row in world.rows()] == [key_id, other_id]

    with world.factory.begin() as session:
        session.execute(
            update(AuditLog).values(created_at=func.now() - timedelta(minutes=61))
        )
    _refused(world, raw)
    _refused(world, raw)

    assert len(world.rows()) == 3


def test_requests_at_the_same_time_write_one_entry(world: World) -> None:
    raw, _ = _revoked(world)
    together = threading.Barrier(8)
    codes: list[str] = []

    def ask() -> None:
        together.wait()
        codes.append(_refused(world, raw)["code"])

    threads = [threading.Thread(target=ask) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert codes == ["INVALID_API_KEY"] * 8
    assert len(world.rows()) == 1


def test_a_request_does_not_wait_for_another_that_is_recording(world: World) -> None:
    raw, key_id = _revoked(world)
    with world.factory.begin() as holder:
        holder.execute(
            text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:key))"),
            {"namespace": auth.REFUSED_KEY_LOCK_NAMESPACE, "key": str(key_id)},
        )
        _refused(world, raw)

    assert world.rows() == []


def test_what_names_no_key_of_a_tenant_leaves_no_entry(world: World) -> None:
    revoked, _ = _revoked(world)
    narrow, _ = _key(world)

    _refused(world, "bf_nobody_has_this_key_0000")
    _refused(world, revoked[:16] + "not-the-secret")  # the prefix is not the key
    assert world.client.get(URL).status_code == 401
    # A key that works and lacks a scope is not a refused key.
    forbidden = world.client.get(
        "/api/v1/jobs", headers={"Authorization": f"Bearer {narrow}"}
    )
    assert forbidden.status_code == 403

    assert world.rows() == []


def test_the_refusal_stands_if_the_entry_cannot_be_written(
    fresh_migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _world(fresh_migrated_engine, monkeypatch)
    raw, _ = _revoked(world)
    with fresh_migrated_engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN RAISE EXCEPTION 'refused'; END $$"
            )
        )
        connection.execute(
            text(
                "CREATE TRIGGER refuse BEFORE INSERT ON audit_logs FOR EACH ROW "
                "EXECUTE FUNCTION refuse()"
            )
        )

    assert _refused(world, raw)["code"] == "INVALID_API_KEY"
    assert world.rows() == []
