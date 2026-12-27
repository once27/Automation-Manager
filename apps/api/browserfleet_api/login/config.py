"""Login settings from the environment. Login is off unless an issuer is set.

A half-made configuration is an error, so that login cannot be off by accident. No
message holds a value.
"""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

ISSUER_ENV = "BROWSERFLEET_OIDC_ISSUER"
CLIENT_ID_ENV = "BROWSERFLEET_OIDC_CLIENT_ID"
CLIENT_SECRET_FILE_ENV = "BROWSERFLEET_OIDC_CLIENT_SECRET_FILE"
GROUPS_CLAIM_ENV = "BROWSERFLEET_OIDC_GROUPS_CLAIM"
SCOPES_ENV = "BROWSERFLEET_OIDC_SCOPES"
DASHBOARD_URL_ENV = "BROWSERFLEET_DASHBOARD_URL"
SESSION_HOURS_ENV = "BROWSERFLEET_SESSION_HOURS"
SESSION_IDLE_ENV = "BROWSERFLEET_SESSION_IDLE_MINUTES"
DEFAULT_GROUPS_CLAIM = "groups"
DEFAULT_SCOPES = "openid profile email"
DEFAULT_SESSION_HOURS = 8
MAX_SESSION_HOURS = 24
DEFAULT_IDLE_MINUTES = 60
MIN_IDLE_MINUTES = 5
CALLBACK_PATH = "/auth/callback"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class LoginConfigError(ValueError):
    """The login settings are missing or unsafe. The message holds no secret."""


@dataclass(frozen=True, slots=True)
class LoginSettings:
    issuer: str  # compared exactly, so never changed, not even a final slash
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    groups_claim: str = DEFAULT_GROUPS_CLAIM
    scopes: str = DEFAULT_SCOPES
    session_length: timedelta = timedelta(hours=DEFAULT_SESSION_HOURS)
    session_idle: timedelta = timedelta(minutes=DEFAULT_IDLE_MINUTES)

    @property
    def plain_http(self) -> bool:
        """Only ever to this machine."""
        return urlsplit(self.issuer).scheme == "http"


def _is_text(value: str) -> bool:
    """Printable ASCII without spaces."""
    return bool(value) and all("!" <= char <= "~" for char in value)


def url_problem(url: str, *, loopback_http: bool) -> str | None:
    """What is wrong with an address, in fixed words, or ``None``.

    ``urlsplit`` drops line breaks and keeps a backslash, which other programs read
    as a slash, so both are refused before it.
    """
    if not _is_text(url) or "\\" in url:
        return "is not a valid URL."
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        return "is not a valid URL."
    if parts.scheme not in ("http", "https") or not host:
        return "must be a full https:// URL."
    if "@" in parts.netloc:
        return "must not hold a user name or a password."
    if "#" in url:
        return "must not hold a fragment (#)."
    if parts.scheme == "http" and not (
        loopback_http and host.casefold() in _LOOPBACK_HOSTS
    ):
        return "must use https://. http:// is accepted only for this machine."
    return None


def _address(name: str, url: str) -> str:
    problem = url_problem(url, loopback_http=True)
    if problem is None and "?" in url:
        problem = "must not hold a query (?)."
    if problem is not None:
        raise LoginConfigError(f"{name} {problem}")
    return url


def _redirect_uri(url: str) -> str:
    parts = urlsplit(_address(DASHBOARD_URL_ENV, url))
    if parts.path not in ("", "/"):
        raise LoginConfigError(f"{DASHBOARD_URL_ENV} must not hold a path.")
    return f"{parts.scheme}://{parts.netloc}{CALLBACK_PATH}"


def _is_loopback(url: str) -> bool:
    return (urlsplit(url).hostname or "").casefold() in _LOOPBACK_HOSTS


def _refuse_a_provider_nobody_reaches(issuer: str, redirect_uri: str) -> None:
    """People open the provider's page in their own browser.

    With the dashboard elsewhere, a provider on this machine is a mistake, or one for
    development (``scripts/``) that was left behind and lets anybody in.
    """
    if _is_loopback(issuer) and not _is_loopback(redirect_uri):
        raise LoginConfigError(
            f"{ISSUER_ENV} is on this machine, but {DASHBOARD_URL_ENV} is not: people "
            "on other machines could not reach the login page."
        )


def _client_secret(path: str) -> str:
    try:
        secret = Path(path).read_bytes().strip().decode("ascii")
    except (OSError, ValueError):
        raise LoginConfigError(
            f"{CLIENT_SECRET_FILE_ENV} must name a readable file of plain ASCII text."
        ) from None
    if not _is_text(secret):
        raise LoginConfigError(
            f"{CLIENT_SECRET_FILE_ENV} must hold one secret of printable ASCII, "
            "without spaces."
        )
    return secret


def _scopes(raw: str) -> str:
    scopes = raw.split()
    if "openid" not in scopes:
        raise LoginConfigError(f"{SCOPES_ENV} must hold openid.")
    if not all(_is_text(scope) and not set('"\\') & set(scope) for scope in scopes):
        raise LoginConfigError(f"{SCOPES_ENV} must be words separated by spaces.")
    return " ".join(scopes)


def _whole_number(name: str, raw: str, *, default: int, low: int, high: int) -> int:
    if not raw:
        return default
    number = int(raw) if raw.isascii() and raw.isdigit() and len(raw) < 10 else -1
    if not low <= number <= high:
        raise LoginConfigError(f"{name} must be a whole number from {low} to {high}.")
    return number


def load_login_settings(
    environ: Mapping[str, str] | None = None,
) -> LoginSettings | None:
    """The settings, or ``None`` when login is off."""
    values = os.environ if environ is None else environ

    def read(name: str) -> str:
        return values.get(name, "").strip()

    issuer = read(ISSUER_ENV)
    if not issuer:
        # BROWSERFLEET_DASHBOARD_URL has a use without login, so it does not count.
        for name in (
            CLIENT_ID_ENV,
            CLIENT_SECRET_FILE_ENV,
            GROUPS_CLAIM_ENV,
            SCOPES_ENV,
            SESSION_HOURS_ENV,
            SESSION_IDLE_ENV,
        ):
            if read(name):
                raise LoginConfigError(f"{name} is set, but {ISSUER_ENV} is not.")
        return None
    for name in (CLIENT_ID_ENV, CLIENT_SECRET_FILE_ENV, DASHBOARD_URL_ENV):
        if not read(name):
            raise LoginConfigError(f"{ISSUER_ENV} is set, so {name} is needed too.")
    client_id = read(CLIENT_ID_ENV)
    if not _is_text(client_id):
        raise LoginConfigError(
            f"{CLIENT_ID_ENV} must be printable ASCII, without spaces."
        )
    groups_claim = read(GROUPS_CLAIM_ENV) or DEFAULT_GROUPS_CLAIM
    if not groups_claim.isprintable():
        raise LoginConfigError(f"{GROUPS_CLAIM_ENV} must be printable text.")
    hours = _whole_number(
        SESSION_HOURS_ENV,
        read(SESSION_HOURS_ENV),
        default=DEFAULT_SESSION_HOURS,
        low=1,
        high=MAX_SESSION_HOURS,
    )
    idle = _whole_number(
        SESSION_IDLE_ENV,
        read(SESSION_IDLE_ENV),
        default=DEFAULT_IDLE_MINUTES,
        low=MIN_IDLE_MINUTES,
        high=hours * 60,
    )
    issuer = _address(ISSUER_ENV, issuer)
    redirect_uri = _redirect_uri(read(DASHBOARD_URL_ENV))
    _refuse_a_provider_nobody_reaches(issuer, redirect_uri)
    return LoginSettings(
        issuer=issuer,
        client_id=client_id,
        client_secret=_client_secret(read(CLIENT_SECRET_FILE_ENV)),
        redirect_uri=redirect_uri,
        groups_claim=groups_claim,
        scopes=_scopes(read(SCOPES_ENV) or DEFAULT_SCOPES),
        session_length=timedelta(hours=hours),
        session_idle=timedelta(minutes=idle),
    )
