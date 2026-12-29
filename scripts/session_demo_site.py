"""A small website that the ``session_demo`` workflow can log in to (ADR-0020).

    uv run --all-packages python scripts/session_demo_site.py --port 8765

It listens on 127.0.0.1 only, so the worker must run on the same machine. Submit
``session_demo`` jobs with ``{"url": "http://127.0.0.1:8765/account"}`` as input and a
session whose origin is ``http://127.0.0.1:8765``.

* ``/account``: the account if the browser is logged in, else a button that logs in.
  There is no password. It prints a line at each login.
* ``/slow``: the same, after ``--slow-seconds``, to act while a job is running.
* ``/broken``: logs the browser out and offers nothing, so the run fails and the
  saved state must stay as it was.

The login is one random cookie, made anew at each start. It is never printed.
"""

from __future__ import annotations

import argparse
import secrets
import threading
from contextlib import suppress
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

_COOKIE = "sid"
_DAY = 24 * 60 * 60
_ACCOUNT_PAGE = "<p data-session-demo-account>demo user</p>"
_LOGIN_PAGE = (
    '<form method="post" action="/login">'
    "<button data-session-demo-login>Log in</button></form>"
)


class SessionDemoSite(ThreadingHTTPServer):
    """The site, with what a test needs to look at and to steer."""

    def __init__(self, port: int = 0, *, slow_seconds: float = 20.0) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.token = secrets.token_hex(16)  # the value of the login cookie
        self.logins = 0
        self.slow_seconds = slow_seconds
        self.reached = threading.Event()  # a request for /slow is being held
        self.reached_logged_in = False  # whether that one had the login
        self._released = threading.Event()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def hold(self) -> None:
        """Hold the next requests for ``/slow`` until ``release``."""
        self.reached.clear()
        self._released.clear()

    def release(self) -> None:
        self._released.set()

    def wait_for_release(self) -> None:
        self._released.wait(self.slow_seconds)


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    @property
    def _site(self) -> SessionDemoSite:
        return cast(SessionDemoSite, self.server)

    def _logged_in(self) -> bool:
        cookies: SimpleCookie = SimpleCookie()
        with suppress(CookieError):
            cookies.load(self.headers.get("Cookie", ""))
        sent = cookies.get(_COOKIE)
        return sent is not None and secrets.compare_digest(
            sent.value.encode(), self._site.token.encode()
        )

    def do_GET(self) -> None:
        path = self.path.partition("?")[0]
        if path == "/broken":
            self._page("<p>Something went wrong.</p>", cookie="", max_age=0)
            return
        if path not in ("/account", "/slow"):
            self.send_error(404)
            return
        logged_in = self._logged_in()
        if path == "/slow":
            self._site.reached_logged_in = logged_in
            self._site.reached.set()
            self._site.wait_for_release()
        self._page(_ACCOUNT_PAGE if logged_in else _LOGIN_PAGE)

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path != "/login":
            self.send_error(404)
            return
        self._site.logins += 1
        print(f"login number {self._site.logins}", flush=True)
        self.send_response(303)
        self._set_cookie(self._site.token, _DAY)
        self.send_header("Location", "/account")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _set_cookie(self, value: str, max_age: int) -> None:
        self.send_header(
            "Set-Cookie",
            f"{_COOKIE}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax",
        )

    def _page(self, body: str, *, cookie: str | None = None, max_age: int = 0) -> None:
        content = f"<!doctype html><title>Session demo</title>{body}".encode()
        # The browser of a job that was killed while it waited has gone.
        with suppress(ConnectionError):
            self.send_response(200)
            if cookie is not None:
                self._set_cookie(cookie, max_age)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--slow-seconds", type=float, default=20.0)
    options = parser.parse_args()
    site = SessionDemoSite(options.port, slow_seconds=options.slow_seconds)
    print(f"session demo site at {site.origin}/account", flush=True)
    with site, suppress(KeyboardInterrupt):
        site.serve_forever()


if __name__ == "__main__":
    main()
