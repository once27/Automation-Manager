"""Stop a disabled worker's runs as its socket is closed.

A disabled worker cannot reconnect, so it can never report what it still runs, and
its job is ended when the lease runs out. Told nothing, it would go on acting on
the website until the job's own deadline, perhaps beside a retry. So the process
that holds the socket sends ``job.cancel`` for each run and closes at once,
without waiting for an answer. Best effort: it does not reach a worker that does
not know ``job.cancel``, or one whose socket no process holds.
"""

import logging
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from browserfleet_api.workers.connections import WorkerConnectionRegistry
from browserfleet_api.workers.protocol import job_cancel_envelope
from browserfleet_api.workers.service import find_runs_to_stop

logger = logging.getLogger(__name__)

# A socket that cannot take a message in this time is closed without the rest.
SEND_TIMEOUT_SECONDS = 2.0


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
        for payload in await run_in_threadpool(
            find_runs_to_stop,
            session_factory,
            tenant_id=tenant_id,
            worker_id=worker_id,
        ):
            message = job_cancel_envelope(worker_id, payload).model_dump_json()
            if not await registry.send_if_current(
                worker_id, connection_id, message, timeout=SEND_TIMEOUT_SECONDS
            ):
                break
    except Exception:
        logger.exception("could not stop the runs of disabled worker %s", worker_id)
    finally:
        await registry.disconnect(worker_id)
