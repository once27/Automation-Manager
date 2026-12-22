"""SQLAlchemy engine and session factory helpers."""

from collections.abc import Callable, Mapping
from contextlib import suppress

from psycopg import Connection
from sqlalchemy import URL, Engine, event, make_url
from sqlalchemy import create_engine as sqlalchemy_create_engine
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

from browserfleet_api.structured_logs import hide_connection_text


class DatabaseURLError(ValueError):
    """The database URL cannot be used. The message never holds any of it."""

    def __init__(self) -> None:
        super().__init__(
            "BROWSERFLEET_DATABASE_URL is not a PostgreSQL URL that can be used; it "
            "must begin with postgresql+psycopg:// and special characters in the "
            "password must be percent-encoded"
        )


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


def _parse(database_url: str) -> URL:
    """Refuse a URL that cannot work, without the library's text, which quotes it."""
    try:
        url = make_url(database_url)
        url.get_dialect()
    except (ArgumentError, ValueError, ImportError):
        raise DatabaseURLError from None
    if url.get_backend_name() != "postgresql":
        raise DatabaseURLError
    if "@" in (url.host or ""):  # the rest of a password with an unescaped "@"
        raise DatabaseURLError
    # With a "/" or "?" after that "@", the rest is read as the database's name or an
    # option, which may hold an "@". That is accepted, but then an error that names the
    # host is not shown. In the raw text: the parser drops an option without a value.
    _, _, rest = database_url.partition("://")
    if url.password is None:
        after_host = rest.partition("/")[2] + rest.partition("?")[2]
    else:
        after_host = rest.partition(":")[2].partition("@")[2]
    hide_connection_text("@" in after_host)
    return url


def create_engine(
    database_url: str,
    *,
    engine_options: Mapping[str, object] | None = None,
) -> Engine:
    """Create a SQLAlchemy engine without connecting until first use.

    Raises ``DatabaseURLError`` for a URL that cannot be used.
    """
    url = _parse(database_url)
    # Parameters are job input. PostgreSQL's own text quotes it too, so logs never
    # show the text of a database error; this covers whatever prints one itself.
    options = {"hide_parameters": True, **(engine_options or {})}
    try:
        engine = sqlalchemy_create_engine(url, **options)
    except (ArgumentError, ValueError, ImportError):  # hosts and ports, "plugin"
        raise DatabaseURLError from None
    event.listen(engine, "connect", _use_utc)
    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a factory that leaves transaction boundaries to callers."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


_AFTER_COMMIT = "browserfleet_after_commit"


def run_after_commit(session: Session, action: Callable[[], None]) -> None:
    """Call ``action`` once this transaction has committed, and never otherwise.

    For log lines: an error in it is dropped, because the caller would take it for a
    failed commit. It must not use the session.
    """
    session.info.setdefault(_AFTER_COMMIT, []).append(action)


@event.listens_for(Session, "after_commit")
def _run_actions(session: Session) -> None:
    if session.in_nested_transaction():  # a savepoint: nothing is committed yet
        return
    for action in session.info.pop(_AFTER_COMMIT, []):
        with suppress(Exception):  # the commit has succeeded
            action()


@event.listens_for(Session, "after_soft_rollback")
def _drop_actions(session: Session, _previous: SessionTransaction) -> None:
    # Also of a savepoint, which may drop too much. Nothing here uses savepoints.
    session.info.pop(_AFTER_COMMIT, None)


@event.listens_for(Session, "after_transaction_end")
def _forget_actions(session: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is None:  # closed without a commit
        session.info.pop(_AFTER_COMMIT, None)
