"""What the worker says about CPU and memory in a heartbeat."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

import psutil
import pytest
from browserfleet_worker import usage as usage_module
from browserfleet_worker.client import WorkerClient, WorkerTransport
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    MessageType,
    ServerControlPayload,
    decode_message,
)
from browserfleet_worker.usage import UsageReader
from test_client import FakeTransport, registered, server_message
from test_config import config_payload


class Host:
    """Stands in for psutil. The first CPU reading is 0.0, as psutil's is."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.cpu: list[Any] = [37.5]
        self.memory: Any = 62.0
        self.reads = 0
        monkeypatch.setattr(psutil, "cpu_percent", self._cpu_percent)
        monkeypatch.setattr(psutil, "virtual_memory", self._virtual_memory)
        monkeypatch.setattr(usage_module, "MIN_INTERVAL_SECONDS", 0)

    def _cpu_percent(self, interval: float | None = None) -> float:
        assert not interval, "this would block the event loop"
        self.reads += 1
        if self.reads == 1:
            return 0.0
        value = self.cpu.pop(0) if len(self.cpu) > 1 else self.cpu[0]
        if isinstance(value, Exception):
            raise value
        return value

    def _virtual_memory(self) -> SimpleNamespace:
        return SimpleNamespace(percent=self.memory)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Host:
    return Host(monkeypatch)


def _heartbeats(pings: int) -> list[dict[str, Any]]:
    """The payload of each heartbeat a worker sends when pinged this often."""
    config = WorkerConfig.model_validate(config_payload())
    ping = server_message(
        config.worker_id, MessageType.SERVER_PING, ServerControlPayload()
    )
    stop = server_message(
        config.worker_id, MessageType.WORKER_SHUTDOWN, ServerControlPayload()
    )
    transport = FakeTransport([registered(config.worker_id), *[ping] * pings, stop])

    async def connector(_: WorkerConfig) -> WorkerTransport:
        return transport

    asyncio.run(WorkerClient(config, connector=connector).run())
    messages = [decode_message(item) for item in transport.sent]
    return [
        message.payload
        for message in messages
        if message.message_type is MessageType.WORKER_HEARTBEAT
    ]


def test_heartbeat_reports_host_usage(host: Host) -> None:
    """The host's, not the container's: psutil does not know a container's limits."""
    [heartbeat] = _heartbeats(1)

    # Not the 0.0 that psutil gives first: the worker took that one at startup.
    assert heartbeat["resource_usage"] == {"cpu": 0.375, "memory": 0.62}


def test_a_failed_reading_does_not_stop_the_heartbeat(
    host: Host, caplog: pytest.LogCaptureFixture
) -> None:
    host.cpu = [OSError("no /proc"), OSError("no /proc"), 0.0, 25.0]

    with caplog.at_level(logging.WARNING):
        heartbeats = _heartbeats(4)

    # After a failure the next reading starts a new CPU interval, so it is not sent.
    assert [heartbeat["resource_usage"] for heartbeat in heartbeats] == [
        {},
        {},
        {},
        {"cpu": 0.25, "memory": 0.62},
    ]
    assert all(heartbeat["status"] == "ONLINE" for heartbeat in heartbeats)
    warnings = [r for r in caplog.records if "CPU and memory" in r.message]
    assert len(warnings) == 1


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, 150.0, None])
def test_an_impossible_reading_is_not_sent(host: Host, bad: Any) -> None:
    reader = UsageReader()
    reader.read()
    host.memory = bad

    assert reader.read() == {}


def test_readings_close_together_are_not_taken_again(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    """psutil's CPU figure means nothing over a very short interval."""
    reader = UsageReader()
    reader.read()
    first = reader.read()
    monkeypatch.setattr(usage_module, "MIN_INTERVAL_SECONDS", 60)
    host.cpu = [99.0]

    assert reader.read() == first == {"cpu": 0.375, "memory": 0.62}
    assert host.reads == 2


def test_psutil_gives_both_readings_here(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_module, "MIN_INTERVAL_SECONDS", 0)
    reader = UsageReader()
    assert reader.read() == {}

    reading = reader.read()

    assert set(reading) == {"cpu", "memory"}
    assert all(0 <= value <= 1 for value in reading.values())
    assert reading["memory"] > 0
