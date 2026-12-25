"""The migration that lets an operator allow traces for a tenant."""

from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from database_support import ALEMBIC_INI, fresh_migrated_engine
from sqlalchemy import Connection, Engine, inspect, text

__all__ = ["fresh_migrated_engine"]

REVISION = "f3b6d0a9c471"


def _has_column(connection: Connection) -> bool:
    inspector = inspect(connection)
    inspector.clear_cache()
    found = {column["name"] for column in inspector.get_columns("tenants")}
    connection.commit()
    return "capture_traces" in found


def test_no_existing_tenant_is_allowed_traces(fresh_migrated_engine: Engine) -> None:
    with fresh_migrated_engine.connect() as connection:
        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
        connection.commit()
        config = Config(str(ALEMBIC_INI))
        config.attributes.update(connection=connection, version_table_schema=schema)
        scripts = ScriptDirectory.from_config(config)
        assert len(scripts.get_heads()) == 1
        revision = scripts.get_revision(REVISION)
        assert revision is not None and isinstance(revision.down_revision, str)

        command.downgrade(config, revision.down_revision)
        connection.commit()
        assert not _has_column(connection)
        connection.execute(
            text("INSERT INTO tenants (id, name, slug) VALUES (:id, 'T', 'kept')"),
            {"id": uuid4()},
        )
        connection.commit()

        command.upgrade(config, "head")
        command.check(config)
        connection.commit()
        assert _has_column(connection)
        rows = connection.execute(text("SELECT slug, capture_traces FROM tenants"))
        assert rows.all() == [("kept", False)]
