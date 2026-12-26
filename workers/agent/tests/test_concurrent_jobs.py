"""Jobs run beside the receive loop, and outlive the connection that sent them."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from browserfleet_worker import client as client_module
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import (
    ConnectionRejectedError,
    WorkerClient,
    WorkerTransport,
)
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.environments import docker_linux
from browserfleet_worker.protocol import (
    MessageEnvelope,
    MessageType,
    ProtocolError,
    ServerControlPayload,
    decode_message,
    make_envelope,
)
from browserfleet_worker.workflows.registry import WorkflowRegistry
from server_replies import reply_to
from test_client import registered, server_message
from test_config import config_payload
from test_execution import FakeEnvironment, dispatch_payload_for

LIMIT_SECONDS = 5


class Socket:
    """A live connection that the test can watch, feed and break."""

    def __init__(self, *incoming: str) -> None:
        self.incoming: asyncio.Queue[str | Exception] = asyncio.Queue()
        for message in incoming:
            self.incoming.put_nowait(message)
        self.sent: list[str] = []
        self.closed = False
        self.failing: set[MessageType] = set()
        self.answers = True  # grants and acknowledgements, as the API sends them
        self.unanswered: set[MessageType] = set()  # requests the "server" ignores

    async def send(self, data: str) -> None:
        if decode_message(data).message_type in self.failing:
            raise ConnectionError("lost")
        self.sent.append(data)
        if (
            self.answers
            and decode_message(data).message_type not in self.unanswered
            and (answer := reply_to(data)) is not None
        ):
            self.incoming.put_nowait(answer)

    async def recv(self) -> str:
        item = await self.incoming.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True

    def drop(self) -> None:
        self.failing = set(MessageType)
        self.incoming.put_nowait(ConnectionError("lost"))

    def messages(self, *types: MessageType) -> list[MessageEnvelope]:
        decoded = [decode_message(item) for item in self.sent]
        return [m for m in decoded if not types or m.message_type in types]

    def types(self) -> list[MessageType]:
        return [message.message_type for message in self.messages()]


class Gated:
    """A workflow that runs until the test releases it."""

    def __init__(self) -> None:
        self.started = 0
        self.finished = 0
        self.cancelled = 0
        self.release = asyncio.Event()

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        self.started += 1
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        self.finished += 1
        return {"ok": True}


class Immediate(Gated):
    def __init__(self) -> None:
        super().__init__()
        self.release.set()


def config(max_concurrency: int = 2) -> WorkerConfig:
    payload = config_payload()
    payload["capabilities"] = {
        "browsers": ["chromium"],
        "execution_modes": ["headless"],
        "session_modes": ["ephemeral"],
        "max_concurrency": max_concurrency,
    }
    return WorkerConfig.model_validate(payload)


def dispatch(worker: WorkerConfig) -> str:
    return make_envelope(
        message_type=MessageType.JOB_DISPATCH,
        worker_id=worker.worker_id,
        payload=dispatch_payload_for(),
    ).model_dump_json()


def control(worker: WorkerConfig, message_type: MessageType) -> str:
    return server_message(worker.worker_id, message_type, ServerControlPayload())


class Connections:
    """Hands out sockets in order; the next connect waits until one is offered."""

    def __init__(self, *sockets: Socket) -> None:
        self._offered: asyncio.Queue[Socket | Exception] = asyncio.Queue()
        for socket in sockets:
            self.offer(socket)
        self.attempts = 0

    def offer(self, socket: Socket | Exception) -> None:
        self._offered.put_nowait(socket)

    async def __call__(self, _: WorkerConfig) -> WorkerTransport:
        self.attempts += 1
        item = await self._offered.get()
        if isinstance(item, Exception):
            raise item
        return item


async def _no_wait(delay: float) -> None:
    if delay >= 60:  # the heartbeat interval in these messages
        await asyncio.Event().wait()


def client_for(
    worker: WorkerConfig,
    connections: Connections,
    workflow: Gated,
    sleep: Callable[[float], Awaitable[None]] = _no_wait,
) -> WorkerClient:
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", workflow)
    return WorkerClient(
        worker,
        connector=connections,
        sleep=sleep,
        execution_manager=ExecutionManager(FakeEnvironment(), registry),
    )


async def until(condition: Callable[[], bool]) -> None:
    while not condition():
        await asyncio.sleep(0.01)


def drive(
    client: WorkerClient, steps: Callable[[asyncio.Task[None]], Awaitable[None]]
) -> None:
    """Run the client while ``steps`` plays the server; fail rather than hang."""

    async def main() -> None:
        running = asyncio.create_task(client.run())
        try:
            async with asyncio.timeout(LIMIT_SECONDS):
                await steps(running)
        finally:
            running.cancel()
            await asyncio.wait({running})

    asyncio.run(main())


async def stop(client: WorkerClient, running: asyncio.Task[None]) -> None:
    client.request_shutdown()
    await running


def test_server_messages_are_handled_while_a_job_runs() -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        socket.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        [heartbeat] = socket.messages(MessageType.WORKER_HEARTBEAT)
        assert heartbeat.payload["status"] == "BUSY"
        assert heartbeat.payload["free_concurrency"] == 1
        assert len(heartbeat.payload["active_lease_ids"]) == 1
        socket.incoming.put_nowait(control(worker, MessageType.WORKER_DRAIN))
        await until(lambda: MessageType.WORKER_DRAINING in socket.types())
        assert workflow.finished == 0
        workflow.release.set()
        await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        await stop(client, running)

    drive(client, steps)


def test_jobs_run_together_up_to_the_limit() -> None:
    worker = config(max_concurrency=2)
    socket = Socket(
        registered(worker.worker_id),
        dispatch(worker),
        dispatch(worker),
        dispatch(worker),
    )
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_REJECTED in socket.types())
        await until(lambda: workflow.started == 2)
        assert workflow.finished == 0
        assert client.active_jobs_count == 2
        [rejected] = socket.messages(MessageType.JOB_REJECTED)
        assert rejected.payload["reason"] == "worker max concurrency reached"
        workflow.release.set()
        await until(lambda: len(socket.messages(MessageType.JOB_COMPLETED)) == 2)
        await until(lambda: client.active_jobs_count == 0)
        await stop(client, running)

    drive(client, steps)


def test_the_worker_never_holds_more_leases_than_a_heartbeat_can_list() -> None:
    worker = config(max_concurrency=256)
    socket = Socket(
        registered(worker.worker_id), control(worker, MessageType.SERVER_PING)
    )
    client = client_for(worker, Connections(socket), Gated())

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        [heartbeat] = socket.messages(MessageType.WORKER_HEARTBEAT)
        assert heartbeat.payload["free_concurrency"] == 100
        await stop(client, running)

    drive(client, steps)


@pytest.mark.parametrize("first_still_running", [True, False])
def test_repeated_dispatch_id_executes_once(first_still_running: bool) -> None:
    worker = config()
    message = dispatch(worker)
    socket = Socket(registered(worker.worker_id), message)
    workflow = Gated() if first_still_running else Immediate()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        if first_still_running:
            await until(lambda: workflow.started == 1)
        else:
            await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        socket.incoming.put_nowait(message)
        socket.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        workflow.release.set()
        await until(lambda: client.active_jobs_count == 0)
        await stop(client, running)

    drive(client, steps)

    assert workflow.started == 1
    assert len(socket.messages(MessageType.JOB_ACCEPTED)) == 1
    # A rejection would requeue the job the first delivery is still running.
    assert socket.messages(MessageType.JOB_REJECTED) == []


@pytest.mark.parametrize("finishes", ["while disconnected", "after reconnecting"])
def test_result_is_delivered_after_reconnect(finishes: str) -> None:
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    second = Socket(registered(worker.worker_id))
    connections = Connections(first)
    workflow = Gated()
    client = client_for(worker, connections, workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        first.drop()
        await until(lambda: connections.attempts == 2)
        if finishes == "while disconnected":
            workflow.release.set()
            await until(lambda: client.active_jobs_count == 0)
            connections.offer(second)
        else:
            connections.offer(second)
            await until(lambda: MessageType.WORKER_REGISTER in second.types())
            second.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
            await until(lambda: MessageType.WORKER_HEARTBEAT in second.types())
            workflow.release.set()
        await until(lambda: MessageType.JOB_COMPLETED in second.types())
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    drive(client, steps)

    assert workflow.cancelled == 0
    [started] = first.messages(MessageType.JOB_STARTED)
    [completed] = second.messages(MessageType.JOB_COMPLETED)
    for key in ("job_id", "dispatch_id", "lease_id", "execution_id"):
        assert completed.payload[key] == started.payload[key]
    assert completed.payload["result"] == {"ok": True}
    assert first.messages(MessageType.JOB_COMPLETED) == []
    # The grant made the job RUNNING, so the result needs nothing sent ahead of it,
    # and neither job.accepted nor job.started is repeated.
    assert second.messages(MessageType.JOB_STARTED, MessageType.JOB_ACCEPTED) == []
    assert client.unconfirmed_reports_count == 0


def test_result_that_fails_to_send_reconnects_and_is_sent_again() -> None:
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    first.failing = {MessageType.JOB_COMPLETED}  # receiving still works
    second = Socket(registered(worker.worker_id))
    workflow = Immediate()
    client = client_for(worker, Connections(first, second), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_COMPLETED in second.types())
        await stop(client, running)

    drive(client, steps)

    assert first.closed is True
    assert workflow.started == 1


def test_send_that_fails_after_the_reconnect_moves_to_the_new_connection() -> None:
    """A send into a dead socket can raise only after the next one is up."""
    worker = config()
    fail_now = asyncio.Event()
    sending = asyncio.Event()

    class Stalls(Socket):
        async def send(self, data: str) -> None:
            if decode_message(data).message_type is MessageType.JOB_COMPLETED:
                sending.set()
                await fail_now.wait()
                raise ConnectionError("lost")
            await super().send(data)

    first = Stalls(registered(worker.worker_id), dispatch(worker))
    second = Socket(registered(worker.worker_id))
    client = client_for(worker, Connections(first, second), Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await sending.wait()
        first.incoming.put_nowait(ConnectionError("lost"))
        second.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: MessageType.WORKER_HEARTBEAT in second.types())
        fail_now.set()
        await until(lambda: MessageType.JOB_COMPLETED in second.types())
        await stop(client, running)

    drive(client, steps)


def test_shutdown_reports_every_running_job() -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker), dispatch(worker))
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 2)
        await stop(client, running)

    drive(client, steps)

    failed = socket.messages(MessageType.JOB_FAILED)
    assert [m.payload["error_code"] for m in failed] == ["WORKER_SHUTDOWN"] * 2
    assert len({m.payload["job_id"] for m in failed}) == 2
    assert socket.closed is True


@pytest.mark.parametrize("connection_drops", [False, True])
def test_server_shutdown_lets_running_jobs_finish(connection_drops: bool) -> None:
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    second = Socket(registered(worker.worker_id))
    workflow = Gated()
    client = client_for(worker, Connections(first, second), workflow)
    live = second if connection_drops else first

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        first.incoming.put_nowait(control(worker, MessageType.WORKER_SHUTDOWN))
        await until(lambda: MessageType.WORKER_DRAINING in first.types())
        if connection_drops:
            first.drop()
            await until(lambda: MessageType.WORKER_REGISTER in second.types())
        live.incoming.put_nowait(dispatch(worker))
        live.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: MessageType.WORKER_HEARTBEAT in live.types())
        [rejected] = live.messages(MessageType.JOB_REJECTED)
        assert rejected.payload["reason"] == "worker is shutting down"
        [heartbeat] = live.messages(MessageType.WORKER_HEARTBEAT)
        assert heartbeat.payload["status"] == "DRAINING"
        assert not running.done()
        workflow.release.set()
        await running

    drive(client, steps)

    assert workflow.started == 1
    assert workflow.cancelled == 0
    assert len(live.messages(MessageType.JOB_COMPLETED)) == 1


def test_server_shutdown_waits_to_deliver_a_held_result() -> None:
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    second = Socket(registered(worker.worker_id))
    connections = Connections(first)
    workflow = Gated()
    client = client_for(worker, connections, workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        first.incoming.put_nowait(control(worker, MessageType.WORKER_SHUTDOWN))
        await until(lambda: MessageType.WORKER_DRAINING in first.types())
        first.drop()
        await until(lambda: connections.attempts == 2)
        workflow.release.set()
        await until(lambda: client.active_jobs_count == 0)
        assert not running.done()
        # One failed attempt later, it is still trying.
        connections.offer(OSError("still down"))
        connections.offer(second)
        await running

    drive(client, steps)

    assert len(second.messages(MessageType.JOB_COMPLETED)) == 1


def test_job_the_api_was_not_told_about_is_not_run() -> None:
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    first.failing = {MessageType.JOB_ACCEPTED}
    second = Socket(registered(worker.worker_id))
    workflow = Immediate()
    client = client_for(worker, Connections(first, second), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.WORKER_REGISTER in second.types())
        await until(lambda: client.active_jobs_count == 0)
        await stop(client, running)

    drive(client, steps)

    assert workflow.started == 0
    assert second.types() == [MessageType.WORKER_REGISTER]


@pytest.mark.parametrize("interrupted", [False, True])
def test_rejected_connection_lets_the_job_end_before_the_worker_does(
    interrupted: bool,
) -> None:
    """A disabled worker is refused; its running job is not killed, as before."""
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    connections = Connections(first)
    workflow = Gated()
    client = client_for(worker, connections, workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        first.drop()
        connections.offer(ConnectionRejectedError("disabled"))
        await until(lambda: connections.attempts == 2)
        await asyncio.wait({running}, timeout=0.2)
        assert not running.done()
        if interrupted:
            client.request_shutdown()
        else:
            workflow.release.set()
        with pytest.raises(ConnectionRejectedError):
            await running

    drive(client, steps)

    assert (workflow.finished, workflow.cancelled) == (
        (0, 1) if interrupted else (1, 0)
    )


# A frame that is not an envelope, a well-formed message the server may not send
# twice, and what the real socket adapter raises for a binary frame.
INVALID_FRAMES: dict[str, Callable[[WorkerConfig], str | Exception]] = {
    "not an envelope": lambda _: '{"nonsense": 1}',
    "unexpected type": lambda worker: registered(worker.worker_id),
    "binary": lambda _: ProtocolError("received non-text WebSocket frame"),
}


def statuses(socket: Socket) -> list[str]:
    return [m.payload["status"] for m in socket.messages(MessageType.WORKER_HEARTBEAT)]


async def refuses_the_worker(running: asyncio.Task[None]) -> None:
    with pytest.raises(ConnectionRejectedError, match="protocol message was invalid"):
        await running


async def send_invalid(socket: Socket, running: asyncio.Task[None]) -> None:
    """Deliver a bad frame and check that the worker stays for its job."""
    socket.incoming.put_nowait('{"nonsense": 1}')
    await until(socket.incoming.empty)
    await asyncio.wait({running}, timeout=0.2)
    assert not running.done()
    assert socket.closed is False


@pytest.mark.parametrize("cause", ["invalid message", "server shutdown"])
def test_heartbeat_continues_while_jobs_wind_down(cause: str) -> None:
    """A quiet job must not let the API time the socket out."""
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    workflow = Gated()

    async def short_interval(_: float) -> None:
        await asyncio.sleep(0.01)

    client = client_for(worker, Connections(socket), workflow, short_interval)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        socket.incoming.put_nowait(
            '{"nonsense": 1}'
            if cause == "invalid message"
            else control(worker, MessageType.WORKER_SHUTDOWN)
        )
        await until(socket.incoming.empty)
        before = len(statuses(socket))
        await until(lambda: len(statuses(socket)) >= before + 3)
        workflow.release.set()
        if cause == "invalid message":
            await refuses_the_worker(running)
        else:
            await running

    drive(client, steps)

    assert len(socket.messages(MessageType.JOB_COMPLETED)) == 1


def test_new_modes_after_an_invalid_message_do_not_stop_the_heartbeat() -> None:
    """The worker is on its way out: it stays on this connection for its job."""
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    connections = Connections(socket)
    workflow = Gated()

    async def short_interval(_: float) -> None:
        await asyncio.sleep(0.01)

    client = client_for(worker, connections, workflow, short_interval)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        await send_invalid(socket, running)
        client.renew_registration([])
        await asyncio.sleep(0.8)  # longer than leaving takes
        before = len(statuses(socket))
        await until(lambda: len(statuses(socket)) >= before + 3)
        workflow.release.set()
        await refuses_the_worker(running)

    drive(client, steps)

    assert connections.attempts == 1
    assert len(socket.messages(MessageType.JOB_COMPLETED)) == 1


def test_new_modes_after_an_invalid_message_go_with_the_next_registration() -> None:
    """If the connection drops all the same, the job still has to be reported."""
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    second = Socket(registered(worker.worker_id))
    connections = Connections(first, second)
    workflow = Gated()
    client = client_for(worker, connections, workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        await send_invalid(first, running)
        client.renew_registration([])
        await asyncio.sleep(0.8)  # longer than leaving takes
        first.drop()
        await until(lambda: MessageType.WORKER_REGISTER in second.types())
        workflow.release.set()
        await refuses_the_worker(running)

    drive(client, steps)

    [registration] = second.messages(MessageType.WORKER_REGISTER)
    assert registration.payload["capabilities"]["execution_modes"] == []
    assert len(second.messages(MessageType.JOB_COMPLETED)) == 1


@pytest.mark.parametrize("kind", INVALID_FRAMES)
def test_invalid_message_lets_the_running_job_report_first(kind: str) -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        socket.incoming.put_nowait(INVALID_FRAMES[kind](worker))
        await until(socket.incoming.empty)
        await asyncio.wait({running}, timeout=0.2)
        assert not running.done()
        assert socket.closed is False
        # No new work, a second bad frame changes nothing, and the job stays.
        socket.incoming.put_nowait(dispatch(worker))
        socket.incoming.put_nowait('{"nonsense": 2}')
        socket.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        [heartbeat] = socket.messages(MessageType.WORKER_HEARTBEAT)
        assert heartbeat.payload["free_concurrency"] == 0
        workflow.release.set()
        await refuses_the_worker(running)

    drive(client, steps)

    assert workflow.started == 1
    assert workflow.cancelled == 0
    assert len(socket.messages(MessageType.JOB_ACCEPTED)) == 1
    [rejected] = socket.messages(MessageType.JOB_REJECTED)
    assert rejected.payload["reason"] == "worker is shutting down"
    assert len(socket.messages(MessageType.JOB_COMPLETED)) == 1
    assert socket.closed is True
    # The API keeps a drain until an operator enables the worker.
    assert statuses(socket) == ["BUSY"]
    assert MessageType.WORKER_DRAINING not in socket.types()


def test_dispatch_arriving_as_the_last_job_reports_is_handed_back() -> None:
    worker = config()

    class DispatchesOnReport(Socket):
        async def send(self, data: str) -> None:
            await super().send(data)
            if decode_message(data).message_type is MessageType.JOB_COMPLETED:
                # After the receive loop has seen that no job is left.
                asyncio.get_running_loop().call_later(
                    0.05, self.incoming.put_nowait, dispatch(worker)
                )

    socket = DispatchesOnReport(registered(worker.worker_id), dispatch(worker))
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        await send_invalid(socket, running)
        workflow.release.set()
        await refuses_the_worker(running)

    drive(client, steps)

    assert workflow.started == 1
    assert socket.types()[-2:] == [MessageType.JOB_COMPLETED, MessageType.JOB_REJECTED]


@pytest.mark.parametrize("finishes", ["while disconnected", "after reconnecting"])
def test_connection_lost_after_an_invalid_message_still_delivers(
    finishes: str,
) -> None:
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    second = Socket(registered(worker.worker_id))
    connections = Connections(first)
    workflow = Gated()
    client = client_for(worker, connections, workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        await send_invalid(first, running)
        first.drop()
        await until(lambda: connections.attempts == 2)
        if finishes == "while disconnected":
            workflow.release.set()
            await until(lambda: client.active_jobs_count == 0)
            connections.offer(second)
        else:
            connections.offer(second)
            await until(lambda: MessageType.WORKER_REGISTER in second.types())
            second.incoming.put_nowait(dispatch(worker))
            second.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
            await until(lambda: MessageType.WORKER_HEARTBEAT in second.types())
            assert MessageType.JOB_REJECTED in second.types()
            assert statuses(second) == ["BUSY"]
            workflow.release.set()
        await refuses_the_worker(running)

    drive(client, steps)

    assert workflow.started == 1
    assert len(second.messages(MessageType.JOB_COMPLETED)) == 1
    assert connections.attempts == 2


@pytest.mark.parametrize("connected", [True, False])
def test_shutdown_after_an_invalid_message(connected: bool) -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    connections = Connections(socket)
    workflow = Gated()
    client = client_for(worker, connections, workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        await send_invalid(socket, running)
        if not connected:
            socket.drop()
            await until(lambda: connections.attempts == 2)
        client.request_shutdown()
        await refuses_the_worker(running)

    drive(client, steps)

    assert workflow.cancelled == 1
    assert [
        m.payload["error_code"] for m in socket.messages(MessageType.JOB_FAILED)
    ] == (["WORKER_SHUTDOWN"] if connected else [])
    assert socket.closed is True


def test_invalid_message_does_not_abandon_a_report_that_failed_to_send() -> None:
    """The bad frame is read after the last job ended, its report still held."""
    worker = config()

    class Breaks(Socket):
        async def send(self, data: str) -> None:
            if decode_message(data).message_type is MessageType.JOB_COMPLETED:
                self.incoming.put_nowait('{"nonsense": 1}')
                raise ConnectionError("lost")
            await super().send(data)

    first = Breaks(registered(worker.worker_id), dispatch(worker))
    second = Socket(registered(worker.worker_id))
    client = client_for(worker, Connections(first, second), Immediate())

    async def steps(running: asyncio.Task[None]) -> None:
        await refuses_the_worker(running)

    drive(client, steps)

    assert len(second.messages(MessageType.JOB_COMPLETED)) == 1


def test_cancelling_the_client_cancels_its_jobs() -> None:
    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        running.cancel()
        await asyncio.wait({running})
        assert workflow.cancelled == 1

    drive(client, steps)


def test_two_launches_start_one_browser_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    started = 0

    class Driver:
        def __init__(self) -> None:
            self._playwright = asyncio.ensure_future(self._start())

        async def _start(self) -> object:
            nonlocal started
            started += 1
            await asyncio.sleep(0.05)
            return object()

    def playwright(driver: object) -> object:
        return driver

    monkeypatch.setattr(docker_linux, "PlaywrightClient", Driver)
    monkeypatch.setattr(docker_linux, "Playwright", playwright)

    async def main() -> None:
        environment = docker_linux.DockerLinuxEnvironment()
        await asyncio.gather(environment.start(), environment.start())

    asyncio.run(main())

    assert started == 1


def test_shutdown_notes_results_that_could_not_be_delivered(
    caplog: pytest.LogCaptureFixture,
) -> None:
    worker = config()
    first = Socket(registered(worker.worker_id), dispatch(worker))
    connections = Connections(first)
    workflow = Gated()
    client = client_for(worker, connections, workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        first.drop()
        await until(lambda: connections.attempts == 2)
        await stop(client, running)

    drive(client, steps)

    assert workflow.cancelled == 1
    assert "1 job report(s) were not confirmed by the server" in caplog.text
    assert client_module.__name__ in {record.name for record in caplog.records}
