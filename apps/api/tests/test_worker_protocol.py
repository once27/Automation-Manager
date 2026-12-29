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


def _registration(**extra: object) -> str:
    return _envelope(
        message_type="worker.register",
        payload={
            "worker_name": "linux-01",
            "platform": "linux",
            "environment": "docker",
            "worker_version": "0.1.0",
            "capabilities": {},
            "resources": {},
            **extra,
        },
    )


def test_registration_without_features_still_parses_as_an_old_worker() -> None:
    _, payload = parse_worker_message(_registration())

    assert isinstance(payload, RegistrationPayload)
    assert payload.features == []
    assert payload.workflows == []


def test_registration_carries_features_and_approved_workflows() -> None:
    _, payload = parse_worker_message(
        _registration(
            features=["job.lease", "job.report.ack"],
            workflows=[{"name": "demo_extraction", "version": "1.0.0"}],
        )
    )

    assert isinstance(payload, RegistrationPayload)
    assert payload.features == ["job.lease", "job.report.ack"]
    assert [(w.name, w.version) for w in payload.workflows] == [
        ("demo_extraction", "1.0.0")
    ]


@pytest.mark.parametrize(
    "extra",
    [
        {"features": ["x"] * 21},
        {"features": [""]},
        {"workflows": [{"name": "a", "version": "1", "extra": 1}]},
        {"workflows": [{"name": "a", "version": "1"}] * 501},
    ],
)
def test_registration_bounds_features_and_workflows(extra: dict[str, object]) -> None:
    with pytest.raises(ProtocolValidationError):
        parse_worker_message(_registration(**extra))


def test_the_worker_reads_what_the_api_sends_and_the_api_reads_what_it_sends() -> None:
    """The two ``protocol.py`` files describe the same messages."""
    from browserfleet_api.workers import protocol as api
    from browserfleet_worker import protocol as worker

    lease = api.JobLeaseRenewPayload(
        job_id=uuid4(),
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        granted=True,
        lease_expires_at=datetime.now(UTC),
    )
    ack = api.JobReportAckPayload(message_id=uuid4(), job_id=uuid4())
    for message_type, payload in (
        (worker.MessageType.JOB_LEASE_RENEW, lease),
        (worker.MessageType.JOB_REPORT_ACK, ack),
    ):
        envelope = worker.make_envelope(
            message_type=message_type, worker_id=uuid4(), payload=payload
        )
        parsed = worker.parse_payload(envelope)
        assert parsed.model_dump(mode="json") == payload.model_dump(mode="json")

    assert api.FEATURE_JOB_LEASE == worker.FEATURE_JOB_LEASE
    assert api.FEATURE_REPORT_ACK == worker.FEATURE_REPORT_ACK
    assert set(api.RegistrationPayload.model_fields) == set(
        worker.RegistrationPayload.model_fields
    )
    registration = worker.RegistrationPayload(
        worker_name="w",
        platform="linux",
        environment="docker",
        worker_version="0.1.0",
        capabilities=worker.RegistrationCapabilities(
            browsers=["chromium"],
            execution_modes=["headless"],
            session_modes=["ephemeral"],
            max_concurrency=1,
            workflow_checksums={"demo_extraction": {"1.0.0": "sha256:" + "0a" * 32}},
        ),
        resources=worker.WorkerResources(cpu_cores=1, memory_mb=1024),
        active_execution_ids=[uuid4()],
        features=[worker.FEATURE_JOB_LEASE],
        workflows=[worker.WorkflowRef(name="demo_extraction", version="1.0.0")],
    )
    sent = api.RegistrationPayload.model_validate(registration.model_dump(mode="json"))
    assert sent.features == [worker.FEATURE_JOB_LEASE]
    assert sent.active_execution_ids == registration.active_execution_ids
    assert sent.capabilities["workflow_checksums"] == {
        "demo_extraction": {"1.0.0": "sha256:" + "0a" * 32}
    }


def test_uploaded_files_are_named_in_the_same_words() -> None:
    from browserfleet_api.workers import protocol as api
    from browserfleet_worker import protocol as worker

    assert api.FEATURE_JOB_ARTIFACTS == worker.FEATURE_JOB_ARTIFACTS
    for name in (
        "JobDispatchPayload",
        "JobArtifactFile",
        "JobArtifactsPayload",
        "JobArtifactLink",
        "JobArtifactUploadUrlPayload",
    ):
        assert set(getattr(api, name).model_fields) == set(
            getattr(worker, name).model_fields
        )

    checksum = "sha256:" + "0a" * 32
    said = worker.JobArtifactsPayload(
        job_id=uuid4(),
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        execution_id=uuid4(),
        files=[worker.JobArtifactFile(kind="log", size_bytes=3, checksum=checksum)],
    )
    for message_type in (
        worker.MessageType.JOB_ARTIFACTS_READY,
        worker.MessageType.JOB_ARTIFACTS_UPLOADED,
    ):
        _, read = parse_worker_message(
            _envelope(message_type=message_type, payload=said.model_dump(mode="json"))
        )
        assert isinstance(read, api.JobArtifactsPayload)
        assert read.model_dump() == said.model_dump()

    answer = api.JobArtifactUploadUrlPayload(
        message_id=uuid4(),
        job_id=uuid4(),
        uploads=[api.JobArtifactLink(kind="log", url="http://storage.test/x")],
    )
    envelope = worker.make_envelope(
        message_type=worker.MessageType.JOB_ARTIFACT_UPLOAD_URL,
        worker_id=uuid4(),
        payload=answer,
    )
    parsed = worker.parse_payload(envelope)
    assert parsed.model_dump(mode="json") == answer.model_dump(mode="json")


def test_a_checksum_is_asked_for_and_answered_in_the_same_words() -> None:
    from browserfleet_api.workers import protocol as api
    from browserfleet_worker import protocol as worker

    assert api.FEATURE_ARTIFACT_CHECKSUM == worker.FEATURE_ARTIFACT_CHECKSUM
    for name in ("ArtifactUploadSpec", "JobCompletedPayload", "JobFailedPayload"):
        assert set(getattr(api, name).model_fields) == set(
            getattr(worker, name).model_fields
        )

    artifact_id, checksum = uuid4(), "sha256:" + "0a" * 32
    asked = api.ArtifactUploadSpec(artifact_id=artifact_id, url="u", checksum="sha256")
    read = worker.ArtifactUploadSpec.model_validate(asked.model_dump(mode="json"))
    assert read.checksum == "sha256"
    # Left out and not null: an older peer refuses a name it does not know.
    not_asked = api.ArtifactUploadSpec(artifact_id=artifact_id, url="u")
    assert set(not_asked.model_dump(mode="json")) == {"artifact_id", "url"}

    now = datetime.now(UTC)
    completed = worker.JobCompletedPayload(
        job_id=uuid4(),
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        execution_id=uuid4(),
        started_at=now,
        finished_at=now,
        duration_ms=1,
    )
    failed = worker.JobFailedPayload(
        job_id=uuid4(),
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        execution_id=uuid4(),
        finished_at=now,
        error_code="E",
        error_message="boom",
    )
    for kind, report in (("job.completed", completed), ("job.failed", failed)):
        silent = report.model_dump(mode="json")
        assert "artifact_checksums" not in silent
        _, parsed = parse_worker_message(_envelope(message_type=kind, payload=silent))
        assert isinstance(parsed, JobCompletedPayload | JobFailedPayload)
        assert parsed.artifact_checksums == {}

        report.artifact_checksums = {artifact_id: checksum}
        said = report.model_dump(mode="json")
        assert said["artifact_checksums"] == {str(artifact_id): checksum}
        _, parsed = parse_worker_message(_envelope(message_type=kind, payload=said))
        assert isinstance(parsed, JobCompletedPayload | JobFailedPayload)
        assert parsed.artifact_checksums == {artifact_id: checksum}


@pytest.mark.parametrize(
    "checksums",
    [{"not-an-id": "x"}, {str(uuid4()): "x" for _ in range(11)}],
    ids=["bad-id", "eleven"],
)
def test_report_bounds_its_checksums(checksums: dict[str, str]) -> None:
    body = _report(error_code="E", error_message="boom", artifact_checksums=checksums)
    with pytest.raises(ProtocolValidationError):
        parse_worker_message(_envelope(message_type="job.failed", payload=body))
