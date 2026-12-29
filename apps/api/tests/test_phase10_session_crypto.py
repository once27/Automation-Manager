"""Phase 10: sealed states, the key file, and the session messages of the protocol."""

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from browserfleet_api.sessions import crypto
from browserfleet_api.sessions.keys import (
    KEY_FILE_ENV,
    KeyringFile,
    SessionKeyError,
    load_key_provider,
)
from browserfleet_api.workers import protocol as api
from browserfleet_worker import protocol as worker
from browserfleet_worker import session_snapshot
from pydantic import SecretStr, ValidationError

CANARY = "canary-state-value"
KEY = bytes(range(32))
CHECKSUM = "sha256:" + "0a" * 32


def bound(**changed: Any) -> bytes:
    values: dict[str, Any] = {
        "tenant_id": uuid4(),
        "session_id": uuid4(),
        "generation": 1,
        "version": 1,
    }
    values.update(changed)
    return crypto.associated_data(**values)


def test_the_api_opens_what_the_worker_seals() -> None:
    tenant_id, session_id = uuid4(), uuid4()
    names: dict[str, Any] = {
        "tenant_id": tenant_id,
        "session_id": session_id,
        "generation": 3,
        "version": 7,
    }
    associated = crypto.associated_data(**names)
    assert associated == session_snapshot.associated_data(**names)
    assert crypto.MAX_SEALED_BYTES == session_snapshot.MAX_SEALED_BYTES
    origin = "https://app.example.test"
    sealed = session_snapshot.seal_state(
        {
            "cookies": [],
            "origins": [
                {"origin": origin, "localStorage": [{"name": "t", "value": CANARY}]}
            ],
        },
        browser="chromium",
        origins=[origin],
        key=KEY,
        associated=associated,
    )
    assert CANARY.encode() not in sealed
    assert crypto.open_sealed(sealed, KEY, associated)


@pytest.mark.parametrize(
    "changed", ["tenant_id", "session_id", "generation", "version"]
)
def test_an_object_opens_only_where_it_was_made(changed: str) -> None:
    names: dict[str, Any] = {
        "tenant_id": uuid4(),
        "session_id": uuid4(),
        "generation": 1,
        "version": 1,
    }
    sealed = crypto.seal(CANARY.encode(), KEY, crypto.associated_data(**names))
    names[changed] = uuid4() if changed.endswith("_id") else 2
    with pytest.raises(crypto.SealError) as raised:
        crypto.open_sealed(sealed, KEY, crypto.associated_data(**names))
    assert CANARY not in str(raised.value)


def test_a_damaged_object_or_a_wrong_key_is_refused() -> None:
    associated = bound()
    sealed = crypto.seal(b"state", KEY, associated)
    for wrong, key in (
        (sealed[:-1] + bytes([sealed[-1] ^ 1]), KEY),
        (b"XXXX" + sealed[4:], KEY),
        (sealed[:10], KEY),
        (sealed, bytes(32)),
        (sealed, KEY[:16]),
        (sealed + bytes(crypto.MAX_SEALED_BYTES), KEY),
    ):
        with pytest.raises(crypto.SealError):
            crypto.open_sealed(wrong, key, associated)


def test_a_data_key_is_unwrapped_only_as_it_was_wrapped() -> None:
    data_key, associated = crypto.new_data_key(), bound()
    ring = KeyringFile("k1", {"k1": KEY})
    key_id, wrapped = ring.wrap(data_key, associated)
    assert key_id == "k1" and data_key not in wrapped
    # After a rotation the old key still opens what it wrapped.
    rotated = KeyringFile("k2", {"k1": KEY, "k2": bytes(32)})
    assert rotated.unwrap(key_id, wrapped, associated) == data_key
    assert rotated.wrap(data_key, associated)[0] == "k2"
    for wrong_id, value, data in (
        ("k2", wrapped, associated),
        ("k1", wrapped, bound()),
        ("k1", wrapped[:-1], associated),
        ("k1", b"", associated),
    ):
        with pytest.raises(crypto.SealError):
            rotated.unwrap(wrong_id, value, data)
    with pytest.raises(SessionKeyError):
        ring.unwrap("k9", wrapped, associated)


def key_file(tmp_path: Path, content: str) -> dict[str, str]:
    path = tmp_path / "session-keys.json"
    path.write_text(content, encoding="utf-8")
    return {KEY_FILE_ENV: str(path)}


def test_without_a_key_file_sessions_are_off() -> None:
    assert load_key_provider({}) is None
    assert load_key_provider({KEY_FILE_ENV: "  "}) is None


def test_a_key_file_is_read(tmp_path: Path) -> None:
    encoded = base64.b64encode(KEY).decode()
    document = json.dumps({"active": "k1", "keys": {"k1": encoded}})
    ring = load_key_provider(key_file(tmp_path, document))
    assert ring is not None and ring.active_key_id == "k1" and ring.has("k1")
    assert encoded not in repr(ring)


SECRET = base64.b64encode(b"s" * 32).decode()


@pytest.mark.parametrize(
    "content",
    [
        f"not json {SECRET}",
        f'["{SECRET}"]',
        f'{{"active": "k1", "keys": "{SECRET}"}}',
        f'{{"active": "k2", "keys": {{"k1": "{SECRET}"}}}}',
        f'{{"active": "k1", "keys": {{"k1": "{SECRET[:20]}"}}}}',
        f'{{"active": "k|1", "keys": {{"k|1": "{SECRET}"}}}}',
    ],
)
def test_a_bad_key_file_is_refused_without_quoting_it(
    tmp_path: Path, content: str
) -> None:
    with pytest.raises(SessionKeyError) as raised:
        load_key_provider(key_file(tmp_path, content))
    assert SECRET[:20] not in str(raised.value)
    assert raised.value.__context__ is None


def test_a_missing_key_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SessionKeyError):
        load_key_provider({KEY_FILE_ENV: str(tmp_path / "nowhere.json")})


# --------------------------------------------------------------------- protocol


def grant(**changed: Any) -> api.SessionGrant:
    secret = SecretStr(base64.b64encode(KEY).decode())
    values: dict[str, Any] = {
        "session_id": uuid4(),
        "associated": api.SessionBinding(tenant_id=uuid4(), generation=2),
        "browser": "chromium",
        "origins": ["https://app.example.test"],
        "restore": api.SessionRestore(url="https://s/r?sig=1", key=secret, version=3),
        "save": api.SessionSave(url="https://s/w?sig=2", key=secret, version=4),
    }
    values.update(changed)
    return api.SessionGrant(**values)


def lease(**values: Any) -> api.JobLeaseRenewPayload:
    return api.JobLeaseRenewPayload(
        job_id=uuid4(), dispatch_id=uuid4(), lease_id=uuid4(), **values
    )


def test_the_grant_reaches_the_worker_and_is_not_shown() -> None:
    encoded = base64.b64encode(KEY).decode()
    sent = lease(granted=True, lease_expires_at=datetime.now(UTC), session=grant())
    assert encoded not in repr(sent) and "sig=" not in repr(sent)
    envelope = api.server_envelope(
        message_type="job.lease.renew", worker_id=uuid4(), payload=sent
    )
    read = worker.parse_payload(worker.decode_message(envelope.model_dump_json()))
    assert isinstance(read, worker.JobLeaseRenewPayload) and read.session is not None
    assert read.session.associated.generation == 2
    assert read.session.save.version == 4
    assert read.session.restore is not None
    assert read.session.restore.key.get_secret_value() == encoded
    assert encoded not in repr(read)
    for name in ("SessionGrant", "SessionRestore", "SessionSave", "SessionBinding"):
        assert set(getattr(api, name).model_fields) == set(
            getattr(worker, name).model_fields
        )


def test_an_ordinary_grant_names_no_session() -> None:
    # An older worker refuses a name it does not know, even with null.
    sent = lease(granted=False)
    assert "session" not in sent.model_dump(mode="json")
    with pytest.raises(ValidationError):
        lease(granted=False, session=grant())
    with pytest.raises(ValidationError):
        grant(origins=[])
    assert api.FEATURE_SESSION_STATE == worker.FEATURE_SESSION_STATE
    assert api.ERROR_SESSION_RESTORE_FAILED == worker.ERROR_SESSION_RESTORE_FAILED
    assert api.ERROR_SESSION_UNAVAILABLE == worker.ERROR_SESSION_UNAVAILABLE


def completed(report: Any) -> dict[str, Any]:
    now = datetime.now(UTC).isoformat()
    ids = {
        name: str(uuid4())
        for name in ("job_id", "dispatch_id", "lease_id", "execution_id")
    }
    body = {**ids, "started_at": now, "finished_at": now, "duration_ms": 1}
    return body if report is None else {**body, "session_state": report}


def read_by_api(body: dict[str, Any]) -> api.JobCompletedPayload:
    envelope = api.MessageEnvelope(
        protocol_version="v1",
        message_id=uuid4(),
        message_type="job.completed",
        timestamp=datetime.now(UTC),
        payload=body,
    )
    _, payload = api.parse_worker_message(envelope.model_dump_json())
    assert isinstance(payload, api.JobCompletedPayload)
    return payload


@pytest.mark.parametrize(
    "report",
    [
        {"saved": True, "version": 2, "size_bytes": 100, "checksum": CHECKSUM},
        {"saved": False, "reason": "upload_failed"},
    ],
)
def test_the_api_reads_what_the_worker_says_about_the_state(
    report: dict[str, Any],
) -> None:
    said = worker.JobCompletedPayload.model_validate(completed(report))
    body = said.model_dump(mode="json")
    assert body["session_state"] == report
    read = read_by_api(body)
    assert read.session_state is not None
    assert read.session_state.model_dump(mode="json") == report


@pytest.mark.parametrize(
    "report",
    [
        {"saved": True},
        {"saved": False},
        {"saved": False, "reason": "because"},
        {"saved": False, "reason": "timeout", "version": 1},
        {"saved": True, "version": 1, "size_bytes": 1, "checksum": "sha256:no"},
        "saved",
    ],
)
def test_a_report_that_cannot_be_read_does_not_cost_the_result(report: Any) -> None:
    assert read_by_api(completed(report)).session_state is None
    with pytest.raises(ValidationError):
        worker.JobCompletedPayload.model_validate(completed(report))


def test_a_run_without_a_session_reports_none() -> None:
    said = worker.JobCompletedPayload.model_validate(completed(None))
    assert "session_state" not in said.model_dump(mode="json")
    assert read_by_api(completed(None)).session_state is None
