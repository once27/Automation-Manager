"""Unit tests for the Phase 3 versioned worker protocol boundary."""

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from browserfleet_api.workers.protocol import (
    MAX_MESSAGE_BYTES,
    HeartbeatPayload,
    JobCompletedPayload,
    JobFailedPayload,
    JobRejectedPayload,
    ProtocolValidationError,
    RegistrationPayload,
    parse_worker_message,
)


def _envelope(*, message_type: str, payload: dict[str, object]) -> str:
    return json.dumps(
        {
            "protocol_version": "v1",
            "message_id": str(uuid4()),
            "message_type": message_type,
            "timestamp": datetime.now(UTC).isoformat(),
            "payload": payload,
        }
    )


def test_registration_message_is_versioned_and_typed() -> None:
    worker_id = uuid4()
    envelope, payload = parse_worker_message(
        _envelope(
            message_type="worker.register",
            payload={
                "worker_name": "linux-01",
                "platform": "linux",
                "environment": "docker",
                "worker_version": "0.1.0",
                "capabilities": {"browsers": ["chromium"]},
                "resources": {"cpu_cores": 4},
                "active_execution_ids": [str(worker_id)],
            },
        )
    )

    assert envelope.protocol_version == "v1"
    assert isinstance(payload, RegistrationPayload)
    assert payload.worker_name == "linux-01"
    assert payload.active_execution_ids == [worker_id]


def test_heartbeat_rejects_unknown_fields_and_invalid_status() -> None:
    with pytest.raises(ProtocolValidationError):
        parse_worker_message(
            _envelope(
                message_type="worker.heartbeat",
                payload={
                    "status": "offline",
                    "free_concurrency": 1,
                    "unexpected": "field",
                },
            )
        )


def test_heartbeat_message_uses_canonical_statuses() -> None:
    _, payload = parse_worker_message(
        _envelope(
            message_type="worker.heartbeat",
            payload={"status": "ONLINE", "free_concurrency": 1},
        )
    )

    assert isinstance(payload, HeartbeatPayload)
    assert payload.status == "ONLINE"


@pytest.mark.parametrize(
    "message",
    [
        "not json",
        _envelope(message_type="job.completed", payload={}),
        json.dumps(
            {
                "protocol_version": "v2",
                "message_id": str(uuid4()),
                "message_type": "worker.draining",
                "timestamp": datetime.now(UTC).isoformat(),
                "payload": {},
            }
        ),
    ],
)
def test_invalid_or_unsupported_messages_are_rejected(message: str) -> None:
    with pytest.raises(ProtocolValidationError):
        parse_worker_message(message)


def test_message_size_limit_is_enforced_before_json_parsing() -> None:
    with pytest.raises(ProtocolValidationError):
        parse_worker_message("x" * (MAX_MESSAGE_BYTES + 1))


def _job_ids() -> dict[str, object]:
    return {key: str(uuid4()) for key in ("job_id", "dispatch_id", "lease_id")}


def _report(**fields: object) -> dict[str, object]:
    now = datetime.now(UTC).isoformat()
    return {**_job_ids(), "execution_id": str(uuid4()), "finished_at": now, **fields}


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e400"])
def test_non_finite_numbers_become_null(number: str) -> None:
    # PostgreSQL JSON has no such values; the shipped encoder sends null for them.
    message = _envelope(
        message_type="job.completed",
        payload=_report(
            started_at=datetime.now(UTC).isoformat(),
            duration_ms=1,
            result={"v": ["__N__"]},
        ),
    ).replace('"__N__"', number)

    _, payload = parse_worker_message(message)

    assert isinstance(payload, JobCompletedPayload)
    assert payload.result == {"v": [None]}


def test_non_finite_heartbeat_usage_becomes_null() -> None:
    _, payload = parse_worker_message(
        _envelope(
            message_type="worker.heartbeat",
            payload={
                "status": "ONLINE",
                "free_concurrency": 1,
                "resource_usage": {"cpu": float("nan")},
            },
        )
    )

    assert isinstance(payload, HeartbeatPayload)
    assert payload.resource_usage == {"cpu": None}


@pytest.mark.parametrize(
    "timestamp", ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"]
)
@pytest.mark.parametrize(
    ("message_type", "field"),
    [
        ("job.started", "started_at"),
        ("job.completed", "started_at"),
        ("job.completed", "finished_at"),
        ("job.failed", "started_at"),
        ("job.failed", "finished_at"),
        ("job.failed", "timestamp"),
    ],
)
def test_timestamps_outside_the_utc_range_are_rejected(
    message_type: str, field: str, timestamp: str
) -> None:
    now = datetime.now(UTC).isoformat()
    body = _report(started_at=now)
    if message_type == "job.started":
        del body["finished_at"]
    elif message_type == "job.completed":
        body["duration_ms"] = 1
    else:
        body.update(error_code="E", error_message="boom")
    if field != "timestamp":
        body[field] = timestamp
    message = json.loads(_envelope(message_type=message_type, payload=body))
    if field == "timestamp":
        message[field] = timestamp

    with pytest.raises(ProtocolValidationError):
        parse_worker_message(json.dumps(message))


@pytest.mark.parametrize(
    ("error_message", "stored"), [("boom", "boom"), ("\x00", "EXECUTION_ERROR")]
)
def test_failure_with_a_nul_only_error_code_is_still_recorded(
    error_message: str, stored: str
) -> None:
    _, payload = parse_worker_message(
        _envelope(
            message_type="job.failed",
            payload=_report(error_code="\x00\x00", error_message=error_message),
        )
    )

    assert isinstance(payload, JobFailedPayload)
    assert payload.error_code == "EXECUTION_ERROR"
    assert payload.error_message == stored


def test_rejection_with_a_nul_only_reason_is_still_recorded() -> None:
    _, payload = parse_worker_message(
        _envelope(message_type="job.rejected", payload={**_job_ids(), "reason": "\x00"})
    )

    assert isinstance(payload, JobRejectedPayload)
    assert payload.reason == "no reason given"
