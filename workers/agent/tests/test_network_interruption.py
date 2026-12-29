"""A job outlives its connection: a TCP relay cuts or stalls the link to a fake
server, and the worker reconnects and delivers the result once.

The client, its WebSocket library and the sockets are real. Run on every platform.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from functools import partial
from typing import Any

import pytest
import websockets.asyncio.client
from browserfleet_worker import client as client_module
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import WorkerClient, connect_websocket
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    MessageEnvelope,
    MessageType,
    decode_message,
    encode_message,
    make_envelope,
)
from browserfleet_worker.reconnect import ExponentialBackoff
from browserfleet_worker.workflows.registry import WorkflowRegistry
from server_replies import reply_to
from test_client import registered
from test_config import config_payload
from test_execution import dispatch_payload_for
from test_shutdown import _Environment  # pyright: ignore[reportPrivateUsage]
from websockets.asyncio.server import ServerConnection, serve

_PING_SECONDS = 0.3


class _Link:
    def __init__(self, *writers: asyncio.StreamWriter) -> None:
        self.writers = writers
        self.stalled = False


class _Relay:
    """Between the worker and the server, so that the network between them can fail."""

    def __init__(self, server_port: int) -> None:
        self._server_port = server_port
        self.links: list[_Link] = []
        self.down = False  # new connections are closed at once
        self.dropped = 0  # bytes a stalled link swallowed

    async def accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if self.down:
            writer.transport.abort()
            return
        upstream_reader, upstream = await asyncio.open_connection(
            "127.0.0.1", self._server_port
        )
        link = _Link(writer, upstream)
        self.links.append(link)
        await asyncio.gather(
            self._pump(link, reader, upstream),
            self._pump(link, upstream_reader, writer),
        )

    async def _pump(
        self, link: _Link, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        with suppress(OSError):
            while data := await reader.read(65_536):
                if link.stalled:
                    self.dropped += len(data)
                else:
                    writer.write(data)
                    await writer.drain()
        if not link.stalled:  # a silent link does not say that one end has gone
            writer.close()

    def cut(self) -> None:
        """Both ends see the connection break, and no new one gets through."""
        self.down = True
        for link in self.links:
            for writer in link.writers:
                writer.transport.abort()

    def stall(self) -> None:
        """The open connections stay open and carry nothing. New ones are healthy."""
        for link in self.links:
            link.stalled = True


class _Held:
    """A workflow that ends when the test says so."""

    def __init__(self) -> None:
        self.runs = 0
        self.running = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        self.runs += 1
        self.running.set()
        await self.release.wait()
        return {"ok": True}


class _Server:
    def __init__(self, config: WorkerConfig) -> None:
        self.config = config
        self.connections: list[list[MessageEnvelope]] = []

    async def handle(self, connection: ServerConnection) -> None:
        received: list[MessageEnvelope] = []
        self.connections.append(received)
        first = len(self.connections) == 1
        with suppress(websockets.exceptions.ConnectionClosed):
            async for message in connection:
                assert isinstance(message, str)
                received.append(decode_message(message))
                if received[-1].message_type is MessageType.WORKER_REGISTER:
                    await connection.send(registered(self.config.worker_id))
                    if first:
                        await connection.send(self._dispatch())
                elif (answer := reply_to(message)) is not None:
                    await connection.send(answer)

    def _dispatch(self) -> str:
        return encode_message(
            make_envelope(
                message_type=MessageType.JOB_DISPATCH,
                worker_id=self.config.worker_id,
                payload=dispatch_payload_for(timeout_seconds=30),
            )
        )

    def got(self, message_type: MessageType) -> list[MessageEnvelope]:
        return [
            message
            for received in self.connections
            for message in received
            if message.message_type is message_type
        ]


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


@asynccontextmanager
async def _interruptible(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[tuple[WorkerClient, _Held, _Server, _Relay]]:
    """A worker that runs one job, connected to the server through the relay."""
    # The worker's pings notice a silent link in 40 s. Shortened here only.
    monkeypatch.setattr(client_module, "_DEFAULT_PING_SECONDS", _PING_SECONDS)
    monkeypatch.setattr(
        websockets.asyncio.client,
        "connect",
        partial(
            websockets.asyncio.client.connect,
            proxy=None,
        ),
    )
    config = WorkerConfig.model_validate(config_payload())
    server = _Server(config)
    workflow = _Held()
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", workflow)
    async with serve(server.handle, "127.0.0.1", 0) as listening:
        relay = _Relay(next(iter(listening.sockets)).getsockname()[1])
        front = await asyncio.start_server(relay.accept, "127.0.0.1", 0)
        endpoint = f"ws://127.0.0.1:{front.sockets[0].getsockname()[1]}"
        client = WorkerClient(
            config.model_copy(update={"endpoint": endpoint}),
            connector=connect_websocket,
            execution_manager=ExecutionManager(_Environment(), registry),
            backoff=ExponentialBackoff(initial_seconds=0.05, maximum_seconds=0.2),
        )
        running = asyncio.create_task(client.run())
        try:
            await _until(workflow.running.is_set)
            await _until(lambda: bool(server.got(MessageType.JOB_STARTED)))
            yield client, workflow, server, relay
            client.request_shutdown()
            async with asyncio.timeout(10):
                await running
        finally:
            running.cancel()
            relay.cut()
            front.close()


def _assert_delivered_once(
    client: WorkerClient, workflow: _Held, server: _Server
) -> None:
    completed = server.got(MessageType.JOB_COMPLETED)
    # One result, not one frame: a job that ends just as the worker is back can
    # have its report sent twice, as the same message, which the API ignores.
    assert len({message.message_id for message in completed}) == 1
    assert server.got(MessageType.JOB_FAILED) == []
    assert workflow.runs == 1
    assert client.unconfirmed_reports_count == 0
    assert client.active_jobs_count == 0


@pytest.mark.parametrize("finishes", ["while_disconnected", "after_reconnect"])
def test_a_job_survives_a_cut_connection(
    finishes: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        async with _interruptible(monkeypatch) as (client, workflow, server, relay):
            relay.cut()
            if finishes == "while_disconnected":
                workflow.release.set()
                await _until(lambda: client.unconfirmed_reports_count == 1)
                assert server.got(MessageType.JOB_COMPLETED) == []
                relay.down = False
            else:
                relay.down = False
                await _until(lambda: len(server.connections) == 2)
                await _until(lambda: bool(server.connections[1]))
                # The new registration keeps the lease of the job still running.
                [started] = server.got(MessageType.JOB_STARTED)
                assert server.connections[1][0].payload["active_execution_ids"] == [
                    started.payload["execution_id"]
                ]
                workflow.release.set()
            await _until(
                lambda: (
                    client.unconfirmed_reports_count == 0
                    and bool(server.got(MessageType.JOB_COMPLETED))
                )
            )
            _assert_delivered_once(client, workflow, server)

    asyncio.run(run())


def test_a_report_lost_in_a_silent_stall_is_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async with _interruptible(monkeypatch) as (client, workflow, server, relay):
            relay.stall()
            workflow.release.set()
            # The send succeeds, and the bytes go nowhere: nothing but the missing
            # acknowledgement says so.
            await _until(lambda: client.unconfirmed_reports_count == 1)
            await _until(lambda: relay.dropped > 0)
            await _until(lambda: bool(server.got(MessageType.JOB_COMPLETED)))
            await _until(lambda: client.unconfirmed_reports_count == 0)
            assert len(server.connections) == 2
            assert server.connections[1][-1].message_type is MessageType.JOB_COMPLETED
            _assert_delivered_once(client, workflow, server)

    asyncio.run(run())
