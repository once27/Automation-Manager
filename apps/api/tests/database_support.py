"""The PostgreSQL schema the integration tests share, and how it is kept clean.

Migrating is the slow part of a database test (11 migrations and a drift check,
1.5 s idle and 4 to 5 s under load). So each pytest process migrates one schema
once (the session fixture ``_migrated_schema`` in ``conftest.py``), and every test
that asks for ``migrated_engine`` gets an engine on it, empty:

* setup checks, in one pass, that the schema is still the migrated one (version is
  the head, the columns, indexes and constraints are unchanged) and that every
  table is empty. If not, it drops and rebuilds the schema and fails the test with
  the name of the test that ran before (the pollution is that test's);
* teardown disposes the engine and truncates every table (``RESTART IDENTITY
  CASCADE``) with a lock timeout. A lock wait means something is still writing
  after its test (a thread, a subprocess): the teardown fails and lists the
  sessions that hold the tables.

A test that changes the schema or the version (a downgrade, a hand-set revision)
uses ``fresh_migrated_engine``, which migrates a schema of its own and drops it.

``_migrated_schema`` must stay in ``conftest.py``: a fixture imported into a test
module is registered again for each module, and then it is built once per module.
``migrated_engine`` and ``fresh_migrated_engine`` are imported into test modules
with ``# noqa: F401`` and only ask for it by name.
"""

import os
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, pool, text

API_ROOT = Path(__file__).parents[1]
ALEMBIC_INI = API_ROOT / "alembic.ini"

# Not reset: it holds the revision the guard checks.
VERSION_TABLE = "alembic_version"
LOCK_TIMEOUT = "5s"

# The name of the test whose teardown ran last in this process, for the failure message.
_previous_test = "(none yet)"

_FINGERPRINT = """
SELECT md5(coalesce(string_agg(item, '|' ORDER BY item), '')) FROM (
    SELECT 'column ' || c.relname || '.' || a.attname || ' '
           || format_type(a.atttypid, a.atttypmod) || ' ' || a.attnotnull::text
           || ' ' || coalesce(pg_get_expr(d.adbin, d.adrelid), '') AS item
    FROM pg_attribute a
    JOIN pg_class c ON c.oid = a.attrelid
    LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
    WHERE c.relnamespace = to_regnamespace(:schema) AND c.relkind = 'r'
      AND a.attnum > 0 AND NOT a.attisdropped
  UNION ALL
    SELECT 'index ' || pg_get_indexdef(i.indexrelid)
    FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    WHERE c.relnamespace = to_regnamespace(:schema)
  UNION ALL
    SELECT 'constraint ' || t.relname || ' ' || k.conname || ' '
           || pg_get_constraintdef(k.oid)
    FROM pg_constraint k JOIN pg_class t ON t.oid = k.conrelid
    WHERE t.relnamespace = to_regnamespace(:schema)
) AS items
"""


def require_database_url() -> str:
    """The database tests use, or a skip when none is set."""
    url = os.environ.get("BROWSERFLEET_TEST_DATABASE_URL")
    if url is None:
        pytest.skip(
            "set BROWSERFLEET_TEST_DATABASE_URL to run PostgreSQL integration tests"
        )
    return url


def schema_engine(database_url: str, schema: str) -> Engine:
    """An engine whose connections see ``schema`` first, then ``public``."""
    return create_engine(
        database_url, connect_args={"options": f"-csearch_path={schema},public"}
    )


def _admin_engine(database_url: str, schema: str | None = None) -> Engine:
    """An engine with no pool: nothing it opens outlives its ``with`` block."""
    if schema is None:
        return create_engine(database_url, poolclass=pool.NullPool)
    return create_engine(
        database_url,
        poolclass=pool.NullPool,
        connect_args={"options": f"-csearch_path={schema},public"},
    )


def _config(schema: str) -> Config:
    config = Config(str(ALEMBIC_INI))
    config.attributes["version_table_schema"] = schema
    return config


def head_revision() -> str:
    head = ScriptDirectory.from_config(Config(str(ALEMBIC_INI))).get_current_head()
    assert head is not None
    return head


def migrate(database_url: str, schema: str) -> None:
    """Create ``schema``, upgrade it to the head and check the models for drift."""
    admin = _admin_engine(database_url)
    try:
        with admin.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    finally:
        admin.dispose()
    engine = schema_engine(database_url, schema)
    config = _config(schema)
    try:
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            command.check(config)
    finally:
        engine.dispose()


def drop_schema(database_url: str, schema: str) -> None:
    admin = _admin_engine(database_url)
    try:
        with admin.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    finally:
        admin.dispose()


def new_schema_name() -> str:
    return f"test_{uuid4().hex}"


def table_names(database_url: str, schema: str) -> list[str]:
    """Every table the reset empties (all but the version table)."""
    admin = _admin_engine(database_url)
    try:
        with admin.connect() as connection:
            return list(
                connection.execute(
                    text(
                        "SELECT tablename FROM pg_tables WHERE schemaname = :schema "
                        "AND tablename <> :version ORDER BY tablename"
                    ),
                    {"schema": schema, "version": VERSION_TABLE},
                ).scalars()
            )
    finally:
        admin.dispose()


def fingerprint(database_url: str, schema: str) -> str:
    """A hash of the columns, indexes and constraints of ``schema``."""
    admin = _admin_engine(database_url, schema)
    try:
        with admin.connect() as connection:
            return connection.execute(
                text(_FINGERPRINT), {"schema": schema}
            ).scalar_one()
    finally:
        admin.dispose()


def problems(database_url: str, schema: str, expected_fingerprint: str) -> list[str]:
    """Why ``schema`` is not the empty, migrated schema a test expects."""
    found: list[str] = []
    admin = _admin_engine(database_url, schema)
    try:
        with admin.connect() as connection:
            version = (
                connection.execute(text(f"SELECT version_num FROM {VERSION_TABLE}"))
                .scalars()
                .all()
            )
            if version != [head_revision()]:
                found.append(f"version is {version}, not the head")
            tables = table_names(database_url, schema)
            if tables:
                union = " UNION ALL ".join(
                    f"SELECT '{name}' WHERE EXISTS (SELECT 1 FROM \"{name}\")"
                    for name in tables
                )
                found.extend(
                    f"table {name} has rows"
                    for name in connection.execute(text(union)).scalars()
                )
    finally:
        admin.dispose()
    if fingerprint(database_url, schema) != expected_fingerprint:
        found.append("the columns, indexes or constraints changed")
    return found


def reset(database_url: str, schema: str) -> None:
    """Empty every table. Fails, naming the sessions, if one cannot be locked."""
    tables = table_names(database_url, schema)
    if not tables:
        return
    listed = ", ".join(f'"{schema}"."{name}"' for name in tables)
    admin = _admin_engine(database_url)
    try:
        with admin.connect() as connection:
            try:
                with connection.begin():
                    connection.exec_driver_sql(
                        f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"
                    )
                    connection.exec_driver_sql(
                        f"TRUNCATE {listed} RESTART IDENTITY CASCADE"
                    )
            except Exception as error:
                raise RuntimeError(
                    f"could not empty schema {schema} within {LOCK_TIMEOUT}: something "
                    "still uses it after its test ended (a thread or a subprocess). "
                    f"{blocking_sessions(database_url, schema)}"
                ) from error
    finally:
        admin.dispose()


def blocking_sessions(database_url: str, schema: str) -> str:
    admin = _admin_engine(database_url)
    try:
        with admin.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT DISTINCT a.pid, a.state, left(a.query, 120) "
                    "FROM pg_stat_activity a JOIN pg_locks l ON l.pid = a.pid "
                    "JOIN pg_class c ON c.oid = l.relation "
                    "WHERE c.relnamespace = to_regnamespace(:schema) "
                    "AND a.pid <> pg_backend_pid()"
                ),
                {"schema": schema},
            ).all()
    finally:
        admin.dispose()
    return "Sessions holding its tables: " + (
        "; ".join(f"pid {pid} {state}: {query}" for pid, state, query in rows)
        or "none found any more"
    )


class SchemaState:
    """What a process knows about its shared schema: the name and the fingerprint."""

    def __init__(self, database_url: str, schema: str) -> None:
        self.database_url = database_url
        self.schema = schema
        self.fingerprint = fingerprint(database_url, schema)

    def rebuild(self) -> None:
        drop_schema(self.database_url, self.schema)
        migrate(self.database_url, self.schema)
        self.fingerprint = fingerprint(self.database_url, self.schema)


@pytest.fixture
def migrated_engine(
    request: pytest.FixtureRequest, _migrated_schema: SchemaState
) -> Iterator[Engine]:
    """An engine on the migrated schema of this process, with every table empty."""
    global _previous_test
    state = _migrated_schema
    found = problems(state.database_url, state.schema, state.fingerprint)
    if found:
        # Rebuild, so the next test starts clean, and fail this one: the pollution
        # came from the test before it (a thread, a subprocess or a changed schema),
        # and a rebuild alone would hide it as a silent cost.
        state.rebuild()
        pytest.fail(
            f"the shared test schema was not clean ({'; '.join(found)}). It has been "
            f"rebuilt. The test that ran before: {_previous_test}",
            pytrace=False,
        )
    engine = schema_engine(state.database_url, state.schema)
    try:
        yield engine
    finally:
        _previous_test = request.node.nodeid
        engine.dispose()
        reset(state.database_url, state.schema)


@pytest.fixture
def fresh_migrated_engine() -> Iterator[Engine]:
    """A schema of its own, migrated and dropped for this test.

    For tests that change the schema or the version.
    """
    database_url = require_database_url()
    schema = new_schema_name()
    migrate(database_url, schema)
    engine = schema_engine(database_url, schema)
    try:
        yield engine
    finally:
        engine.dispose()
        drop_schema(database_url, schema)
