"""An OpenID provider for development, on this machine. IT LETS ANYBODY IN AS ANYBODY.

It shows a page with made-up people instead of a login, so that the login of the API
and the dashboard can be tried without a real provider:

    uv run --all-packages python scripts/login_dev_provider.py \
        --dashboard-url http://localhost:3000 --secret-file <a new file>

It must not become a provider for anything else. It listens on 127.0.0.1 only, sends
people back only to a dashboard on this machine, and makes a new client secret and a
new signing key at every start. It prints no secret, code, token or full address.
Stop it with Ctrl+C, which also deletes the secret file.
"""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote_plus, urlencode, urlsplit

from joserfc import jws
from joserfc.jwk import RSAKey

ADDRESS = "127.0.0.1"  # not an option, on purpose
DEFAULT_PORT = 9400
CLIENT_ID = "browserfleet-dev"
CODE_SECONDS = 60.0
CHOICE_SECONDS = 600.0  # how long the page with the people can stay open
TOKEN_SECONDS = 300
MAX_BODY = 16 * 1024
MAX_WAITING = 100
_KEY_ID = "dev"
_DASHBOARD = re.compile(
    r"http://(?:localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?/?"
)
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")  # a SHA-256 in base64url
_WARNING = "Development only. This provider lets anybody in as anybody."

Clock = Callable[[], float]


class CannotStart(Exception):
    """The text is for the terminal, and holds none of the values it is about."""


@dataclass(frozen=True, slots=True)
class Person:
    subject: str
    name: str
    email: str
    groups: tuple[str, ...]


PEOPLE = {
    person.subject: person
    for person in (
        Person("dev-vera", "Vera Viewer", "vera@example.com", ("dev-viewers",)),
        Person("dev-otto", "Otto Operator", "otto@example.com", ("dev-operators",)),
        Person("dev-ada", "Ada Admin", "ada@example.com", ("dev-admins", "dev-globex")),
        Person("dev-nils", "Nils Nobody", "nils@example.com", ()),
    )
}


@dataclass(frozen=True, slots=True)
class Login:
    """A login the dashboard asked for. Its client and address are checked already."""

    state: str
    nonce: str
    challenge: str


class Once[T]:
    """Keeps a value under a random name, for a short time and for one use."""

    def __init__(self, seconds: float, clock: Clock) -> None:
        self._seconds = seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._kept: dict[str, tuple[float, T]] = {}

    def put(self, value: T) -> str:
        name = secrets.token_urlsafe(32)
        with self._lock:
            while len(self._kept) >= MAX_WAITING:
                del self._kept[next(iter(self._kept))]  # the oldest
            self._kept[name] = (self._clock() + self._seconds, value)
        return name

    def take(self, name: str) -> T | None:
        with self._lock:
            until, value = self._kept.pop(name, (0.0, None))
        return value if self._clock() < until else None


def callback_address(dashboard_url: str) -> str:
    """Where people are sent back to; only ever on this machine."""
    found = _DASHBOARD.fullmatch(dashboard_url)
    if found is None or not 0 < int(found[1] or 80) < 65536:
        raise CannotStart(
            "--dashboard-url must be http:// to localhost, 127.0.0.1 or [::1], "
            "without a path. This provider lets anybody in as anybody, so it serves "
            "only a dashboard on this machine."
        )
    return f"{dashboard_url.rstrip('/')}/auth/callback"


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _same(given: str, wanted: str) -> bool:
    return secrets.compare_digest(given.encode(), wanted.encode())


def _fields(text: str) -> dict[str, str] | None:
    """The fields of a query or a form; ``None`` if one is there twice."""
    try:
        found = parse_qs(text, max_num_fields=50)
    except ValueError:
        return None
    if any(len(values) != 1 for values in found.values()):
        return None
    return {name: values[0] for name, values in found.items()}


class Provider:
    def __init__(self, callback: str, clock: Clock) -> None:
        self.host = ""  # set once the port is known
        self.callback = callback
        self.client_secret = secrets.token_urlsafe(32)
        self._key = RSAKey.generate_key(2048, {"kid": _KEY_ID})
        self._choices = Once[Login](CHOICE_SECONDS, clock)
        self._codes = Once[tuple[Login, Person]](CODE_SECONDS, clock)

    @property
    def issuer(self) -> str:
        return f"http://{self.host}"

    def discovery(self) -> dict[str, Any]:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/authorize",
            "token_endpoint": f"{self.issuer}/token",
            "jwks_uri": f"{self.issuer}/jwks",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
            "token_endpoint_auth_methods_supported": ["client_secret_basic"],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": ["openid", "profile", "email"],
            "authorization_response_iss_parameter_supported": True,
        }

    def keys(self) -> dict[str, Any]:
        public = self._key.as_dict(private=False)
        return {"keys": [{**public, "use": "sig", "alg": "RS256"}]}

    def begin(self, query: dict[str, str] | None) -> tuple[str, str]:
        """The name of the login for the page, or what is wrong with the request.

        Every problem ends on a page here, never on a redirect. The texts repeat
        nothing from the request.
        """
        if query is None:
            return "", "A parameter is there twice, or there are too many."
        if query.get("client_id") != CLIENT_ID:
            return "", f"The client ID is not {CLIENT_ID}."
        if query.get("redirect_uri") != self.callback:
            return "", (
                "The address to go back to does not belong to the dashboard that this "
                "provider was started for (--dashboard-url)."
            )
        if query.get("response_type") != "code":
            return "", "Only response_type=code works here."
        if "openid" not in query.get("scope", "").split():
            return "", "The scope openid is missing."
        challenge = query.get("code_challenge", "")
        if query.get("code_challenge_method") != "S256" or not _CHALLENGE.fullmatch(
            challenge
        ):
            return "", "PKCE with S256 is missing."
        state, nonce = query.get("state"), query.get("nonce")
        if not state or not nonce:
            return "", "The state or the nonce is missing."
        return self._choices.put(Login(state, nonce, challenge)), ""

    def choose(self, form: dict[str, str]) -> str | None:
        """Where the browser goes after the choice, or ``None``."""
        choice = form.get("person", "")
        person = PEOPLE.get(choice)
        if person is None and choice != "stop":
            return None
        login = self._choices.take(form.get("login", ""))
        if login is None:
            return None
        if person is None:
            answer = {"error": "access_denied"}
        else:
            answer = {"code": self._codes.put((login, person))}
        fields = {**answer, "state": login.state, "iss": self.issuer}
        return f"{self.callback}?{urlencode(fields)}"

    def _is_client(self, authorization: str) -> bool:
        kind, _, encoded = authorization.partition(" ")
        try:
            pair = base64.b64decode(encoded, validate=True).decode("ascii")
        except ValueError:
            return False
        client_id, _, secret = pair.partition(":")
        right_id = _same(unquote_plus(client_id), CLIENT_ID)
        right_secret = _same(unquote_plus(secret), self.client_secret)
        return kind.casefold() == "basic" and right_id and right_secret

    def token(
        self, authorization: str, form: dict[str, str] | None
    ) -> tuple[int, dict[str, Any]]:
        if not self._is_client(authorization):
            return 401, {"error": "invalid_client"}
        if form is None:
            return 400, {"error": "invalid_request"}
        if form.get("grant_type") != "authorization_code":
            return 400, {"error": "unsupported_grant_type"}
        # Used up by the first try, also by a wrong one.
        asked = self._codes.take(form.get("code", ""))
        verifier = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        if (
            asked is None
            or form.get("redirect_uri") != self.callback
            or not _same(_encode(verifier), asked[0].challenge)
        ):
            return 400, {"error": "invalid_grant"}
        login, person = asked
        access_token = secrets.token_urlsafe(32)  # nothing here accepts it
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "sub": person.subject,
            "aud": CLIENT_ID,
            "iat": now,
            "exp": now + TOKEN_SECONDS,
            "nonce": login.nonce,
            "at_hash": _encode(hashlib.sha256(access_token.encode()).digest()[:16]),
            "name": person.name,
            "email": person.email,
            "groups": list(person.groups),
        }
        id_token = jws.serialize_compact(
            {"alg": "RS256", "kid": _KEY_ID},
            json.dumps(claims).encode(),
            self._key,
            ["RS256"],
        )
        return 200, {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": TOKEN_SECONDS,
            "id_token": id_token,
        }


# ------------------------------------------------------------------------ the pages

_STYLE = """
body { font: 16px/1.5 system-ui, sans-serif; max-width: 34rem; margin: 3rem auto;
  padding: 0 1rem; color: #1c1c1c; background: #fff }
.warning { border: 2px solid #b45309; background: #fffbeb; padding: .75rem 1rem;
  font-weight: 600 }
button { display: block; width: 100%; margin: .5rem 0; padding: .6rem 1rem;
  font: inherit; text-align: left; cursor: pointer }
small { display: block; color: #555 }
"""


def _page(title: str, content: str) -> bytes:
    """``content`` is HTML made here. Nothing from a request may be put into it."""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width">'
        f"<title>{escape(title)}</title><style>{_STYLE}</style></head><body>"
        f'<p class="warning">{escape(_WARNING)}</p>'
        f"<h1>{escape(title)}</h1>{content}</body></html>"
    ).encode()


def _choice_page(login: str) -> bytes:
    buttons = "".join(
        f'<button name="person" value="{escape(person.subject)}">'
        f"{escape(person.name)}<small>Groups: "
        f"{escape(', '.join(person.groups) or 'none')}</small></button>"
        for person in PEOPLE.values()
    )
    return _page(
        "Who do you want to be?",
        '<form method="post" action="/choose">'
        f'<input type="hidden" name="login" value="{escape(login)}">{buttons}'
        '<button name="person" value="stop">Stop the login</button></form>',
    )


def _problem_page(problem: str) -> bytes:
    return _page("This login does not work", f"<p>{escape(problem)}</p>")


# ----------------------------------------------------------------------- the server


class _Handler(BaseHTTPRequestHandler):
    provider: Provider
    timeout = 10  # browsers open connections they may never use

    def do_GET(self) -> None:
        self._answer("")

    def do_POST(self) -> None:
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,9}", length) or int(length) > MAX_BODY:
            self._problem(413, "The request has no length, or is too large.")
            return
        body = self.rfile.read(int(length))
        self._answer(body.decode("utf-8", "replace"))

    def _answer(self, body: str) -> None:
        # Another name that leads here would let a foreign web page read the answers.
        if self.headers.get_all("Host") != [self.provider.host]:
            self._problem(421, "Open this provider only by the address it printed.")
            return
        parts = urlsplit(self.path)
        match self.command, parts.path:
            case "GET", "/.well-known/openid-configuration":
                self._json(200, self.provider.discovery())
            case "GET", "/jwks":
                self._json(200, self.provider.keys())
            case "GET", "/authorize":
                login, problem = self.provider.begin(_fields(parts.query))
                if problem:
                    self._problem(400, problem)
                else:
                    self._html(200, _choice_page(login))
            case "POST", "/choose":
                address = self.provider.choose(_fields(body) or {})
                if address is None:
                    self._problem(
                        400, "This page was used already or is too old. Log in again."
                    )
                else:
                    self._send(303, b"", Location=address)
            case "POST", "/token":
                status, answer = self.provider.token(
                    self.headers.get("Authorization", ""), _fields(body)
                )
                extra = {"WWW-Authenticate": "Basic"} if status == 401 else {}
                self._json(status, answer, **extra)
            case _:
                self._problem(404, "There is nothing at this address.")

    def _json(self, status: int, document: dict[str, Any], **headers: str) -> None:
        body = json.dumps(document).encode()
        self._send(status, body, **{"Content-Type": "application/json", **headers})

    def _html(self, status: int, body: bytes) -> None:
        # No form-action: Chrome applies it to the redirect after the form too, and it
        # cannot name [::1].
        self._send(
            status,
            body,
            **{
                "Content-Type": "text/html; charset=utf-8",
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; "
                    "base-uri 'none'; frame-ancestors 'none'"
                ),
            },
        )

    def _problem(self, status: int, problem: str) -> None:
        self._html(status, _problem_page(problem))

    def _send(self, status: int, body: bytes, **headers: str) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(
        self, code: int, message: str | None = None, explain: str | None = None
    ) -> None:
        """For what the base class refuses. Its own page repeats the request."""
        self.close_connection = True
        self._problem(code, "This provider cannot read the request.")

    def log_message(self, format: str, *args: Any) -> None:
        """Nothing: the address of a request holds the state and the nonce."""


class Server(ThreadingHTTPServer):
    # On Windows this would let a second program share the port.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, port: int, provider: Provider) -> None:
        class Handler(_Handler):
            pass

        Handler.provider = provider
        self.provider = provider
        super().__init__((ADDRESS, port), Handler)
        provider.host = f"{ADDRESS}:{self.server_port}"

    def server_bind(self) -> None:
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Without the text of the error, which may quote the request."""
        kind = sys.exc_info()[0]
        name = kind.__name__ if kind else "unknown"
        print(f"A request ended with an error: {name}", file=sys.stderr, flush=True)


def _write_secret(path: Path, secret: str) -> None:
    try:
        # O_EXCL: never over an existing file, whoever made it.
        file = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise CannotStart(
            "The secret file exists already. If a provider that was killed left it "
            "behind, delete it."
        ) from None
    except OSError as error:
        raise CannotStart(
            f"The secret file cannot be made: {error.strerror}."
        ) from None
    with os.fdopen(file, "w", encoding="ascii") as opened:
        opened.write(secret)


@contextmanager
def open_server(
    dashboard_url: str, secret_file: Path, port: int, clock: Clock = time.monotonic
) -> Generator[Server]:
    """A server that has its port and its secret file. The file goes at the end."""
    provider = Provider(callback_address(dashboard_url), clock)
    try:
        server = Server(port, provider)
    except OSError as error:
        raise CannotStart(
            f"Port {port} cannot be used, perhaps because another program has it: "
            f"{error.strerror}."
        ) from None
    with server:
        _write_secret(secret_file, provider.client_secret)
        try:
            yield server
        finally:
            secret_file.unlink(missing_ok=True)


# ------------------------------------------------------------------ the command line


def _port(text: str) -> int:
    port = int(text)
    if not 1024 <= port < 65536:
        raise ValueError
    return port


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=f"An OpenID provider for this machine. {_WARNING}",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--dashboard-url",
        required=True,
        help="the dashboard's address, for example http://localhost:3000",
    )
    parser.add_argument(
        "--secret-file",
        required=True,
        type=Path,
        help="a new file for the client secret; it is deleted at the end",
    )
    parser.add_argument(
        "--port", type=_port, default=DEFAULT_PORT, help="default: %(default)s"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    options = make_parser().parse_args(argv)
    # Any normal way to stop it must delete the secret file, not only Ctrl+C.
    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.default_int_handler)
    secret_file: Path = options.secret_file.absolute()
    try:
        with open_server(options.dashboard_url, secret_file, options.port) as server:
            print(_WARNING)
            print(f"Issuer:      {server.provider.issuer}")
            print(f"Client ID:   {CLIENT_ID}")
            print(f"Secret file: {secret_file}")
            print("Start the API after this. Stop with Ctrl+C.", flush=True)
            server.serve_forever()
    except CannotStart as problem:
        print(problem, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
