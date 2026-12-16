"""Shared pytest configuration for the API test suite."""

import os

import pytest
from sqlalchemy import create_engine, make_url, text

_FALSE_VALUES = frozenset({"", "0", "false", "no", "off"})


def pytest_configure(config: pytest.Config) -> None:
    """Fail CI runs that would otherwise skip the PostgreSQL integration tests.

    Locally, the integration tests skip when ``BROWSERFLEET_TEST_DATABASE_URL`` is
    unset so the suite runs without Docker. In CI (GitHub Actions sets
    ``CI=true``), a missing database must fail the run, not silently pass it.
    """
    in_ci = os.environ.get("CI", "").strip().casefold() not in _FALSE_VALUES
    for name in (
        "BROWSERFLEET_TEST_DATABASE_URL",
        "BROWSERFLEET_TEST_ARTIFACT_ENDPOINT",
        "BROWSERFLEET_TEST_RABBITMQ_URL",
    ):
        if in_ci and not os.environ.get(name):
            raise pytest.UsageError(
                f"CI is set but {name} is not; integration tests would be skipped. "
                "Provide the service in CI."
            )
    _use_own_database(config)


def _use_own_database(config: pytest.Config) -> None:
    """Give each pytest-xdist worker its own database.

    The lock tests count the sessions blocked in the current database, so tests
    running side by side in one database would see each other. The run id keeps
    two runs on one server (two worktrees) apart. A killed run leaves its
    ``*_gw*`` databases behind.
    """
    url = os.environ.get("BROWSERFLEET_TEST_DATABASE_URL")
    worker = getattr(config, "workerinput", None)
    if worker is None or not url:
        return
    base = make_url(url)
    name = f"{base.database}_{worker['workerid']}_{worker['testrunuid'][:8]}"
    _administer(url, f'CREATE DATABASE "{name}"')
    config.add_cleanup(lambda: _administer(url, f'DROP DATABASE "{name}" WITH (FORCE)'))
    os.environ["BROWSERFLEET_TEST_DATABASE_URL"] = base.set(
        database=name
    ).render_as_string(hide_password=False)


def _administer(url: str, statement: str) -> None:
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as connection:
            connection.execute(text(statement))
    finally:
        engine.dispose()
