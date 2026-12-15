"""In-process delivery of Phase 3 worker control commands.

Persisted status is authoritative. This registry only provides prompt delivery to
connections owned by this API process; reconnecting workers reconcile from state.
"""

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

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
