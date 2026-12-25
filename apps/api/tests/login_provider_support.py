"""An OpenID provider for tests, on this machine. It lets anybody in as anybody.

It checks what a provider checks (client login, PKCE, redirect address, a code used
once) and can be told to misbehave: ``answers`` replaces the answer of one path, and
``claims`` and ``header`` change the next ID tokens.
"""

import base64
import hashlib
import json
import threading
import time
from collections import Counter
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from browserfleet_api.login.config import LoginSettings
from browserfleet_api.login.provider import Identity, LoginStart, ProviderClient
from joserfc import jws
from joserfc.jwk import ECKey, RSAKey

CLIENT_ID = "browserfleet"
# Characters that differ between the raw and the encoded form of a client login.
CLIENT_SECRET = "zqsecret%2B+/:client"
REDIRECT_URI = "http://127.0.0.1:3000/auth/callback"
SUBJECT = "zqsubject-1076915035"
EMAIL = "zqperson@example.com"
DISCOVERY = "/.well-known/openid-configuration"

Key = RSAKey | ECKey
Answer = Callable[[BaseHTTPRequestHandler], None]


@cache
def signing_key(name: str, kind: str = "RSA") -> Key:
    """Made once, because an RSA key takes a while."""
    if kind == "EC":
        return ECKey.generate_key("P-256", {"kid": name})
    return RSAKey.generate_key(2048, {"kid": name})


def public(key: Key, **changes: Any) -> dict[str, Any]:
    """The entry of a key in the provider's list; ``None`` leaves a member out."""
    entry: dict[str, Any] = {**key.as_dict(private=False), "use": "sig", **changes}
    return {name: value for name, value in entry.items() if value is not None}


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def forge(
    header: dict[str, Any], claims: dict[str, Any], sign: Callable[[bytes], bytes]
) -> str:
    """A token made by hand, for what no library would sign."""
    body = (
        f"{encode(json.dumps(header).encode())}.{encode(json.dumps(claims).encode())}"
    )
    return f"{body}.{encode(sign(body.encode()))}"


def send_json(
    request: BaseHTTPRequestHandler,
    document: object,
    status: int = 200,
    **headers: str,
) -> None:
    body = json.dumps(document).encode()
    request.send_response(status)
    for name, value in headers.items():
        request.send_header(name.replace("_", "-"), value)
    request.send_header("Content-Length", str(len(body)))
    request.end_headers()
    request.wfile.write(body)


class FakeProvider:
    def __init__(self) -> None:
        self.issuer = ""
        self.key: Key = signing_key("first")
        self.algorithm = "RS256"
        self.listed = [public(self.key)]
        self.discovery: dict[str, Any] = {}
        self.answers: dict[str, Answer] = {}
        self.calls: Counter[str] = Counter()
        self.claims: dict[str, Any] = {}  # a value of ``None`` removes the claim
        self.header: dict[str, Any] = {}
        self.token: Callable[[dict[str, Any], dict[str, Any]], str] = self.sign
        self.token_answer: dict[str, Any] = {}
        self.last_id_token = ""
        self._codes: dict[str, dict[str, str]] = {}
        self._numbers = count()

    def sign(self, header: dict[str, Any], claims: dict[str, Any]) -> str:
        return jws.serialize_compact(
            header, json.dumps(claims).encode(), self.key, [self.algorithm]
        )

    def rotate(self, name: str, *, keep: bool = False) -> None:
        self.key = signing_key(name)
        self.listed = [*(self.listed if keep else []), public(self.key)]

    def authorize(self, url: str) -> str:
        """What the browser and the person do; gives the code of the callback."""
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == (
            f"{self.issuer}/authorize"
        )
        query = {name: values[0] for name, values in parse_qs(parts.query).items()}
        assert query["response_type"] == "code"
        assert query["code_challenge_method"] == "S256"
        assert query["client_id"] == CLIENT_ID
        assert "openid" in query["scope"].split()
        code = f"zqcode-{next(self._numbers)}"
        self._codes[code] = query
        return code

    # ----------------------------------------------------------------- its answers

    def handle(self, request: BaseHTTPRequestHandler) -> None:
        path = urlsplit(request.path).path
        self.calls[path] += 1
        # Many would compress an answer unless told not to, and we refuse those.
        assert request.headers["Accept-Encoding"] == "identity"
        length = int(request.headers.get("Content-Length") or 0)
        body = request.rfile.read(length).decode()
        if path in self.answers:
            self.answers[path](request)
        elif path == DISCOVERY:
            send_json(request, self.document())
        elif path == "/jwks":
            send_json(request, {"keys": self.listed})
        elif path == "/token" and request.command == "POST":
            self._token(request, {n: v[0] for n, v in parse_qs(body).items()})
        else:
            send_json(request, {"error": "not_found"}, 404)

    def document(self) -> dict[str, Any]:
        found: dict[str, Any] = {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token",
            "jwks_uri": f"{self.issuer}/jwks",
            **self.discovery,
        }
        return {name: value for name, value in found.items() if value is not None}

    def _client_login(
        self, request: BaseHTTPRequestHandler, form: dict[str, str]
    ) -> tuple[str | None, str | None]:
        methods = self.discovery.get(
            "token_endpoint_auth_methods_supported", ["client_secret_basic"]
        )
        if "client_secret_basic" not in methods:
            assert request.headers["Authorization"] is None
            return form.get("client_id"), form.get("client_secret")
        assert "client_secret" not in form
        encoded = request.headers["Authorization"].removeprefix("Basic ")
        name, _, secret = base64.b64decode(encoded).decode().partition(":")
        return unquote(name), unquote(secret)

    def _token(self, request: BaseHTTPRequestHandler, form: dict[str, str]) -> None:
        if self._client_login(request, form) != (CLIENT_ID, CLIENT_SECRET):
            send_json(request, {"error": "invalid_client"}, 401)
            return
        asked = self._codes.pop(form.get("code", ""), None)
        verifier = form.get("code_verifier", "").encode()
        if (
            form.get("grant_type") != "authorization_code"
            or asked is None
            or form.get("redirect_uri") != asked["redirect_uri"]
            or encode(hashlib.sha256(verifier).digest()) != asked["code_challenge"]
        ):
            text = "zqdescription of the provider"
            send_json(
                request, {"error": "invalid_grant", "error_description": text}, 400
            )
            return
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "sub": SUBJECT,
            "aud": CLIENT_ID,
            "iat": now,
            "exp": now + 300,
            "nonce": asked["nonce"],
            "email": EMAIL,
            **self.claims,
        }
        header = {"alg": self.algorithm, "kid": self.key.kid, **self.header}
        self.last_id_token = self.token(
            {name: value for name, value in header.items() if value is not None},
            {name: value for name, value in claims.items() if value is not None},
        )
        answer = {
            "access_token": "zqaccess",
            "token_type": "Bearer",
            "id_token": self.last_id_token,
            **self.token_answer,
        }
        send_json(request, {n: v for n, v in answer.items() if v is not None})


@contextmanager
def fake_provider() -> Generator[FakeProvider]:
    provider = FakeProvider()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            provider.handle(self)

        do_POST = do_GET

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False  # a test may leave an answer unfinished
    provider.issuer = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, args=(0.02,))
    thread.start()
    try:
        yield provider
    finally:
        server.shutdown()
        thread.join(10)
        server.server_close()


def settings_for(issuer: str, **changes: Any) -> LoginSettings:
    values: dict[str, Any] = {
        "issuer": issuer,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "redirect_uri": REDIRECT_URI,
        **changes,
    }
    return LoginSettings(**values)


class Clock:
    """The client's clock for what it keeps. The time in tokens is the real one."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def log_in(
    client: ProviderClient, provider: FakeProvider, begun: LoginStart | None = None
) -> Identity:
    """A whole login, as the dashboard and the browser would do it."""
    begun = begun or client.start()
    code = provider.authorize(begun.url)
    return client.complete(
        code=code, nonce=begun.nonce, code_verifier=begun.code_verifier
    )
