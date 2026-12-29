"""Make uvicorn refuse a WebSocket message that is too large while it is receiving it.

The protocol's own check runs on a message that has already arrived, and uvicorn
accepts 16 MiB unless it is told otherwise. An ASGI application is not handed the
server's settings, and ``--ws-max-size`` is easy to leave out, so the limit is set on
them when a connection is made. That covers every way of starting uvicorn.
"""

from collections.abc import Callable
from functools import wraps
from importlib import import_module
from typing import Any

from browserfleet_api.workers.protocol import MAX_MESSAGE_BYTES

# Every implementation ``--ws`` can name. ``auto``, the default, is one of them.
_PROTOCOLS = (
    ("uvicorn.protocols.websockets.websockets_impl", "WebSocketProtocol"),
    ("uvicorn.protocols.websockets.websockets_sansio_impl", "WebSocketsSansIOProtocol"),
    ("uvicorn.protocols.websockets.wsproto_impl", "WSProtocol"),
)
_MARK = "_browserfleet_message_limit"


def limit_websocket_messages() -> None:
    """Limit every uvicorn WebSocket connection made from now on. Safe to repeat.

    A smaller ``--ws-max-size`` is kept.
    """
    for module_name, class_name in _PROTOCOLS:
        try:
            module = import_module(module_name)
        except ImportError:  # its library is not installed, so it cannot be used
            continue
        protocol: Any = getattr(module, class_name)
        if not getattr(protocol.__init__, _MARK, False):
            protocol.__init__ = _limited(protocol.__init__)


def _limited(initialise: Callable[..., None]) -> Callable[..., None]:
    @wraps(initialise)
    def with_limit(self: Any, config: Any, *args: Any, **kwargs: Any) -> None:
        config.ws_max_size = min(config.ws_max_size, MAX_MESSAGE_BYTES)
        initialise(self, config, *args, **kwargs)

    setattr(with_limit, _MARK, True)
    return with_limit
