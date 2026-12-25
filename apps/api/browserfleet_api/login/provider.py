"""The client for the OpenID provider: start a login, and check how it ended.

Call it from ordinary functions only, never from a coroutine: each call to the
provider runs an event loop of its own, because only that can end a call after a
fixed time, however slowly the answer drips in. The one exception is a DNS lookup that
hangs: it cannot be stopped, so the call ends when the system's resolver gives up.

The state, the nonce and the PKCE verifier are given to the caller and not kept. No
code, token, verifier, secret or text of the provider is put into a log line, an
exception or a ``repr``.
"""

import asyncio
import base64
import logging
import re
import secrets
import threading
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import quote

import httpx2
from authlib import oauth2  # pyright: ignore[reportMissingTypeStubs]
from authlib.integrations import (  # pyright: ignore[reportMissingTypeStubs]
    httpx_client,
)

from browserfleet_api.login.config import LoginSettings, url_problem
from browserfleet_api.login.errors import (
    LoginBusy,
    LoginError,
    LoginFailed,
    ProviderUnavailable,
)
from browserfleet_api.login.id_token import UnknownKey, read_object, verify_id_token
from browserfleet_api.request_body import is_storable

logger = logging.getLogger(__name__)

CALL_SECONDS = 5.0  # for one whole answer, from connecting to its last byte
MAX_ANSWER_BYTES = 256 * 1024
MAX_CALLS = 4  # logins that use the provider at a time, in each process
KEEP_SECONDS = 3600.0  # discovery document and keys
KEEP_FAILURE_SECONDS = 10.0
NEW_KEYS_SECONDS = 60.0  # at most one fetch for an unknown key in this time
MAX_CODE = 4096
_WELL_KNOWN = "/.well-known/openid-configuration"
_OURS = re.compile(r"[A-Za-z0-9_-]{43}")  # what secrets.token_urlsafe(32) makes
_MAX_SHOWN = 320
# RFC 6749, 5.2. Only these words of the provider are repeated.
_TOKEN_ERRORS = frozenset(
    {
        "invalid_request",
        "invalid_client",
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
    }
)
_oauth2: Any = oauth2  # Authlib ships no types
_httpx_client: Any = httpx_client


@dataclass(frozen=True, slots=True)
class LoginStart:
    """Where to send the browser, and what its session must keep until it is back."""

    url: str = field(repr=False)
    state: str = field(repr=False)
    nonce: str = field(repr=False)
    code_verifier: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class Identity:
    """A person, as the provider describes them. Only issuer and subject identify."""

    issuer: str
    subject: str = field(repr=False)
    groups: tuple[str, ...] = field(repr=False)
    groups_left_out: bool  # too many for the token, so the list says nothing
    email: str | None = field(repr=False)  # to show, never to decide
    name: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class Metadata:
    """What we use of the provider's discovery document."""

    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    auth_method: str
    names_itself: bool  # RFC 9207: the callback always holds ``iss``


@dataclass(frozen=True, slots=True)
class _Discovery:
    metadata: Metadata | None
    reason: str
    until: float


@dataclass(frozen=True, slots=True)
class _Keys:
    uri: str
    keys: list[dict[str, Any]] = field(repr=False)
    until: float


class _BadAnswer(Exception):
    """An answer we do not use. The text is one of our own words."""


class _CodeRefused(Exception):
    pass


class _Limited(httpx2.AsyncByteStream):
    def __init__(self, stream: httpx2.AsyncByteStream) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        size = 0
        async for part in self._stream:
            size += len(part)
            if size > MAX_ANSWER_BYTES:
                raise _BadAnswer("too_large")
            yield part

    async def aclose(self) -> None:
        await self._stream.aclose()


async def _guard(response: httpx2.Response) -> None:
    """Runs before the body is read."""
    if 300 <= response.status_code < 400:
        raise _BadAnswer("redirect")
    if response.headers.get("content-encoding", "identity").casefold() != "identity":
        raise _BadAnswer("compressed")  # not asked for, and it would hide its size
    response.stream = _Limited(cast(httpx2.AsyncByteStream, response.stream))


def _basic(
    client: Any, method: str, uri: str, headers: Any, body: Any
) -> tuple[str, Any, Any]:
    """Client login as RFC 6749, 2.3.1 has it: both parts are encoded first."""
    pair = f"{quote(client.client_id, safe='')}:{quote(client.client_secret, safe='')}"
    headers["Authorization"] = f"Basic {base64.b64encode(pair.encode()).decode()}"
    return uri, headers, body


def _check_token_answer(response: httpx2.Response) -> httpx2.Response:
    if response.status_code == 200:
        return response
    try:
        error = read_object(response.content).get("error")
    except ValueError:
        error = None
    if error == "invalid_grant":
        raise _CodeRefused
    if isinstance(error, str) and error in _TOKEN_ERRORS:
        raise _BadAnswer(error)
    raise _BadAnswer(f"status_{response.status_code}")


def read_metadata(document: dict[str, Any], issuer: str) -> Metadata:
    """Raises ``ProviderUnavailable`` for a document we cannot trust or use."""
    if document.get("issuer") != issuer:
        raise ProviderUnavailable("discovery_issuer")

    def address(name: str) -> str:
        url = document.get(name)
        # A provider elsewhere has no business sending us to this machine by http.
        if not isinstance(url, str) or url_problem(
            url, loopback_http=issuer.startswith("http://")
        ):
            raise ProviderUnavailable("discovery_address")
        return url

    methods = document.get("token_endpoint_auth_methods_supported")
    if methods is None:  # the default of OpenID Connect Discovery
        methods = ["client_secret_basic"]
    for method in ("client_secret_basic", "client_secret_post"):
        if isinstance(methods, list) and method in methods:
            return Metadata(
                authorization_endpoint=address("authorization_endpoint"),
                token_endpoint=address("token_endpoint"),
                jwks_uri=address("jwks_uri"),
                auth_method=method,
                names_itself=document.get(
                    "authorization_response_iss_parameter_supported"
                )
                is True,
            )
    raise ProviderUnavailable("discovery_client_login")


def _read_keys(document: dict[str, Any]) -> list[dict[str, Any]]:
    keys = document.get("keys")
    if not isinstance(keys, list):
        raise _BadAnswer("no_keys")
    entries = cast(list[Any], keys)
    return [cast(dict[str, Any], key) for key in entries if isinstance(key, dict)]


def _to_show(value: object) -> str | None:
    if isinstance(value, str) and 0 < len(value) <= _MAX_SHOWN and value.isprintable():
        return value
    return None


def _identity(claims: dict[str, Any], settings: LoginSettings) -> Identity:
    name = settings.groups_claim
    found: Any = claims.get(name)
    values = cast(list[Any], found) if isinstance(found, list) else [found]
    # Microsoft Entra names the claims it left out, or says only "hasgroups".
    elsewhere: Any = claims.get("_claim_names")
    left_out = name not in claims and (
        (isinstance(elsewhere, dict) and name in elsewhere)
        or (name == "groups" and claims.get("hasgroups") is True)
    )
    return Identity(
        issuer=settings.issuer,
        subject=claims["sub"],
        # Compared in the database later, which cannot take every string.
        groups=tuple(
            value
            for value in values
            if isinstance(value, str) and value and is_storable(value)
        ),
        groups_left_out=left_out,
        email=_to_show(claims.get("email")),
        name=_to_show(claims.get("name")),
    )


class ProviderClient:
    """One for each process. Safe to use from several threads."""

    def __init__(
        self,
        settings: LoginSettings,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._monotonic = monotonic
        self._slots = threading.BoundedSemaphore(MAX_CALLS)
        # Each is held while its document is fetched, so that one fetch serves all who
        # wait. Two, and kept keys are read without theirs: a slow fetch holds up only
        # the logins that need it. Who waits has a slot.
        self._fetching_metadata = threading.Lock()
        self._fetching_keys = threading.Lock()
        self._discovery: _Discovery | None = None
        self._keys: _Keys | None = None
        self._keys_tried_at: float | None = None

    # ------------------------------------------------------------------- the login

    def start(self) -> LoginStart:
        metadata = self._cached_metadata()
        if metadata is None:
            with self._slot():
                metadata = self._metadata()
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        client = _oauth2.OAuth2Client(
            session=None,
            client_id=self._settings.client_id,
            redirect_uri=self._settings.redirect_uri,
            scope=self._settings.scopes,
            code_challenge_method="S256",
        )
        url, _ = client.create_authorization_url(
            metadata.authorization_endpoint,
            state=state,
            nonce=nonce,
            code_verifier=verifier,
        )
        return LoginStart(url=url, state=state, nonce=nonce, code_verifier=verifier)

    def complete(
        self, *, code: str, nonce: str, code_verifier: str, issuer: str | None = None
    ) -> Identity:
        """Exchange the code and check the answer.

        ``issuer`` is the ``iss`` of the callback, if it had one (RFC 9207). The
        caller has compared the state with the browser's session.
        """
        try:
            with self._slot():
                return self._complete(code, nonce, code_verifier, issuer)
        except LoginFailed as error:
            logger.warning(
                "a login was refused: %s", error, extra={"error_code": error.reason}
            )
            raise

    def _complete(
        self, code: str, nonce: str, verifier: str, issuer: str | None
    ) -> Identity:
        # The library leaves an empty code or verifier out of its request.
        if (
            not 0 < len(code) <= MAX_CODE
            or not code.isascii()
            or not code.isprintable()
            or not _OURS.fullmatch(nonce)
            or not _OURS.fullmatch(verifier)
        ):
            raise LoginFailed("request_invalid")
        metadata = self._metadata()
        # Before the code is sent: it may belong to another provider.
        if issuer != self._settings.issuer and (
            issuer is not None or metadata.names_itself
        ):
            raise LoginFailed("callback_issuer")
        answer = self._exchange(metadata, code, verifier)
        id_token, access_token = answer.get("id_token"), answer.get("access_token")
        if not isinstance(id_token, str):
            raise LoginFailed("token_missing")
        claims = self._verify(
            metadata,
            id_token,
            nonce,
            access_token if isinstance(access_token, str) else None,
        )
        identity = _identity(claims, self._settings)
        if identity.groups_left_out:
            logger.warning(
                "the provider left the groups out of an ID token, usually because "
                "there are too many; rules on groups cannot match"
            )
        return identity

    def _verify(
        self, metadata: Metadata, id_token: str, nonce: str, access_token: str | None
    ) -> dict[str, Any]:
        def verify(keys: _Keys) -> dict[str, Any]:
            return verify_id_token(
                id_token,
                keys.keys,
                issuer=self._settings.issuer,
                client_id=self._settings.client_id,
                nonce=nonce,
                access_token=access_token,
            )

        keys = self._signing_keys(metadata.jwks_uri)
        try:
            return verify(keys)
        except UnknownKey:
            pass
        newer = self._signing_keys(metadata.jwks_uri, instead_of=keys)
        if newer is not keys:
            try:
                return verify(newer)
            except UnknownKey:
                pass
        raise LoginFailed("unknown_key")

    # ------------------------------------------------- what is kept between logins

    def _cached_metadata(self) -> Metadata | None:
        """Without waiting for a fetch that another thread may be in."""
        cached = self._discovery
        if cached is None or self._monotonic() >= cached.until:
            return None
        if cached.metadata is None:
            raise ProviderUnavailable(cached.reason)
        return cached.metadata

    def _metadata(self) -> Metadata:
        with self._fetching_metadata:
            cached = self._cached_metadata()  # another login may have fetched it
            if cached is not None:
                return cached
            issuer = self._settings.issuer
            metadata: Metadata | None = None
            reason = ""
            try:
                document = self._get(
                    issuer.rstrip("/") + _WELL_KNOWN, "discovery", dict[str, Any]
                )
                metadata = read_metadata(document, issuer)
            except ProviderUnavailable as error:
                reason = error.reason
            keep = KEEP_FAILURE_SECONDS if metadata is None else KEEP_SECONDS
            self._discovery = _Discovery(metadata, reason, self._monotonic() + keep)
        if metadata is not None:
            return metadata
        if reason != "discovery_failed":  # that one is logged already
            logger.warning(
                "the discovery document of the OpenID provider cannot be used: %s",
                reason,
                extra={"error_code": reason},
            )
        raise ProviderUnavailable(reason)

    def _cached_keys(self, uri: str) -> _Keys | None:
        """Without waiting for a fetch that another thread may be in."""
        cached = self._keys
        if cached is None or cached.uri != uri or self._monotonic() >= cached.until:
            return None
        return cached

    def _signing_keys(self, uri: str, instead_of: _Keys | None = None) -> _Keys:
        """The keys, fetched if there are none, or if ``instead_of`` lacked one.

        That second kind of fetch is limited, because an ID token causes it.
        """
        cached = self._cached_keys(uri)
        if cached is not None and cached is not instead_of:
            return cached
        with self._fetching_keys:
            cached = self._cached_keys(uri)  # another login may have fetched them
            now = self._monotonic()
            tried = self._keys_tried_at
            since = float("inf") if tried is None else now - tried
            if cached is not None:
                if cached is not instead_of or since < NEW_KEYS_SECONDS:
                    return cached
            elif since < KEEP_FAILURE_SECONDS:
                raise ProviderUnavailable("keys_failed")
            self._keys_tried_at = now
            found = _Keys(
                uri,
                self._get(uri, "keys", _read_keys),
                self._monotonic() + KEEP_SECONDS,
            )
            self._keys = found
            return found

    # ------------------------------------------------------------------- the calls

    @contextmanager
    def _slot(self) -> Generator[None]:
        if not self._slots.acquire(blocking=False):
            raise LoginBusy("busy")
        try:
            yield
        finally:
            self._slots.release()

    def _options(self) -> dict[str, Any]:
        """For every client: no redirects, and the limits of ``_guard``.

        A proxy and certificates from the environment count, as for traces, but no
        proxy sees what goes to this machine unencrypted.
        """
        return {
            "headers": {"Accept-Encoding": "identity"},
            "timeout": CALL_SECONDS,
            "follow_redirects": False,
            "event_hooks": {"response": [_guard]},
            "trust_env": not self._settings.plain_http,
            "transport": self._transport,
        }

    def _get[T](self, url: str, what: str, read: Callable[[dict[str, Any]], T]) -> T:
        async def get() -> T:
            async with httpx2.AsyncClient(**self._options()) as client:
                response = await client.get(url, headers={"Accept": "application/json"})
            if response.status_code != 200:
                raise _BadAnswer(f"status_{response.status_code}")
            return read(read_object(response.content))

        return self._call(get, what)

    def _exchange(self, metadata: Metadata, code: str, verifier: str) -> dict[str, Any]:
        async def post() -> dict[str, Any]:
            client = _httpx_client.AsyncOAuth2Client(
                client_id=self._settings.client_id,
                client_secret=self._settings.client_secret,
                token_endpoint_auth_method=metadata.auth_method,
                redirect_uri=self._settings.redirect_uri,
                **self._options(),
            )
            async with client:
                client.register_client_auth_method(("client_secret_basic", _basic))
                client.register_compliance_hook(
                    "access_token_response", _check_token_answer
                )
                return dict(
                    await client.fetch_token(
                        metadata.token_endpoint,
                        grant_type="authorization_code",
                        code=code,
                        code_verifier=verifier,
                    )
                )

        return self._call(post, "token_endpoint")

    def _call[T](self, work: Callable[[], Coroutine[Any, Any, T]], what: str) -> T:
        """Run one call to the provider, and turn every failure into one of ours."""

        async def in_time() -> T:
            async with asyncio.timeout(CALL_SECONDS):
                return await work()

        failure: LoginError = ProviderUnavailable(f"{what}_failed")
        detail = ""
        try:
            return asyncio.run(in_time())
        except _CodeRefused:
            failure = LoginFailed("code_refused")
        except _BadAnswer as error:
            detail = str(error)
        except Exception as error:  # noqa: BLE001  (its text may quote anything)
            detail = type(error).__name__
        if detail:
            logger.warning(
                "a call to the OpenID provider did not work: %s (%s)",
                failure,
                detail,
                extra={"error_code": failure.reason},
            )
        # Outside the handler, so that the exception does not hold the other one.
        raise failure
