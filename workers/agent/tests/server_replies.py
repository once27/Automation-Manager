"""What the API sends back to a worker, for the fake sockets in these tests.

The real server answers ``job.accepted`` with a grant and acknowledges each
outcome report. Fakes that play the server call ``reply_to`` on what the worker
sent, and queue what it returns.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from browserfleet_worker.protocol import (
    MessageType,
    decode_message,
    encode_message,
    make_envelope,
)

_ACKNOWLEDGED = (
    MessageType.JOB_CANCELLED,
    MessageType.JOB_COMPLETED,
    MessageType.JOB_FAILED,
    MessageType.JOB_REJECTED,
)


def grant(sent: str, *, granted: bool = True) -> str:
    """The answer to a ``job.accepted``."""
    request = decode_message(sent)
    payload = request.payload
    return encode_message(
        make_envelope(
            message_type=MessageType.JOB_LEASE_RENEW,
            worker_id=request.worker_id,
            payload={
                "job_id": payload["job_id"],
                "dispatch_id": payload["dispatch_id"],
                "lease_id": payload["lease_id"],
                "granted": granted,
                "lease_expires_at": (
                    (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
                    if granted
                    else None
                ),
            },
        )
    )


def ack(sent: str) -> str:
    """The acknowledgement of a report."""
    report = decode_message(sent)
    return encode_message(
        make_envelope(
            message_type=MessageType.JOB_REPORT_ACK,
            worker_id=report.worker_id,
            payload={
                "message_id": str(report.message_id),
                "job_id": report.payload["job_id"],
            },
        )
    )


def reply_to(sent: str) -> str | None:
    """What a healthy server answers to this message, if anything."""
    message_type = decode_message(sent).message_type
    if message_type is MessageType.JOB_ACCEPTED:
        return grant(sent)
    if message_type in _ACKNOWLEDGED:
        return ack(sent)
    return None
