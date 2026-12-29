"""HTTP to the control plane: authentication, errors and safe retries."""

import ipaddress
import json
import random
import ssl
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import Enum, auto
from typing import Any, cast
from urllib.parse import urlsplit

import httpx2
from pydantic import BaseModel, ValidationError

from browserfleet import _clock
from browserfleet.errors import (
    APIError,
    AuthenticationError,
    BrowserFleetError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    PreconditionFailedError,
    ResponseError,
    ServerError,
    TransportError,
    UnprocessableError,
)

_BACKOFF_FIRST_SECONDS = 0.5
_BACKOFF_MAX_SECONDS = 8.0
_RETRY_AFTER_MAX_SECONDS = 30.0
_TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})
# A 503 that says the deployment lacks a feature will not change.
_PERMANENT_CODES = frozenset({"ARTIFACT_STORAGE_UNAVAILABLE", "SESSIONS_DISABLED"})
# The request cannot have reached the server.
_NEVER_SENT = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout)
_TRANSIENT_FAILURES = (
    httpx2.TimeoutException,
    httpx2.NetworkError,
    httpx2.RemoteProtocolError,
    httpx2.ProxyError,
)
_ERRORS: dict[int, type[APIError]] = {
    401: AuthenticationError,
    403: PermissionDeniedError,
    404: NotFoundError,
    409: ConflictError,
    412: PreconditionFailedError,
    422: UnprocessableError,
}


class Retry(Enum):
    """When a call may be sent a second time."""

    #: Reads, and writes the server deduplicates: after any transient failure.
    TRANSIENT = auto()
    #: Only when the server cannot have acted: not sent, or refused with 429.
    NOT_APPLIED = auto()
    #: Only when the request never left.
    NOT_SENT = auto()


def is_transient(error: BrowserFleetError) -> bool:
    """Whether asking again later may give another answer."""
    if isinstance(error, TransportError):
        return True
    return (
        isinstance(error, APIError)
        and error.status_code in _TRANSIENT_STATUSES
        and error.code not in _PERMANENT_CODES
    )


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_url(url: str, *, allow_insecure_http: bool, what: str) -> bool:
    """Refuse a URL that would send a secret in clear text over a network.

    Returns whether environment proxies may be used for it. The message never
    quotes the URL, which may carry a credential.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        raise ValueError(f"{what} is not a valid URL") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError(f"{what} must be an http:// or https:// URL with a host")
    if parts.username is not None or parts.password is not None or parts.fragment:
        raise ValueError(f"{what} must not contain a user, password or fragment")
    if parts.scheme == "https":
        return True
    if is_loopback(host):
        # A proxy would get the secret in clear text, and is not this machine.
        return False
    if not allow_insecure_http:
        raise ValueError(
            f"{what} uses http:// to a host that is not this machine, which sends "
            "secrets unencrypted. Use https://, or pass allow_insecure_http=True "
            "on a network you trust."
        )
    return True


def encode_body(body: dict[str, Any]) -> bytes:
    """Encode once, so a retry resends the same bytes. Refuses NaN."""
    return json.dumps(
        body, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def parse_body[Model: BaseModel](
    response: httpx2.Response, model: type[Model]
) -> Model:
    try:
        return model.model_validate_json(response.content)
    except ValidationError:
        pass  # not chained: it quotes the body, which may hold job data
    error = ResponseError(response.status_code, response.headers.get("X-Request-ID"))
    # The status said a write succeeded, whatever the body is.
    error.outcome_unknown = response.request.method != "GET"
    raise error


def _retry_after(response: httpx2.Response) -> float | None:
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return None
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
        return max((when - datetime.now(UTC)).total_seconds(), 0.0)
    except (TypeError, ValueError, OverflowError):
        return None


def _envelope(response: httpx2.Response) -> dict[str, Any] | None:
    try:
        body: Any = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    error: Any = cast(dict[str, Any], body).get("error")
    if not isinstance(error, dict):
        return None
    fields = cast(dict[str, Any], error)
    if not isinstance(fields.get("code"), str):
        return None
    return fields


def _api_error(response: httpx2.Response) -> APIError:
    status = response.status_code
    fields = _envelope(response)
    request_id = response.headers.get("X-Request-ID")
    code: str | None = None
    details: dict[str, Any] | None = None
    if fields is None:
        message = f"The server answered {status} without a BrowserFleet error body."
        if 300 <= status < 400:
            message += " Redirects are not followed; check base_url."
    else:
        code = str(fields["code"])
        message = str(fields.get("message"))
        request_id = fields.get("request_id") or request_id
        if isinstance(fields.get("details"), dict):
            details = fields["details"]
    kind = _ERRORS.get(status, ServerError if status >= 500 else APIError)
    return kind(
        status_code=status,
        code=code,
        message=message,
        request_id=request_id,
        details=details,
        retry_after=_retry_after(response),
    )


def _delay(attempt: int, retry_after: float | None) -> float:
    ceiling = min(_BACKOFF_FIRST_SECONDS * 2 ** min(attempt, 10), _BACKOFF_MAX_SECONDS)
    delay = random.uniform(ceiling / 2, ceiling)
    if retry_after is not None:
        delay = max(delay, min(retry_after, _RETRY_AFTER_MAX_SECONDS))
    return delay


class Transport:
    """One connection pool to one API, with one key."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout: float,
        max_retries: int,
        ssl_context: ssl.SSLContext | None,
        allow_insecure_http: bool,
        http_transport: httpx2.BaseTransport | None,
    ) -> None:
        # Visible ASCII only: anything else would make the HTTP library quote the
        # header, key included, in its own error.
        if not api_key or not all("!" <= character <= "~" for character in api_key):
            raise ValueError("api_key must be non-empty, without spaces or newlines")
        if urlsplit(base_url).query:
            raise ValueError("base_url must not contain a query")
        trust_env = check_url(
            base_url, allow_insecure_http=allow_insecure_http, what="base_url"
        )
        if not timeout > 0:
            raise ValueError("timeout must be a positive number of seconds")
        if max_retries < 0:
            raise ValueError("max_retries must be 0 or more")
        self.base_url = base_url
        self.timeout = timeout
        self.max_retries = max_retries
        self.ssl_context = ssl_context
        self.allow_insecure_http = allow_insecure_http
        self.http_transport = http_transport
        self._client = httpx2.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            verify=ssl_context or True,
            trust_env=trust_env,
            follow_redirects=False,
            transport=http_transport,
        )

    def close(self) -> None:
        self._client.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        retry: Retry = Retry.TRANSIENT,
        params: dict[str, str | int] | None = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> httpx2.Response:
        """Return a 2xx response or raise. ``path`` is relative to ``base_url``."""
        writes = method != "GET"
        retries = self.max_retries if max_retries is None else max_retries
        if content is not None:
            headers = {"Content-Type": "application/json", **(headers or {})}
        unclear = False  # whether an earlier attempt may have taken effect
        attempt = 0
        while True:
            error: BrowserFleetError
            retry_after: float | None = None
            try:
                response = self._client.request(
                    method,
                    path,
                    params=params or None,
                    content=content,
                    headers=headers,
                    timeout=self.timeout if timeout is None else timeout,
                )
            except httpx2.RequestError as failure:
                unsent = isinstance(failure, _NEVER_SENT)
                may_retry = isinstance(failure, _TRANSIENT_FAILURES) and (
                    retry is Retry.TRANSIENT or unsent
                )
                applied = not unsent
                # The text of some failures quotes the request, so only a failure
                # to connect, where nothing was sent, is quoted.
                reason = type(failure).__name__
                if isinstance(failure, (httpx2.ConnectError, httpx2.ConnectTimeout)):
                    reason += f": {failure}"
                error = TransportError(f"{method} {path}: no response ({reason})")
            else:
                if response.is_success:
                    return response
                error = _api_error(response)
                retry_after = error.retry_after
                status = error.status_code
                if retry is Retry.TRANSIENT:
                    may_retry = is_transient(error)
                else:
                    may_retry = retry is Retry.NOT_APPLIED and status == 429
                applied = status >= 500
            # Raised outside the handler above, so nothing from httpx2 is chained.
            if not may_retry or attempt >= retries:
                error.outcome_unknown = writes and (unclear or applied)
                raise error
            unclear = unclear or applied
            _clock.sleep(_delay(attempt, retry_after))
            attempt += 1
