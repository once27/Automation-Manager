"""Shared pytest configuration for the API test suite."""

import os

import pytest

_FALSE_VALUES = frozenset({"", "0", "false", "no", "off"})


def pytest_configure(config: pytest.Config) -> None:
    """Fail CI runs that would otherwise skip the PostgreSQL integration tests.

    Locally, the integration tests skip when ``BROWSERFLEET_TEST_DATABASE_URL`` is
    unset so the suite runs without Docker. In CI (GitHub Actions sets
    ``CI=true``), a missing database must fail the run, not silently pass it.
    """
    del config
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
