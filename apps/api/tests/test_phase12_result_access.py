# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 12 slice A4a: who may see a job's result, its screenshot and its trace."""

from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from browserfleet_api.audit.log import cli_actor
from browserfleet_api.db.models import (
    Artifact,
    Job,
    JobAttempt,
    JobEvent,
    Tenant,
    User,
    Workflow,
)
from browserfleet_api.login.access import AccessError, add_rule
from browserfleet_api.main import app
from browserfleet_api.scopes import Role
from browserfleet_api.workflow_locks import lock_family_exclusive
from browserfleet_api.workflow_result_access_cli import set_result_access
from database_support import (  # noqa: F401  (fixtures)
    ALEMBIC_INI,
    fresh_migrated_engine,
    migrated_engine,
)
from log_support import Lines, clean_logging, lines  # noqa: F401  (fixtures)
from login_session_support import add_person, ask, person, turn_login_on
from retention_support import RecordingStore, Run, make_run
from sqlalchemy import Connection, Engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from test_phase11_access_rules import ANN, STAFF, _in_thread, sessions
from test_phase11_api_keys import add_key, call
from test_phase11_audit import (
    MARK,
    VERSION,
    World,
    _wait_for_blocked,
    world,  # noqa: F401  (fixture)
)
from test_phase11_tenant_isolation import _submission

REVISION = "d8b2f5e0a794"
SECRET = "zqinvoice"
RESULT = {"items": [SECRET]}
TYPED = "zqpassword"
INPUT = {"url": "https://example.com/", "password": TYPED}
# Of an API key that was made before ``result:read`` existed, with all it could have
# that shows something of a job.
OLD_SCOPES = ("workflow:read", "job:read", "job:write", "worker:read", "audit:read")


def ran(world: World, access: str | None, status: str = "SUCCEEDED") -> Run:
    """A job with a result on itself and on its attempt, and with a screenshot."""
    run = make_run(world.factory, world.tenant_id)
    run.record(world.factory, RecordingStore())
    with world.factory.begin() as session:
        job = session.get_one(Job, run.job_id)
        job.status, job.result_payload = status, RESULT
        job.input_payload = INPUT
        session.get_one(JobAttempt, run.attempt_id).result_payload = RESULT
        session.get_one(Workflow, job.workflow_id).result_access = access
        session.add(
            JobEvent(
                tenant_id=run.tenant_id,
                job_id=run.job_id,
                event_type="job.late_result",
                source="worker",
                # Not something the API writes. If it did, it would not be shown.
                payload={"result": RESULT},
            )
        )
    return run


def version_of(world: World, run: Run) -> Workflow:
    with world.factory() as session:
        job = session.get_one(Job, run.job_id)
        return session.get_one(Workflow, job.workflow_id)


def mark(world: World, run: Run, access: str, code: int = 0) -> str:
    version = version_of(world, run)
    return world.cli(
        "set-workflow-result-access", "--name", version.name,
        "--version", version.version, "--access", access, code=code,
    )  # fmt: skip


def file_of(world: World, run: Run, kind: str) -> UUID:
    with world.factory.begin() as session:
        artifact = Artifact(
            tenant_id=run.tenant_id,
            job_id=run.job_id,
            attempt_id=run.attempt_id,
            artifact_type=kind,
            object_key=f"files/{uuid4()}",
            content_type="text/plain",
            size_bytes=1,
            checksum="sha256:0",
        )
        session.add(artifact)
        session.flush()
        return artifact.id


# ------------------------------------------------------------------------- the result


@pytest.mark.parametrize(
    ("access", "without_the_right"),
    [(None, True), ("job_readers", True), ("restricted", False)],
)
def test_a_restricted_result_needs_result_read(
    world: World, access: str | None, without_the_right: bool
) -> None:
    run = ran(world, access)
    old = add_key(world, *OLD_SCOPES)
    reader = add_key(world, "job:read", "result:read")
    job = f"/jobs/{run.job_id}"
    for key, allowed in ((old, without_the_right), (reader, True)):
        shown = {
            "result": RESULT if allowed else None,
            "result_withheld": not allowed,
        }
        detail = call(world, key, "GET", job, 200).json()
        assert {name: detail[name] for name in shown} == shown
        assert detail["result_access"] == access
        alone = call(world, key, "GET", f"{job}/result", 200).json()
        assert alone == {
            "job_id": str(run.job_id),
            "status": "SUCCEEDED",
            "result_access": access,
            **shown,
        }
        [attempt] = call(world, key, "GET", f"{job}/attempts", 200).json()["items"]
        assert {name: attempt[name] for name in shown} == shown


@pytest.mark.parametrize(
    ("access", "behind_a_login", "without_the_right"),
    [
        (None, None, True),
        ("job_readers", None, True),
        ("restricted", None, False),
        # As the result: a job with secrets is restricted whatever its version says.
        ("job_readers", "secrets", False),
    ],
)
def test_the_input_of_a_restricted_job_needs_result_read(
    world: World,
    access: str | None,
    behind_a_login: str | None,
    without_the_right: bool,
) -> None:
    run = ran(world, access, "QUEUED")
    if behind_a_login:
        with world.factory.begin() as session:
            session.get_one(Job, run.job_id).secret_refs = {"password": "shop"}
    old = add_key(world, *OLD_SCOPES)
    reader = add_key(world, "job:read", "result:read")
    for key, allowed in ((old, without_the_right), (reader, True)):
        detail = call(world, key, "GET", f"/jobs/{run.job_id}", 200).json()
        assert detail["input"] == (INPUT if allowed else None)
        assert detail["input_withheld"] is not allowed


def test_the_right_alone_reads_no_job(world: World) -> None:
    run = ran(world, None)
    only = add_key(world, "result:read")
    for path in ("", "/result", "/attempts"):
        call(world, only, "GET", f"/jobs/{run.job_id}{path}", 403)


def test_a_restricted_result_is_in_no_answer(world: World, lines: Lines) -> None:
    """Every route that says something of a job, and what is written about it."""
    old = add_key(world, *OLD_SCOPES)
    run = ran(world, "restricted")
    job = f"/jobs/{run.job_id}"
    version = version_of(world, run)
    answers = [
        call(world, old, "GET", path, 200)
        for path in (
            "/jobs", "/jobs/stats", "/jobs/timeline", job, f"{job}/result",
            f"{job}/events",
            f"{job}/attempts", f"{job}/artifacts", f"/workers/{run.worker_id}",
            f"/workflows/{version.workflow_family_id}", "/audit-logs",
        )
    ]  # fmt: skip

    def change(run: Run, verb: str) -> dict[str, Any]:
        options = {"headers": {"If-Match": '"1"', "Authorization": bearer}}
        path = f"/jobs/{run.job_id}/{verb}"
        answers.append(world.http("POST", path, 202, **options))
        return answers[-1].json()

    bearer = f"Bearer {old.secret}"
    # Such jobs have no result in practice. Here they have, so that the answer could
    # show it.
    for status, verb in (("QUEUED", "cancel"), ("FAILED", "retry")):
        shown = change(ran(world, "restricted", status), verb)
        assert (shown["result"], shown["result_withheld"]) == (None, True), verb

    names = {"name": version.name, "version": version.version}
    headers = {"Idempotency-Key": "once", "Authorization": bearer}
    body = _submission(workflow=names, input=INPUT)
    for _ in range(2):
        answers.append(world.http("POST", "/jobs", 202, json=body, headers=headers))
        with world.factory.begin() as session:  # the second one finds a finished job
            job_id = UUID(answers[-1].json()["id"])
            made = session.get_one(Job, job_id)
            made.status, made.result_payload = "SUCCEEDED", RESULT
    assert answers[-1].json()["status"] == "SUCCEEDED"
    assert answers[-1].json()["id"] == answers[-2].json()["id"]

    assert SECRET in world.http("GET", job, 200).text  # the probe finds it
    for answer in answers:
        assert SECRET not in answer.text, answer.request.url
        assert TYPED not in answer.text, answer.request.url
    for written in (lines.text, str([row.metadata_json for row in world.rows()])):
        assert SECRET not in written and TYPED not in written


def test_every_answer_with_a_result_can_say_that_it_is_withheld() -> None:
    """A new answer with a result: use ``_shown_result`` of ``jobs/router.py``."""
    schemas = app.openapi()["components"]["schemas"]
    found = {
        name: "result_withheld" in schema["properties"]
        for name, schema in schemas.items()
        if "result" in schema.get("properties", {})
    }
    assert found == {
        "JobDetailResponse": True,
        "JobResultResponse": True,
        "JobAttemptResponse": True,
    }
    # The input of a job is withheld by the same rule.
    with_input = {
        name: "input_withheld" in schema["properties"]
        for name, schema in schemas.items()
        if "input" in schema.get("properties", {}) and name.endswith("Response")
    }
    assert with_input == {"JobDetailResponse": True}


def test_a_job_without_a_result_is_not_called_withheld(world: World) -> None:
    run = ran(world, "restricted", "FAILED")
    with world.factory.begin() as session:
        session.get_one(Job, run.job_id).result_payload = None
        session.get_one(JobAttempt, run.attempt_id).result_payload = None
    old = add_key(world, *OLD_SCOPES)
    job = f"/jobs/{run.job_id}"
    [attempt] = call(world, old, "GET", f"{job}/attempts", 200).json()["items"]
    detail = call(world, old, "GET", job, 200).json()
    alone = call(world, old, "GET", f"{job}/result", 200).json()
    for shown in (attempt, detail, alone):
        assert (shown["result"], shown["result_withheld"]) == (None, False)


# -------------------------------------------------------------------------- the files


@pytest.mark.parametrize("access", [None, "restricted"])
def test_a_file_that_shows_the_pages_is_as_restricted_as_the_result(
    world: World, access: str | None
) -> None:
    run = ran(world, access)
    files = {
        "screenshot": run.artifact_id,
        "log": file_of(world, run, "log"),
        "trace": file_of(world, run, "trace"),
        "something_new": file_of(world, run, "something_new"),
    }
    # Written out, as (nobody has said, restricted).
    allowed = {
        ("job:read",): (
            {"screenshot", "log", "something_new"},
            {"log"},
        ),
        ("job:read", "result:read"): (
            {"screenshot", "log", "something_new"},
            {"screenshot", "log", "something_new"},
        ),
        ("job:read", "trace:read"): (set(files), {"log"}),
        ("job:read", "result:read", "trace:read"): (set(files), set(files)),
    }
    for scopes, by_access in allowed.items():
        key = add_key(world, *scopes)
        opened = by_access[access == "restricted"]
        listed = call(world, key, "GET", f"/jobs/{run.job_id}/artifacts", 200).json()
        # The files are named all the same, and the list says which open.
        assert {
            item["artifact_type"]: item["download_withheld"] for item in listed["items"]
        } == {kind: kind not in opened for kind in files}, scopes
        for kind, artifact_id in files.items():
            before = len(world.rows())
            answer = call(
                world,
                key,
                "GET",
                f"/artifacts/{artifact_id}/download-url",
                200 if kind in opened else 403,
            )
            assert len(world.rows()) == before + (kind in opened)
            if kind not in opened:
                assert answer.json()["error"]["code"] == "INSUFFICIENT_SCOPE"


# ------------------------------------------------------------------- marking a version


def test_marking_a_version_counts_at_once_for_jobs_that_ran(world: World) -> None:
    run, other = ran(world, None), ran(world, None)
    old = add_key(world, *OLD_SCOPES)
    link = f"/artifacts/{run.artifact_id}/download-url"

    def withheld(run: Run) -> bool:
        detail = call(world, old, "GET", f"/jobs/{run.job_id}", 200).json()
        assert (detail["result"] is None) == detail["result_withheld"]
        return detail["result_withheld"]

    call(world, old, "GET", link, 200)
    assert not withheld(run)
    before = len(world.rows())

    printed = mark(world, run, "restricted")
    assert "not_stated -> restricted" in printed and "result:read" in printed
    assert withheld(run) and not withheld(other)
    call(world, old, "GET", link, 403)
    assert "already restricted" in mark(world, run, "restricted")

    assert "restricted -> job_readers" in mark(world, run, "job_readers")
    assert not withheld(run)
    assert "job_readers -> not_stated" in mark(world, run, "not_stated")
    assert not withheld(run)

    version = version_of(world, run)
    assert [
        (row.action, row.target_id, row.metadata_json) for row in world.rows()[before:]
    ] == [
        (
            "workflow.result_access_changed",
            version.workflow_family_id,
            {"version_id": str(version.id), "old_access": old_, "new_access": new},
        )
        for old_, new in (
            (None, "restricted"),
            ("restricted", "job_readers"),
            ("job_readers", None),
        )
    ]


def test_marking_names_the_versions_that_stay_open(world: World) -> None:
    run = ran(world, None)
    version = version_of(world, run)
    path = f"/workflows/{version.workflow_family_id}/versions"
    # Of another workflow and of another tenant: not a word about them.
    ran(world, None)
    make_run(world.factory)
    assert "NOT restricted" not in mark(world, run, "restricted")
    for name, access in (("a\x1b", "job_readers"), ("b", "restricted")):
        body = {**VERSION, "version": name, "result_access": access}
        world.http("POST", path, 201, json=body)
    for _ in range(2):  # also when it was marked already
        printed = mark(world, run, "restricted")
        assert "NOT restricted" in printed
        assert "version(s) 'a\\x1b' of this workflow" in printed
    assert "NOT restricted" not in mark(world, run, "job_readers")


def test_marking_needs_a_version_of_this_tenant(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    foreign = make_run(world.factory)  # of a tenant of its own
    before = len(world.rows())
    mark(world, foreign, "restricted", code=1)
    assert "does not exist in this tenant" in capsys.readouterr().err
    assert version_of(world, foreign).result_access is None
    with pytest.raises(SystemExit):
        mark(world, foreign, "everybody")
    assert len(world.rows()) == before


def test_a_version_is_registered_with_its_access(world: World) -> None:
    def add(version: str, status: int = 201, **said: Any) -> Any:
        body = {**VERSION, "version": version, **said}
        path = f"/workflows/{family}/versions"
        return world.http("POST", path, status, json=body).json()

    made = world.http("POST", "/workflows", 201, json={"name": "flow", **VERSION})
    family = made.json()["id"]
    assert made.json()["versions"][0]["result_access"] is None
    assert add("2")["result_access"] is None
    assert add("3", result_access="job_readers")["result_access"] == "job_readers"
    for wrong in ("everybody", "", True):
        add("x", 422, result_access=wrong)
    assert add("4", result_access="restricted")["result_access"] == "restricted"
    # From here on, a version that says nothing does not open what was closed.
    assert add("5")["result_access"] == "restricted"
    assert add("6", result_access=None)["result_access"] == "restricted"
    assert add("7", result_access="job_readers")["result_access"] == "job_readers"
    # The others are as they were, and the log has what was stored.
    shown = world.http("GET", f"/workflows/{family}", 200).json()["versions"]
    expected = [
        None, None, "job_readers", "restricted", "restricted", "restricted",
        "job_readers",
    ]  # fmt: skip
    assert [each["result_access"] for each in shown] == expected
    assert [row.metadata_json["result_access"] for row in world.rows()] == expected

    other = {"name": "other", **VERSION, "result_access": "restricted"}
    first = world.http("POST", "/workflows", 201, json=other).json()["versions"][0]
    assert first["result_access"] == "restricted"


def test_a_version_added_while_another_is_marked_is_restricted_too(
    world: World,
) -> None:
    run = ran(world, None)
    version = version_of(world, run)
    path = f"/workflows/{version.workflow_family_id}/versions"
    with world.factory.begin() as first:
        set_result_access(
            first,
            cli_actor(),
            tenant_id=world.tenant_id,
            name=version.name,
            version=version.version,
            result_access="restricted",
        )
        thread, results = _in_thread(
            lambda: world.http("POST", path, 201, json=VERSION).json()["result_access"]
        )
        _wait_for_blocked(world.engine, 1)
        assert results == []
    thread.join(15)
    assert results == ["restricted"]


def test_marking_waits_for_the_lock_of_the_family(world: World) -> None:
    """Which a new version holds while it looks at the others."""
    run = ran(world, None)
    family_id = version_of(world, run).workflow_family_id
    with world.factory.begin() as holder:
        lock_family_exclusive(holder, family_id)
        thread, results = _in_thread(lambda: mark(world, run, "restricted"))
        _wait_for_blocked(world.engine, 1)
        assert results == []
    thread.join(15)
    assert "-> restricted" in str(results[0])


# ------------------------------------------------------------------------- the people


@pytest.mark.parametrize(
    ("role", "allowed"), [("viewer", False), ("operator", True), ("admin", True)]
)
def test_operators_and_admins_see_restricted_results(
    world: World, monkeypatch: pytest.MonkeyPatch, role: str, allowed: bool
) -> None:
    turn_login_on(monkeypatch)
    token, _ = add_person(world.factory, world.tenant_id, role)
    restricted, usual = ran(world, "restricted"), ran(world, None)
    for run, sees in ((restricted, allowed), (usual, True)):
        shown = ask(world, token, path=f"/api/v1/jobs/{run.job_id}")[1]
        assert shown["result"] == (RESULT if sees else None)
        assert shown["result_withheld"] is not sees
        link = ask(
            world, token, path=f"/api/v1/artifacts/{run.artifact_id}/download-url"
        )
        assert link[0] == (200 if sees else 403)


def trace_rule(
    world: World, value: str, role: Role, *, subject: bool = False, traces: bool = True
) -> UUID:
    with world.factory.begin() as session:
        rule, _ = add_rule(
            session,
            cli_actor(),
            tenant_id=world.tenant_id,
            kind="subject" if subject else "group",
            value=value,
            role=role,
            read_traces=traces,
        )
        return rule.id


def scopes(world: World, token: str | None) -> set[str]:
    status, shown = ask(world, token)
    assert status == 200
    return set(shown["scopes"])


VIEWER = {"workflow:read", "job:read", "worker:read", "session:read"}
OPERATOR = VIEWER | {"result:read", "job:write", "worker:write", "session:use"}


def test_the_rules_of_a_person_add_up(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The highest role of all of them, and traces if one of them gives traces."""
    turn_login_on(monkeypatch)
    trace_rule(world, "auditors", "viewer")
    trace_rule(world, "staff", "operator", traces=False)
    trace_rule(world, ANN, "viewer", subject=True)
    for groups, subject, expected in (
        (["staff"], "bob", OPERATOR),
        (["auditors"], "bob", VIEWER | {"trace:read"}),
        (["auditors", "staff"], "bob", OPERATOR | {"trace:read"}),
        (["staff", "auditors"], "bob", OPERATOR | {"trace:read"}),
        (["staff"], ANN, OPERATOR | {"trace:read"}),
        (["staff"], "bob", OPERATOR),  # out of the group: gone at the next login
    ):
        token = person(world, *groups, subject=subject)
        assert scopes(world, token) == expected, (groups, subject)


def test_the_trace_right_opens_traces_and_ends_with_its_rule(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn_login_on(monkeypatch)
    usual, restricted = ran(world, None), ran(world, "restricted")
    links = {
        run.job_id: f"/api/v1/artifacts/{file_of(world, run, 'trace')}/download-url"
        for run in (usual, restricted)
    }

    def opens(token: str | None, run: Run) -> bool:
        status, _ = ask(world, token, path=links[run.job_id])
        assert status in (200, 403)
        return status == 200

    rule_id = trace_rule(world, STAFF, "viewer")
    plain = trace_rule(world, "others", "admin", traces=False)
    viewer = person(world, STAFF)
    admin = person(world, "others", subject="bob")
    assert opens(viewer, usual) and not opens(admin, usual)
    # It shows the pages, so it does not go around the rule for results.
    assert not opens(viewer, restricted)

    # A rule never changes in place: the right would come or go without a word.
    for traces, value in ((False, STAFF), (True, "others")):
        role: Role = "viewer" if value == STAFF else "admin"
        with pytest.raises(AccessError, match="remove that rule first"):
            trace_rule(world, value, role, traces=traces)

    world.cli("remove-access-rule", "--rule-id", str(rule_id))
    assert sessions(world) == []
    assert ask(world, viewer)[0] == ask(world, viewer, path=links[usual.job_id])[0]
    assert ask(world, viewer)[0] == 401
    trace_rule(world, STAFF, "viewer", traces=False)
    again = person(world, STAFF)
    assert scopes(world, again) == VIEWER and not opens(again, usual)
    assert [
        row.metadata_json for row in world.rows() if row.target_id in (rule_id, plain)
    ] == [
        {"kind": "group", "role": "viewer", "read_traces": True},
        {"kind": "group", "role": "admin", "read_traces": False},
        {"kind": "group", "role": "viewer", "read_traces": True},
    ]


def _disable(world: World, user_id: UUID) -> None:
    world.cli("disable-user", "--user-id", str(user_id))


def _disable_with_sql(world: World, user_id: UUID) -> None:
    with world.factory.begin() as session:
        session.get_one(User, user_id).status = "disabled"


def _suspend(world: World, user_id: UUID) -> None:
    world.cli("suspend-tenant")


def _suspend_with_sql(world: World, user_id: UUID) -> None:
    with world.factory.begin() as session:
        session.get_one(Tenant, world.tenant_id).status = "suspended"


@pytest.mark.parametrize(
    "end", [_disable, _disable_with_sql, _suspend, _suspend_with_sql]
)
def test_the_trace_right_opens_nothing_for_who_is_shut_out(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    end: Callable[[World, UUID], None],
) -> None:
    turn_login_on(monkeypatch)
    trace = file_of(world, ran(world, None), "trace")
    link = f"/api/v1/artifacts/{trace}/download-url"
    trace_rule(world, STAFF, "viewer")
    token = person(world, STAFF)
    assert ask(world, token, path=link)[0] == 200
    with world.factory() as session:
        user_id = session.scalars(select(User.id)).one()
    end(world, user_id)
    assert ask(world, token, path=link)[0] == 401
    assert person(world, STAFF) is None  # and no way back in


def test_a_login_records_that_the_trace_right_came_or_went(
    world: World, monkeypatch: pytest.MonkeyPatch, lines: Lines
) -> None:
    turn_login_on(monkeypatch)
    trace_rule(world, "plain", "viewer", traces=False)
    trace_rule(world, "traces", "viewer")
    first = person(world, "traces")
    second = person(world, "plain")
    # As with the role: what the last login found holds in all browsers.
    assert scopes(world, first) == scopes(world, second) == VIEWER
    person(world, "plain")
    third = person(world, "plain", "traces")
    assert scopes(world, first) == scopes(world, third) == VIEWER | {"trace:read"}

    changes = [
        (row.action, row.metadata_json)
        for row in world.rows()
        if row.actor_type == "user" and row.action != "user.signed_in"
    ]
    assert changes == [
        ("user.created", {"role": "viewer", "read_traces": True}),
        ("user.trace_access_changed", {"read_traces": False}),
        ("user.trace_access_changed", {"read_traces": True}),
    ]
    with world.factory() as session:
        assert session.scalars(select(User.read_traces)).all() == [True]
    assert ANN not in lines.text


def test_a_role_without_a_meaning_gives_no_traces(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn_login_on(monkeypatch)
    token, user_id = add_person(world.factory, world.tenant_id, "owner")
    with world.factory.begin() as session:
        session.get_one(User, user_id).read_traces = True
    assert scopes(world, token) == set()


def test_the_trace_right_from_the_command_line(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    add = ("add-access-rule", "--group", f"{MARK} staff", "--role", "viewer")
    rule_id = world.cli(*add, "--read-traces").split()[2]
    assert "nothing changed" in world.cli(*add, "--read-traces")
    world.cli(*add, code=1)
    error = capsys.readouterr().err
    assert "role viewer with traces" in error and MARK not in error
    world.cli("add-access-rule", "--subject", ANN, "--role", "viewer")
    first, second = world.cli("list-access-rules").splitlines()
    assert first.startswith(f"{rule_id}  viewer with traces  created ")
    assert "  viewer  created " in second

    assert person(world, f"{MARK} staff") is not None
    [line] = world.cli("list-users").splitlines()
    assert "  active  viewer with traces  last login " in line


# ---------------------------------------------------------------------- the migration


def _added(connection: Connection) -> set[tuple[str, str]]:
    inspector = inspect(connection)
    inspector.clear_cache()
    found = {
        (table, column["name"])
        for table in ("workflows", "access_rules", "users")
        for column in inspector.get_columns(table)
        if column["name"] in ("result_access", "read_traces")
    }
    connection.commit()
    return found


def test_the_migration_changes_nothing_that_exists(
    fresh_migrated_engine: Engine,
) -> None:
    ids = {name: uuid4() for name in ("tenant", "family", "version", "rule", "user")}
    with fresh_migrated_engine.connect() as connection:

        def run(statement: str) -> list[Any]:
            done = connection.execute(text(statement), ids)
            found = list(done.all()) if done.returns_rows else []
            connection.commit()
            return found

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
        assert _added(connection) == set()
        run("INSERT INTO tenants (id, name, slug) VALUES (:tenant, 'T', 't')")
        run(
            "INSERT INTO workflow_families (id, tenant_id, name) "
            "VALUES (:family, :tenant, 'f')"
        )
        run(
            "INSERT INTO workflows (id, tenant_id, workflow_family_id, name, version, "
            "package_ref, entrypoint, checksum) "
            "VALUES (:version, :tenant, :family, 'f', '1', 'p', 'e', 'c')"
        )
        run(
            "INSERT INTO access_rules (id, tenant_id, kind, value, role) "
            "VALUES (:rule, :tenant, 'group', 'g', 'admin')"
        )
        run("INSERT INTO users (id, tenant_id, role) VALUES (:user, :tenant, 'admin')")

        command.upgrade(config, "head")
        command.check(config)
        connection.commit()
        assert _added(connection) == {
            ("workflows", "result_access"),
            ("access_rules", "read_traces"),
            ("users", "read_traces"),
        }
        assert run("SELECT result_access FROM workflows") == [(None,)]
        assert run("SELECT read_traces FROM access_rules") == [(False,)]
        assert run("SELECT read_traces FROM users") == [(False,)]
        with pytest.raises(IntegrityError, match="ck_workflows_result_access"):
            run("UPDATE workflows SET result_access = 'everybody'")
        connection.rollback()

        # The way back forgets the mark: the guide says to write it down before.
        run("UPDATE workflows SET result_access = 'restricted'")
        command.downgrade(config, revision.down_revision)
        connection.commit()
        assert _added(connection) == set()
        command.upgrade(config, "head")
        connection.commit()
        assert run("SELECT result_access FROM workflows") == [(None,)]
