"""Exporter settings from the environment.

The numbers cover every tenant, so every scrape needs a token, on loopback too:
containers on this machine can reach it. An address other machines can reach also
needs TLS. There is no override for either.
"""

import ipaddress
import os
import socket
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

HOST_ENV = "BROWSERFLEET_METRICS_HOST"
PORT_ENV = "BROWSERFLEET_METRICS_PORT"
TOKEN_FILE_ENV = "BROWSERFLEET_METRICS_TOKEN_FILE"
CERT_ENV = "BROWSERFLEET_METRICS_TLS_CERT_FILE"
KEY_ENV = "BROWSERFLEET_METRICS_TLS_KEY_FILE"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9464


class MetricsConfigError(ValueError):
    """The exporter settings are wrong or unsafe. The message holds no secret."""


@dataclass(frozen=True, slots=True)
class MetricsSettings:
    host: str  # an address, resolved, so what was checked is what is bound
    port: int
    token: bytes = field(repr=False)
    cert_file: str | None = None
    key_file: str | None = None


def _address(host: str) -> str:
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise MetricsConfigError(f"{HOST_ENV} is not a known address.") from None
    return str(found[0][4][0])


def _port(raw: str) -> int:
    if not raw:
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise MetricsConfigError(f"{PORT_ENV} must be a port from 1 to 65535.")
    return port


def _token(path: str) -> bytes:
    if not path:
        raise MetricsConfigError(
            f"{TOKEN_FILE_ENV} must name a file holding the token scrapes must send."
        )
    try:
        token = Path(path).read_bytes().strip()
    except OSError:
        raise MetricsConfigError(f"{TOKEN_FILE_ENV} cannot be read.") from None
    if not token or not all(33 <= byte <= 126 for byte in token):
        raise MetricsConfigError(
            f"{TOKEN_FILE_ENV} must hold one token of printable ASCII, without spaces."
        )
    return token


def _check_certificate(cert_file: str, key_file: str) -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        # An empty password, so that an encrypted key fails instead of prompting.
        context.load_cert_chain(cert_file, key_file, password=lambda: b"")
    except (OSError, ValueError):
        raise MetricsConfigError(
            f"{CERT_ENV} and {KEY_ENV} must be a readable certificate and its "
            "unencrypted key, in PEM."
        ) from None


def load_metrics_settings(
    environ: Mapping[str, str] | None = None,
) -> MetricsSettings:
    values = os.environ if environ is None else environ

    def read(name: str) -> str:
        return values.get(name, "").strip()

    host = _address(read(HOST_ENV) or DEFAULT_HOST)
    cert_file, key_file = read(CERT_ENV) or None, read(KEY_ENV) or None
    if (cert_file is None) != (key_file is None):
        raise MetricsConfigError(f"Set both {CERT_ENV} and {KEY_ENV}, or neither.")
    if cert_file is not None and key_file is not None:
        _check_certificate(cert_file, key_file)
    token = _token(read(TOKEN_FILE_ENV))
    if not ipaddress.ip_address(host).is_loopback and cert_file is None:
        raise MetricsConfigError(
            f"{HOST_ENV} is an address other machines can reach, which needs "
            f"{CERT_ENV} and {KEY_ENV}."
        )
    return MetricsSettings(
        host=host,
        port=_port(read(PORT_ENV)),
        token=token,
        cert_file=cert_file,
        key_file=key_file,
    )
