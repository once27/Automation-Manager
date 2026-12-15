"""Startup schema-version check: unit and PostgreSQL integration tests."""

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from browserfleet_api.broker.config import BrokerConfigError
from browserfleet_api.db.schema_version import (
    SchemaVersionError,
    expected_head,
    verify_schema_is_current,
)
from browserfleet_api.main import app
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url

API_ROOT = Path(__file__).parents[1]
ALEMBIC_INI = API_ROOT / "alembic.ini"


@dataclass(frozen=True, slots=True)
class EmptySchema:
    engine: Engine
    url: str
    name: str


@pytest.fixture
def empty_schema() -> Iterator[EmptySchema]:
    """Provide an engine whose search_path is an empty temporary schema."""
    database_url = os.environ.get("BROWSERFLEET_TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip(
            "set BROWSERFLEET_TEST_DATABASE_URL to run PostgreSQL integration tests"
        )

    admin_engine = create_engine(database_url)
    schema = f"test_{uuid4().hex}"
    with admin_engine.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    # Only this schema on the path: the version table must not resolve elsewhere.
    url = (
        make_url(database_url)
        .update_query_dict({"options": f"-csearch_path={schema}"})
        .render_as_string(hide_password=False)
    )
    engine = create_engine(url)
    try:
        yield EmptySchema(engine=engine, url=url, name=schema)
    finally:
        engine.dispose()
        with admin_engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin_engine.dispose()


_UNREACHABLE_BROKER = "amqp://nobody:secret@127.0.0.1:1/"


def _migrate(schema: EmptySchema, revision: str) -> None:
    config = Config(str(ALEMBIC_INI))
    config.attributes["version_table_schema"] = schema.name
    with schema.engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, revision)
        connection.commit()


def _previous_revision() -> str:
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    head = script.get_revision(expected_head())
    assert head is not None and isinstance(head.down_revision, str)
    return head.down_revision


def test_migrations_have_exactly_one_head() -> None:
    config = Config(str(ALEMBIC_INI))
    assert ScriptDirectory.from_config(config).get_heads() == [expected_head()]


def test_check_passes_at_head(empty_schema: EmptySchema) -> None:
    _migrate(empty_schema, "head")

    verify_schema_is_current(empty_schema.engine)


def test_check_rejects_unmigrated_database(empty_schema: EmptySchema) -> None:
    with pytest.raises(SchemaVersionError, match="no applied migrations"):
        verify_schema_is_current(empty_schema.engine)


def test_check_rejects_database_behind_head(empty_schema: EmptySchema) -> None:
    previous = _previous_revision()
    _migrate(empty_schema, previous)

    with pytest.raises(SchemaVersionError) as raised:
        verify_schema_is_current(empty_schema.engine)

    message = str(raised.value)
    assert previous in message
    assert expected_head() in message
    assert "upgrade head" in message


def test_check_reports_unreachable_database_without_credentials() -> None:
    engine = create_engine(
        "postgresql+psycopg://audit-user:never-shown@127.0.0.1:1/missing",
        connect_args={"connect_timeout": 2},
    )
    try:
        with pytest.raises(SchemaVersionError) as raised:
            verify_schema_is_current(engine)
    finally:
        engine.dispose()

    assert "never-shown" not in str(raised.value)
    assert "audit-user" not in str(raised.value)


def test_api_refuses_to_start_on_stale_schema(
    empty_schema: EmptySchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    _migrate(empty_schema, _previous_revision())
    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", empty_schema.url)
    monkeypatch.setenv("BROWSERFLEET_RABBITMQ_URL", _UNREACHABLE_BROKER)

    with pytest.raises(SchemaVersionError), TestClient(app):
        pass


def test_api_starts_at_head(
    empty_schema: EmptySchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    _migrate(empty_schema, "head")
    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", empty_schema.url)
    # Nothing listens here: the API still starts and serves REST (D16).
    monkeypatch.setenv("BROWSERFLEET_RABBITMQ_URL", _UNREACHABLE_BROKER)

    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}


def test_api_refuses_to_start_without_a_broker_url(
    empty_schema: EmptySchema, monkeypatch: pytest.MonkeyPatch
) -> None:
    _migrate(empty_schema, "head")
    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", empty_schema.url)
    monkeypatch.delenv("BROWSERFLEET_RABBITMQ_URL", raising=False)

    with (
        pytest.raises(BrokerConfigError, match="BROWSERFLEET_RABBITMQ_URL"),
        TestClient(app),
    ):
        pass
