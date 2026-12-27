# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""Login settings: off, complete, or a refusal to start (Phase 11, slices 13b, 13d)."""

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from browserfleet_api.login.config import (
    CLIENT_ID_ENV,
    CLIENT_SECRET_FILE_ENV,
    DASHBOARD_URL_ENV,
    GROUPS_CLAIM_ENV,
    ISSUER_ENV,
    SCOPES_ENV,
    SESSION_HOURS_ENV,
    SESSION_IDLE_ENV,
    LoginConfigError,
    load_login_settings,
)
from browserfleet_api.main import app, lifespan
from log_support import clean_logging  # noqa: F401  (fixture)

SECRET = "zqsecret"


@pytest.fixture
def environ(tmp_path: Path) -> dict[str, str]:
    secret = tmp_path / "secret"
    secret.write_text(f"{SECRET}\n")
    return {
        ISSUER_ENV: "https://login.example.com/realm/",
        CLIENT_ID_ENV: "browserfleet",
        CLIENT_SECRET_FILE_ENV: str(secret),
        DASHBOARD_URL_ENV: "https://fleet.example.com/",
    }


def test_login_is_off_without_an_issuer() -> None:
    assert load_login_settings({}) is None
    # The dashboard's address is also used without login.
    assert load_login_settings({DASHBOARD_URL_ENV: "http://localhost:3000"}) is None


def test_a_complete_configuration_is_read(environ: dict[str, str]) -> None:
    settings = load_login_settings(environ)

    assert settings is not None
    assert settings.issuer == "https://login.example.com/realm/"  # with its slash
    assert settings.client_secret == SECRET
    assert settings.redirect_uri == "https://fleet.example.com/auth/callback"
    assert settings.groups_claim == "groups"
    assert settings.scopes == "openid profile email"
    assert not settings.plain_http
    assert settings.session_length == timedelta(hours=8)
    assert settings.session_idle == timedelta(hours=1)


def test_the_secret_is_not_in_the_text_of_the_settings(environ: dict[str, str]) -> None:
    settings = load_login_settings(environ)

    assert SECRET not in f"{settings!r} {settings}"


@pytest.mark.parametrize(
    "name", [CLIENT_ID_ENV, CLIENT_SECRET_FILE_ENV, DASHBOARD_URL_ENV]
)
def test_half_a_configuration_is_an_error(environ: dict[str, str], name: str) -> None:
    del environ[name]

    with pytest.raises(LoginConfigError, match=f"{name} is needed"):
        load_login_settings(environ)


@pytest.mark.parametrize(
    "name",
    [
        CLIENT_ID_ENV,
        CLIENT_SECRET_FILE_ENV,
        GROUPS_CLAIM_ENV,
        SCOPES_ENV,
        SESSION_HOURS_ENV,
        SESSION_IDLE_ENV,
    ],
)
def test_settings_without_an_issuer_are_an_error(name: str) -> None:
    with pytest.raises(LoginConfigError, match=ISSUER_ENV):
        load_login_settings({name: "openid"})


@pytest.mark.parametrize("name", [ISSUER_ENV, DASHBOARD_URL_ENV])
@pytest.mark.parametrize(
    "url",
    [
        "http://login.example.com",
        "http://127.0.0.1.example.com",
        "http://localhost@login.example.com",
        "https://person:zqsecret@login.example.com",
        "https://login.example.com?zqsecret",
        "https://login.example.com#zqsecret",
        "https://login.example.com\\@127.0.0.1",
        "https://login.example.com\\x",
        "https://login.exa\nmple.com",
        "https://login.example.com:port",
        "ftp://login.example.com",
        "login.example.com",
        "https://",
    ],
)
def test_an_unsafe_address_is_refused(
    environ: dict[str, str], name: str, url: str
) -> None:
    environ[name] = url

    with pytest.raises(LoginConfigError, match=name) as caught:
        load_login_settings(environ)

    assert "zqsecret" not in str(caught.value)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_http_is_accepted_for_this_machine(environ: dict[str, str], host: str) -> None:
    environ[ISSUER_ENV] = f"http://{host}:8080"
    environ[DASHBOARD_URL_ENV] = f"http://{host}:3000"

    settings = load_login_settings(environ)

    assert settings is not None and settings.plain_http


@pytest.mark.parametrize(
    "issuer",
    ["http://127.0.0.1:9400", "http://LOCALHOST:9400", "https://[::1]:9400/realm"],
)
def test_a_provider_on_this_machine_needs_a_dashboard_on_it(
    environ: dict[str, str], issuer: str
) -> None:
    environ[ISSUER_ENV] = issuer

    with pytest.raises(LoginConfigError, match="could not reach the login page"):
        load_login_settings(environ)

    environ[DASHBOARD_URL_ENV] = "http://localhost:3000"
    assert load_login_settings(environ) is not None


def test_the_dashboard_address_has_no_path(environ: dict[str, str]) -> None:
    environ[DASHBOARD_URL_ENV] = "https://fleet.example.com/dashboard"

    with pytest.raises(LoginConfigError, match="path"):
        load_login_settings(environ)


@pytest.mark.parametrize(
    "content", [b"", b" \n", b"two words", "zqs\u00e9cret".encode(), b"\xff\xfez\x00"]
)
def test_a_bad_secret_file_is_refused(environ: dict[str, str], content: bytes) -> None:
    Path(environ[CLIENT_SECRET_FILE_ENV]).write_bytes(content)

    with pytest.raises(LoginConfigError, match=CLIENT_SECRET_FILE_ENV) as caught:
        load_login_settings(environ)

    assert (
        caught.value.__cause__ is None
        and caught.value.__suppress_context__
        or (caught.value.__context__ is None)
    )


def test_a_missing_secret_file_is_refused(environ: dict[str, str]) -> None:
    environ[CLIENT_SECRET_FILE_ENV] += ".missing"

    with pytest.raises(LoginConfigError, match="readable file"):
        load_login_settings(environ)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        (CLIENT_ID_ENV, "two words"),
        (CLIENT_ID_ENV, "caf\u00e9"),
        (CLIENT_ID_ENV, "a\nb"),
        (GROUPS_CLAIM_ENV, "a\nb"),
        (GROUPS_CLAIM_ENV, "a\u0000b"),
    ],
)
def test_a_bad_client_id_or_groups_claim_is_refused(
    environ: dict[str, str], name: str, value: str
) -> None:
    environ[name] = value

    with pytest.raises(LoginConfigError, match=name) as caught:
        load_login_settings(environ)

    assert value not in str(caught.value)


@pytest.mark.parametrize("scopes", ["profile email", 'openid "x"', "openid caf\u00e9"])
def test_bad_scopes_are_refused(environ: dict[str, str], scopes: str) -> None:
    environ[SCOPES_ENV] = scopes

    with pytest.raises(LoginConfigError, match=SCOPES_ENV):
        load_login_settings(environ)


@pytest.mark.parametrize(
    ("hours", "idle"), [("1", "5"), ("1", "60"), ("24", "1440"), ("", "480")]
)
def test_the_length_of_a_session_is_read(
    environ: dict[str, str], hours: str, idle: str
) -> None:
    settings = load_login_settings(
        environ | {SESSION_HOURS_ENV: hours, SESSION_IDLE_ENV: idle}
    )

    assert settings is not None
    assert settings.session_length == timedelta(hours=int(hours or 8))
    assert settings.session_idle == timedelta(minutes=int(idle))


@pytest.mark.parametrize(
    ("changes", "name"),
    [
        ({SESSION_HOURS_ENV: "0"}, SESSION_HOURS_ENV),
        ({SESSION_HOURS_ENV: "25"}, SESSION_HOURS_ENV),
        ({SESSION_HOURS_ENV: "8.5"}, SESSION_HOURS_ENV),
        ({SESSION_HOURS_ENV: "zqsecret"}, SESSION_HOURS_ENV),
        ({SESSION_HOURS_ENV: "\u0668"}, SESSION_HOURS_ENV),  # an Arabic 8
        ({SESSION_HOURS_ENV: "9" * 5000}, SESSION_HOURS_ENV),
        ({SESSION_IDLE_ENV: "4"}, SESSION_IDLE_ENV),
        ({SESSION_IDLE_ENV: "-60"}, SESSION_IDLE_ENV),
        ({SESSION_IDLE_ENV: "481"}, SESSION_IDLE_ENV),
        ({SESSION_HOURS_ENV: "1", SESSION_IDLE_ENV: "61"}, SESSION_IDLE_ENV),
    ],
)
def test_a_length_out_of_bounds_is_refused(
    environ: dict[str, str], changes: dict[str, str], name: str
) -> None:
    with pytest.raises(LoginConfigError, match=f"{name} must be a whole") as caught:
        load_login_settings(environ | changes)

    assert "zqsecret" not in str(caught.value)


def test_a_bad_login_setting_stops_the_start_of_the_api(
    clean_logging: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before a database or the broker is asked for."""
    monkeypatch.setenv("BROWSERFLEET_RABBITMQ_URL", "amqp://u:p@127.0.0.1:1/")
    monkeypatch.delenv(ISSUER_ENV, raising=False)
    monkeypatch.setenv(SESSION_HOURS_ENV, "8")

    async def start() -> None:
        async with lifespan(app):
            pytest.fail("it started")

    with pytest.raises(LoginConfigError, match=ISSUER_ENV):
        asyncio.run(start())
