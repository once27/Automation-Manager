"""A dump of every table can be restored (scripts/backup/check_restore.py), and the
check notices when it was not: each comparison is given a fault it must report.

``pg_dump`` runs in the container behind the test database's port. Where there is a
database but no such container these tests fail; they do not skip.
"""

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import check_restore
import pytest
from browserfleet_api.db.session import create_engine
from check_restore import CheckFailed, Credentials, Server, TemporaryDatabases
from database_support import require_database_url
from sqlalchemy import Connection, Engine, make_url
from sqlalchemy.exc import OperationalError


@dataclass(frozen=True, slots=True)
class Restored:
    server: Server
    databases: TemporaryDatabases
    source: Engine
    target: Engine
    source_name: str
    target_name: str
    dump: Path
    credentials: Credentials


@pytest.fixture(scope="module")
def restored(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Restored]:
    """One seeded database, its dump, and the copy made from it."""
    server = Server(require_database_url())
    path = tmp_path_factory.mktemp("dump") / "check.dump"
    with TemporaryDatabases(server) as databases:
        source_name, target_name = (
            databases.create("source"),
            databases.create("target"),
        )
        source, target = server.engine(source_name), server.engine(target_name)
        try:
            check_restore.migrate(source)
            credentials = check_restore.seed(source)
            check_restore.dump(server, source_name, path)
            check_restore.restore(server, target_name, path)
            yield Restored(
                server, databases, source, target,
                source_name, target_name, path, credentials,
            )  # fmt: skip
        finally:
            source.dispose()
            target.dispose()


def _differences(source: Connection, target: Connection) -> list[str]:
    return check_restore.differences(
        check_restore.take_snapshot(source), check_restore.take_snapshot(target)
    )


def test_every_table_has_a_row_and_the_copy_is_the_same(restored: Restored) -> None:
    with restored.source.connect() as source, restored.target.connect() as target:
        assert check_restore.empty_tables(source) == []
        assert _differences(source, target) == []


def test_a_table_the_seed_forgets_is_named(restored: Restored) -> None:
    with restored.source.connect() as source:
        source.exec_driver_sql("CREATE TABLE added_later (id integer)")
        assert check_restore.empty_tables(source) == ["added_later"]


@pytest.mark.parametrize(
    ("fault", "reported"),
    [
        ("DELETE FROM outbox_events", "table outbox_events has 0 rows, not 1"),
        (
            "UPDATE jobs SET input_payload = jsonb_set(input_payload, '{number}', '1.6')",
            "table jobs has other content in its 1 rows",
        ),
        # An empty string in place of NULL, which many exports cannot tell apart.
        (
            "UPDATE jobs SET idempotency_key = ''",
            "table jobs has other content in its 1 rows",
        ),
        ("DROP TABLE api_instances", "table api_instances is missing"),
        ("CREATE TABLE extra ()", "table extra is only in the restored database"),
        ("DROP INDEX ix_jobs_tenant_created", "missing: index CREATE INDEX ix_jobs_"),
        (
            "ALTER TABLE jobs DROP CONSTRAINT ck_jobs_max_attempts",
            "missing: constraint jobs.ck_jobs_max_attempts",
        ),
        (
            """ALTER TABLE workers DROP CONSTRAINT ck_workers_status,
            ADD CONSTRAINT ck_workers_status CHECK (status IN ('ONLINE', 'OFFLINE'))""",
            "missing: constraint workers.ck_workers_status",
        ),
        (
            "ALTER TABLE jobs ALTER COLUMN priority DROP DEFAULT",
            "missing: column jobs.priority smallint NOT NULL DEFAULT '0'",
        ),
    ],
)
def test_a_fault_in_the_copy_is_reported(
    restored: Restored, fault: str, reported: str
) -> None:
    # The change is never committed: closing the connection takes it back.
    with restored.source.connect() as source, restored.target.connect() as target:
        target.exec_driver_sql(fault)
        found = _differences(source, target)
    assert any(line.startswith(reported) for line in found), found


def test_a_sequence_that_fell_behind_is_reported(restored: Restored) -> None:
    # The schema has no sequence today; one that restarts would reuse numbers.
    with restored.source.connect() as source, restored.target.connect() as target:
        for connection in (source, target):
            connection.exec_driver_sql("CREATE SEQUENCE numbers")
        assert _differences(source, target) == []
        source.exec_driver_sql("SELECT setval('numbers', 7)")
        assert _differences(source, target) == [
            "missing: sequence numbers at 7",
            "new: sequence numbers at its start",
        ]


_TRIGGER = """CREATE FUNCTION note() RETURNS trigger LANGUAGE plpgsql
    AS 'BEGIN RETURN NEW; END'; CREATE TRIGGER noted BEFORE UPDATE ON jobs
    FOR EACH ROW EXECUTE FUNCTION note()"""


@pytest.mark.parametrize(
    ("made", "fault", "reported"),
    [
        (
            _TRIGGER,
            "DROP TRIGGER noted ON jobs",
            "missing: trigger CREATE TRIGGER noted",
        ),
        (
            _TRIGGER,
            "ALTER TABLE jobs DISABLE TRIGGER noted",
            "missing: trigger CREATE TRIGGER noted",
        ),
        (
            "CREATE FUNCTION one() RETURNS integer LANGUAGE sql AS 'SELECT 1'",
            """CREATE OR REPLACE FUNCTION one() RETURNS integer LANGUAGE sql
            AS 'SELECT 2'""",
            "missing: function CREATE OR REPLACE FUNCTION public.one()",
        ),
        (
            "CREATE VIEW waiting AS SELECT id FROM jobs WHERE status = 'QUEUED'",
            "CREATE OR REPLACE VIEW waiting AS SELECT id FROM jobs",
            "missing: view waiting",
        ),
        (
            "CREATE TYPE mood AS ENUM ('good', 'bad')",
            "ALTER TYPE mood RENAME VALUE 'bad' TO 'sad'",
            "missing: type mood",
        ),
        (
            "CREATE DOMAIN small AS integer CHECK (VALUE < 10)",
            "ALTER DOMAIN small DROP CONSTRAINT small_check",
            "missing: constraint small.small_check",
        ),
        ("CREATE SCHEMA other", "DROP SCHEMA other", "missing: schema other"),
        (
            "CREATE SCHEMA other; CREATE TABLE other.kept AS SELECT 1 AS id",
            "UPDATE other.kept SET id = 2",
            "table other.kept has other content in its 1 rows",
        ),
    ],
)
def test_a_fault_in_what_the_schema_does_not_use_yet_is_reported(
    restored: Restored, made: str, fault: str, reported: str
) -> None:
    with restored.source.connect() as source, restored.target.connect() as target:
        for connection in (source, target):
            connection.exec_driver_sql(made)
        assert _differences(source, target) == []
        target.exec_driver_sql(fault)
        found = _differences(source, target)
    assert any(line.startswith(reported) for line in found), found


def test_the_restored_credentials_work_and_a_revoked_key_does_not(
    restored: Restored,
) -> None:
    assert check_restore.sign_in_problems(restored.target, restored.credentials) == []
    swapped = Credentials(
        api_key=restored.credentials.revoked_api_key,
        revoked_api_key=restored.credentials.api_key,
        worker_credential="bfw_unknown",
    )
    assert check_restore.sign_in_problems(restored.target, swapped) == [
        "the API key got 401, not 200",
        "a revoked API key got 200, not 401",
        "the worker credential was refused",
    ]


@pytest.mark.parametrize("kept", [0.5, 0.95])
def test_a_truncated_dump_fails_and_leaves_nothing(
    restored: Restored, tmp_path: Path, kept: float
) -> None:
    whole = restored.dump.read_bytes()
    cut = tmp_path / "cut.dump"
    cut.write_bytes(whole[: int(len(whole) * kept)])
    name = restored.databases.create(f"cut{int(kept * 100)}")
    with pytest.raises(CheckFailed, match="pg_restore failed"):
        check_restore.restore(restored.server, name, cut)
    engine = restored.server.engine(name)
    try:
        assert check_restore.snapshot_of(engine).tables == {}
    finally:
        engine.dispose()


def test_a_failed_dump_is_an_error(restored: Restored, tmp_path: Path) -> None:
    with pytest.raises(CheckFailed, match=r"pg_dump failed \(exit 1\)"):
        check_restore.dump(
            restored.server, f"{restored.source_name}_not_there", tmp_path / "x.dump"
        )


def test_a_database_with_tables_is_not_restored_over(restored: Restored) -> None:
    with pytest.raises(CheckFailed, match="is not empty"):
        check_restore.restore(restored.server, restored.target_name, restored.dump)


def _databases_left(url: str, printed: str) -> int:
    """How many databases of the run that printed this still exist."""
    name = printed.split("tables with rows in ")[1].split()[0]
    engine = Server(url).engine("postgres")
    try:
        with engine.connect() as connection:
            return connection.exec_driver_sql(
                "SELECT count(*) FROM pg_database WHERE starts_with(datname, %s)",
                (name.removesuffix("_source"),),
            ).scalar_one()
    finally:
        engine.dispose()


def test_the_whole_script_passes_and_drops_its_databases(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    url = require_database_url()
    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", url)
    assert check_restore.main([]) == 0
    printed = "".join(capfd.readouterr())
    assert "PASS" in printed
    password = make_url(url).password
    assert password and password not in printed
    assert _databases_left(url, printed) == 0


def test_the_whole_script_fails_when_the_copy_lacks_a_row(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    url = require_database_url()
    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", url)
    restore = check_restore.restore

    def restore_and_lose_a_row(server: Server, database: str, path: Path) -> None:
        restore(server, database, path)
        engine = server.engine(database)
        try:
            with engine.begin() as connection:
                connection.exec_driver_sql("DELETE FROM job_events")
        finally:
            engine.dispose()

    monkeypatch.setattr(check_restore, "restore", restore_and_lose_a_row)
    assert check_restore.main([]) == 1
    printed = "".join(capfd.readouterr())
    assert "table job_events has 0 rows, not 1" in printed and "PASS" not in printed
    assert _databases_left(url, printed) == 0


def test_a_wrong_password_is_not_printed(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    url = make_url(require_database_url()).set(password="not-the-password")
    monkeypatch.setitem(
        os.environ,
        "BROWSERFLEET_DATABASE_URL",
        url.render_as_string(hide_password=False),
    )
    assert check_restore.main([]) == 1
    printed = "".join(capfd.readouterr())
    assert "FAIL: PostgreSQL:" in printed and "not-the-password" not in printed


@pytest.fixture(scope="module")
def victim(restored: Restored) -> Iterator[tuple[str, Engine]]:
    """An empty database that the check has no business in."""
    name = restored.databases.create("victim")
    engine = restored.server.engine(name)
    yield name, engine
    engine.dispose()


@pytest.mark.parametrize(
    ("option", "variables"),
    [
        ("dbname={victim}", {}),
        ("service=elsewhere", {}),
        ("options=-csearch_path%3Dpg_temp", {}),
        ("conninfo=dbname%3D{victim}", {}),
        ("hostaddr=127.0.0.1", {}),
        ("sslmode=prefer&dbname={victim}", {}),
        ("", {"PGSERVICE": "elsewhere"}),
        ("", {"PGHOSTADDR": "127.0.0.1"}),
        ("", {"PGOPTIONS": "-csearch_path=pg_temp"}),
    ],
)
def test_a_setting_that_leads_elsewhere_is_refused_before_anything_is_made(
    victim: tuple[str, Engine],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capfd: pytest.CaptureFixture[str],
    option: str,
    variables: dict[str, str],
) -> None:
    name, engine = victim
    services = tmp_path / "services.conf"
    services.write_text(f"[elsewhere]\ndbname={name}\n", encoding="utf-8")
    monkeypatch.setenv("PGSERVICEFILE", str(services))
    for variable, value in variables.items():
        monkeypatch.setenv(variable, value)
    url = f"{require_database_url()}?{option.format(victim=name)}"
    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", url)

    assert check_restore.main([]) == 1

    printed = "".join(capfd.readouterr())
    for variable in variables:
        monkeypatch.delenv(variable)
    assert check_restore.snapshot_of(engine).tables == {}
    assert "FAIL: " in printed and "tables with rows in" not in printed
    # An unescaped "?" in a password makes its rest look like an option.
    assert name not in printed


def test_a_url_without_a_host_is_refused() -> None:
    with pytest.raises(CheckFailed, match="host"):
        Server("postgresql+psycopg:///browserfleet", "container")


def test_variables_that_only_fill_gaps_change_nothing(
    victim: tuple[str, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PGDATABASE", victim[0])
    monkeypatch.setenv("PGPORT", "1")
    engine = Server(require_database_url()).engine("postgres")
    with engine.connect() as connection:
        found = connection.exec_driver_sql("SELECT current_database()").scalar_one()
    engine.dispose()
    assert found == "postgres"


def test_no_statement_runs_in_another_database_than_the_one_asked_for(
    victim: tuple[str, Engine],
) -> None:
    name, engine = victim
    url = make_url(require_database_url()).set(database=name)
    astray = check_restore.only_in(
        create_engine(url.render_as_string(hide_password=False)),
        "bf_restore_check_mine",
    )
    with pytest.raises(CheckFailed, match=f"connected to {name}, not to"):
        check_restore.migrate(astray)
    astray.dispose()
    assert check_restore.snapshot_of(engine).tables == {}


def _first_drop_fails(monkeypatch: pytest.MonkeyPatch, server: Server) -> list[str]:
    """Refuse the first DROP that is tried; returns every one that was tried."""
    tried: list[str] = []
    administer = server.administer

    def refuse_the_first(statement: str) -> None:
        if statement.startswith("DROP"):
            tried.append(statement)
            if len(tried) == 1:
                raise OperationalError(statement, None, Exception("no connection"))
        administer(statement)

    monkeypatch.setattr(server, "administer", refuse_the_first)
    return tried


@pytest.mark.parametrize("fails_inside", [False, True])
def test_a_drop_that_fails_stops_no_other_and_hides_no_error(
    monkeypatch: pytest.MonkeyPatch, fails_inside: bool
) -> None:
    server = Server(require_database_url())
    names: list[str] = []
    try:
        with monkeypatch.context() as patch:
            tried = _first_drop_fails(patch, server)
            with (
                pytest.raises(CheckFailed) as caught,
                TemporaryDatabases(server) as databases,
            ):
                names += [databases.create("one"), databases.create("two")]
                if fails_inside:
                    raise CheckFailed("the real error")
        shown = check_restore.explain(caught.value)
        assert len(tried) == 2
        assert names[0] in shown and names[1] not in shown
        assert ("the real error" in shown) is fails_inside
    finally:
        for name in names:
            server.administer(f'DROP DATABASE IF EXISTS "{name}"')


SCRIPTS = Path(check_restore.__file__).parent
REVOKED_LATER = 1000


@dataclass(frozen=True, slots=True)
class Restoring:
    """The state of a restore just before go_live.sql: the names are its own."""

    server: Server
    live: str
    databases: TemporaryDatabases
    dump: Path

    def put_back(self, suffix: str) -> None:
        name = self.databases.create(f"live{self.live[-6:]}_{suffix}")
        check_restore.restore(self.server, name, self.dump)

    def execute(self, database: str, *statements: str) -> None:
        engine = self.server.engine(database)
        try:
            with engine.begin() as connection:
                for statement in statements:
                    connection.exec_driver_sql(statement)
        finally:
            engine.dispose()

    def read(self, database: str, query: str) -> list[object]:
        engine = self.server.engine(database)
        try:
            with engine.connect() as connection:
                return list(connection.exec_driver_sql(query).scalars())
        finally:
            engine.dispose()

    def psql(self, script: str, database: str, *arguments: str) -> str:
        with (SCRIPTS / script).open("rb") as file:
            return self.server.client(
                "psql", "-U", self.server.user, "-w", "-d", database, *arguments,
                "-f", "-", stdin=file,
            )  # fmt: skip

    def go_live(self, *arguments: str) -> str:
        return self.psql(
            "go_live.sql", "postgres", "-v", f"live={self.live}", *arguments
        )

    def exists(self, database: str) -> bool:
        names = self.read("postgres", "SELECT datname FROM pg_database")
        return database in names


@pytest.fixture
def restoring(restored: Restored) -> Iterator[Restoring]:
    token = uuid4().hex[:6]
    live = f"{restored.source_name.removesuffix('_source')}_live{token}"
    yield Restoring(restored.server, live, restored.databases, restored.dump)
    # Its name since go_live.sql, which the list of created databases does not have.
    restored.server.administer(f'DROP DATABASE IF EXISTS "{live}" WITH (FORCE)')


# What the operator did after the backup, in the database that is replaced.
_DONE_SINCE = (
    "UPDATE api_keys SET revoked_at = now() WHERE name LIKE 'later%%'",
    "UPDATE api_keys SET expires_at = '2026-01-01Z' WHERE name = 'works'",
    "UPDATE worker_credentials SET revoked_at = now()",
    "UPDATE tenants SET artifact_retention_days = 0, max_concurrent_jobs = 3",
    "UPDATE tenants SET capture_traces = true",
    "UPDATE workflows SET checksum = 'sha256:1'",
    "UPDATE artifacts SET retention_until = NULL",
    "UPDATE users SET status = 'disabled'",
    "DELETE FROM access_rules",
)
_KEYS = f"""INSERT INTO api_keys (id, tenant_id, name, key_prefix, secret_hash, scopes)
    SELECT md5('later' || n)::uuid, t.id, 'later ' || n, 'bf_later', 'hash ' || n, '{{}}'::text[]
    FROM tenants t, generate_series(1, {REVOKED_LATER}) AS n"""
_DUE = "UPDATE artifacts SET retention_until = now() - interval '1 day'"
_ACCEPTED = """SELECT name FROM api_keys WHERE revoked_at IS NULL
    AND coalesce(expires_at, 'infinity') > now()"""


def test_go_live_takes_over_revocations_and_retention_or_does_nothing(
    restoring: Restoring,
) -> None:
    old, new = f"{restoring.live}_before_restore", f"{restoring.live}_restored"
    restoring.put_back("restored")
    restoring.execute(new, _KEYS, _DUE)

    # The old database cannot be read: no guess that nothing was revoked.
    with pytest.raises(CheckFailed, match="psql failed"):
        restoring.go_live()
    assert not restoring.exists(restoring.live)
    assert len(restoring.read(new, _ACCEPTED)) == REVOKED_LATER + 1

    restoring.put_back("before_restore")
    restoring.execute(old, _KEYS, *_DONE_SINCE)

    # Something undoes a revocation: the check at the end sees it.
    restoring.execute(
        new,
        "CREATE FUNCTION undo() RETURNS trigger LANGUAGE plpgsql "
        "AS 'BEGIN NEW.revoked_at := NULL; RETURN NEW; END'",
        "CREATE TRIGGER undo BEFORE UPDATE ON worker_credentials "
        "FOR EACH ROW EXECUTE FUNCTION undo()",
    )
    with pytest.raises(CheckFailed, match=r"not put into service: 1 secret\(s\)"):
        restoring.go_live()
    assert not restoring.exists(restoring.live)
    assert len(restoring.read(new, _ACCEPTED)) == REVOKED_LATER + 1
    restoring.execute(new, "DROP FUNCTION undo() CASCADE")
    # The same for retention.
    restoring.execute(
        new,
        "CREATE FUNCTION undo() RETURNS trigger LANGUAGE plpgsql "
        "AS 'BEGIN RETURN OLD; END'",
        "CREATE TRIGGER undo BEFORE UPDATE ON artifacts "
        "FOR EACH ROW EXECUTE FUNCTION undo()",
    )
    with pytest.raises(CheckFailed, match=r"0 secret\(s\).*1 retention\(s\) differ"):
        restoring.go_live()
    restoring.execute(new, "DROP FUNCTION undo() CASCADE")
    # And for logins.
    restoring.execute(
        new,
        "CREATE FUNCTION undo() RETURNS trigger LANGUAGE plpgsql "
        "AS 'BEGIN RETURN NULL; END'",
        *(
            f"CREATE TRIGGER undo BEFORE {change} FOR EACH ROW EXECUTE FUNCTION undo()"
            for change in (
                "DELETE ON user_sessions",
                "DELETE ON access_rules",
                "UPDATE ON users",
            )
        ),
    )
    with pytest.raises(
        CheckFailed,
        match=r"1 session\(s\) and 1 access rule\(s\).* 1 disabled person\(s\)",
    ):
        restoring.go_live()
    assert not restoring.exists(restoring.live)
    restoring.execute(new, "DROP FUNCTION undo() CASCADE")

    printed = restoring.go_live()

    live = restoring.live
    assert f"IN SERVICE: {live}" in printed
    assert not restoring.exists(new)
    assert restoring.read(live, _ACCEPTED) == []
    assert restoring.read(
        live, "SELECT id FROM worker_credentials WHERE revoked_at IS NULL"
    ) == []  # fmt: skip
    assert restoring.read(live, "SELECT retention_until FROM artifacts") == [None]
    assert restoring.read(live, "SELECT artifact_retention_days FROM tenants") == [0]
    # Nobody comes back in: not with a session, a removed rule or as a disabled person.
    assert restoring.read(live, "SELECT id FROM user_sessions") == []
    assert restoring.read(live, "SELECT id FROM access_rules") == []
    assert restoring.read(live, "SELECT status FROM users") == ["disabled"]
    # The old one is only read.
    assert len(restoring.read(old, "SELECT id FROM api_keys")) == REVOKED_LATER + 2

    # The rest is for the operator, who sees it in the comparison.
    settings = [
        set(restoring.psql("settings.sql", name, "-At").splitlines())
        for name in (old, live)
    ]
    # The ID is in the line, but nothing that names a person.
    [user] = restoring.read(live, "SELECT id::text FROM users")
    assert f"user {user} status=disabled" in settings[0] & settings[1]
    changed = settings[0] - settings[1]
    assert [line.split()[-2:] for line in changed if "tenant " in line] == [
        ["capture_traces=true", "max_concurrent_jobs=3"]
    ]
    assert [line.split()[-1] for line in changed if "workflow version" in line] == [
        "checksum=sha256:1"
    ]
    assert len(changed) == 2 == len(settings[1] - settings[0])
    everything = " ".join(settings[0] | settings[1])
    assert " result_access=restricted " in everything
    assert "a@example.com" not in everything


def test_go_live_with_rows_that_only_one_database_has(restoring: Restoring) -> None:
    old, new = f"{restoring.live}_before_restore", f"{restoring.live}_restored"
    restoring.put_back("restored")
    restoring.put_back("before_restore")
    key = """INSERT INTO api_keys (id, tenant_id, name, key_prefix, secret_hash, scopes)
        SELECT gen_random_uuid(), id, '{0}', 'bf_{0}', '{0}', '{{}}'::text[] FROM tenants"""
    artifact = """INSERT INTO artifacts (id, tenant_id, job_id, artifact_type,
        object_key, content_type, size_bytes, checksum, retention_until)
        SELECT gen_random_uuid(), tenant_id, id, 'screenshot', '{0}', 'image/png', 1,
        '', '2030-01-01Z' FROM jobs"""
    # The clean-up deleted the artifact since the backup. The key is gone too.
    restoring.execute(new, key.format("gone"), artifact.format("gone"))
    restoring.execute(new, "INSERT INTO tenants (id, name, slug) VALUES "
                      "('00000000-0000-4000-8000-000000000001', 'x', 'x')")  # fmt: skip
    restoring.execute(old, key.format("made"), artifact.format("made"))

    # Tenants are never deleted: this is not the database the backup was made of, and
    # what it does not say about revocations must not pass for "none".
    with pytest.raises(CheckFailed, match="lacks 1 tenant"):
        restoring.go_live()
    assert not restoring.exists(restoring.live)
    assert "gone" in restoring.read(new, _ACCEPTED)

    restoring.execute(new, "DELETE FROM tenants WHERE slug = 'x'")
    restoring.go_live()
    # A key the old database does not know is one it refuses.
    assert restoring.read(restoring.live, _ACCEPTED) == ["works"]
    assert restoring.read(
        restoring.live,
        "SELECT object_key || ' ' || coalesce(retention_until::date::text, 'kept') "
        "FROM artifacts WHERE object_key IN ('gone', 'made')",
    ) == ["gone 2030-01-01"]


_PEOPLE = """INSERT INTO users (id, tenant_id, oidc_issuer, oidc_subject, role, status)
    SELECT gen_random_uuid(), id, 'https://login.example', '{0}', 'viewer', '{1}'
    FROM tenants WHERE slug {2} 'new'"""


def test_go_live_keeps_out_who_was_disabled_since_the_backup(
    restoring: Restoring,
) -> None:
    old, new = f"{restoring.live}_before_restore", f"{restoring.live}_restored"
    restoring.put_back("restored")
    restoring.put_back("before_restore")
    rule = "SELECT id::text || value FROM access_rules"
    kept = restoring.read(new, rule)
    assert len(kept) == 1
    # They first logged in after the backup, so the restored database has no such person,
    # and a rule for their group would let them in as a new one.
    restoring.execute(
        old,
        "INSERT INTO tenants (id, name, slug) VALUES (gen_random_uuid(), 'n', 'new')",
        _PEOPLE.format("left", "disabled", "<>"),
        _PEOPLE.format("still here", "active", "<>"),
        _PEOPLE.format("elsewhere", "disabled", "="),
        "INSERT INTO access_rules (id, tenant_id, kind, value, role) "
        "SELECT gen_random_uuid(), id, 'group', 'added since', 'admin' FROM tenants",
    )

    printed = restoring.go_live()

    live = restoring.live
    assert restoring.read(
        live,
        "SELECT oidc_subject || ' ' || status FROM users WHERE oidc_subject IS NOT NULL",
    ) == ["left disabled"]
    # A rule both have stays. One made since is for the operator to add again.
    assert restoring.read(live, rule) == kept
    assert "left" not in printed and "login.example" not in printed
    # Their address is only for show, so it is not copied.
    assert restoring.read(
        live, "SELECT email FROM users WHERE status = 'disabled'"
    ) == [None]


# A version of the backup's workflow, or of another one, with the same ID wherever it is.
_WORKFLOW = """INSERT INTO workflow_families (id, tenant_id, name)
    SELECT md5('other')::uuid, id, 'other' FROM tenants"""
_VERSION = """INSERT INTO workflows (id, tenant_id, workflow_family_id, name, version,
        package_ref, entrypoint, checksum, result_access)
    SELECT md5('{0}')::uuid, tenant_id, id, name, '{0}', 'p', 'e', 'c', {1}
    FROM workflow_families WHERE name {2} 'other'"""


def test_go_live_restricts_again_what_was_restricted_since_the_backup(
    restoring: Restoring,
) -> None:
    old, new = f"{restoring.live}_before_restore", f"{restoring.live}_restored"
    restoring.put_back("restored")
    restoring.put_back("before_restore")
    nobody, readers, restricted = "NULL", "'job_readers'", "'restricted'"
    # What the old and the restored database say; None: it has no such version.
    versions = (
        ("closed", restricted, nobody, "<>", "restricted"),
        ("closed again", restricted, readers, "<>", "restricted"),
        ("opened", readers, restricted, "<>", "restricted"),
        ("open", readers, nobody, "<>", None),
        ("usual", nobody, readers, "<>", "job_readers"),
        # Its workflow has restricted versions, and nobody can ask about this one.
        ("unknown", None, readers, "<>", "restricted"),
        ("elsewhere", nobody, nobody, "=", None),
        ("unknown elsewhere", None, readers, "=", "job_readers"),
        ("unknown and closed", None, restricted, "=", "restricted"),
    )
    for database, place in ((old, 1), (new, 2)):
        restoring.execute(
            database,
            _WORKFLOW,
            *(
                _VERSION.format(version[0], version[place], version[3])
                for version in versions
                if version[place] is not None
            ),
        )
    marks = "SELECT version || ' ' || coalesce(result_access, '-') FROM workflows"
    before = {database: set(restoring.read(database, marks)) for database in (old, new)}

    # Something undoes it: the check at the end sees it, and nothing has changed.
    restoring.execute(
        new,
        "CREATE FUNCTION undo() RETURNS trigger LANGUAGE plpgsql "
        "AS 'BEGIN RETURN NULL; END'",
        "CREATE TRIGGER undo BEFORE UPDATE ON workflows "
        "FOR EACH ROW EXECUTE FUNCTION undo()",
    )
    with pytest.raises(CheckFailed, match=r"the results of 3 workflow version\(s\)"):
        restoring.go_live()
    assert not restoring.exists(restoring.live)
    assert set(restoring.read(new, marks)) == before[new]
    restoring.execute(new, "DROP FUNCTION undo() CASCADE")

    # The second run, after the first one failed.
    restoring.go_live()
    expected = {f"{name} {mark or '-'}" for name, _, _, _, mark in versions}
    after = set(restoring.read(restoring.live, marks))
    assert expected <= after
    assert len(after) == len(versions) + 1  # and the backup's own, restricted in both
    assert all(str(line).endswith(" restricted") for line in after - expected)
    assert set(restoring.read(old, marks)) == before[old]  # the old one is only read

    # Once more on what it made: nothing is left to do.
    restoring.execute(
        "postgres", f'ALTER DATABASE "{restoring.live}" RENAME TO "{new}"'
    )
    restoring.go_live()
    assert set(restoring.read(restoring.live, marks)) == after


# A session with a saved state, under the same ID wherever it is.
_BROWSER_SESSION = """INSERT INTO browser_sessions (id, tenant_id, name, browser,
        session_mode, storage_ref, storage_version)
    SELECT md5('{0}')::uuid, id, '{0}', 'chromium', 'persistent', '{0}', '1'
    FROM tenants"""
_STATE = """INSERT INTO session_snapshots (id, tenant_id, session_id, generation,
        version, status, object_key, key_id, wrapped_key, attempt_id)
    SELECT gen_random_uuid(), id, md5('{0}')::uuid, 1, {1}, '{2}', '{0} {1}', 'k1',
        decode('00', 'hex'), md5('{0} run')::uuid FROM tenants"""
_HELD = """INSERT INTO session_leases (id, tenant_id, session_id, job_id, worker_id,
        attempt_id, status, expires_at)
    SELECT gen_random_uuid(), j.tenant_id, md5('{0}')::uuid, j.id, w.id,
        md5('{0} run')::uuid, 'active', now() FROM jobs j, workers w"""
_SESSIONS = """SELECT concat_ws(' ', name, status, generation,
        coalesce(storage_ref, '-'), (SELECT count(wrapped_key) FROM session_snapshots s
        WHERE s.session_id = b.id)) FROM browser_sessions b ORDER BY name"""


def test_go_live_ends_again_the_sessions_that_were_ended_since_the_backup(
    restoring: Restoring,
) -> None:
    old, new = f"{restoring.live}_before_restore", f"{restoring.live}_restored"
    restoring.put_back("restored")
    restoring.put_back("before_restore")
    both = ("expired since", "reset since", "revoked since", "untouched")
    for database, names in ((old, both), (new, (*both, "unknown"))):
        restoring.execute(
            database,
            *(_BROWSER_SESSION.format(name) for name in names),
            *(_STATE.format(name, 1, "current") for name in names),
        )
    # A run had succeeded at the backup, and its upload waited to be checked.
    restoring.execute(
        new, _STATE.format("reset since", 2, "declared"), _HELD.format("reset since")
    )
    restoring.execute(
        old,
        "UPDATE browser_sessions SET status = 'expired' WHERE name = 'expired since'",
        "UPDATE browser_sessions SET generation = 2 WHERE name = 'reset since'",
        "UPDATE browser_sessions SET status = 'revoked', generation = 2, "
        "revoked_at = now() WHERE name = 'revoked since'",
    )

    # Something undoes it: the check at the end sees it, and nothing has changed.
    restoring.execute(
        new,
        "CREATE FUNCTION undo() RETURNS trigger LANGUAGE plpgsql "
        "AS 'BEGIN RETURN NULL; END'",
        "CREATE TRIGGER undo BEFORE UPDATE ON browser_sessions "
        "FOR EACH ROW EXECUTE FUNCTION undo()",
    )
    with pytest.raises(CheckFailed, match=r"not put into service: 4 persistent"):
        restoring.go_live()
    assert not restoring.exists(restoring.live)
    restoring.execute(new, "DROP FUNCTION undo() CASCADE")

    printed = restoring.go_live()

    live = restoring.live
    assert "sessions_ended_in_old" in printed
    # "session" is the seeded one, which both have as it was.
    assert restoring.read(live, _SESSIONS) == [
        "expired since expired 1 expired since 0",
        "reset since available 2 - 0",
        "revoked since revoked 2 - 0",
        "session available 1 - 1",
        "unknown revoked 2 - 0",
        "untouched available 1 untouched 1",
    ]
    assert restoring.read(
        live,
        "SELECT status || ' ' || outcome FROM session_leases WHERE outcome IS NOT NULL",
    ) == ["released superseded"]


def test_go_live_a_second_time_leaves_no_list_behind(restoring: Restoring) -> None:
    """The lists name people. Other tests may use the same container at the same time,
    so this looks for a person of its own."""
    marker = f"zq{uuid4().hex}"
    restoring.put_back("restored")
    restoring.put_back("before_restore")
    restoring.execute(
        f"{restoring.live}_before_restore", _PEOPLE.format(marker, "disabled", "<>")
    )

    def left() -> str:
        return restoring.server.client(
            "sh",
            "-c",
            'grep -rl "$1" /tmp/bf_go_live.* 2>/dev/null || true',
            "sh",
            marker,
        )

    restoring.go_live()
    assert left() == ""
    with pytest.raises(CheckFailed, match="_restored.* does not exist"):
        restoring.go_live()
    assert left() == ""


def test_go_live_after_a_release_without_login(restoring: Restoring) -> None:
    old = f"{restoring.live}_before_restore"
    restoring.put_back("restored")
    restoring.put_back("before_restore")
    restoring.execute(
        old,
        "UPDATE users SET status = 'disabled'",
        "DROP TABLE user_sessions, access_rules",
        "ALTER TABLE users DROP COLUMN oidc_issuer, DROP COLUMN oidc_subject, "
        "DROP COLUMN last_login_at",
        "ALTER TABLE workflows DROP COLUMN result_access",
        # Nor persistent sessions.
        "ALTER TABLE browser_sessions DROP COLUMN generation",
    )
    restoring.go_live()
    live = restoring.live
    # That release restricts nothing: what the restored database says stays.
    marks = restoring.read(live, "SELECT result_access FROM workflows")
    assert marks == ["restricted"]
    assert restoring.read(live, "SELECT status FROM users") == ["disabled"]
    assert restoring.read(live, "SELECT id FROM access_rules") == []
    assert restoring.read(live, "SELECT id FROM user_sessions") == []
    assert restoring.read(live, "SELECT status FROM browser_sessions") == ["available"]


def test_go_live_without_the_old_database_accepts_nobody_and_deletes_nothing(
    restoring: Restoring,
) -> None:
    restoring.put_back("restored")
    restoring.execute(f"{restoring.live}_restored", _DUE)
    restoring.go_live("-v", "old_is_lost=yes")
    live = restoring.live
    assert restoring.read(live, _ACCEPTED) == []
    assert restoring.read(
        live, "SELECT id FROM worker_credentials WHERE revoked_at IS NULL"
    ) == []  # fmt: skip
    assert restoring.read(live, "SELECT retention_until FROM artifacts") == [None]
    assert restoring.read(live, "SELECT artifact_retention_days FROM tenants") == [0]
    # Nor which session was revoked.
    assert restoring.read(live, "SELECT status FROM browser_sessions") == ["revoked"]
    assert restoring.read(
        live, "SELECT id FROM session_snapshots WHERE wrapped_key IS NOT NULL"
    ) == []  # fmt: skip
    # Nobody knows which of the backup's rules still held.
    assert restoring.read(live, "SELECT id FROM access_rules") == []
    assert restoring.read(live, "SELECT id FROM user_sessions") == []
