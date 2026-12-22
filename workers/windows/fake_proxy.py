"""A stand-in HTTP proxy for CI: says what it is asked for, and answers pages itself.

    python -I -S fake_proxy.py

It listens on a free port of 127.0.0.1 and prints one line for each thing it hears:
``listening port=<port>`` first, then ``page <url>`` for a page asked of the proxy,
``script <path>`` when the automatic configuration script is fetched, and
``connect <host:port>`` for a tunnel, which it refuses. The rest of a line is the
client's User-Agent.

Its script, at any path ending in ``.pac``, names this proxy for hosts under
``.invalid`` only, so that nothing else on the machine is sent here. Standard library
only: the Python of an installed release runs it.
"""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_SCRIPT = """function FindProxyForURL(url, host) {
  return dnsDomainIs(host, ".invalid") ? "PROXY 127.0.0.1:%d" : "DIRECT";
}
"""
_SAYING = threading.Lock()


def say(line: str) -> None:
    with _SAYING:
        print(line, flush=True)


class Handler(BaseHTTPRequestHandler):
    def _heard(self, what: str) -> None:
        say(f"{what} {self.path} {self.headers.get('User-Agent', '-')}")

    def _answer(self, kind: str, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.startswith("/") and self.path.endswith(".pac"):
            self._heard("script")
            port = self.connection.getsockname()[1]
            self._answer("application/x-ns-proxy-autoconfig", (_SCRIPT % port).encode())
        else:
            self._heard("page")
            self._answer("text/html", b"<title>proxied</title>")

    def do_CONNECT(self) -> None:
        self._heard("connect")
        self.send_error(502)

    def log_message(self, format: str, *args: object) -> None:
        pass


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    say(f"listening port={server.server_port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
