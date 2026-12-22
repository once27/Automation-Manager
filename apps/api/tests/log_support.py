"""Helpers for the logging tests: the real handler, and its output read back."""

import asyncio
import json
import logging
import sys
import threading
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

import pytest
import uvicorn
from browserfleet_api import structured_logs
from browserfleet_api.structured_logs import (
    FORMAT_ENV,
    configure_logging,
    hide_connection_text,
)
from starlette.types import ASGIApp

SECRET = "zqsecret"
KEY = "bf_zqsecretAbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
CREDENTIAL = "bfw_zqsecretAbCdEfGhIjKlMnOpQrStUvWxYz012345678"
_NAMES = (None, "browserfleet_api", "uvicorn", "uvicorn.error", "uvicorn.access")


class Lines:
    """What the real handler wrote.

    ``logger`` is a logger of its own whose lines go nowhere else, except that pytest
    adds its handler while a test runs.
    """

    def __init__(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._capsys = capsys
        self._text = ""
        self.logger = logging.getLogger(f"browserfleet_api.test_{uuid4().hex}")
        self.logger.propagate = False
        ours = [
            handler
            for handler in logging.getLogger().handlers
            if type(handler).__module__ == structured_logs.__name__
        ]
        assert len(ours) == 1
        self._ours = ours
        self.logger.addHandler(ours[0])

    def without_pytest(self) -> None:
        """Its handler raises on a bad log call, which would hide what ours does."""
        self.logger.handlers[:] = self._ours

    @property
    def text(self) -> str:
        self._text += self._capsys.readouterr().err
        return self._text

    def all(self) -> list[dict[str, Any]]:
        assert self.text.isascii()
        return [json.loads(line) for line in self.text.splitlines()]

    def one(self) -> dict[str, Any]:
        [line] = self.all()
        return line


@pytest.fixture
def clean_logging() -> Iterator[None]:
    """Loggers as in a new process, put back afterwards.

    A uvicorn server that an earlier test started in this process leaves its
    ``log_level`` on ``uvicorn.error``, which would drop the lines a test expects.
    """
    loggers = [logging.getLogger(name) for name in _NAMES]
    before = [(x, list(x.handlers), x.level, x.propagate) for x in loggers]
    hooks = sys.excepthook, threading.excepthook
    for logger in loggers[1:]:  # the root's level is pytest's
        logger.setLevel(logging.NOTSET)
    yield
    for logger, handlers, level, propagate in before:
        logger.handlers[:] = handlers
        logger.setLevel(level)
        logger.propagate = propagate
    sys.excepthook, threading.excepthook = hooks
    hide_connection_text(False)


@pytest.fixture
def lines(
    clean_logging: None,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> Lines:
    monkeypatch.delenv(FORMAT_ENV, raising=False)
    configure_logging("api")
    return Lines(capsys)


@contextmanager
def real_server(app: ASGIApp) -> Generator[int]:
    """uvicorn on a port of its own, with the logging already set up.

    On a selector event loop, asyncio's default on Linux, whatever the platform: it
    keeps the context of whoever last resumed reading, which Windows' own does not.
    """
    server = uvicorn.Server(
        uvicorn.Config(app, port=0, lifespan="off", log_config=None)
    )

    def run() -> None:
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(server.serve())

    thread = threading.Thread(target=run)
    thread.start()
    try:
        ends = time.monotonic() + 20
        while not server.started:
            assert thread.is_alive() and time.monotonic() < ends, "no server"
            time.sleep(0.01)
        yield server.servers[0].sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(20)
    assert not thread.is_alive()
