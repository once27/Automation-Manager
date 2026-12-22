"""The shared test schema stays clean, and the guard says so when it does not."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from browserfleet_api.db.models import Tenant
from database_support import (
    SchemaState,
    drop_schema,
    fingerprint,
    fresh_migrated_engine,
    head_revision,
    migrated_engine,
    problems,
    reset,
    table_names,
)
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

__all__ = ["fresh_migrated_engine", "migrated_engine"]


def _url() -> str:
    return os.environ["BROWSERFLEET_TEST_DATABASE_URL"]


def _schema(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(connection.scalar(text("SELECT current_schema()")))


def _add_tenant(engine: Engine) -> None:
    with Session(engine) as session:
        session.add(Tenant(name="Tenant", slug="tenant-self-test", status="active"))
        session.commit()


def _rows(engine: Engine) -> dict[str, int]:
    found: dict[str, int] = {}
    with engine.connect() as connection:
        for name in table_names(_url(), _schema(engine)):
            count = connection.scalar(text(f'SELECT count(*) FROM "{name}"'))
            if count:
                found[name] = int(count)
    return found


def test_reset_empties_every_table_and_keeps_the_version(
    migrated_engine: Engine,
) -> None:
    _add_tenant(migrated_engine)
    assert _rows(migrated_engine) == {"tenants": 1}

    reset(_url(), _schema(migrated_engine))

    assert _rows(migrated_engine) == {}
    with migrated_engine.connect() as connection:
        version = connection.scalars(text("SELECT version_num FROM alembic_version"))
        assert version.all() == [head_revision()]


def test_the_guard_reports_rows_left_by_an_earlier_test(
    fresh_migrated_engine: Engine,
) -> None:
    schema = _schema(fresh_migrated_engine)
    state = SchemaState(_url(), schema)
    assert problems(_url(), schema, state.fingerprint) == []

    _add_tenant(fresh_migrated_engine)

    assert problems(_url(), schema, state.fingerprint) == ["table tenants has rows"]


def test_the_guard_reports_a_changed_version(fresh_migrated_engine: Engine) -> None:
    schema = _schema(fresh_migrated_engine)
    state = SchemaState(_url(), schema)
    with fresh_migrated_engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = 'older'"))

    assert problems(_url(), schema, state.fingerprint) == [
        "version is ['older'], not the head"
    ]


def test_the_guard_reports_a_changed_schema_and_rebuild_repairs_it(
    fresh_migrated_engine: Engine,
) -> None:
    schema = _schema(fresh_migrated_engine)
    state = SchemaState(_url(), schema)
    with fresh_migrated_engine.begin() as connection:
        connection.execute(text("ALTER TABLE tenants ADD COLUMN extra integer"))
        connection.execute(text("CREATE INDEX ix_self_test ON jobs (created_at)"))
    assert fingerprint(_url(), schema) != state.fingerprint
    assert problems(_url(), schema, state.fingerprint) == [
        "the columns, indexes or constraints changed"
    ]

    fresh_migrated_engine.dispose()
    state.rebuild()

    assert problems(_url(), schema, state.fingerprint) == []
    drop_schema(_url(), schema)  # the fixture drops it again, harmlessly


def test_a_lock_that_is_never_released_fails_the_reset_and_names_the_session(
    fresh_migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("database_support.LOCK_TIMEOUT", "300ms")
    schema = _schema(fresh_migrated_engine)
    with fresh_migrated_engine.connect() as holder:
        holder.execute(text("SELECT count(*) FROM tenants"))
        with pytest.raises(RuntimeError, match="still uses it") as caught:
            reset(_url(), schema)
        assert "pid" in str(caught.value)


_LEAKING_TESTS = """
import database_support
from browserfleet_api.db.models import Tenant
from database_support import migrated_engine
from sqlalchemy.orm import Session

__all__ = ["migrated_engine"]


def test_leaks_a_row(monkeypatch, migrated_engine):
    # Teardown that does not empty the tables: what a late write looks like.
    # (monkeypatch is asked for first so it is undone after the engine's teardown.)
    monkeypatch.setattr(database_support, "reset", lambda *args: None)
    with Session(migrated_engine) as session:
        session.add(Tenant(name="T", slug="tenant-leak", status="active"))
        session.commit()


def test_after_the_leak(migrated_engine):
    pass


def test_after_the_rebuild(migrated_engine):
    pass
"""


def test_a_row_left_by_one_test_fails_the_next_and_the_one_after_is_clean(
    tmp_path: Path,
) -> None:
    tests = Path(__file__).parent
    (tmp_path / "test_leaks.py").write_text(_LEAKING_TESTS, encoding="utf-8")
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "conftest",
            "-p",
            "no:xdist",
            "-q",
            "-rE",
            "--rootdir",
            str(tmp_path),
            str(tmp_path),
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                [str(tests), str(tests.parent), os.environ.get("PYTHONPATH", "")]
            ),
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    out = done.stdout
    assert "1 passed" in out or "2 passed" in out, out
    assert "1 error" in out, out
    assert "ERROR test_leaks.py::test_after_the_leak" in out, out
    assert "table tenants has rows" in out, out
    assert "The test that ran before: test_leaks.py::test_leaks_a_row" in out, out
