"""Tenant-scoped routes for listing, rotating and revoking worker credentials."""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_serializer
from starlette.concurrency import run_in_threadpool

from browserfleet_api.api_keys.service import MAX_OVERLAP_SECONDS, CallerInactiveError
from browserfleet_api.auth import APIKeyPrincipal, invalid_api_key
from browserfleet_api.db.models import WorkerCredential
from browserfleet_api.errors import APIError
from browserfleet_api.request_body import RequestBody
from browserfleet_api.workers.credentials import (
    CredentialNotFoundError,
    CredentialStatus,
    IssuedCredential,
    credential_status,
    list_credentials,
    revoke_credential,
    rotate_credential,
)
from browserfleet_api.workers.disabling import disconnect_ended_credential
from browserfleet_api.workers.pools import WorkerNotFoundError
from browserfleet_api.workers.router import (
    WorkerProvisioner,
    WorkerReader,
    connection_registry,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/workers/{worker_id}/credentials", tags=["workers"])

# The largest OFFSET that PostgreSQL accepts.
_MAX_OFFSET = 2**63 - 1


class WorkerCredentialRotate(RequestBody):
    """How long earlier credentials go on working; 0 revokes them at once."""

    model_config = ConfigDict(extra="forbid")

    overlap_seconds: Annotated[int, Field(strict=True, ge=0, le=MAX_OVERLAP_SECONDS)]


class WorkerCredentialResponse(BaseModel):
    """One credential, without its secret, which nobody can read again."""

    id: UUID
    key_prefix: str
    status: CredentialStatus
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None

    @field_serializer(
        "created_at", "last_used_at", "expires_at", "revoked_at", when_used="json"
    )
    def serialize_time(self, value: datetime | None) -> str | None:
        if value is None:
            return None
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


class WorkerCredentialListResponse(BaseModel):
    """One page of a worker's credentials."""

    items: list[WorkerCredentialResponse]
    limit: int
    offset: int


class IssuedWorkerCredentialResponse(BaseModel):
    """A new credential and its secret, which is shown only here."""

    worker_credential: WorkerCredentialResponse
    secret: str


def _credential_response(credential: WorkerCredential) -> WorkerCredentialResponse:
    return WorkerCredentialResponse(
        id=credential.id,
        key_prefix=credential.key_prefix,
        status=credential_status(credential, datetime.now(UTC)),
        created_at=credential.created_at,
        last_used_at=credential.last_used_at,
        expires_at=credential.expires_at,
        revoked_at=credential.revoked_at,
    )


@contextmanager
def _http_errors() -> Generator[None]:
    """Turn a refused change into its documented answer."""
    try:
        yield
    except CallerInactiveError:
        raise invalid_api_key() from None
    except WorkerNotFoundError:
        raise APIError(
            status_code=404,
            code="WORKER_NOT_FOUND",
            message="The worker was not found.",
        ) from None
    except CredentialNotFoundError:
        raise APIError(
            status_code=404,
            code="WORKER_CREDENTIAL_NOT_FOUND",
            message="The worker has no such credential.",
        ) from None


async def _end_connection(
    request: Request, principal: APIKeyPrincipal, worker_id: UUID
) -> None:
    """Close this process's socket if its credential has ended. Never raises.

    The change is committed, and an error here would cost the caller the new secret.
    The outbox row and the next heartbeat close the socket as well.
    """
    try:
        await disconnect_ended_credential(
            connection_registry(request.app),
            request.app.state.session_factory,
            tenant_id=principal.tenant_id,
            worker_id=worker_id,
        )
    except Exception:
        logger.exception(
            "could not check the socket of worker %s after a revocation", worker_id
        )


@router.get("", response_model=WorkerCredentialListResponse)
def list_worker_credentials(
    worker_id: UUID,
    principal: WorkerReader,
    request: Request,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0, le=_MAX_OFFSET)] = 0,
) -> WorkerCredentialListResponse:
    """List a worker's credentials, oldest first; never a secret or its hash."""
    with _http_errors(), request.app.state.session_factory() as session:
        items = [
            _credential_response(credential)
            for credential in list_credentials(
                session,
                tenant_id=principal.tenant_id,
                worker_id=worker_id,
                limit=limit,
                offset=offset,
            )
        ]
    return WorkerCredentialListResponse(items=items, limit=limit, offset=offset)


@router.post(
    "/rotate",
    response_model=IssuedWorkerCredentialResponse,
    status_code=status.HTTP_201_CREATED,
)
async def rotate_worker_credential(
    worker_id: UUID,
    body: WorkerCredentialRotate,
    principal: WorkerProvisioner,
    request: Request,
    response: Response,
) -> IssuedWorkerCredentialResponse:
    """Issue a new credential and end the earlier ones, at once or after an overlap.

    A lost answer cannot be asked for again; rotating again replaces what was lost.
    """

    def rotate() -> IssuedCredential:
        with request.app.state.session_factory.begin() as session:
            return rotate_credential(
                session,
                principal.actor,
                tenant_id=principal.tenant_id,
                worker_id=worker_id,
                overlap_seconds=body.overlap_seconds,
            )

    with _http_errors():
        issued = await run_in_threadpool(rotate)
    if body.overlap_seconds == 0:
        await _end_connection(request, principal, worker_id)
    response.headers["Cache-Control"] = "no-store"
    return IssuedWorkerCredentialResponse(
        worker_credential=_credential_response(issued.credential), secret=issued.secret
    )


@router.post("/{credential_id}/revoke", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_worker_credential(
    worker_id: UUID,
    credential_id: UUID,
    principal: WorkerProvisioner,
    request: Request,
) -> None:
    """End one credential at once, and the connection that was opened with it.

    Repeating it changes nothing. The worker's other credentials go on working.
    """

    def revoke() -> None:
        with request.app.state.session_factory.begin() as session:
            revoke_credential(
                session,
                principal.actor,
                tenant_id=principal.tenant_id,
                worker_id=worker_id,
                credential_id=credential_id,
            )

    with _http_errors():
        await run_in_threadpool(revoke)
    await _end_connection(request, principal, worker_id)
