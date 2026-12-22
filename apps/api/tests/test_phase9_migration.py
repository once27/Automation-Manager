"""The retention migration is additive and can be taken back."""

import os
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, create_engine, inspect, text

REVISION = "d4f8a1c6e937"
ALEMBIC_INI = Path(__file__).parents[1] / "alembic.ini"
INDEX = "ix_artifacts_retention_until"


@pytest.fixture
def connection() -> Iterator[Connection]:
    """A connection whose search path is an empty schema of its own."""
    url = os.environ.get("BROWSERFLEET_TEST_DATABASE_URL")
    if url is None:
        pytest.skip(
            "set BROWSERFLEET_TEST_DATABASE_URL to run PostgreSQL integration tests"
        )
    schema = f"test_{uuid4().hex}"
    admin = create_engine(url)
    with admin.begin() as setup:
        setup.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    engine = create_engine(
        url, connect_args={"options": f"-csearch_path={schema},public"}
    )
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()
        with admin.begin() as teardown:
            teardown.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()


def _present(connection: Connection) -> tuple[bool, bool, bool]:
    inspector = inspect(connection)
    inspector.clear_cache()
    columns = {column["name"] for column in inspector.get_columns("tenants")}
    indexes = {index["name"] for index in inspector.get_indexes("artifacts")}
    # Nullable and without a default, so no existing artifact is rewritten.
    bucket = any(
        column["name"] == "bucket" and column["nullable"] and column["default"] is None
        for column in inspector.get_columns("artifacts")
    )
    return "artifact_retention_days" in columns, INDEX in indexes, bucket


def test_retention_migration_goes_up_down_and_up(connection: Connection) -> None:
    schema = connection.execute(text("SELECT current_schema()")).scalar_one()
    config = Config(str(ALEMBIC_INI))
    config.attributes.update(connection=connection, version_table_schema=schema)
    scripts = ScriptDirectory.from_config(config)
    assert len(scripts.get_heads()) == 1
    revision = scripts.get_revision(REVISION)
    assert revision is not None and isinstance(revision.down_revision, str)
    before = revision.down_revision

    command.upgrade(config, before)
    connection.execute(
        text("INSERT INTO tenants (id, name, slug) VALUES (:id, 'T', 'kept')"),
        {"id": uuid4()},
    )
    connection.commit()
    assert _present(connection) == (False, False, False)

    command.upgrade(config, REVISION)
    assert _present(connection) == (True, True, True)
    # The rows that were there keep everything, as before.
    row = connection.execute(text("SELECT slug, artifact_retention_days FROM tenants"))
    assert row.all() == [("kept", None)]
    connection.commit()

    command.downgrade(config, before)
    assert _present(connection) == (False, False, False)
    slugs = connection.execute(text("SELECT slug FROM tenants")).scalars().all()
    assert slugs == ["kept"]
    connection.commit()

    command.upgrade(config, "head")
    command.check(config)
    assert _present(connection) == (True, True, True)
