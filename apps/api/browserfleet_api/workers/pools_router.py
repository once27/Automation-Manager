"""Tenant-scoped routes for worker pools and for moving a worker between them."""

import re
from collections.abc import Generator
from datetime import UTC, datetime
from typing import Annotated, Any, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    WithJsonSchema,
    field_serializer,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from browserfleet_api.auth import APIKeyPrincipal, require_api_key
from browserfleet_api.db.models import WorkerPool
from browserfleet_api.errors import APIError
from browserfleet_api.request_body import RequestBody
from browserfleet_api.scheduler.capacity import count_active
from browserfleet_api.workers.pools import (
    MAX_CONCURRENCY,
    MAX_DESCRIPTION,
    MAX_LABEL_LENGTH,
    MAX_LABELS,
    MAX_POOL_NAME,
    PoolNameTakenError,
    PoolNotFoundError,
    WorkerNotFoundError,
    check_description,
    check_labels,
    check_name,
    create_pool,
    edit_pool,
    get_pool,
    move_worker,
    pool_version,
)
from browserfleet_api.workers.router import WorkerResponse, worker_response

router = APIRouter(prefix="/api/v1", tags=["worker-pools"])
PoolReader = Annotated[APIKeyPrincipal, Depends(require_api_key("worker:read"))]
# Separate from worker:write: a pool decides which workers may take a job.
PoolWriter = Annotated[APIKeyPrincipal, Depends(require_api_key("pool:write"))]

# The largest OFFSET that PostgreSQL accepts.
_MAX_OFFSET = 2**63 - 1
_ETAG = re.compile(r'"([0-9a-f]{32})"\Z')


def _pool_name(value: str) -> str:
    return check_name(value, MAX_POOL_NAME)


PoolName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_POOL_NAME),
    AfterValidator(_pool_name),
]
Description = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_DESCRIPTION),
    AfterValidator(check_description),
]
# Checked as a whole: an error inside a dict would name the submitted key.
Labels = Annotated[
    dict[str, Any],
    AfterValidator(check_labels),
    WithJsonSchema(
        {
            "type": "object",
            "maxProperties": MAX_LABELS,
            "additionalProperties": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_LABEL_LENGTH,
            },
        }
    ),
]
Concurrency = Annotated[int, Field(strict=True, ge=1, le=MAX_CONCURRENCY)]


class WorkerPoolCreate(RequestBody):
    """A new pool. The tenant always comes from the API key."""

    model_config = ConfigDict(extra="forbid")

    name: PoolName
    description: Description | None = None
    labels: Labels = Field(default_factory=dict)
    max_concurrency: Concurrency


class WorkerPoolEdit(RequestBody):
    """The fields to change; one that is left out keeps its value.

    ``labels`` replaces the whole object. Only ``description`` can be null.
    """

    model_config = ConfigDict(extra="forbid")

    description: Description | None = None
    labels: Labels | None = None
    max_concurrency: Concurrency | None = None

    @model_validator(mode="after")
    def changes_something(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("at least one field is required")
        for name in ("labels", "max_concurrency"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} must not be null")
        return self


class WorkerPoolResponse(BaseModel):
    """One pool of the tenant."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    description: str | None
    labels: dict[str, Any]
    max_concurrency: int
    created_at: datetime

    @field_serializer("created_at", when_used="json")
    def serialize_created_at(self, value: datetime) -> str:
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class WorkerPoolListResponse(BaseModel):
    """One page of the tenant's pools."""

    items: list[WorkerPoolResponse]
    limit: int
    offset: int


class WorkerPoolAssignment(RequestBody):
    """The worker's pool, or null for none. It has to be said which."""

    model_config = ConfigDict(extra="forbid")

    pool_id: UUID | None


def _session(request: Request) -> Generator[Session, None, None]:
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        yield session


DatabaseSession = Annotated[Session, Depends(_session)]


def _pool_not_found() -> APIError:
    return APIError(
        status_code=404,
        code="WORKER_POOL_NOT_FOUND",
        message="The worker pool was not found.",
    )


def _parse_if_match(value: str | None) -> str:
    if value is None:
        raise APIError(
            status_code=428,
            code="PRECONDITION_REQUIRED",
            message="If-Match must contain the pool's current ETag.",
        )
    match = _ETAG.match(value.strip())
    if match is None:
        raise APIError(
            status_code=400,
            code="INVALID_IF_MATCH",
            message="If-Match must be one strong worker pool ETag.",
        )
    return match[1]


def _pool_response(pool: WorkerPool, response: Response) -> WorkerPoolResponse:
    response.headers["ETag"] = f'"{pool_version(pool)}"'
    return WorkerPoolResponse.model_validate(pool)


@router.post(
    "/worker-pools",
    response_model=WorkerPoolResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_worker_pool(
    body: WorkerPoolCreate,
    principal: PoolWriter,
    session: DatabaseSession,
    response: Response,
) -> WorkerPoolResponse:
    """Create a pool. Its name is unique in the tenant and cannot be changed."""
    try:
        with session.begin():
            pool = create_pool(
                session,
                principal.actor,
                tenant_id=principal.tenant_id,
                **body.model_dump(),
            )
    except PoolNameTakenError:
        raise APIError(
            status_code=409,
            code="WORKER_POOL_NAME_CONFLICT",
            message="A worker pool with this name already exists for the tenant.",
        ) from None
    return _pool_response(pool, response)


@router.get("/worker-pools", response_model=WorkerPoolListResponse)
def list_worker_pools(
    principal: PoolReader,
    session: DatabaseSession,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> WorkerPoolListResponse:
    """List the tenant's pools, oldest first."""
    pools = session.scalars(
        select(WorkerPool)
        .where(WorkerPool.tenant_id == principal.tenant_id)
        .order_by(WorkerPool.created_at, WorkerPool.id)
        .limit(limit)
        .offset(offset)
    )
    return WorkerPoolListResponse(
        items=[WorkerPoolResponse.model_validate(pool) for pool in pools],
        limit=limit,
        offset=offset,
    )


@router.get("/worker-pools/{pool_id}", response_model=WorkerPoolResponse)
def get_worker_pool(
    pool_id: UUID,
    principal: PoolReader,
    session: DatabaseSession,
    response: Response,
) -> WorkerPoolResponse:
    """Return one pool only when it belongs to the authenticated tenant."""
    try:
        pool = get_pool(session, tenant_id=principal.tenant_id, pool_id=pool_id)
    except PoolNotFoundError:
        raise _pool_not_found() from None
    return _pool_response(pool, response)


@router.patch("/worker-pools/{pool_id}", response_model=WorkerPoolResponse)
def edit_worker_pool(
    pool_id: UUID,
    body: WorkerPoolEdit,
    principal: PoolWriter,
    session: DatabaseSession,
    response: Response,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> WorkerPoolResponse:
    """Change a pool that has not changed since the caller read it."""
    expected = _parse_if_match(if_match)
    try:
        with session.begin():
            pool = get_pool(
                session, tenant_id=principal.tenant_id, pool_id=pool_id, lock=True
            )
            if pool_version(pool) != expected:
                raise APIError(
                    status_code=412,
                    code="WORKER_POOL_VERSION_MISMATCH",
                    message="The worker pool has changed since it was read.",
                )
            edit_pool(
                session, principal.actor, pool, body.model_dump(exclude_unset=True)
            )
    except PoolNotFoundError:
        raise _pool_not_found() from None
    return _pool_response(pool, response)


@router.put("/workers/{worker_id}/pool", response_model=WorkerResponse)
def set_worker_pool(
    worker_id: UUID,
    body: WorkerPoolAssignment,
    principal: PoolWriter,
    session: DatabaseSession,
) -> WorkerResponse:
    """Move a worker into a pool or out of one. Jobs it already has go on."""
    try:
        with session.begin():
            worker = move_worker(
                session,
                principal.actor,
                tenant_id=principal.tenant_id,
                worker_id=worker_id,
                pool_id=body.pool_id,
            )
            active = count_active(
                session, tenant_id=principal.tenant_id, worker_id=worker_id
            )
    except WorkerNotFoundError:
        raise APIError(
            status_code=404,
            code="WORKER_NOT_FOUND",
            message="The worker was not found.",
        ) from None
    except PoolNotFoundError:
        raise _pool_not_found() from None
    return worker_response(worker, active)
