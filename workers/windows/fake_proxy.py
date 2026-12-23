"""A stand-in HTTP proxy for CI: says what it is asked for, and answers pages itself.

    python -I -S fake_proxy.py [--tunnel | --login]

It listens on a free port of 127.0.0.1 and prints one line for each thing it hears:
``listening port=<port>`` first, then ``page <url>`` for a page asked of the proxy,
``script <path>`` when the automatic configuration script is fetched, and
``connect <host:port>`` for a tunnel, which it refuses. The rest of a line is the
client's User-Agent.

--tunnel   make the tunnels to 127.0.0.1, and refuse the others
--login    answer everything with 407, as a proxy that wants a user name does

Its script, at any path ending in ``.pac``, names this proxy for hosts under
``.invalid`` only, so that nothing else on the machine is sent here. Standard library
only: the Python of an installed release runs it.
"""

import socket
import sys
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


def _copy(source: socket.socket, target: socket.socket) -> None:
    """Until one side closes; then both are, so that the other copy ends too."""
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    for side in (source, target):
        try:
            side.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


class Handler(BaseHTTPRequestHandler):
    tunnel = False
    login = False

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
            if self.login:
                self.send_error(407)
                return
            self._answer("text/html", b"<title>proxied</title>")

    def do_CONNECT(self) -> None:
        self._heard("connect")
        self.protocol_version = "HTTP/1.1"  # websockets reads no other answer
        host, _, port = self.path.rpartition(":")
        if self.login:
            self.send_error(407)
        elif self.tunnel and host == "127.0.0.1" and port.isdecimal():
            try:
                server = socket.create_connection((host, int(port)), timeout=20)
            except OSError:
                self.send_error(502)
                return
            with server:
                server.settimeout(None)
                self.send_response(200)
                self.end_headers()
                back = threading.Thread(
                    target=_copy, args=(server, self.connection), daemon=True
                )
                back.start()
                _copy(self.connection, server)
                back.join()
            self.close_connection = True
        else:
            self.send_error(502)

    def log_message(self, format: str, *args: object) -> None:
        pass


def main(arguments: list[str]) -> None:
    if arguments not in ([], ["--tunnel"], ["--login"]):
        raise SystemExit("usage: fake_proxy.py [--tunnel | --login]")
    Handler.tunnel = arguments == ["--tunnel"]
    Handler.login = arguments == ["--login"]
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    say(f"listening port={server.server_port}")
    server.serve_forever()


if __name__ == "__main__":
    main(sys.argv[1:])
