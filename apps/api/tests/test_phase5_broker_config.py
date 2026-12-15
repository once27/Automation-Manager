"""Phase 5 slice 3: broker settings (D17, D33, D57, D58). No services needed."""

import asyncio

import pytest
from browserfleet_api.broker.config import (
    ALLOW_INSECURE_ENV,
    PREFIX_ENV,
    URL_ENV,
    BrokerConfigError,
    load_broker_settings,
    publisher_poll_seconds,
)
from browserfleet_api.broker.topology import Names

PASSWORD = "s3cret-pass-word"


def test_broker_url_must_be_set() -> None:
    for environ in ({}, {URL_ENV: ""}, {URL_ENV: "   "}):
        with pytest.raises(BrokerConfigError, match=URL_ENV):
            load_broker_settings(environ)


def test_loopback_hosts_may_use_plain_amqp() -> None:
    for host in ("localhost", "127.0.0.1", "[::1]"):
        settings = load_broker_settings({URL_ENV: f"amqp://u:{PASSWORD}@{host}:5672/"})
        assert settings.names == Names.for_prefix("browserfleet")


def test_plain_amqp_to_a_remote_host_is_refused() -> None:
    for host in ("rabbitmq", "broker.example.com", "10.0.0.7"):
        with pytest.raises(BrokerConfigError) as raised:
            load_broker_settings({URL_ENV: f"amqp://u:{PASSWORD}@{host}:5672/"})
        assert ALLOW_INSECURE_ENV in str(raised.value)
        assert PASSWORD not in str(raised.value)


def test_amqps_and_the_allow_flag_permit_a_remote_host() -> None:
    load_broker_settings({URL_ENV: f"amqps://u:{PASSWORD}@broker.example.com/"})
    load_broker_settings(
        {
            URL_ENV: f"amqp://u:{PASSWORD}@rabbitmq:5672/",
            ALLOW_INSECURE_ENV: "true",
        }
    )
    with pytest.raises(BrokerConfigError):
        load_broker_settings(
            {URL_ENV: "amqp://u:p@rabbitmq/", ALLOW_INSECURE_ENV: "maybe"}
        )


@pytest.mark.parametrize(
    "url", ["http://localhost/", "localhost", "amqp:///vhost", "amqp://:5672", "//x"]
)
def test_a_url_that_is_not_amqp_is_refused_without_echoing_it(url: str) -> None:
    with pytest.raises(BrokerConfigError) as raised:
        load_broker_settings({URL_ENV: url})
    assert url not in str(raised.value)


def test_certificate_checking_cannot_be_turned_off_in_the_url() -> None:
    with pytest.raises(BrokerConfigError, match="no_verify_ssl"):
        load_broker_settings(
            {URL_ENV: "amqps://u:p@broker.example.com/?no_verify_ssl=1"}
        )


@pytest.mark.parametrize(
    "query",
    [
        "no_verify_ssl=1",
        "no%5Fverify%5Fssl=1",
        "no%5fverify%5fssl=1",
        "%6Eo_verify_ssl=1",
        "no_verify_ssl=true",
        "no_verify_ssl=",
        "no_verify_ssl",
        "cafile=x&no_verify_ssl=1",
        "no_verify_ssl=0&no_verify_ssl=1",
    ],
)
def test_encoded_spellings_of_no_verify_ssl_are_refused(query: str) -> None:
    # aiormq reads the decoded query, so the check must decode it the same way.
    url = f"amqps://u:{PASSWORD}@broker.example.com/?{query}"
    with pytest.raises(BrokerConfigError, match="no_verify_ssl") as raised:
        load_broker_settings({URL_ENV: url})
    assert PASSWORD not in str(raised.value)
    assert url not in str(raised.value)


def test_no_verify_ssl_zero_keeps_checking_on_and_is_allowed() -> None:
    load_broker_settings(
        {URL_ENV: "amqps://u:p@broker.example.com/?no_verify_ssl=0&heartbeat=30"}
    )


@pytest.mark.parametrize(
    ("query", "verifies"),
    [
        ("no_verify_ssl=1", False),
        ("no%5Fverify%5Fssl=1", False),
        ("%6Eo_verify_ssl=1", False),
        ("no_verify_ssl=0", True),
    ],
)
def test_the_refusal_matches_what_aiormq_does_with_the_url(
    query: str, verifies: bool
) -> None:
    from aiormq.connection import Connection
    from yarl import URL

    url = f"amqps://u:p@broker.example.com/?{query}"

    async def read() -> bool:  # the constructor wants a running loop
        return Connection(URL(url)).ssl_certs.verify

    assert asyncio.run(read()) is verifies
    if verifies:
        load_broker_settings({URL_ENV: url})
    else:
        with pytest.raises(BrokerConfigError):
            load_broker_settings({URL_ENV: url})


def test_settings_never_show_the_url() -> None:
    settings = load_broker_settings({URL_ENV: f"amqp://u:{PASSWORD}@localhost/"})
    assert PASSWORD not in repr(settings)
    assert PASSWORD not in str(settings)


def test_prefix_is_checked_and_names_follow_it() -> None:
    settings = load_broker_settings(
        {URL_ENV: "amqp://u:p@localhost/", PREFIX_ENV: "acme.prod"}
    )
    assert settings.names.dispatch == "acme.prod.dispatch"
    assert settings.names.events == "acme.prod.events"
    assert settings.names.dlx == "acme.prod.dlx"
    assert settings.names.dead == "acme.prod.dead"
    for bad in ("Has Space", "", "x" * 60, "-lead"):
        if bad == "":
            continue  # an empty value means "use the default"
        with pytest.raises(BrokerConfigError, match=PREFIX_ENV):
            load_broker_settings({URL_ENV: "amqp://u:p@localhost/", PREFIX_ENV: bad})


def test_publisher_poll_seconds_is_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BROWSERFLEET_PUBLISHER_POLL_SECONDS", raising=False)
    assert publisher_poll_seconds() == 0.5
    monkeypatch.setenv("BROWSERFLEET_PUBLISHER_POLL_SECONDS", "2")
    assert publisher_poll_seconds() == 2
    for bad in ("0", "0.01", "301", "soon"):
        monkeypatch.setenv("BROWSERFLEET_PUBLISHER_POLL_SECONDS", bad)
        with pytest.raises(ValueError, match="BROWSERFLEET_PUBLISHER_POLL_SECONDS"):
            publisher_poll_seconds()
