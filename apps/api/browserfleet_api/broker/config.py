"""Broker settings from the environment (D16, D17, D29, D33, D57, D58).

There is no default broker URL: a forgotten setting must not silently give workers
that never receive jobs. Error messages never contain the URL, which holds the
password.
"""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from yarl import URL

from browserfleet_api.broker.topology import Names

URL_ENV = "BROWSERFLEET_RABBITMQ_URL"
ALLOW_INSECURE_ENV = "BROWSERFLEET_RABBITMQ_ALLOW_INSECURE"
PREFIX_ENV = "BROWSERFLEET_BROKER_PREFIX"
POLL_ENV = "BROWSERFLEET_PUBLISHER_POLL_SECONDS"
DEFAULT_PREFIX = "browserfleet"
DEFAULT_POLL_SECONDS = 0.5
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_PREFIX = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"", "0", "false", "no", "off"})


class BrokerConfigError(ValueError):
    """The broker settings are missing or unsafe. The message holds no secret."""


@dataclass(frozen=True, slots=True)
class BrokerSettings:
    url: str = field(repr=False)
    names: Names

    def __str__(self) -> str:
        return f"BrokerSettings(names={self.names})"


def _turns_verification_off(url: str) -> bool:
    """Whether the query switches certificate checking off, as aiormq reads it.

    aiormq reads ``yarl.URL(url).query.get("no_verify_ssl", "0") == "0"``, after
    percent-decoding, so the key is read the same way here. Any value other than
    "0" counts as off. A URL yarl cannot parse is refused too.
    """
    try:
        query = URL(url).query
    except ValueError:
        raise BrokerConfigError(f"{URL_ENV} is not a valid URL.") from None
    return any(
        key.casefold() == "no_verify_ssl" and value != "0"
        for key, value in query.items()
    )


def load_broker_settings(
    environ: Mapping[str, str] | None = None,
) -> BrokerSettings:
    values = os.environ if environ is None else environ
    url = values.get(URL_ENV, "").strip()
    if not url:
        raise BrokerConfigError(
            f"{URL_ENV} is not set. Set it to the RabbitMQ address (amqps://...)."
        )
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        raise BrokerConfigError(f"{URL_ENV} is not a valid URL.") from None
    if parts.scheme not in ("amqp", "amqps") or not host:
        raise BrokerConfigError(
            f"{URL_ENV} must be an amqp:// or amqps:// URL with a host."
        )
    if _turns_verification_off(url):
        raise BrokerConfigError(
            f"{URL_ENV} turns certificate checking off (no_verify_ssl), which is not allowed."
        )
    if parts.scheme == "amqp" and host.casefold() not in _LOOPBACK_HOSTS:
        allowed = values.get(ALLOW_INSECURE_ENV, "").strip().casefold()
        if allowed not in _TRUE | _FALSE:
            raise BrokerConfigError(f"{ALLOW_INSECURE_ENV} must be true or false.")
        if allowed not in _TRUE:
            raise BrokerConfigError(
                f"{URL_ENV} uses amqp:// to a host that is not this machine, which "
                f"sends the password and every message unencrypted. Use amqps://, "
                f"or set {ALLOW_INSECURE_ENV}=true on a network you trust."
            )
    prefix = values.get(PREFIX_ENV, "").strip() or DEFAULT_PREFIX
    if _PREFIX.fullmatch(prefix) is None:
        raise BrokerConfigError(
            f"{PREFIX_ENV} must be 1 to 40 characters of a-z, 0-9, '.', '_' or '-', "
            "starting with a letter or digit."
        )
    return BrokerSettings(url=url, names=Names.for_prefix(prefix))


def publisher_poll_seconds() -> float:
    raw = os.environ.get(POLL_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_POLL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0.05 <= value <= 300:
        raise ValueError(f"{POLL_ENV} must be from 0.05 to 300 seconds")
    return value
