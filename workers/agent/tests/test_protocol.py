import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from browserfleet_worker.protocol import (
    MAX_MESSAGE_BYTES,
    MessageEnvelope,
    MessageType,
    ProtocolError,
    decode_message,
    encode_message,
    make_envelope,
    parse_payload,
)
from test_execution import dispatch_payload_for


def test_round_trip_versioned_envelope() -> None:
    worker_id = uuid4()
    envelope = make_envelope(
        message_type=MessageType.WORKER_HEARTBEAT,
        worker_id=worker_id,
        payload={"status": "ONLINE", "active_execution_ids": [], "resource_usage": {}},
    )

    decoded = decode_message(encode_message(envelope))

    assert decoded.protocol_version == "v1"
    assert decoded.worker_id == worker_id


def test_unsupported_protocol_is_rejected() -> None:
    with pytest.raises(ProtocolError, match="invalid protocol envelope"):
        decode_message(
            MessageEnvelope(
                protocol_version="v1",
                message_id=uuid4(),
                message_type=MessageType.SERVER_PING,
                timestamp=datetime.now(UTC),
                worker_id=uuid4(),
                payload={},
            )
            .model_copy(update={"protocol_version": "v2"})
            .model_dump_json()
        )


def test_oversized_message_is_rejected() -> None:
    with pytest.raises(ProtocolError, match="maximum protocol size"):
        decode_message("x" * (MAX_MESSAGE_BYTES + 1))


# Valid ISO 8601 that has no UTC equivalent.
OUT_OF_RANGE = ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"]


@pytest.mark.parametrize("timestamp", OUT_OF_RANGE)
def test_envelope_timestamp_outside_the_utc_range_is_rejected(timestamp: str) -> None:
    body = make_envelope(
        message_type=MessageType.SERVER_PING, worker_id=uuid4(), payload={}
    ).model_dump(mode="json")
    body["timestamp"] = timestamp

    with pytest.raises(ProtocolError, match="invalid protocol envelope"):
        decode_message(json.dumps(body))


@pytest.mark.parametrize("timestamp", OUT_OF_RANGE)
def test_lease_expiry_outside_the_utc_range_is_rejected(timestamp: str) -> None:
    payload = dispatch_payload_for().model_dump(mode="json")
    payload["lease_expires_at"] = timestamp
    envelope = make_envelope(
        message_type=MessageType.JOB_DISPATCH, worker_id=uuid4(), payload=payload
    )

    with pytest.raises(ProtocolError, match="invalid server message payload"):
        parse_payload(envelope)


def test_lease_and_acknowledgement_messages_are_server_messages() -> None:
    from browserfleet_worker.protocol import JobLeaseRenewPayload, JobReportAckPayload

    lease = make_envelope(
        message_type=MessageType.JOB_LEASE_RENEW,
        worker_id=uuid4(),
        payload={
            "job_id": str(uuid4()),
            "dispatch_id": str(uuid4()),
            "lease_id": str(uuid4()),
            "granted": False,
        },
    )
    ack = make_envelope(
        message_type=MessageType.JOB_REPORT_ACK,
        worker_id=uuid4(),
        payload={"message_id": str(uuid4()), "job_id": str(uuid4())},
    )

    parsed_lease = parse_payload(lease)
    assert isinstance(parsed_lease, JobLeaseRenewPayload)
    assert parsed_lease.granted is False and parsed_lease.lease_expires_at is None
    assert isinstance(parse_payload(ack), JobReportAckPayload)


@pytest.mark.parametrize("timestamp", OUT_OF_RANGE)
def test_granted_lease_expiry_outside_the_utc_range_is_rejected(timestamp: str) -> None:
    envelope = make_envelope(
        message_type=MessageType.JOB_LEASE_RENEW,
        worker_id=uuid4(),
        payload={
            "job_id": str(uuid4()),
            "dispatch_id": str(uuid4()),
            "lease_id": str(uuid4()),
            "granted": True,
            "lease_expires_at": timestamp,
        },
    )

    with pytest.raises(ProtocolError, match="invalid server message payload"):
        parse_payload(envelope)
