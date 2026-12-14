"""SQLAlchemy engine and session factory helpers."""

from collections.abc import Mapping

from psycopg import Connection
from sqlalchemy import Engine, event
from sqlalchemy import create_engine as sqlalchemy_create_engine
from sqlalchemy.orm import Session, sessionmaker


def _use_utc(connection: Connection, _record: object) -> None:
    """Pin the session time zone, which decides how stored timestamps read back.

    Outside UTC, a value near year 1 or 9999 converts to a year that Python's
    datetime cannot hold. A SET outranks PGTZ, which connection options do not,
    and runs in autocommit so that the pool's rollback cannot undo it.
    """
    autocommit = connection.autocommit
    connection.autocommit = True
    connection.execute("SET TIME ZONE 'UTC'")
    connection.autocommit = autocommit


def create_engine(
    database_url: str,
    *,
    engine_options: Mapping[str, object] | None = None,
) -> Engine:
    """Create a SQLAlchemy engine without connecting until first use."""
    engine = sqlalchemy_create_engine(database_url, **(dict(engine_options or {})))
    event.listen(engine, "connect", _use_utc)
    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a factory that leaves transaction boundaries to callers."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
