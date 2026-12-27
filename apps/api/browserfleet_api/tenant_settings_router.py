"""What the platform's operator has set for the caller's tenant, read-only.

An operator changes these with the admin CLI: they limit what a tenant may use.
"""

from collections.abc import Generator
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.artifacts.retention import (
    KEEP_FOREVER,
    kept_days,
    trace_kept_days,
)
from browserfleet_api.auth import Principal, require_access
from browserfleet_api.db.models import Tenant

router = APIRouter(prefix="/api/v1/tenant", tags=["tenant"])
SettingsReader = Annotated[Principal, Depends(require_access("worker:read"))]


class ArtifactRetention(BaseModel):
    """How long a new artifact is kept."""

    days: int | None = Field(description="Null: kept forever.")
    source: Literal["tenant", "default", "forever"] = Field(
        description="A period set for the tenant, the platform's default, or "
        "'keep forever' set for the tenant."
    )


class TraceSettings(BaseModel):
    """Whether jobs may record traces, and how long a new one is kept at most."""

    allowed: bool
    max_days: int


class TenantSettingsResponse(BaseModel):
    """The settings of the caller's tenant."""

    max_concurrent_jobs: int | None = Field(description="Null: no limit.")
    artifact_retention: ArtifactRetention
    traces: TraceSettings


def _session(request: Request) -> Generator[Session, None, None]:
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        yield session


def _source(tenant_days: int | None) -> Literal["tenant", "default", "forever"]:
    if tenant_days is None:
        return "default"
    return "forever" if tenant_days == KEEP_FOREVER else "tenant"


@router.get("/settings", response_model=TenantSettingsResponse)
def get_tenant_settings(
    principal: SettingsReader,
    session: Annotated[Session, Depends(_session)],
) -> TenantSettingsResponse:
    """Return the limits of the caller's tenant. Only the operator can change them.

    The platform's defaults are those of the API process that answers.
    """
    limit, tenant_days, traces = (
        session.execute(
            select(
                Tenant.max_concurrent_jobs,
                Tenant.artifact_retention_days,
                Tenant.capture_traces,
            ).where(Tenant.id == principal.tenant_id)
        )
        .tuples()
        .one()
    )
    return TenantSettingsResponse(
        max_concurrent_jobs=limit,
        artifact_retention=ArtifactRetention(
            days=kept_days(tenant_days), source=_source(tenant_days)
        ),
        traces=TraceSettings(allowed=traces, max_days=trace_kept_days(tenant_days)),
    )
