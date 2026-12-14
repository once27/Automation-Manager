"""Server-chosen identifiers, so a worker can never name another object."""

from uuid import UUID, uuid5


def screenshot_artifact_id(attempt_id: UUID) -> UUID:
    return uuid5(attempt_id, "screenshot")


def artifact_object_key(
    *, tenant_id: UUID, job_id: UUID, attempt_id: UUID, artifact_id: UUID
) -> str:
    return f"tenants/{tenant_id}/jobs/{job_id}/attempts/{attempt_id}/{artifact_id}"
