"""Verify that the database schema matches the migrations shipped with the code."""

from pathlib import Path

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"

_UPGRADE_HINT = (
    "Apply migrations with: uv run --project apps/api alembic "
    "-c apps/api/alembic.ini upgrade head"
)


class SchemaVersionError(RuntimeError):
    """The database schema is not at the migration head this code expects."""


def expected_head(migrations_dir: Path = MIGRATIONS_DIR) -> str:
    """Return the single Alembic head revision of the bundled migrations."""
    config = Config()
    config.set_main_option("script_location", str(migrations_dir))
    heads = ScriptDirectory.from_config(config).get_heads()
    if len(heads) != 1:
        raise SchemaVersionError(
            f"Expected exactly one migration head, found {len(heads)}: "
            f"{sorted(heads)}. Merge the migration branches before starting."
        )
    return heads[0]


def verify_schema_is_current(engine: Engine, migrations_dir: Path = MIGRATIONS_DIR) -> None:
    """Raise ``SchemaVersionError`` unless the database is at the migration head.

    The error messages never include the database URL or credentials.
    """
    head = expected_head(migrations_dir)
    try:
        with engine.connect() as connection:
            current = MigrationContext.configure(connection).get_current_heads()
    except SQLAlchemyError as error:
        raise SchemaVersionError(
            "Could not read the database schema version; check that PostgreSQL "
            "is reachable and BROWSERFLEET_DATABASE_URL is correct."
        ) from error

    if not current:
        raise SchemaVersionError(
            f"The database has no applied migrations; expected revision {head}. "
            f"{_UPGRADE_HINT}"
        )
    if current != (head,):
        raise SchemaVersionError(
            f"The database schema is at revision {', '.join(current)} but this "
            f"code expects {head}. {_UPGRADE_HINT}"
        )
