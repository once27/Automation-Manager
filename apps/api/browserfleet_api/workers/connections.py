"""In-process delivery of Phase 3 worker control commands.

Persisted status is authoritative. This registry only provides prompt delivery to
connections owned by this API process; reconnecting workers reconcile from state.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

logger = logging.getLogger(__name__)

SendCommand = Callable[[str], Awaitable[None]]
Disconnect = Callable[[], None]


class WorkerConnectionRegistry:
    """Track the latest local socket for a worker without storing secrets."""

    def __init__(self) -> None:
        self._connections: dict[UUID, tuple[UUID, SendCommand, Disconnect]] = {}
        self._lock = asyncio.Lock()

    async def register(
        self,
        *,
        worker_id: UUID,
        connection_id: UUID,
        send: SendCommand,
        disconnect: Disconnect,
    ) -> None:
        async with self._lock:
            self._connections[worker_id] = (connection_id, send, disconnect)

    async def remove(self, *, worker_id: UUID, connection_id: UUID) -> None:
        async with self._lock:
            existing = self._connections.get(worker_id)
            if existing is not None and existing[0] == connection_id:
                del self._connections[worker_id]

    async def disconnect(self, worker_id: UUID) -> None:
        """Ask the worker's connection handler to close its own socket."""
        async with self._lock:
            existing = self._connections.get(worker_id)
        if existing is not None:
            existing[2]()

    def is_connected(self, worker_id: UUID) -> bool:
        """Whether this process holds a socket for the worker.

        Not async and without the lock, so a route that holds database locks can
        ask without waiting on the event loop; one lookup in a dict.
        """
        return worker_id in self._connections

    async def send(self, worker_id: UUID, message: str) -> bool:
        async with self._lock:
            existing = self._connections.get(worker_id)
        if existing is None:
            return False
        await existing[1](message)
        return True

    def worker_ids(self) -> list[UUID]:
        """The workers whose socket this process holds, without waiting."""
        return list(self._connections)

    def connection_id_of(self, worker_id: UUID) -> UUID | None:
        """The connection this process holds for the worker, without waiting."""
        existing = self._connections.get(worker_id)
        return None if existing is None else existing[0]

    async def send_if_current(
        self, worker_id: UUID, connection_id: UUID, message: str, *, timeout: float
    ) -> bool:
        """Send only if the socket held now is still the one the caller checked.

        A worker that reconnects between the caller's check and this send must not
        be given a message meant for its old connection. A send that does not finish
        in ``timeout`` seconds closes the socket, which may be half written.
        """
        async with self._lock:
            existing = self._connections.get(worker_id)
        if existing is None or existing[0] != connection_id:
            return False
        try:
            await asyncio.wait_for(existing[1](message), timeout)
        except Exception:  # noqa: BLE001  (a socket that cannot be written to is gone)
            logger.warning("could not send to worker %s; closing its socket", worker_id)
            existing[2]()
            return False
        return True
