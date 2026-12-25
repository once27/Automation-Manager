"""Tenant-scoped artifact listing and download links."""

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, field_serializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.artifacts.kinds import download_scope
from browserfleet_api.artifacts.retention import not_expired
from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import record
from browserfleet_api.auth import (
    APIKeyPrincipal,
    insufficient_scope,
    require_api_key,
)
from browserfleet_api.db.models import Artifact, Job
from browserfleet_api.errors import APIError

_DOWNLOAD_LIFETIME = timedelta(minutes=5)

router = APIRouter(prefix="/api/v1", tags=["artifacts"])
ArtifactReader = Annotated[APIKeyPrincipal, Depends(require_api_key("job:read"))]


class ArtifactResponse(BaseModel):
    id: UUID
    attempt_id: UUID | None
    artifact_type: str
    content_type: str
    size_bytes: int
    checksum: str
    created_at: datetime
    # Not listed or downloadable after this time; null means it is kept.
    retention_until: datetime | None

    @field_serializer("created_at", "retention_until", when_used="json")
    def serialize_time(self, value: datetime | None) -> str | None:
        if value is None:
            return None
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class ArtifactListResponse(BaseModel):
    items: list[ArtifactResponse]


class DownloadUrlResponse(BaseModel):
    url: str
    expires_in_seconds: int


def _session(request: Request) -> Generator[Session, None, None]:
    with request.app.state.session_factory() as session:
        yield session


@router.get("/jobs/{job_id}/artifacts", response_model=ArtifactListResponse)
def list_job_artifacts(
    job_id: UUID,
    principal: ArtifactReader,
    session: Annotated[Session, Depends(_session)],
) -> ArtifactListResponse:
    job = session.scalar(
        select(Job.id).where(Job.tenant_id == principal.tenant_id, Job.id == job_id)
    )
    if job is None:
        raise APIError(
            status_code=404, code="JOB_NOT_FOUND", message="The job was not found."
        )
    rows = session.scalars(
        select(Artifact)
        .where(
            Artifact.tenant_id == principal.tenant_id,
            Artifact.job_id == job_id,
            not_expired(),
        )
        .order_by(Artifact.created_at, Artifact.id)
    )
    return ArtifactListResponse(
        items=[
            ArtifactResponse.model_validate(row, from_attributes=True) for row in rows
        ]
    )


@router.get("/artifacts/{artifact_id}/download-url", response_model=DownloadUrlResponse)
def artifact_download_url(
    artifact_id: UUID,
    principal: ArtifactReader,
    request: Request,
    session: Annotated[Session, Depends(_session)],
) -> DownloadUrlResponse:
    """Sign a link and record who asked for it (ADR-0013).

    What is done with the link is not recorded: storage serves the file itself. A trace
    needs ``trace:read`` as well: it holds what the job typed, and its cookies.
    """
    artifact = session.scalar(
        select(Artifact).where(
            Artifact.tenant_id == principal.tenant_id,
            Artifact.id == artifact_id,
            not_expired(),
        )
    )
    if artifact is None:
        raise APIError(
            status_code=404,
            code="ARTIFACT_NOT_FOUND",
            message="The artifact was not found.",
        )
    needed = download_scope(artifact.artifact_type)
    if needed is not None and needed not in principal.scopes:
        raise insufficient_scope()
    store = getattr(request.app.state, "artifact_store", None)
    if store is None:
        raise APIError(
            status_code=503,
            code="ARTIFACT_STORAGE_UNAVAILABLE",
            message="Artifact storage is not configured.",
        )
    link = DownloadUrlResponse(
        url=store.download_url(artifact.object_key, expires=_DOWNLOAD_LIFETIME),
        expires_in_seconds=int(_DOWNLOAD_LIFETIME.total_seconds()),
    )
    record(
        session,
        principal.actor,
        tenant_id=principal.tenant_id,
        action=Action.ARTIFACT_LINK_ISSUED,
        target_id=artifact.id,
        job_id=artifact.job_id,
    )
    # Before the answer: a link that could not be recorded is not given out.
    session.commit()
    return link
