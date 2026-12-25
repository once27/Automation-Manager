"""Stop the runs of a worker that is cut off, as its socket is closed.

A disabled worker, or one whose credential was revoked or whose tenant was suspended,
cannot reconnect, so it cannot report what it still runs, and its job is ended when the
lease runs out. Told nothing, it would go on acting on the website until the job's own
deadline, perhaps beside a retry. So the process that holds the socket sends
``job.cancel`` for each run and closes at once, without waiting for an answer. Best
effort: it does not reach a worker that does not know ``job.cancel``, or one whose
socket no process holds.
"""

import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from browserfleet_api.db.models import Tenant
from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.protocol import (
    WORKER_DISABLED_REASON,
    job_cancel_envelope,
)
from browserfleet_api.workers.provisioning import credential_works
from browserfleet_api.workers.service import find_runs_to_stop

logger = logging.getLogger(__name__)

# A socket that cannot take a message in this time is closed without the rest.
SEND_TIMEOUT_SECONDS = 2.0
CREDENTIAL_REVOKED_REASON = "credential_revoked"
TENANT_SUSPENDED_REASON = "tenant_suspended"


async def disconnect_disabled_worker(
    registry: WorkerConnectionRegistry,
    session_factory: sessionmaker[Session],
    *,
    tenant_id: UUID,
    worker_id: UUID,
) -> None:
    """Send the stops on this process's socket for the worker, if any, then close it.

    Call it after the disable has been committed. Whatever goes wrong, the socket
    is closed.
    """
    connection_id = registry.connection_id_of(worker_id)
    if connection_id is None:
        return
    try:
        await _stop_runs(
            registry,
            session_factory,
            tenant_id=tenant_id,
            worker_id=worker_id,
            connection_id=connection_id,
            reason=WORKER_DISABLED_REASON,
        )
    finally:
        # Whichever socket is held now: a disabled worker may have none.
        await registry.disconnect(worker_id)


async def disconnect_ended_credential(
    registry: WorkerConnectionRegistry,
    session_factory: sessionmaker[Session],
    *,
    tenant_id: UUID,
    worker_id: UUID,
) -> None:
    """Cut off this process's socket for the worker if it may no longer be open.

    That is when its credential has ended or its tenant is not active. Call it after
    that has been committed. A socket that may stay is left alone, so this is safe to
    repeat and to call for any worker. Only the socket that was checked is closed: the
    worker may have come back with its new credential meanwhile. Raises if the tenant
    or the credential cannot be read.
    """
    held = registry.held(worker_id)
    if held is None:
        return
    reason = await run_in_threadpool(
        _reason_to_close,
        session_factory,
        tenant_id=tenant_id,
        worker_id=worker_id,
        credential_id=held.credential_id,
    )
    if reason is None:
        return
    try:
        await _stop_runs(
            registry,
            session_factory,
            tenant_id=tenant_id,
            worker_id=worker_id,
            connection_id=held.connection_id,
            reason=reason,
        )
    finally:
        await registry.disconnect_if_current(worker_id, held.connection_id)


def _reason_to_close(
    session_factory: sessionmaker[Session],
    *,
    tenant_id: UUID,
    worker_id: UUID,
    credential_id: UUID,
) -> str | None:
    """Why the socket has to be closed; ``None`` if it may stay."""
    with session_factory() as session:
        status = session.scalar(select(Tenant.status).where(Tenant.id == tenant_id))
        if status != "active":
            return TENANT_SUSPENDED_REASON
        if not credential_works(
            session,
            tenant_id=tenant_id,
            worker_id=worker_id,
            credential_id=credential_id,
        ):
            return CREDENTIAL_REVOKED_REASON
    return None


async def _stop_runs(
    registry: WorkerConnectionRegistry,
    session_factory: sessionmaker[Session],
    *,
    tenant_id: UUID,
    worker_id: UUID,
    connection_id: UUID,
    reason: str,
) -> None:
    """Ask the worker to stop each run. An error is logged: the close matters more."""
    try:
        for payload in await run_in_threadpool(
            find_runs_to_stop,
            session_factory,
            tenant_id=tenant_id,
            worker_id=worker_id,
            reason=reason,
        ):
            message = job_cancel_envelope(worker_id, payload).model_dump_json()
            if not await registry.send_if_current(
                worker_id, connection_id, message, timeout=SEND_TIMEOUT_SECONDS
            ):
                break
    except Exception:
        logger.exception("could not stop the runs of worker %s (%s)", worker_id, reason)
