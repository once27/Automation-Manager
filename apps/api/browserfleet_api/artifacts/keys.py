"""Server-chosen identifiers, so a worker can never name another object."""

import re
from dataclasses import dataclass
from uuid import UUID, uuid5

# Uploads land here, never at an artifact's own key: no link that can write is ever
# signed for a recorded artifact (ADR-0012).
UPLOAD_PREFIX = "uploads/"

_UPLOAD_KEY = re.compile(
    r"uploads/tenants/([0-9a-f-]{36})/jobs/([0-9a-f-]{36})"
    r"/attempts/([0-9a-f-]{36})/([0-9a-f-]{36})"
)


@dataclass(frozen=True, slots=True)
class UploadIdentity:
    """What an upload's key says it is."""

    tenant_id: UUID
    job_id: UUID
    attempt_id: UUID
    artifact_id: UUID

    @property
    def object_key(self) -> str:
        """Where the artifact is kept once it is recorded."""
        return artifact_object_key(
            tenant_id=self.tenant_id,
            job_id=self.job_id,
            attempt_id=self.attempt_id,
            artifact_id=self.artifact_id,
        )


def screenshot_artifact_id(attempt_id: UUID) -> UUID:
    return uuid5(attempt_id, "screenshot")


def artifact_object_key(
    *, tenant_id: UUID, job_id: UUID, attempt_id: UUID, artifact_id: UUID
) -> str:
    return f"tenants/{tenant_id}/jobs/{job_id}/attempts/{attempt_id}/{artifact_id}"


def upload_key(object_key: str) -> str:
    return UPLOAD_PREFIX + object_key


def parse_upload_key(key: str) -> UploadIdentity | None:
    """The upload a key names, or ``None`` if this server did not make the key."""
    match = _UPLOAD_KEY.fullmatch(key)
    if match is None:
        return None
    try:
        identity = UploadIdentity(*(UUID(part) for part in match.groups()))
    except ValueError:
        return None
    # UUID() accepts other spellings, and only screenshots are uploaded today.
    if upload_key(
        identity.object_key
    ) != key or identity.artifact_id != screenshot_artifact_id(identity.attempt_id):
        return None
    return identity
