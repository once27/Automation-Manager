"""The migrations for persistent browser sessions."""

from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from database_support import ALEMBIC_INI, fresh_migrated_engine
from sqlalchemy import Connection, Engine, inspect, text

__all__ = ["fresh_migrated_engine"]

BEFORE = "d8b2f5e0a794"
# The drift check compares neither conditions nor whether an index is valid.
PARTIAL = {
    "ix_jobs_tenant_session": (
        "jobs USING btree (tenant_id, session_id) WHERE (session_id IS NOT NULL)"
    ),
    "uq_session_snapshots_one_current": (
        "session_snapshots USING btree (tenant_id, session_id) "
        "WHERE ((status)::text = 'current'::text)"
    ),
}


def _partial_indexes(connection: Connection) -> dict[str, str]:
    rows = connection.execute(
        text(
            "SELECT c.relname, pg_get_indexdef(i.indexrelid), i.indisvalid"
            " FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid"
            " WHERE c.relnamespace = to_regnamespace(current_schema())"
            " AND c.relname = ANY(:names)"
        ),
        {"names": list(PARTIAL)},
    ).all()
    schema = connection.execute(text("SELECT current_schema()")).scalar_one()
    connection.commit()
    assert all(valid for _, _, valid in rows)
    return {
        name: definition.partition(" ON ")[2].replace(f"{schema}.", "")
        for name, definition, _ in rows
    }


def test_it_goes_down_and_up_and_keeps_a_saved_state(
    fresh_migrated_engine: Engine,
) -> None:
    with fresh_migrated_engine.connect() as connection:
        schema = connection.execute(text("SELECT current_schema()")).scalar_one()
        connection.commit()
        config = Config(str(ALEMBIC_INI))
        config.attributes.update(connection=connection, version_table_schema=schema)
        assert _partial_indexes(connection) == PARTIAL

        ids = {"t": uuid4(), "s": uuid4(), "a": uuid4(), "r": uuid4()}
        for statement in (
            "INSERT INTO tenants (id, name, slug) VALUES (:t, 'T', 'kept')",
            (
                "INSERT INTO browser_sessions"
                " (id, tenant_id, name, browser, session_mode)"
                " VALUES (:s, :t, 'n', 'chromium', 'persistent')"
            ),
            (
                "INSERT INTO session_snapshots (id, tenant_id, session_id, generation,"
                " version, status, object_key, key_id, attempt_id)"
                " VALUES (:r, :t, :s, 1, 1, 'current', 'k', 'k1', :a)"
            ),
        ):
            connection.execute(text(statement), ids)
        connection.commit()

        with pytest.raises(RuntimeError, match="saved state"):
            command.downgrade(config, BEFORE)
        connection.rollback()
        connection.execute(text("DELETE FROM session_snapshots"))
        connection.commit()

        command.downgrade(config, BEFORE)
        connection.commit()
        assert "session_snapshots" not in inspect(connection).get_table_names(schema)
        assert _partial_indexes(connection) == {}

        command.upgrade(config, "head")
        command.check(config)
        connection.commit()
        assert _partial_indexes(connection) == PARTIAL
