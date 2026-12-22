"""Shared pytest configuration for the API test suite."""

import os
from collections.abc import Iterator
from typing import Any

import pytest
from database_support import (
    SchemaState,
    drop_schema,
    migrate,
    new_schema_name,
    require_database_url,
)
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
    name = _own_database_name(url, worker)
    _administer(url, f'CREATE DATABASE "{name}"')
    os.environ["BROWSERFLEET_TEST_DATABASE_URL"] = (
        make_url(url).set(database=name).render_as_string(hide_password=False)
    )


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    """Drop the worker's database from the main process, once the workers are gone.

    Not from the worker: execnet interrupts one that is still busy 5 seconds after
    it was told to end, and a drop waits for a running checkpoint, which can take
    minutes on a busy server. The interrupted drop left the database behind.
    """
    url = os.environ.get("BROWSERFLEET_TEST_DATABASE_URL")
    if not url:
        return
    name = _own_database_name(url, node.workerinput)
    node.config.add_cleanup(
        lambda: _administer(url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    )


def _own_database_name(url: str, worker: dict[str, Any]) -> str:
    base = make_url(url).database
    return f"{base}_{worker['workerid']}_{worker['testrunuid'][:8]}"


def _administer(url: str, statement: str) -> None:
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as connection:
            connection.execute(text(statement))
    finally:
        engine.dispose()


@pytest.fixture(scope="session")
def _migrated_schema() -> Iterator[SchemaState]:
    """One migrated schema for the whole process (one per xdist worker database).

    It lives here, not in ``database_support``: a fixture imported into test
    modules is registered once per module, and then it is built once per module.
    ``migrated_engine`` keeps it empty between tests; see ``database_support``.
    """
    database_url = require_database_url()
    schema = new_schema_name()
    migrate(database_url, schema)
    try:
        yield SchemaState(database_url, schema)
    finally:
        drop_schema(database_url, schema)
