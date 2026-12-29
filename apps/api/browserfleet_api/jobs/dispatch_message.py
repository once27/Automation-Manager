"""The ``job.dispatch`` message, built from stored rows (D2, D52).

Used twice: when a job is assigned, to refuse a job that could never be sent, and
by the consumer that sends it, which builds the same message again from the
database. Neither the job input nor the upload URL ever enters the outbox or the
broker.
"""

import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from browserfleet_api.artifacts.keys import artifact_object_key, screenshot_artifact_id
from browserfleet_api.artifacts.kinds import ArtifactKind
from browserfleet_api.artifacts.storage import ArtifactStore
from browserfleet_api.db.models import Worker
from browserfleet_api.jobs.schemas import artifact_policy_spec, execution_spec
from browserfleet_api.tracing import trace_id_for
from browserfleet_api.workers.protocol import (
    FEATURE_ARTIFACT_CHECKSUM,
    FEATURE_JOB_ARTIFACTS,
    FEATURE_JOB_CONTEXT,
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


def declares_feature(worker: Worker, feature: str) -> bool:
    """Whether the worker's latest registration listed this feature."""
    features = worker.capabilities.get("features")
    return isinstance(features, list) and feature in features


def runs_with_leases(worker: Worker) -> bool:
    """A worker that does not wait for a grant must never be given a job (D4)."""
    return declares_feature(worker, FEATURE_JOB_LEASE)


def declares_checksums(worker: Worker) -> bool:
    """Whether the worker can be asked for the checksum of what it uploads."""
    return declares_feature(worker, FEATURE_ARTIFACT_CHECKSUM)


def uploads_after_result(worker: Worker) -> bool:
    """Whether the worker can be told which files to upload once a job has ended."""
    return declares_feature(worker, FEATURE_JOB_ARTIFACTS)


def takes_context(worker: Worker) -> bool:
    """Whether the worker can be told whose run it is and that the job is traced."""
    return declares_feature(worker, FEATURE_JOB_CONTEXT)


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
    secret_refs: Mapping[str, str] | None = None,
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
        secrets=dict(secret_refs or {}),
    )


def add_context(
    payload: JobDispatchPayload,
    *,
    tenant_id: UUID,
    attempt_id: UUID,
    trace_id: str | None,
) -> None:
    """Only for a worker that ``takes_context``. ``trace_id`` if the job is traced."""
    payload.tenant_id = tenant_id
    payload.attempt_id = attempt_id
    payload.trace_id = trace_id


def reserve_upload_room(payload: JobDispatchPayload) -> None:
    """Add the longest possible upload offer, and all that only some workers are sent,
    for the size check only."""
    if payload.artifact_policy.screenshots != "never":
        payload.screenshot_upload = ArtifactUploadSpec(
            artifact_id=uuid4(), url=UPLOAD_URL_RESERVE, checksum="sha256"
        )
    payload.artifact_kinds = [kind.value for kind in ArtifactKind]
    add_context(
        payload, tenant_id=uuid4(), attempt_id=uuid4(), trace_id=trace_id_for(uuid4())
    )


def add_upload(
    payload: JobDispatchPayload,
    store: ArtifactStore,
    *,
    tenant_id: UUID,
    job_id: UUID,
    attempt_id: UUID,
    ask_checksum: bool,
) -> None:
    """Offer the worker a signed URL for the screenshot. The URL is computed locally.

    ``ask_checksum`` only for a worker that ``declares_checksums``.
    """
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
    payload.screenshot_upload = ArtifactUploadSpec(
        artifact_id=artifact_id, url=url, checksum="sha256" if ask_checksum else None
    )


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


class NotDispatchable(Exception):
    """A job that could never be sent. ``reason`` is for logs, not for a client."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def check_sendable(
    *,
    job_id: UUID,
    attempt_number: int,
    workflow_name: str,
    workflow_version: str,
    execution_config: dict[str, Any],
    timeout_seconds: Any,
    input_payload: dict[str, Any],
    artifact_policy: dict[str, Any],
    secret_refs: Mapping[str, str] | None = None,
) -> None:
    """Raise ``NotDispatchable`` unless the job can be sent in one message.

    Builds the message as it will be built when it is sent, with a longest-possible
    upload URL, so a job that passes here always fits later (D52). It never calls
    the artifact store: the real URL is made when the message is sent.
    """
    try:
        payload = build_payload(
            job_id=job_id,
            attempt_number=attempt_number,
            dispatch_id=uuid4(),
            lease_id=uuid4(),
            lease_expires_at=datetime.now(UTC),
            workflow_name=workflow_name,
            workflow_version=workflow_version,
            execution_config=execution_config,
            timeout_seconds=timeout_seconds,
            input_payload=input_payload,
            artifact_policy=artifact_policy,
            secret_refs=secret_refs,
        )
        reserve_upload_room(payload)
        encode(uuid4(), payload)
    except DispatchTooLarge:
        raise NotDispatchable("the input is larger than one protocol message") from None
    except ValueError:
        raise NotDispatchable("the execution settings are not supported") from None
