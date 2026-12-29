"""The client object."""

import ssl
from types import TracebackType
from typing import Self

import httpx2

from browserfleet.artifacts import Artifacts
from browserfleet.jobs import Jobs
from browserfleet.sessions import Sessions
from browserfleet.transport import Transport
from browserfleet.workflows import Workflows


class BrowserFleet:
    """A client for one BrowserFleet deployment, with one API key.

    ``base_url`` is the address of your control plane. ``https`` is required
    except to this machine; ``allow_insecure_http`` lifts that on a network you
    trust. For a private certificate authority pass ``ssl_context``. Proxy and
    ``SSL_CERT_FILE`` variables are honoured, except for ``http`` to this machine.
    ``timeout`` bounds each network operation, not a whole call.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout: float = 30.0,
        max_retries: int = 2,
        ssl_context: ssl.SSLContext | None = None,
        allow_insecure_http: bool = False,
        _transport: httpx2.BaseTransport | None = None,  # for the SDK's own tests
    ) -> None:
        self._transport = Transport(
            base_url=base_url,
            api_key=api_key,
            timeout=timeout,
            max_retries=max_retries,
            ssl_context=ssl_context,
            allow_insecure_http=allow_insecure_http,
            http_transport=_transport,
        )
        self.jobs = Jobs(self._transport)
        self.artifacts = Artifacts(self._transport)
        self.workflows = Workflows(self._transport)
        self.sessions = Sessions(self._transport)

    def close(self) -> None:
        self._transport.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"BrowserFleet(base_url={self._transport.base_url!r})"
