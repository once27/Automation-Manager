"""The shipped WebSocket connector against a real local socket."""

import asyncio
from uuid import uuid4

from browserfleet_worker import __version__
from browserfleet_worker.client import WorkerClient, WorkerTransport, connect_websocket
from browserfleet_worker.config import WorkerCapabilities, WorkerConfig, WorkerResources
from browserfleet_worker.protocol import (
    MessageType,
    ServerControlPayload,
    decode_message,
)
from pydantic import SecretStr
from test_client import FakeTransport, registered, server_message
from test_config import config_payload
from websockets.asyncio.server import ServerConnection, serve

CREDENTIAL = "bfw_test_connector_credential_0001"


def test_connector_authenticates_with_the_worker_scheme() -> None:
    received: list[str | None] = []

    async def handler(connection: ServerConnection) -> None:
        assert connection.request is not None
        received.append(connection.request.headers.get("Authorization"))

    async def run() -> None:
        async with serve(handler, "127.0.0.1", 0) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            config = WorkerConfig(
                endpoint="wss://fleet.local/api/v1/workers/connect",
                credential=SecretStr(CREDENTIAL),
                worker_id=uuid4(),
                worker_name="test-worker",
                platform="linux",
                environment="docker",
                worker_version="0.1.0",
                capabilities=WorkerCapabilities(
                    browsers=["chromium"],
                    execution_modes=["headless"],
                    session_modes=["ephemeral"],
                    max_concurrency=1,
                ),
                resources=WorkerResources(cpu_cores=1, memory_mb=512),
                # The config insists on wss; a copy skips that for a loopback test.
            ).model_copy(update={"endpoint": f"ws://127.0.0.1:{port}"})
            transport = await connect_websocket(config)
            await transport.close()

    asyncio.run(run())

    assert received == [f"Worker {CREDENTIAL}"]


def test_registration_reports_the_code_version_not_the_typed_one() -> None:
    typed = {**config_payload(), "worker_version": "typed-by-an-operator"}
    config = WorkerConfig.model_validate(typed)
    transport = FakeTransport(
        [
            registered(config.worker_id),
            server_message(
                config.worker_id, MessageType.WORKER_SHUTDOWN, ServerControlPayload()
            ),
        ]
    )

    async def connector(_: WorkerConfig) -> WorkerTransport:
        return transport

    asyncio.run(WorkerClient(config, connector=connector).run())

    registration = decode_message(transport.sent[0])
    assert registration.message_type is MessageType.WORKER_REGISTER
    assert registration.payload["worker_version"] == __version__
