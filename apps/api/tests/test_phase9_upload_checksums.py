# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""A screenshot is recorded only if it is the file its worker declared."""

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import pytest
from artifact_support import PNG, Bucket, bucket, put
from browserfleet_api.artifacts.storage import StoredObject
from browserfleet_api.db.models import Artifact
from browserfleet_api.jobs.dispatch_message import build_payload, reserve_upload_room
from fastapi.testclient import TestClient
from log_support import Lines, clean_logging, lines
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from test_phase4_dispatch import (
    AUTH,
    FEATURES,
    Seed,
    _dispatch,
    _FakeStore,
    _register,
    _report,
    _settle_screenshot_checks,
    api_client,
    migrated_engine,
    seed,
)
from test_phase5_leases import _accept, _answer, _attempts, _job, _send
from test_phase6_cancellation import _connect
from test_phase6_loss import _lose, _silent

__all__ = [
    "api_client",
    "bucket",
    "clean_logging",
    "lines",
    "migrated_engine",
    "seed",
]

CHECKED = [*FEATURES, "artifact.checksum"]
OTHER = PNG + b"not what the worker made"
MISMATCH = "artifact.checksum_mismatch"
UNCHECKED = "artifact.unchecked"
OLD_WORKER = "does not declare the checksum"


def _sha256(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


class _Holds(_FakeStore):
    """Storage in which every upload is ``data``, or cannot be read if None."""

    def __init__(self, data: bytes | None) -> None:
        self.data = data
        self.reads = 0

    def inspect(self, key: str) -> StoredObject:
        self.reads += 1
        if self.data is None:
            return cast(StoredObject, None)
        return StoredObject(len(self.data), _sha256(self.data), "artifacts")


def _use(client: TestClient, store: object) -> None:
    cast(Any, client.app).state.artifact_store = store


def _recorded(engine: Engine) -> list[str | None]:
    with Session(engine) as session:
        return list(session.scalars(select(Artifact.checksum)))


def _start(
    client: TestClient, websocket: Any, seed: Seed, features: list[str] = CHECKED
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The seeded job's dispatch and its granted execution."""
    _register(websocket, seed.worker_id, features=features)
    dispatch = _dispatch(client, websocket, seed.job_id)
    execution, answer = _accept(websocket, seed, dispatch)
    assert answer["granted"] is True
    return dispatch, execution


def _run(
    client: TestClient,
    engine: Engine,
    seed: Seed,
    declared: object,
    *,
    message_type: str = "job.completed",
    upload: Callable[[str], object] = lambda url: None,
    times: int = 1,
) -> dict[str, Any]:
    """One run whose report declares this checksum. Returns its dispatch."""
    with _connect(client) as websocket:
        dispatch, execution = _start(client, websocket, seed)
        offered = dispatch["screenshot_upload"]
        upload(offered["url"])
        report = {
            **_report(message_type, execution),
            "artifact_ids": [offered["artifact_id"]],
            "artifact_checksums": {offered["artifact_id"]: declared},
        }
        for _ in range(times):
            sent = _send(websocket, seed, message_type, report)
            assert _answer(websocket, "job.report.ack")["message_id"] == sent
        # Also shows that the socket is still open.
        _settle_screenshot_checks(client, websocket, engine, seed)
    return dispatch


def _events(lines: Lines, event: str) -> list[dict[str, Any]]:
    return [line for line in lines.all() if line.get("event") == event]


# ------------------------------------------------------------------- real storage


def test_a_matching_checksum_is_recorded(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    bucket: Bucket,
    lines: Lines,
) -> None:
    _use(api_client, bucket.store())

    dispatch = _run(
        api_client,
        migrated_engine,
        seed,
        _sha256(PNG),
        upload=lambda url: put(url, PNG),
    )

    assert dispatch["screenshot_upload"]["checksum"] == "sha256"
    assert _recorded(migrated_engine) == [_sha256(PNG)]
    assert _events(lines, MISMATCH) == []
    assert _events(lines, UNCHECKED) == []


def test_a_changed_upload_is_not_recorded(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    bucket: Bucket,
    lines: Lines,
) -> None:
    """Someone else who holds the link uses it before the report arrives."""
    _use(api_client, bucket.store())

    def swapped(url: str) -> None:
        assert [put(url, PNG), put(url, OTHER)] == [200, 200]

    _run(api_client, migrated_engine, seed, _sha256(PNG), upload=swapped)

    assert _recorded(migrated_engine) == []
    listed = api_client.get(f"/api/v1/jobs/{seed.job_id}/artifacts", headers=AUTH)
    assert listed.json()["items"] == []
    assert len(_events(lines, MISMATCH)) == 1


def test_the_same_bytes_again_are_recorded(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, bucket: Bucket
) -> None:
    _use(api_client, bucket.store())

    def twice(url: str) -> None:
        assert [put(url, PNG), put(url, PNG)] == [200, 200]

    _run(api_client, migrated_engine, seed, _sha256(PNG), upload=twice)

    assert _recorded(migrated_engine) == [_sha256(PNG)]


# --------------------------------------------------------------------- a mismatch


@pytest.mark.parametrize(
    ("message_type", "status"),
    [("job.completed", "SUCCEEDED"), ("job.failed", "FAILED")],
)
def test_a_mismatch_leaves_the_job_and_its_acknowledgement_alone(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    message_type: str,
    status: str,
) -> None:
    _use(api_client, _Holds(OTHER))

    _run(api_client, migrated_engine, seed, _sha256(PNG), message_type=message_type)

    assert _recorded(migrated_engine) == []
    assert _job(migrated_engine, seed.job_id).status == status
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert attempt.status == status
    events = api_client.get(f"/api/v1/jobs/{seed.job_id}/events", headers=AUTH)
    kinds = [item["event_type"] for item in events.json()["items"]]
    assert kinds[-1] == message_type
    assert not any("artifact" in kind for kind in kinds)


def test_the_mismatch_line_names_the_run_and_not_the_declared_value(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, lines: Lines
) -> None:
    _use(api_client, _Holds(OTHER))

    dispatch = _run(api_client, migrated_engine, seed, _sha256(PNG))

    [line] = _events(lines, MISMATCH)
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert line["level"] == "WARNING"
    assert {name: line[name] for name in ("job_id", "dispatch_id", "worker_id")} == {
        "job_id": str(seed.job_id),
        "dispatch_id": dispatch["dispatch_id"],
        "worker_id": str(seed.worker_id),
    }
    assert line["attempt_id"] == str(attempt.id)
    for value in (_sha256(PNG), _sha256(OTHER)):
        assert value.removeprefix("sha256:") not in lines.text


@pytest.mark.parametrize(
    "declared",
    [
        "sha256:" + _sha256(PNG).removeprefix("sha256:").upper(),
        _sha256(PNG).removeprefix("sha256:"),
        _sha256(PNG) + "\n",
        "x" * 10_000,
        "",
        7,
        None,
        {"sha256": _sha256(PNG)},
    ],
    ids=["upper", "bare", "newline", "long", "empty", "number", "null", "object"],
)
def test_a_malformed_checksum_does_not_cost_the_outcome(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    lines: Lines,
    declared: object,
) -> None:
    _use(api_client, _Holds(PNG))

    _run(api_client, migrated_engine, seed, declared)

    assert _job(migrated_engine, seed.job_id).status == "SUCCEEDED"
    assert _recorded(migrated_engine) == []
    assert len(_events(lines, MISMATCH)) == 1
    assert _events(lines, UNCHECKED) == []


def test_a_repeated_report_is_checked_once(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, lines: Lines
) -> None:
    store = _Holds(OTHER)
    _use(api_client, store)

    _run(api_client, migrated_engine, seed, _sha256(PNG), times=2)

    assert store.reads == 1
    assert len(_events(lines, MISMATCH)) == 1
    assert _recorded(migrated_engine) == []


@pytest.mark.parametrize("data", [PNG, OTHER], ids=["matches", "differs"])
def test_a_late_report_is_checked_too(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, data: bytes
) -> None:
    """The run was declared lost while its worker was away."""
    _use(api_client, _Holds(data))
    with _connect(api_client) as websocket:
        dispatch, execution = _start(api_client, websocket, seed)
        websocket.close()
    _silent(migrated_engine, seed.job_id)
    assert _lose(migrated_engine) == 1
    offered = dispatch["screenshot_upload"]["artifact_id"]

    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=CHECKED)
        report = {
            **_report("job.completed", execution),
            "artifact_ids": [offered],
            "artifact_checksums": {offered: _sha256(PNG)},
        }
        _send(websocket, seed, "job.completed", report)
        _answer(websocket, "job.report.ack")
        _settle_screenshot_checks(api_client, websocket, migrated_engine, seed)

    assert _recorded(migrated_engine) == ([_sha256(PNG)] if data == PNG else [])


# ------------------------------------------------------------------- no mismatch


def test_a_checksum_for_another_artifact_is_ignored(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, lines: Lines
) -> None:
    _use(api_client, _Holds(PNG))
    with _connect(api_client) as websocket:
        dispatch, execution = _start(api_client, websocket, seed)
        report = {
            **_report("job.completed", execution),
            "artifact_ids": [dispatch["screenshot_upload"]["artifact_id"]],
            "artifact_checksums": {str(uuid4()): _sha256(OTHER)},
        }
        _send(websocket, seed, "job.completed", report)
        _settle_screenshot_checks(api_client, websocket, migrated_engine, seed)

    assert _recorded(migrated_engine) == [_sha256(PNG)]
    assert _events(lines, MISMATCH) == []
    assert len(_events(lines, UNCHECKED)) == 1


@pytest.mark.parametrize(
    ("message_type", "extra"),
    [
        ("job.completed", {}),
        # What the shipped worker sends when only the checksum does not fit.
        ("job.completed", {"result": {"text": "x" * 64_000}}),
        ("job.failed", {}),
    ],
    ids=["completed", "result-at-the-limit", "failed"],
)
def test_a_missing_checksum_is_recorded_with_one_warning(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    lines: Lines,
    message_type: str,
    extra: dict[str, Any],
) -> None:
    """The worker declared the feature, and its report says nothing of the file."""
    _use(api_client, _Holds(PNG))
    with _connect(api_client) as websocket:
        dispatch, execution = _start(api_client, websocket, seed)
        report = {
            **_report(message_type, execution),
            **extra,
            "artifact_ids": [dispatch["screenshot_upload"]["artifact_id"]],
        }
        for _ in range(2):
            _send(websocket, seed, message_type, report)
            _answer(websocket, "job.report.ack")
        _settle_screenshot_checks(api_client, websocket, migrated_engine, seed)

    assert _recorded(migrated_engine) == [_sha256(PNG)]
    assert _events(lines, MISMATCH) == []
    [line] = _events(lines, UNCHECKED)
    [attempt] = _attempts(migrated_engine, seed.job_id)
    assert line["level"] == "WARNING"
    assert {
        name: line[name]
        for name in ("job_id", "attempt_id", "dispatch_id", "worker_id")
    } == {
        "job_id": str(seed.job_id),
        "attempt_id": str(attempt.id),
        "dispatch_id": dispatch["dispatch_id"],
        "worker_id": str(seed.worker_id),
    }
    assert _sha256(PNG).removeprefix("sha256:") not in lines.text


def test_unreadable_storage_is_not_a_mismatch(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, lines: Lines
) -> None:
    store = _Holds(None)
    _use(api_client, store)

    _run(api_client, migrated_engine, seed, _sha256(PNG))

    assert store.reads == 1
    assert _recorded(migrated_engine) == []
    assert _events(lines, MISMATCH) == []


# ----------------------------------------------------------------- older workers


def test_an_older_worker_is_sent_no_new_field(
    api_client: TestClient, seed: Seed, migrated_engine: Engine, lines: Lines
) -> None:
    """It would refuse the whole dispatch. Its screenshots are still recorded."""
    _use(api_client, _Holds(PNG))
    with _connect(api_client) as websocket:
        dispatch, execution = _start(api_client, websocket, seed, FEATURES)
        offered = dispatch["screenshot_upload"]
        report = {
            **_report("job.completed", execution),
            "artifact_ids": [offered["artifact_id"]],
        }
        _send(websocket, seed, "job.completed", report)
        _settle_screenshot_checks(api_client, websocket, migrated_engine, seed)

    assert set(offered) == {"artifact_id", "url"}
    assert set(dispatch) == {
        "job_id",
        "attempt_number",
        "dispatch_id",
        "lease_id",
        "lease_expires_at",
        "workflow",
        "execution",
        "input",
        "artifact_policy",
        "screenshot_upload",
    }
    assert _recorded(migrated_engine) == [_sha256(PNG)]
    warned = [line for line in lines.all() if OLD_WORKER in line["message"]]
    assert [line["worker_id"] for line in warned] == [str(seed.worker_id)]
    assert _events(lines, UNCHECKED) == []  # that one line is enough


@pytest.mark.parametrize(
    ("features", "store"),
    [(CHECKED, _Holds(PNG)), (FEATURES, None)],
    ids=["declares", "no-storage"],
)
def test_no_warning_when_nothing_goes_unchecked(
    api_client: TestClient,
    seed: Seed,
    migrated_engine: Engine,
    lines: Lines,
    features: list[str],
    store: object,
) -> None:
    del migrated_engine
    _use(api_client, store)

    with _connect(api_client) as websocket:
        _register(websocket, seed.worker_id, features=features)

    assert _events(lines, "worker.connected")
    assert OLD_WORKER not in lines.text


def test_the_size_check_leaves_room_for_the_new_field() -> None:
    """Else a job accepted at the limit could not be sent to a newer worker."""
    payload = build_payload(
        job_id=uuid4(),
        attempt_number=1,
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        lease_expires_at=datetime.now(UTC),
        workflow_name="demo_extraction",
        workflow_version="1.0.0",
        execution_config={},
        timeout_seconds=30,
        input_payload={},
        artifact_policy={},
    )

    reserve_upload_room(payload)

    sent = payload.model_dump(mode="json")["screenshot_upload"]
    assert sent["checksum"] == "sha256"
