"""A failing proxy does not end the worker, and a refusing one stops it cleanly.

The client, its WebSocket library and the proxy sockets are real: ``websockets``
takes the proxy from the environment, as it takes the system's.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

import pytest
import websockets.asyncio.client
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import (
    ConnectionRejectedError,
    WorkerClient,
    WorkerTransport,
    connect_websocket,
)
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import MessageType
from browserfleet_worker.reconnect import ExponentialBackoff
from browserfleet_worker.workflows.registry import WorkflowRegistry
from test_config import config_payload
from test_network_interruption import (
    _Held,  # pyright: ignore[reportPrivateUsage]
    _Server,  # pyright: ignore[reportPrivateUsage]
    _until,  # pyright: ignore[reportPrivateUsage]
)
from test_shutdown import _Environment  # pyright: ignore[reportPrivateUsage]
from websockets.asyncio.server import serve
from websockets.exceptions import ProxyError

# A name that resolves nowhere: only the proxy can be what answers for it.
_HOST = "api.invalid"
_USER = "proxy-user-MARKER"
_PASSWORD = "proxy-password-MARKER"
_CREDENTIAL = "MARKER-CREDENTIAL-must-not-be-logged-0123456789"


def _status(code: int) -> bytes:
    return f"HTTP/1.1 {code} Nope\r\n\r\n".encode()


@pytest.fixture(autouse=True)
def _no_inherited_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)


class _Proxy:
    """Answers each CONNECT from ``answers`` in turn; the last one is repeated.

    ``None`` tunnels to ``server_port``, as a working proxy does.
    """

    def __init__(self, *answers: bytes | None, server_port: int = 0) -> None:
        self.answers: list[bytes | None] = list(answers)
        self.server_port = server_port
        self.connects = 0
        self.tunnels: list[asyncio.StreamWriter] = []

    async def accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        with suppress(OSError, asyncio.IncompleteReadError):
            request = await reader.readuntil(b"\r\n\r\n")
            assert request.startswith(f"CONNECT {_HOST}:".encode())
            answer = self.answers[min(self.connects, len(self.answers) - 1)]
            self.connects += 1
            if answer is not None:
                writer.write(answer)
                await writer.drain()
                writer.close()
                return
            up_reader, up = await asyncio.open_connection("127.0.0.1", self.server_port)
            self.tunnels += [writer, up]
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await asyncio.gather(_pump(reader, up), _pump(up_reader, writer))

    def cut(self) -> None:
        for writer in self.tunnels:
            writer.transport.abort()

    async def start(self) -> asyncio.Server:
        return await asyncio.start_server(self.accept, "127.0.0.1", 0)


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with suppress(OSError):
        while data := await reader.read(65_536):
            writer.write(data)
            await writer.drain()
    writer.close()


def _url(listening: asyncio.Server, credentials: str = "") -> str:
    return f"http://{credentials}127.0.0.1:{listening.sockets[0].getsockname()[1]}"


def _config(scheme: str = "wss") -> WorkerConfig:
    config = WorkerConfig.model_validate(config_payload())
    endpoint = f"{scheme}://{_HOST}/api/v1/workers/connect"
    return config.model_copy(update={"endpoint": endpoint})


def _client(delays: list[float], until: Callable[[], None] | None = None) -> WorkerClient:
    async def sleep(delay: float) -> None:
        delays.append(delay)
        if until is not None:
            until()

    return WorkerClient(_config(), sleep=sleep)


@pytest.mark.parametrize(
    "transient",
    [_status(500), _status(502), _status(503), _status(429), b"nonsense\r\n\r\n", b""],
    ids=["500", "502", "503", "429", "malformed", "closed"],
)
def test_a_passing_proxy_failure_is_retried(
    transient: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retried until the proxy refuses for good, which shows the retry happened."""

    async def run() -> None:
        proxy = _Proxy(transient, transient, _status(407))
        delays: list[float] = []
        async with await proxy.start() as listening:
            monkeypatch.setenv("HTTPS_PROXY", _url(listening))
            with pytest.raises(ConnectionRejectedError, match="proxy.*407"):
                async with asyncio.timeout(10):
                    await _client(delays).run()
        assert (proxy.connects, len(delays)) == (3, 2)

    asyncio.run(run())


@pytest.mark.parametrize("code", [301, 400, 401, 403, 407])
def test_a_proxy_that_refuses_stops_the_worker(
    code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        proxy = _Proxy(_status(code))
        delays: list[float] = []
        async with await proxy.start() as listening:
            monkeypatch.setenv("HTTPS_PROXY", _url(listening))
            with pytest.raises(ConnectionRejectedError, match=f"proxy.*{code}"):
                async with asyncio.timeout(10):
                    await _client(delays).run()
        assert (proxy.connects, delays) == (1, [])

    asyncio.run(run())


def test_any_other_proxy_error_is_retried() -> None:
    """The base class, not only the subclasses that the proxies above raise."""

    async def run() -> None:
        attempts = 0

        async def connector(_: WorkerConfig) -> WorkerTransport:
            nonlocal attempts
            attempts += 1
            if attempts == 3:
                client.request_shutdown()
            raise ProxyError("proxy failed")

        async def sleep(_: float) -> None:
            pass

        client = WorkerClient(_config(), connector=connector, sleep=sleep)
        async with asyncio.timeout(10):
            await client.run()
        assert attempts == 3

    asyncio.run(run())


def test_a_shutdown_ends_the_wait_between_proxy_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        async def sleep(_: float) -> None:
            client.request_shutdown()
            await asyncio.Event().wait()

        client = WorkerClient(_config(), sleep=sleep)
        async with await _Proxy(_status(502)).start() as listening:
            monkeypatch.setenv("HTTPS_PROXY", _url(listening))
            async with asyncio.timeout(10):
                await client.run()

    asyncio.run(run())


def test_a_job_survives_a_proxy_that_fails_while_reconnecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run() -> None:
        config = _config("ws")
        server = _Server(config)
        workflow = _Held()
        registry = WorkflowRegistry()
        registry.register("demo_extraction", "1.0.0", workflow)
        async with serve(server.handle, "127.0.0.1", 0) as upstream:
            proxy = _Proxy(None, server_port=next(iter(upstream.sockets)).getsockname()[1])
            client = WorkerClient(
                config,
                execution_manager=ExecutionManager(_Environment(), registry),
                backoff=ExponentialBackoff(initial_seconds=0.02, maximum_seconds=0.05),
            )
            async with await proxy.start() as listening:
                monkeypatch.setenv("HTTPS_PROXY", _url(listening))
                running = asyncio.create_task(client.run())
                try:
                    await _until(workflow.running.is_set)
                    await _until(lambda: bool(server.got(MessageType.JOB_STARTED)))
                    proxy.answers = [_status(502)]
                    before = proxy.connects
                    proxy.cut()
                    workflow.release.set()
                    await _until(lambda: proxy.connects >= before + 3)
                    assert not running.done()
                    proxy.answers = [None]
                    await _until(
                        lambda: (
                            client.unconfirmed_reports_count == 0
                            and bool(server.got(MessageType.JOB_COMPLETED))
                        )
                    )
                    client.request_shutdown()
                    async with asyncio.timeout(10):
                        await running
                finally:
                    running.cancel()
                    proxy.cut()
        completed = server.got(MessageType.JOB_COMPLETED)
        assert len({message.message_id for message in completed}) == 1
        assert server.got(MessageType.JOB_FAILED) == []
        assert workflow.runs == 1

    asyncio.run(run())


def _run_command(
    tmp_path: Path, proxy_url: str, variable: str = "HTTPS_PROXY"
) -> subprocess.CompletedProcess[str]:
    payload = config_payload()
    payload["endpoint"] = f"wss://{_HOST}/api/v1/workers/connect"
    payload["credential"] = _CREDENTIAL
    path = tmp_path / "worker.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.lower().endswith("_proxy")
    }
    environment[variable] = proxy_url
    environment["PYTHONPATH"] = str(Path(__file__).parents[1])
    return subprocess.run(
        [sys.executable, "-m", "browserfleet_worker", "--config", str(path),
         "--log-level", "DEBUG"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )  # fmt: skip


def _assert_stopped_without_secrets(
    result: subprocess.CompletedProcess[str], *secrets: str
) -> None:
    output = result.stdout + result.stderr
    assert result.returncode == 1
    stopped = json.loads(result.stderr.splitlines()[-1])
    assert (stopped["level"], stopped["logger"]) == ("ERROR", "browserfleet_worker.main")
    assert stopped["message"].startswith("worker stopped: ")
    for secret in (_CREDENTIAL, *secrets):
        assert secret not in output


def test_the_command_stops_on_407_and_logs_no_credential(tmp_path: Path) -> None:
    async def run() -> None:
        proxy = _Proxy(_status(502), _status(407))
        async with await proxy.start() as listening:
            url = _url(listening, f"{_USER}:{_PASSWORD}@")
            result = await asyncio.to_thread(_run_command, tmp_path, url)
        # A traceback may still appear: websockets logs one of its own when a proxy
        # closes right after answering. It must carry no credential either.
        _assert_stopped_without_secrets(result, _USER, _PASSWORD)
        assert "the proxy rejected the connection with HTTP 407" in result.stderr
        assert proxy.connects == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "setting",
    [
        f"ftp://{_USER}:{_PASSWORD}@proxy:1",
        f"http://{_USER}:{_PASSWORD}@proxy/path",
        f"http://{_USER}:{_PASSWORD}",  # no host: the password reads as the port
    ],
    ids=["scheme", "path", "no-host"],
)
def test_an_invalid_proxy_setting_stops_the_worker_without_quoting_it(
    setting: str, tmp_path: Path
) -> None:
    result = _run_command(tmp_path, setting)

    _assert_stopped_without_secrets(result, _USER, _PASSWORD)
    assert "proxy setting" in result.stderr
    assert "Traceback" not in result.stderr


_SOCKS_HOST = "socks-host-marker.invalid"
_SOCKS_REFUSAL = "cannot connect: SOCKS proxies are not supported"


@pytest.mark.parametrize(
    ("variable", "scheme"),
    [
        ("HTTPS_PROXY", "socks5"),
        ("HTTPS_PROXY", "socks5h"),
        ("HTTPS_PROXY", "socks4"),
        ("HTTPS_PROXY", "socks4a"),
        ("HTTPS_PROXY", "SOCKS5"),
        ("HTTPS_PROXY", "socks"),
        # websockets reads an http:// SOCKS_PROXY as socks5h://.
        ("SOCKS_PROXY", "http"),
    ],
)
def test_a_socks_proxy_stops_the_worker_without_quoting_it(
    variable: str, scheme: str, tmp_path: Path
) -> None:
    setting = f"{scheme}://{_USER}:{_PASSWORD}@{_SOCKS_HOST}:61080"

    result = _run_command(tmp_path, setting, variable)

    _assert_stopped_without_secrets(result, _USER, _PASSWORD, _SOCKS_HOST, "61080")
    assert _SOCKS_REFUSAL in result.stderr
    assert "Traceback" not in result.stderr


def test_a_socks_system_proxy_is_refused_as_socks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What ``urllib`` makes of the Windows system setting ``socks=host:port``."""
    system = {
        "socks": f"socks://{_SOCKS_HOST}:61080",
        "http": f"socks4://{_SOCKS_HOST}:61080",
        "https": f"socks4://{_SOCKS_HOST}:61080",
    }

    def getproxies() -> dict[str, str]:
        return system

    def proxy_bypass(host: str) -> bool:
        return False

    monkeypatch.setattr(urllib.request, "getproxies", getproxies)
    monkeypatch.setattr(urllib.request, "proxy_bypass", proxy_bypass)

    async def run() -> None:
        async with asyncio.timeout(10):
            await WorkerClient(_config()).run()

    with pytest.raises(ConnectionRejectedError, match=_SOCKS_REFUSAL) as raised:
        asyncio.run(run())
    assert _SOCKS_HOST not in str(raised.value)


def test_a_socks_proxy_that_is_bypassed_is_not_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Connected(Exception):
        pass

    async def connect(*_: object, **__: object) -> None:
        raise _Connected

    monkeypatch.setattr(websockets.asyncio.client, "connect", connect)
    monkeypatch.setenv("HTTPS_PROXY", f"socks5://{_SOCKS_HOST}:61080")
    monkeypatch.setenv("NO_PROXY", _HOST)

    with pytest.raises(_Connected):
        asyncio.run(connect_websocket(_config()))


def test_a_certificate_failure_is_retried_not_blamed_on_the_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``SSLCertVerificationError`` is a ``ValueError`` as well as an ``OSError``."""
    attempts = 0

    async def connect(*_: object, **__: object) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 3:
            client.request_shutdown()
        raise ssl.SSLCertVerificationError("certificate has expired")

    async def sleep(_: float) -> None:
        pass

    monkeypatch.setattr(websockets.asyncio.client, "connect", connect)
    client = WorkerClient(_config(), sleep=sleep)

    async def run() -> None:
        async with asyncio.timeout(10):
            await client.run()

    asyncio.run(run())
    assert attempts == 3
