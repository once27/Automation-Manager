"""The ``job.dispatch`` message, built from stored rows (D2, D52).

Used twice: when a job is assigned, to refuse a job that could never be sent, and
by the consumer that sends it, which builds the same message again from the
database. Neither the job input nor the upload URL ever enters the outbox or the
broker.
"""

import json
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from browserfleet_api.artifacts.keys import artifact_object_key, screenshot_artifact_id
from browserfleet_api.artifacts.storage import ArtifactStore
from browserfleet_api.db.models import Worker
from browserfleet_api.jobs.schemas import artifact_policy_spec, execution_spec
from browserfleet_api.workers.protocol import (
    FEATURE_JOB_LEASE,
    MAX_MESSAGE_BYTES,
    ArtifactUploadSpec,
    JobDispatchPayload,
    WorkflowRef,
    server_envelope,
)

# The longest URL ``ArtifactUploadSpec`` allows. At assignment the size check
# leaves room for it, so a job accepted for dispatch always fits later (D52).
UPLOAD_URL_RESERVE = "x" * 4096


class DispatchTooLarge(ValueError):
    """The input does not fit in one protocol message."""


def runs_with_leases(worker: Worker) -> bool:
    """A worker that does not wait for a grant must never be given a job (D4)."""
    features = worker.capabilities.get("features")
    return isinstance(features, list) and FEATURE_JOB_LEASE in features


def build_payload(
    *,
    job_id: UUID,
    attempt_number: int,
    dispatch_id: UUID,
    lease_id: UUID,
    lease_expires_at: datetime,
    workflow_name: str,
    workflow_version: str,
    execution_config: dict[str, Any],
    timeout_seconds: Any,
    input_payload: dict[str, Any],
    artifact_policy: dict[str, Any],
) -> JobDispatchPayload:
    """Raises ``ValueError`` for settings a worker cannot be sent."""
    return JobDispatchPayload(
        job_id=job_id,
        attempt_number=attempt_number,
        dispatch_id=dispatch_id,
        lease_id=lease_id,
        lease_expires_at=lease_expires_at,
        workflow=WorkflowRef(name=workflow_name, version=workflow_version),
        execution=execution_spec(execution_config, timeout_seconds),
        input=input_payload,
        artifact_policy=artifact_policy_spec(artifact_policy),
    )


def reserve_upload_room(payload: JobDispatchPayload) -> None:
    """Add a longest-possible upload URL, for the size check only."""
    if payload.artifact_policy.screenshots != "never":
        payload.screenshot_upload = ArtifactUploadSpec(
            artifact_id=uuid4(), url=UPLOAD_URL_RESERVE
        )


def add_upload(
    payload: JobDispatchPayload,
    store: ArtifactStore,
    *,
    tenant_id: UUID,
    job_id: UUID,
    attempt_id: UUID,
) -> None:
    """Offer the worker a signed URL for the screenshot. The URL is computed locally."""
    if payload.artifact_policy.screenshots == "never":
        return
    artifact_id = screenshot_artifact_id(attempt_id)
    url = store.upload_url(
        artifact_object_key(
            tenant_id=tenant_id,
            job_id=job_id,
            attempt_id=attempt_id,
            artifact_id=artifact_id,
        ),
        expires=timedelta(seconds=payload.execution.timeout_seconds + 300),
    )
    payload.screenshot_upload = ArtifactUploadSpec(artifact_id=artifact_id, url=url)


def encode(worker_id: UUID, payload: JobDispatchPayload) -> str:
    """The text frame. Raises ``DispatchTooLarge``."""
    envelope = server_envelope(
        message_type="job.dispatch",
        worker_id=worker_id,
        payload=payload,
        correlation_id=payload.job_id,
    )
    message = json.dumps(envelope.model_dump(mode="json"), separators=(",", ":"))
    if len(message.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise DispatchTooLarge("the dispatch is larger than one protocol message")
    return message
