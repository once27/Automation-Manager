"""Stop the runs of a worker that is cut off, as its socket is closed.

A disabled worker, or one whose credential was revoked, cannot reconnect, so it can
never report what it still runs, and its job is ended when the lease runs out. Told
nothing, it would go on acting on the website until the job's own deadline, perhaps
beside a retry. So the process that holds the socket sends ``job.cancel`` for each run
and closes at once, without waiting for an answer. Best effort: it does not reach a
worker that does not know ``job.cancel``, or one whose socket no process holds.
"""

import logging
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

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
    """Cut off this process's socket for the worker if its credential has ended.

    Call it after the revocation has been committed. A socket on a credential that
    still works is left alone, so this is safe to repeat and to call for any worker.
    Only the socket that was checked is closed: the worker may have come back with its
    new credential meanwhile. Raises if the credential cannot be read.
    """
    held = registry.held(worker_id)
    if held is None:
        return
    if await run_in_threadpool(
        _works,
        session_factory,
        tenant_id=tenant_id,
        worker_id=worker_id,
        credential_id=held.credential_id,
    ):
        return
    try:
        await _stop_runs(
            registry,
            session_factory,
            tenant_id=tenant_id,
            worker_id=worker_id,
            connection_id=held.connection_id,
            reason=CREDENTIAL_REVOKED_REASON,
        )
    finally:
        await registry.disconnect_if_current(worker_id, held.connection_id)


def _works(
    session_factory: sessionmaker[Session],
    *,
    tenant_id: UUID,
    worker_id: UUID,
    credential_id: UUID,
) -> bool:
    with session_factory() as session:
        return credential_works(
            session,
            tenant_id=tenant_id,
            worker_id=worker_id,
            credential_id=credential_id,
        )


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
