"""Prove that a PostgreSQL backup can be restored, with throwaway data.

    uv run --all-packages python scripts/backup/check_restore.py

It creates two temporary databases on the server in BROWSERFLEET_DATABASE_URL (the
user needs CREATEDB), migrates the first and puts a row in every table, dumps it,
restores the dump into the second and compares the two: rows, content, columns,
indexes, constraints, sequences, views, triggers, functions and types of every schema,
and the schema version. It does not compare owners, grants, row security, extensions or
comments. Then it signs in to the restored copy with an API key and a worker credential,
through the API's own code. Exit code 1, and a line per problem, when anything differs.

It tests the procedure of LOCAL_DEVELOPMENT.md ("Back up and restore PostgreSQL"),
not a backup of yours. The database named in the URL is never opened: each new
connection is asked which database it is in before it is used, and a setting that could
lead it elsewhere is refused. Only databases this run created are dropped. A killed run
leaves its own behind, named ``bf_restore_check_...``.

``pg_dump`` and ``pg_restore`` run inside the container that publishes the server's
port (the Compose one, or CI's service), so their version is the server's.
"""

import argparse
import hashlib
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, Self
from uuid import uuid4

API_ROOT = Path(__file__).resolve().parents[2] / "apps" / "api"
sys.path.insert(0, str(API_ROOT))

from alembic import command
from alembic.config import Config
from browserfleet_api.db import models
from browserfleet_api.db.schema_version import (
    MIGRATIONS_DIR,
    SchemaVersionError,
    verify_schema_is_current,
)
from browserfleet_api.db.session import (
    DatabaseURLError,
    create_engine,
    create_session_factory,
)
from browserfleet_api.main import app
from browserfleet_api.workers.service import (
    WorkerAuthenticationError,
    authenticate_worker,
)
from fastapi.testclient import TestClient
from psycopg import Connection as DriverConnection
from sqlalchemy import Connection, Engine, event, make_url, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

CLIENT_TIMEOUT_SECONDS = 120
# What pg_dump -Fc writes first.
DUMP_MAGIC = b"PGDMP"

# The rest of a URL that may be used: how to connect, never where to. The driver lets an
# option such as "dbname", "service" or "options" win over the URL's own database.
SAFE_URL_OPTIONS = frozenset(
    {
        "application_name",
        "channel_binding",
        "connect_timeout",
        "gssencmode",
        "sslcert",
        "sslcrl",
        "sslkey",
        "sslmode",
        "sslrootcert",
    }
)
# libpq reads these although the URL names a host and a database. Others, such as
# PGDATABASE, only fill in what the URL leaves out, which is nothing.
UNSAFE_VARIABLES = ("PGHOSTADDR", "PGOPTIONS", "PGSERVICE")

_OWN_SCHEMAS = """
WITH own AS (
    SELECT oid, nspname FROM pg_namespace
    WHERE nspname <> 'information_schema' AND nspname NOT LIKE 'pg\\_%'
)
"""
# A name is written with its schema unless that is public.
_TABLES = f"""{_OWN_SCHEMAS}
SELECT c.oid::regclass::text FROM pg_class c JOIN own ON own.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p') ORDER BY 1
"""
_DEFINITIONS = f"""{_OWN_SCHEMAS}
SELECT 'schema ' || nspname FROM own
UNION ALL
SELECT 'column ' || c.oid::regclass::text || '.' || a.attname || ' '
       || format_type(a.atttypid, a.atttypmod)
       || CASE WHEN a.attnotnull THEN ' NOT NULL' ELSE '' END
       || coalesce(' DEFAULT ' || pg_get_expr(d.adbin, d.adrelid), '')
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN own ON own.oid = c.relnamespace
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE c.relkind IN ('r', 'p', 'f', 'c') AND a.attnum > 0 AND NOT a.attisdropped
UNION ALL
SELECT 'index ' || pg_get_indexdef(i.indexrelid)
       || CASE WHEN i.indisvalid THEN '' ELSE ' INVALID' END
FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
JOIN own ON own.oid = c.relnamespace
UNION ALL
SELECT 'constraint '
       || CASE WHEN k.conrelid <> 0 THEN k.conrelid::regclass::text
               ELSE k.contypid::regtype::text END
       || '.' || k.conname || ' ' || pg_get_constraintdef(k.oid)
FROM pg_constraint k JOIN own ON own.oid = k.connamespace
UNION ALL
SELECT 'sequence ' || format('%I.%I', schemaname, sequencename)::regclass::text
       || ' at ' || coalesce(last_value::text, 'its start')
FROM pg_sequences JOIN own ON own.nspname = schemaname
UNION ALL
SELECT 'view ' || c.oid::regclass::text || ' ' || pg_get_viewdef(c.oid)
FROM pg_class c JOIN own ON own.oid = c.relnamespace
WHERE c.relkind IN ('v', 'm')
UNION ALL
SELECT 'trigger ' || pg_get_triggerdef(t.oid) || ' enabled ' || t.tgenabled::text
FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
JOIN own ON own.oid = c.relnamespace
WHERE NOT t.tgisinternal
UNION ALL
SELECT 'function ' || CASE WHEN p.prokind = 'a' THEN p.oid::regprocedure::text
                           ELSE pg_get_functiondef(p.oid) END
FROM pg_proc p JOIN own ON own.oid = p.pronamespace
UNION ALL
SELECT 'type ' || t.oid::regtype::text || ' ' || t.typtype::text || ' '
       || CASE WHEN t.typbasetype <> 0
               THEN format_type(t.typbasetype, t.typtypmod) ELSE '' END
       || CASE WHEN t.typnotnull THEN ' NOT NULL' ELSE '' END
       || coalesce(' DEFAULT ' || t.typdefault, '')
       || coalesce((SELECT string_agg(quote_literal(e.enumlabel), ', '
                                      ORDER BY e.enumsortorder)
                    FROM pg_enum e WHERE e.enumtypid = t.oid), '')
FROM pg_type t JOIN own ON own.oid = t.typnamespace
LEFT JOIN pg_class c ON c.oid = t.typrelid
WHERE t.typtype IN ('d', 'e', 'r') OR c.relkind = 'c'
"""


class CheckFailed(Exception):
    """The backup, the restore or the comparison did not work. Holds no secret."""


@dataclass(frozen=True, slots=True)
class TableContent:
    rows: int
    digest: str


@dataclass(frozen=True, slots=True)
class Snapshot:
    tables: dict[str, TableContent]
    definitions: frozenset[str]


@dataclass(frozen=True, slots=True)
class Credentials:
    api_key: str
    revoked_api_key: str
    worker_credential: str


class Server:
    """The PostgreSQL server, and its client programs inside its own container."""

    def __init__(self, database_url: str, container: str | None = None) -> None:
        create_engine(database_url).dispose()  # refuses a URL that cannot be used
        url = make_url(database_url)
        # Named without what was found: an unescaped "?" in a password makes the rest
        # of it look like an option.
        if not SAFE_URL_OPTIONS.issuperset(url.query):
            raise CheckFailed(
                "BROWSERFLEET_DATABASE_URL has an option that could lead to another "
                f"database; allowed are {', '.join(sorted(SAFE_URL_OPTIONS))}"
            )
        if not url.host:
            raise CheckFailed("BROWSERFLEET_DATABASE_URL names no host")
        if found := [name for name in UNSAFE_VARIABLES if name in os.environ]:
            raise CheckFailed(
                f"unset {', '.join(found)}: it could lead to another database or server"
            )
        self._url = url.set(port=url.port or 5432)
        self.container = container or _container_publishing(url.port or 5432)

    def engine(self, database: str) -> Engine:
        url = self._url.set(database=database)
        return only_in(
            create_engine(url.render_as_string(hide_password=False)), database
        )

    def administer(self, statement: str) -> None:
        engine = self.engine("postgres")
        try:
            with engine.connect() as connection:
                connection.execution_options(isolation_level="AUTOCOMMIT")
                connection.exec_driver_sql(statement)
        finally:
            engine.dispose()

    def version(self) -> str:
        engine = self.engine("postgres")
        try:
            with engine.connect() as connection:
                shown = connection.exec_driver_sql("SHOW server_version").scalar_one()
        finally:
            engine.dispose()
        return str(shown).split()[0]

    def client(
        self,
        program: str,
        *arguments: str,
        stdin: BinaryIO | int = subprocess.DEVNULL,
        stdout: BinaryIO | int = subprocess.PIPE,
    ) -> str:
        """Run a client program in the container; returns what it printed to a pipe.

        Any exit code but 0 is a failure. The password goes through the environment:
        Docker is told only the variable's name.
        """
        try:
            done = subprocess.run(
                ["docker", "exec", "-i", "-e", "PGPASSWORD", self.container,
                 program, *arguments],
                env={**os.environ, "PGPASSWORD": self._url.password or ""},
                stdin=stdin,
                stdout=stdout,
                stderr=subprocess.PIPE,
                timeout=CLIENT_TIMEOUT_SECONDS,
                check=False,
            )  # fmt: skip
        except subprocess.TimeoutExpired:
            raise CheckFailed(
                f"{program} did not end within {CLIENT_TIMEOUT_SECONDS} s"
            ) from None
        if done.returncode != 0:
            reason = done.stderr.decode("utf-8", "replace").strip()
            raise CheckFailed(f"{program} failed (exit {done.returncode}): {reason}")
        return (done.stdout or b"").decode("utf-8", "replace")

    @property
    def user(self) -> str:
        return self._url.username or "postgres"


def only_in(engine: Engine, database: str) -> Engine:
    """Make each new connection prove that it is in this database, before its use."""

    def ask(connection: DriverConnection, _record: object) -> None:
        # The server's answer: the driver only repeats what it was told.
        row = connection.execute("SELECT current_database()").fetchone()
        connection.rollback()
        found = row[0] if row else None
        if found != database:
            connection.close()
            raise CheckFailed(f"connected to {found}, not to {database}; stopped")

    event.listen(engine, "connect", ask)
    return engine


def _container_publishing(port: int) -> str:
    """The one container behind a port of this machine.

    If it is another server than the URL's, pg_dump does not find the database there
    (its name is random) and the check fails.
    """
    if shutil.which("docker") is None:
        raise CheckFailed("docker is not installed; pg_dump runs in the container")
    listed = subprocess.run(
        ["docker", "ps", "--filter", f"publish={port}", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        timeout=CLIENT_TIMEOUT_SECONDS,
        check=False,
    )
    if listed.returncode != 0:
        raise CheckFailed(f"docker ps failed: {listed.stderr.strip()}")
    names = listed.stdout.split()
    if len(names) != 1:
        raise CheckFailed(
            f"expected one container publishing port {port}, found {names or 'none'}; "
            "name the PostgreSQL container with --container"
        )
    return names[0]


class TemporaryDatabases:
    """Databases this run creates, and the only ones it ever drops."""

    def __init__(self, server: Server) -> None:
        self._server = server
        self._prefix = f"bf_restore_check_{secrets.token_hex(6)}"
        self._created: list[str] = []

    def create(self, role: str) -> str:
        name = f"{self._prefix}_{role}"
        # Fails if the name exists, so what is in the list is this run's.
        # template0: nothing a site added to template1 can hide a missing part.
        self._server.administer(f'CREATE DATABASE "{name}" TEMPLATE template0')
        self._created.append(name)
        return name

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        left: list[str] = []
        for name in self._created:
            try:
                self._server.administer(
                    f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'
                )
            except (CheckFailed, SQLAlchemyError) as failed:
                left.append(f"{name} ({explain(failed)})")
        if left:
            said = f"not dropped, do it by hand: {', '.join(left)}"
            if error is None:
                raise CheckFailed(said)
            error.add_note(said)  # beside what went wrong first, not in its place


def explain(error: BaseException) -> str:
    """What an error says, with its notes and without SQLAlchemy's additions."""
    shown = str(error)
    if isinstance(error, SQLAlchemyError):
        # The driver's own text: no password, but it may name the host and the user.
        shown = f"PostgreSQL: {getattr(error, 'orig', None) or error}"
    return "\n".join([shown.strip(), *getattr(error, "__notes__", [])])


def require_same_version(server: Server) -> str:
    """An older pg_dump refuses the server, a newer one may write what it cannot read."""
    expected = server.version()
    for program in ("pg_dump", "pg_restore"):
        printed = server.client(program, "--version")
        if expected not in printed.split():
            raise CheckFailed(
                f"the server is {expected}, but {program} says: {printed.strip()}"
            )
    return expected


def migrate(engine: Engine) -> None:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")


def seed(engine: Engine) -> Credentials:
    """Put a row in every table. A new table needs one here: ``empty_tables``."""
    made = Credentials(
        api_key=f"bf_{secrets.token_urlsafe(32)}",
        revoked_api_key=f"bf_{secrets.token_urlsafe(32)}",
        worker_credential=f"bfw_{secrets.token_urlsafe(32)}",
    )
    now = datetime.now(UTC)
    tenant, user, key, pool, worker = (uuid4() for _ in range(5))
    family, workflow, job, attempt, session_id = (uuid4() for _ in range(5))
    # Text that a dump sent through a wrong encoding would change.
    words = "caf\u00e9 \u6f22\u5b57 \\ \" ' \t end"
    with Session(engine) as session, session.begin():
        rows = [
            models.Tenant(id=tenant, name=words, slug="restore-check"),
            models.User(id=user, tenant_id=tenant, email="a@example.com", role="owner"),
            models.AccessRule(
                tenant_id=tenant,
                kind="group",
                value=words,
                role="viewer",
                read_traces=True,
            ),
            models.UserSession(
                tenant_id=tenant,
                user_id=user,
                tenant_ids=[tenant],
                token_hash="0" * 64,
                expires_at=now,
            ),
            models.ApiKey(
                id=key,
                tenant_id=tenant,
                name="works",
                key_prefix=made.api_key[:16],
                secret_hash=_hash(made.api_key),
                scopes=["job:read"],
            ),
            models.ApiKey(
                tenant_id=tenant,
                name="revoked",
                key_prefix=made.revoked_api_key[:16],
                secret_hash=_hash(made.revoked_api_key),
                scopes=["job:read"],
                revoked_at=now,
            ),
            models.WorkerPool(
                id=pool, tenant_id=tenant, name="pool", max_concurrency=2
            ),
            models.Worker(
                id=worker,
                tenant_id=tenant,
                pool_id=pool,
                name="worker",
                platform="linux",
                environment="docker",
                max_concurrency=2,
            ),
            models.WorkerCredential(
                tenant_id=tenant,
                worker_id=worker,
                key_prefix=made.worker_credential[:16],
                secret_hash=_hash(made.worker_credential),
            ),
            models.WorkflowFamily(id=family, tenant_id=tenant, name="flow"),
            models.Workflow(
                id=workflow,
                tenant_id=tenant,
                workflow_family_id=family,
                name="flow",
                version="1.0.0",
                package_ref="registry.example/flow:1.0.0",
                entrypoint="run",
                checksum="sha256:0",
                result_access="restricted",
            ),
            models.Job(
                id=job,
                tenant_id=tenant,
                workflow_id=workflow,
                workflow_version="1.0.0",
                status="RUNNING",
                input_payload={"text": words, "number": 1.5, "nothing": None},
                assigned_worker_id=worker,
                created_by=user,
                started_at=now,
            ),
            models.JobAttempt(
                id=attempt,
                tenant_id=tenant,
                job_id=job,
                attempt_number=1,
                worker_id=worker,
                dispatch_id=uuid4(),
                lease_id=uuid4(),
                status="RUNNING",
            ),
            models.JobEvent(
                tenant_id=tenant,
                job_id=job,
                attempt_id=attempt,
                event_type="job.started",
                source="worker",
            ),
            models.BrowserSession(
                id=session_id,
                tenant_id=tenant,
                name="session",
                browser="chromium",
                session_mode="ephemeral",
            ),
            models.SessionSnapshot(
                tenant_id=tenant,
                session_id=session_id,
                generation=1,
                version=1,
                status="current",
                object_key=f"sessions/{tenant}/{session_id}/state",
                key_id="k1",
                wrapped_key=bytes(range(256)),
                attempt_id=attempt,
            ),
            models.SessionLease(
                tenant_id=tenant,
                session_id=session_id,
                job_id=job,
                worker_id=worker,
                status="active",
                expires_at=now + timedelta(hours=1),
            ),
            models.Artifact(
                tenant_id=tenant,
                job_id=job,
                attempt_id=attempt,
                artifact_type="screenshot",
                object_key=f"tenants/{tenant}/shot.png",
                content_type="image/png",
                size_bytes=2**40,
                checksum="sha256:0",
            ),
            models.AuditLog(
                tenant_id=tenant,
                actor_api_key_id=key,
                actor_type="api_key",
                action="worker.registered",
                target_type="worker",
                target_id=worker,
            ),
            models.OutboxEvent(
                aggregate_type="job", aggregate_id=job, event_type="job.started"
            ),
            models.ApiInstance(instance_id=uuid4(), alive_since=now, last_seen_at=now),
            models.SchedulerInstance(instance_id=uuid4(), last_pass_at=now),
            models.WorkerUsageSample(
                tenant_id=tenant,
                worker_id=worker,
                sampled_at=now,
                cpu=0.1,
                memory=0.7,
                active_jobs=1,
            ),
        ]
        for row in rows:  # in this order, which the foreign keys need
            session.add(row)
            session.flush()
    return made


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def take_snapshot(connection: Connection) -> Snapshot:
    """Rows and a digest of every table, and the definitions around them."""
    tables: dict[str, TableContent] = {}
    for name in connection.execute(text(_TABLES)).scalars().all():
        # A row as text holds every column, and tells NULL from an empty string.
        rows, digest = connection.exec_driver_sql(
            "SELECT count(*), encode(sha256(convert_to(coalesce("
            "string_agg(line, '' ORDER BY line), ''), 'UTF8')), 'hex') FROM ("
            "SELECT encode(sha256(convert_to(row_::text, 'UTF8')), 'hex') AS line "
            f"FROM {name} AS row_) AS lines"
        ).one()
        tables[name] = TableContent(rows, digest)
    found = connection.execute(text(_DEFINITIONS)).scalars()
    return Snapshot(tables, frozenset(_one_spelling(line) for line in found))


def _one_spelling(definition: str) -> str:
    """The two ways PostgreSQL writes the same list of words, as one.

    ``IN ('a', 'b')`` on a varchar column is stored as a cast of the whole array;
    read back from a dump, it is stored as a cast of each element.
    """
    each = re.sub(r"\(('(?:[^']|'')*'::character varying)\)::text", r"\1", definition)
    return re.sub(r"\((ARRAY\[[^\]]*\])\)::text\[\]", r"\1", each)


def empty_tables(connection: Connection) -> list[str]:
    contents = take_snapshot(connection).tables
    return [name for name, content in contents.items() if content.rows == 0]


def differences(source: Snapshot, restored: Snapshot) -> list[str]:
    """One line for each thing the restored database does not have as it was."""
    found: list[str] = []
    for name in sorted(source.tables.keys() | restored.tables.keys()):
        before, after = source.tables.get(name), restored.tables.get(name)
        if before is None:
            found.append(f"table {name} is only in the restored database")
        elif after is None:
            found.append(f"table {name} is missing")
        elif before.rows != after.rows:
            found.append(f"table {name} has {after.rows} rows, not {before.rows}")
        elif before.digest != after.digest:
            found.append(f"table {name} has other content in its {before.rows} rows")
    found += [
        f"missing: {d}" for d in sorted(source.definitions - restored.definitions)
    ]
    found += [f"new: {d}" for d in sorted(restored.definitions - source.definitions)]
    return found


def dump(server: Server, database: str, path: Path) -> None:
    with path.open("wb") as file:
        server.client("pg_dump", "-U", server.user, "-w", "-Fc", database, stdout=file)
    with path.open("rb") as file:
        if file.read(len(DUMP_MAGIC)) != DUMP_MAGIC:
            raise CheckFailed("pg_dump ended well but did not write a dump")


def restore(server: Server, database: str, path: Path) -> None:
    """Restore into an empty database, whole or not at all."""
    engine = server.engine(database)
    try:
        with engine.connect() as connection:
            relations = connection.execute(
                text(
                    "SELECT count(*) FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname <> 'information_schema' "
                    "AND n.nspname NOT LIKE 'pg\\_%'"
                )
            ).scalar_one()
    finally:
        engine.dispose()
    if relations:
        raise CheckFailed(f"database {database} is not empty; refusing to restore")
    with path.open("rb") as file:
        server.client(
            "pg_restore", "-U", server.user, "-w", "-d", database,
            "--exit-on-error", "--single-transaction",
            stdin=file,
        )  # fmt: skip


def sign_in_problems(engine: Engine, credentials: Credentials) -> list[str]:
    """Use the restored credentials as a client and a worker would.

    Writes ``last_used_at``, so compare the databases first.
    """
    found: list[str] = []
    app.state.session_factory = create_session_factory(engine)
    # Not entered, so the API's start (broker, clean-up) does not run.
    client = TestClient(app)
    for name, key, expected in (
        ("the API key", credentials.api_key, 200),
        ("a revoked API key", credentials.revoked_api_key, 401),
        ("an unknown API key", "bf_unknown", 401),
    ):
        answer = client.get("/api/v1/jobs", headers={"Authorization": f"Bearer {key}"})
        if answer.status_code != expected:
            found.append(f"{name} got {answer.status_code}, not {expected}")
        elif expected == 200 and len(answer.json()["items"]) != 1:
            found.append(f"{name} does not see the restored job")
    try:
        authenticate_worker(app.state.session_factory, credentials.worker_credential)
    except WorkerAuthenticationError:
        found.append("the worker credential was refused")
    return found


def snapshot_of(engine: Engine) -> Snapshot:
    with engine.connect() as connection:
        return take_snapshot(connection)


def run(server: Server) -> None:
    started = time.monotonic()

    def say(line: str) -> None:
        print(f"[{time.monotonic() - started:5.1f} s] {line}", flush=True)

    say(f"PostgreSQL {require_same_version(server)} in {server.container}")
    with (
        TemporaryDatabases(server) as databases,
        tempfile.TemporaryDirectory(prefix="bf-restore-check-") as folder,
    ):
        source_name = databases.create("source")
        target_name = databases.create("target")
        source, target = server.engine(source_name), server.engine(target_name)
        try:
            migrate(source)
            credentials = seed(source)
            with source.connect() as connection:
                if empty := empty_tables(connection):
                    raise CheckFailed(
                        f"no test row in: {', '.join(empty)}. Add one in seed()"
                    )
            before = snapshot_of(source)
            say(f"{len(before.tables)} tables with rows in {source_name}")
            path = Path(folder) / "check.dump"
            dump(server, source_name, path)
            say(f"dumped {path.stat().st_size} bytes")
            restore(server, target_name, path)
            say(f"restored into {target_name}")
            verify_schema_is_current(target)
            problems = differences(before, snapshot_of(target))
            problems += sign_in_problems(target, credentials)
        finally:
            source.dispose()
            target.dispose()
        if problems:
            raise CheckFailed(
                "\n  ".join(["the restored database differs:", *problems])
            )
        say(
            f"same rows, content and {len(before.definitions)} definitions; "
            "API key and worker credential accepted"
        )
    say("PASS (temporary databases dropped)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Test a backup and its restore.")
    parser.add_argument(
        "--container",
        help="the PostgreSQL container, if the port does not tell which it is",
    )
    options = parser.parse_args(argv)
    database_url = os.environ.get("BROWSERFLEET_DATABASE_URL")
    try:
        if not database_url:
            raise CheckFailed("BROWSERFLEET_DATABASE_URL is not set")
        run(Server(database_url, options.container))
    except (
        CheckFailed,
        DatabaseURLError,
        SchemaVersionError,
        SQLAlchemyError,
    ) as error:
        print(f"FAIL: {explain(error)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
