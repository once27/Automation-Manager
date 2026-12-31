"""``/ready`` asks the database; ``/health`` only says that the process answers."""

import asyncio
import os
import socket
import threading
import time
from collections.abc import Iterator

import pytest
from browserfleet_api.main import app
from browserfleet_api.readiness import Readiness
from fastapi.testclient import TestClient

SECRET = "zqpassword"


def _url(port: int) -> str:
    return f"postgresql+psycopg://zquser:{SECRET}@127.0.0.1:{port}/zqdatabase"


class SilentServer:
    """Accepts connections and never answers: a database that is stuck."""

    def __init__(self) -> None:
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self.listener.getsockname()[1]
        self.accepted: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            self.accepted.append(connection)

    def close(self) -> None:
        self.listener.close()
        for connection in self.accepted:
            connection.close()


@pytest.fixture
def silent() -> Iterator[SilentServer]:
    server = SilentServer()
    yield server
    server.close()


def _ask(monkeypatch: pytest.MonkeyPatch, url: str) -> tuple[int, str, float]:
    readiness = Readiness(url)
    monkeypatch.setattr(app.state, "readiness", readiness, raising=False)
    # Not entered: the lifespan needs a broker.
    client = TestClient(app)
    began = time.monotonic()
    answer = client.get("/ready")
    took = time.monotonic() - began
    assert client.get("/health").status_code == 200
    readiness.close()
    return answer.status_code, answer.text, took


def test_ready_with_a_database_that_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    url = os.environ.get("BROWSERFLEET_TEST_DATABASE_URL")
    if url is None:
        pytest.skip("BROWSERFLEET_TEST_DATABASE_URL is not set")

    status, body, _ = _ask(monkeypatch, url)

    assert (status, body) == (200, '{"status":"ok"}')


@pytest.mark.parametrize("database", ["refuses", "silent"])
def test_not_ready_without_the_database_and_says_nothing_of_it(
    database: str, silent: SilentServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    if database == "refuses":
        with socket.create_server(("127.0.0.1", 0)) as unused:
            port = unused.getsockname()[1]
    else:
        port = silent.port

    status, body, took = _ask(monkeypatch, _url(port))

    assert status == 503
    assert '"code":"NOT_READY"' in body
    for hidden in (SECRET, "zquser", "zqdatabase", "127.0.0.1", str(port)):
        assert hidden not in body
    assert took < 4.5  # inside the 5 s of the container's health check


def test_checks_that_wait_share_one_connection(silent: SilentServer) -> None:
    """Anyone may ask, without a limit, so asking must not use up connections."""
    readiness = Readiness(_url(silent.port))

    async def ask_often() -> list[bool]:
        return await asyncio.gather(*(readiness.check() for _ in range(20)))

    assert asyncio.run(ask_often()) == [False] * 20
    assert len(silent.accepted) == 1
    readiness.close()
