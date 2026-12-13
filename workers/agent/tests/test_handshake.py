"""Handshake failures and backoff, against a real local server."""

import asyncio
from http import HTTPStatus

import pytest
from browserfleet_worker.client import (
    ConnectionRejectedError,
    WorkerClient,
    WorkerTransport,
    connect_websocket,
)
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import MessageType, ServerControlPayload
from browserfleet_worker.reconnect import ExponentialBackoff
from test_client import FakeTransport, registered, server_message
from test_config import config_payload
from websockets.asyncio.server import ServerConnection, serve
from websockets.http11 import Request, Response


def _run_against(first_failure: HTTPStatus | None) -> tuple[int, list[float]]:
    """Fail the first handshake, then register the worker and shut it down.

    ``None`` drops the first TCP connection in the middle of the handshake.
    """
    config = WorkerConfig.model_validate(config_payload())
    attempts = 0
    delays: list[float] = []

    def process_request(connection: ServerConnection, _: Request) -> Response | None:
        nonlocal attempts
        attempts += 1
        if attempts > 1:
            return None
        if first_failure is None:
            connection.transport.abort()
            return None
        return connection.respond(first_failure, "no\n")

    async def handler(connection: ServerConnection) -> None:
        await connection.recv()
        await connection.send(registered(config.worker_id))
        await connection.send(
            server_message(
                config.worker_id,
                MessageType.WORKER_SHUTDOWN,
                ServerControlPayload(reason="stop"),
            )
        )
        await connection.wait_closed()

    async def sleep(delay: float) -> None:
        if delay < 60:  # the heartbeat interval is 60 in these messages
            delays.append(delay)
        else:
            await asyncio.Event().wait()

    async def run() -> None:
        async with serve(
            handler, "127.0.0.1", 0, process_request=process_request
        ) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            local = config.model_copy(update={"endpoint": f"ws://127.0.0.1:{port}"})

            async def connector(_: WorkerConfig) -> WorkerTransport:
                return await connect_websocket(local)

            client = WorkerClient(
                config,
                connector=connector,
                sleep=sleep,
                backoff=ExponentialBackoff(jitter=lambda: 1.0),
            )
            await asyncio.wait_for(client.run(), timeout=10)

    asyncio.run(run())
    return attempts, delays


@pytest.mark.parametrize(
    "failure",
    [HTTPStatus.BAD_GATEWAY, HTTPStatus.SERVICE_UNAVAILABLE, None],
    ids=["502", "503", "dropped"],
)
def test_transient_handshake_failure_is_retried(failure: HTTPStatus | None) -> None:
    assert _run_against(failure) == (2, [1.0])


@pytest.mark.parametrize("failure", [HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN])
def test_rejected_credential_stops_the_worker_cleanly(failure: HTTPStatus) -> None:
    with pytest.raises(ConnectionRejectedError, match=str(failure.value)):
        _run_against(failure)


def test_backoff_restarts_after_each_successful_registration() -> None:
    config = WorkerConfig.model_validate(config_payload())
    transports = [
        FakeTransport([registered(config.worker_id), OSError("dropped")])
        for _ in range(3)
    ]
    delays: list[float] = []

    async def connector(_: WorkerConfig) -> WorkerTransport:
        return transports.pop(0)

    async def sleep(delay: float) -> None:
        if delay >= 60:
            await asyncio.Event().wait()
        delays.append(delay)
        if not transports:
            client.request_shutdown()

    client = WorkerClient(
        config,
        connector=connector,
        sleep=sleep,
        backoff=ExponentialBackoff(jitter=lambda: 1.0),
    )
    asyncio.run(client.run())

    assert delays == [1.0, 1.0, 1.0]
