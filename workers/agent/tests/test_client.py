from __future__ import annotations

import asyncio
import json
import logging
import ssl
from collections import deque
from pathlib import Path
from uuid import UUID

import pytest
from browserfleet_worker import main as main_module
from browserfleet_worker.client import (
    ConnectionRejectedError,
    WorkerClient,
    WorkerTransport,
)
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    MessageType,
    RegisteredPayload,
    ServerControlPayload,
    decode_message,
    encode_message,
    make_envelope,
)
from browserfleet_worker.reconnect import ExponentialBackoff
from server_replies import reply_to
from test_config import config_payload
from test_execution import dispatch_payload_for


class FakeTransport:
    def __init__(self, incoming: list[str | Exception]) -> None:
        self.incoming = deque(incoming)
        self.sent: list[str] = []
        self.closed = False

    async def send(self, data: str) -> None:
        self.sent.append(data)
        if (answer := reply_to(data)) is not None:
            self.incoming.append(answer)

    async def recv(self) -> str:
        if not self.incoming:  # a quiet socket, not a broken one
            # Bounded, so that a worker which never moves on fails the test.
            await asyncio.sleep(10)
            raise AssertionError("the worker is still reading an exhausted script")
        item = self.incoming.popleft()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True


def server_message(
    worker_id: UUID,
    message_type: MessageType,
    payload: RegisteredPayload | ServerControlPayload,
) -> str:
    return encode_message(
        make_envelope(message_type=message_type, worker_id=worker_id, payload=payload)
    )


def registered(worker_id: UUID) -> str:
    return server_message(
        worker_id,
        MessageType.WORKER_REGISTERED,
        RegisteredPayload(
            worker_id=worker_id,
            connection_id=UUID("00000000-0000-0000-0000-000000000001"),
            heartbeat_interval_seconds=60,
            lease_duration_seconds=240,
        ),
    )


def test_registers_then_drains_and_shuts_down() -> None:
    config = WorkerConfig.model_validate(config_payload())
    transport = FakeTransport(
        [
            registered(config.worker_id),
            server_message(
                config.worker_id,
                MessageType.WORKER_DRAIN,
                ServerControlPayload(reason="maintenance"),
            ),
            server_message(
                config.worker_id,
                MessageType.WORKER_SHUTDOWN,
                ServerControlPayload(reason="stop"),
            ),
        ]
    )

    async def connector(_: WorkerConfig) -> WorkerTransport:
        return transport

    client = WorkerClient(config, connector=connector)
    asyncio.run(client.run())
    sent_types = [decode_message(item).message_type for item in transport.sent]

    assert sent_types == [
        MessageType.WORKER_REGISTER,
        MessageType.WORKER_DRAINING,
        MessageType.WORKER_DRAINING,
    ]
    assert client.draining is True
    assert transport.closed is True


def test_ping_immediately_reports_heartbeat() -> None:
    config = WorkerConfig.model_validate(config_payload())
    transport = FakeTransport(
        [
            registered(config.worker_id),
            server_message(
                config.worker_id, MessageType.SERVER_PING, ServerControlPayload()
            ),
            server_message(
                config.worker_id, MessageType.WORKER_SHUTDOWN, ServerControlPayload()
            ),
        ]
    )

    async def connector(_: WorkerConfig) -> WorkerTransport:
        return transport

    asyncio.run(WorkerClient(config, connector=connector).run())
    sent_types = [decode_message(item).message_type for item in transport.sent]

    assert MessageType.WORKER_HEARTBEAT in sent_types


def test_connection_failure_reconnects_with_jittered_backoff() -> None:
    config = WorkerConfig.model_validate(config_payload())
    first = FakeTransport([OSError("network lost")])
    second = FakeTransport(
        [
            registered(config.worker_id),
            server_message(
                config.worker_id, MessageType.WORKER_SHUTDOWN, ServerControlPayload()
            ),
        ]
    )
    transports = deque([first, second])
    delays: list[float] = []

    async def connector(_: WorkerConfig) -> WorkerTransport:
        return transports.popleft()

    async def sleep(delay: float) -> None:
        if delay >= 60:  # the heartbeat interval in these messages
            await asyncio.Event().wait()
        delays.append(delay)

    client = WorkerClient(
        config,
        connector=connector,
        backoff=ExponentialBackoff(
            initial_seconds=2, maximum_seconds=2, jitter=lambda: 0.5
        ),
        sleep=sleep,
    )
    asyncio.run(client.run())

    assert delays == [1]
    assert first.closed is True
    assert second.closed is True


def test_an_untrusted_certificate_is_named_and_tried_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = WorkerConfig.model_validate(config_payload())
    second = FakeTransport(
        [
            registered(config.worker_id),
            server_message(
                config.worker_id, MessageType.WORKER_SHUTDOWN, ServerControlPayload()
            ),
        ]
    )
    answers: deque[WorkerTransport | Exception] = deque(
        [ssl.SSLCertVerificationError(1, "certificate verify failed"), second]
    )

    async def connector(_: WorkerConfig) -> WorkerTransport:
        answer = answers.popleft()
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def sleep(delay: float) -> None:
        if delay >= 60:  # the heartbeat interval in these messages
            await asyncio.Event().wait()

    with caplog.at_level(logging.WARNING):
        asyncio.run(WorkerClient(config, connector=connector, sleep=sleep).run())

    assert (
        "the certificate of the API, or of an https proxy, is not trusted"
        in caplog.text
    )
    assert second.closed is True


def test_drain_flag_is_taken_from_the_server_after_reconnecting() -> None:
    config = WorkerConfig.model_validate(config_payload())
    drained = FakeTransport(
        [
            registered(config.worker_id),
            server_message(
                config.worker_id, MessageType.WORKER_DRAIN, ServerControlPayload()
            ),
            OSError("closed after enable"),
        ]
    )
    enabled = FakeTransport(
        [
            registered(config.worker_id),
            server_message(
                config.worker_id, MessageType.SERVER_PING, ServerControlPayload()
            ),
            server_message(
                config.worker_id, MessageType.WORKER_SHUTDOWN, ServerControlPayload()
            ),
        ]
    )
    transports = deque([drained, enabled])

    async def connector(_: WorkerConfig) -> WorkerTransport:
        return transports.popleft()

    async def sleep(delay: float) -> None:
        if delay >= 60:  # the heartbeat interval in these messages
            await asyncio.Event().wait()

    asyncio.run(WorkerClient(config, connector=connector, sleep=sleep).run())
    heartbeat = decode_message(enabled.sent[1])

    assert heartbeat.message_type is MessageType.WORKER_HEARTBEAT
    assert heartbeat.payload["status"] == "ONLINE"


def _unconvertible_frames(worker_id: UUID) -> dict[str, list[str | Exception]]:
    """Server frames holding a timestamp that has no UTC equivalent."""
    timestamp = "0001-01-01T00:00:00+05:00"
    registration = json.loads(registered(worker_id))
    registration["timestamp"] = timestamp
    payload = dispatch_payload_for().model_dump(mode="json")
    payload["lease_expires_at"] = timestamp
    dispatch = encode_message(
        make_envelope(
            message_type=MessageType.JOB_DISPATCH,
            worker_id=worker_id,
            payload=payload,
        )
    )
    return {
        "registration": [json.dumps(registration)],
        "dispatch": [registered(worker_id), dispatch],
    }


@pytest.mark.parametrize("stage", ["registration", "dispatch"])
def test_unconvertible_server_timestamp_stops_the_worker_cleanly(
    stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = WorkerConfig.model_validate(config_payload())
    transport = FakeTransport(_unconvertible_frames(config.worker_id)[stage])

    async def connector(_: WorkerConfig) -> WorkerTransport:
        return transport

    client = WorkerClient(config, connector=connector)
    with pytest.raises(ConnectionRejectedError, match="protocol message was invalid"):
        asyncio.run(client.run())

    assert transport.closed is True
    assert client.active_jobs_count == 0
    # The bad dispatch is never accepted.
    assert [decode_message(item).message_type for item in transport.sent] == [
        MessageType.WORKER_REGISTER
    ]

    # The command line entry point reports it instead of ending in a traceback.
    transport = FakeTransport(_unconvertible_frames(config.worker_id)[stage])

    def load_config(_: Path) -> WorkerConfig:
        return config

    def build_client(_: WorkerConfig) -> WorkerClient:
        return WorkerClient(config, connector=connector)

    monkeypatch.setattr(main_module, "load_config", load_config)
    monkeypatch.setattr(main_module, "WorkerClient", build_client)
    assert main_module.main(["--config", "worker.json"]) == 1
