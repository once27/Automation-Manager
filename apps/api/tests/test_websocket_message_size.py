"""A real uvicorn refuses a worker message that is too large as it receives it.

No database or broker: only the worker's credential is stood in for. The server is
given no ``--ws-max-size``, as an operator may start it.
"""

from uuid import uuid4

import pytest
from browserfleet_api.main import app
from browserfleet_api.workers import router as worker_routes
from browserfleet_api.workers.protocol import MAX_MESSAGE_BYTES
from browserfleet_api.workers.service import WorkerPrincipal
from log_support import real_server
from uvicorn.config import WS_PROTOCOLS
from uvicorn.importer import import_from_string
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

# What the route answers a message it has read and cannot parse, and what the
# server answers one it will not read.
_READ_BY_THE_ROUTE = 1008
_TOO_BIG = 1009


@pytest.mark.parametrize("compression", [None, "deflate"])
@pytest.mark.parametrize(
    ("size", "close_code"),
    [
        (MAX_MESSAGE_BYTES, _READ_BY_THE_ROUTE),
        (MAX_MESSAGE_BYTES + 1, _TOO_BIG),
    ],
)
def test_a_message_over_the_limit_is_refused_by_the_server(
    monkeypatch: pytest.MonkeyPatch,
    size: int,
    close_code: int,
    compression: str | None,
) -> None:
    principal = WorkerPrincipal(uuid4(), uuid4(), uuid4())

    def authenticate(*_: object) -> WorkerPrincipal:
        return principal

    monkeypatch.setattr(worker_routes, "authenticate_worker", authenticate)
    # Set by the lifespan, which is off here, or by the route itself.
    for name in ("session_factory", "screenshot_checks"):
        monkeypatch.setattr(app.state, name, None, raising=False)

    with (
        real_server(app) as port,
        connect(
            f"ws://127.0.0.1:{port}/api/v1/workers/connect",
            additional_headers={"Authorization": "Worker stand-in"},
            compression=compression,
            proxy=None,
        ) as socket,
    ):
        socket.send("x" * size)
        with pytest.raises(ConnectionClosed) as closed:
            socket.recv(timeout=10)

    assert closed.value.rcvd is not None
    assert closed.value.rcvd.code == close_code


def test_every_server_backend_is_limited() -> None:
    """An upgrade that moves or adds one would otherwise drop the limit unnoticed."""
    backends = {
        path for name, path in WS_PROTOCOLS.items() if name not in ("auto", "none")
    }
    assert len(backends) >= 3
    for path in backends:
        assert isinstance(path, str)
        protocol = import_from_string(path)
        assert hasattr(protocol.__init__, "_browserfleet_message_limit"), path
