# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slice 3: job cancels, job retries and artifact links in the audit log.

``test_phase11_audit.py`` has a case for each of the three actions as well.
"""

import threading
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import (
    ApiKey,
    Artifact,
    AuditLog,
    Job,
    JobAttempt,
    JobEvent,
    OutboxEvent,
    Tenant,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.main import app
from database_support import (  # noqa: F401  (fixtures)
    fresh_migrated_engine,
    migrated_engine,
)
from log_support import Lines, clean_logging, lines  # noqa: F401  (fixtures)
from retention_support import RecordingStore, Run, expire, make_run
from sqlalchemy import Engine, select, text, update
from sqlalchemy.exc import OperationalError
from test_phase11_audit import (  # noqa: F401  (fixtures)
    MARK,
    World,
    _add_tenant,
    _wait_for_blocked,
    _world,
    world,
)


def _run(world: World, status: str, *, unknown: bool = False) -> Run:
    """A job at version 1 with one run that was granted."""
    run = make_run(world.factory, world.tenant_id)
    with world.factory.begin() as session:
        job = session.get_one(Job, run.job_id)
        job.status, job.input_payload = status, {"text": MARK}
        attempt = session.get_one(JobAttempt, run.attempt_id)
        attempt.status, attempt.outcome_unknown = "FAILED", unknown
        session.add(
            JobEvent(
                tenant_id=run.tenant_id,
                job_id=run.job_id,
                attempt_id=run.attempt_id,
                event_type="job.started",
                source="worker",
                payload={},
            )
        )
    return run


def _artifact(world: World) -> Run:
    run = make_run(world.factory, world.tenant_id)
    run.record(world.factory, RecordingStore())
    return run


def _post(world: World, job_id: UUID, verb: str, status: int, version: int = 1) -> Any:
    return world.http(
        "POST", f"/jobs/{job_id}/{verb}", status, headers={"If-Match": f'"{version}"'}
    )


def _link(world: World, artifact_id: UUID, status: int) -> Any:
    return world.http("GET", f"/artifacts/{artifact_id}/download-url", status)


def _state(world: World) -> list[tuple[Any, ...]]:
    """Everything that a cancel, a retry or a link could have written."""
    with world.factory() as session:
        found: list[tuple[Any, ...]] = [
            (job.id, job.status, job.version, job.max_attempts, job.finished_at)
            for job in session.scalars(select(Job).order_by(Job.id))
        ]
        for model in (JobEvent, OutboxEvent, Artifact, AuditLog):
            found += [
                (id_,) for id_ in session.scalars(select(model.id).order_by(model.id))
            ]
        return found


# --------------------------------------------------------------------- what is recorded


def test_cancel_retry_and_link_name_the_key_and_the_request(world: World) -> None:
    cancelled, retried = _run(world, "RUNNING"), _run(world, "FAILED", unknown=True)
    shown = _artifact(world)
    answers = [
        _post(world, cancelled.job_id, "cancel", 202),
        _post(world, retried.job_id, "retry?confirm_unknown_outcome=true", 202),
        _link(world, shown.artifact_id, 200),
    ]
    entries: list[tuple[str, str, str, dict[str, Any]]] = [
        ("job.cancel_requested", "job", str(cancelled.job_id), {}),
        (
            "job.retry_requested",
            "job",
            str(retried.job_id),
            {"confirmed_unknown_outcome": True},
        ),
        (
            "artifact.link_issued",
            "artifact",
            str(shown.artifact_id),
            {"job_id": str(shown.job_id)},
        ),
    ]
    page = world.http("GET", "/audit-logs", 200).json()
    assert [
        (
            item["action"],
            item["target_type"],
            item["target_id"],
            item["details"],
            item["actor"],
            item["request_id"],
        )
        for item in reversed(page["items"])
    ] == [
        (
            *entry,
            {"type": "api_key", "api_key_id": str(world.key_id)},
            answer.headers["X-Request-ID"],
        )
        for entry, answer in zip(
            entries,
            answers,
            strict=True,
        )
    ]


def test_the_log_line_names_the_job(world: World, lines: Lines) -> None:
    run = _run(world, "QUEUED")
    _post(world, run.job_id, "cancel", 202)
    [line] = [x for x in lines.all() if x.get("event") == "audit.job.cancel_requested"]
    assert line["job_id"] == str(run.job_id)


@pytest.mark.parametrize(
    ("before", "after"),
    [("QUEUED", "CANCELLED"), ("RUNNING", "CANCEL_REQUESTED")],
)
def test_a_repeated_cancel_leaves_no_second_row(
    world: World, before: str, after: str
) -> None:
    run = _run(world, before)
    first = _post(world, run.job_id, "cancel", 202)
    assert (first.json()["status"], first.headers["ETag"]) == (after, '"2"')
    state = _state(world)

    again = _post(world, run.job_id, "cancel", 202, version=2)
    assert (again.json(), again.headers["ETag"]) == (first.json(), '"2"')
    _post(world, run.job_id, "cancel", 412)  # the same request sent twice

    assert _state(world) == state
    assert len(world.rows()) == 1


def test_submitting_and_replaying_a_job_leaves_no_row(world: World) -> None:
    run = _run(world, "SUCCEEDED")
    with world.factory() as session:
        job = session.get_one(Job, run.job_id)
        workflow = session.get_one(Workflow, job.workflow_id)
        family = session.get_one(WorkflowFamily, workflow.workflow_family_id)
        body: dict[str, Any] = {
            "workflow": {"name": family.name, "version": workflow.version},
            "execution": {},
            "requirements": {},
            "input": {},
            "retry_policy": {},
        }
    ids = {
        world.http(
            "POST", "/jobs", 202, json=body, headers={"Idempotency-Key": "once"}
        ).json()["id"]
        for _ in range(2)
    }
    assert len(ids) == 1 and world.rows() == []


def test_each_link_leaves_a_row_also_for_a_key_that_only_reads(world: World) -> None:
    run = _artifact(world)
    with world.factory.begin() as session:
        session.execute(
            update(ApiKey).where(ApiKey.id == world.key_id).values(scopes=["job:read"])
        )
    for _ in range(2):
        _link(world, run.artifact_id, 200)
    assert [row.target_id for row in world.rows()] == [run.artifact_id] * 2
    # Listing artifacts gives nothing out.
    world.http("GET", f"/jobs/{run.job_id}/artifacts", 200)
    assert len(world.rows()) == 2


def test_nothing_of_the_link_or_the_input_is_kept(world: World, lines: Lines) -> None:
    cancelled, shown = _run(world, "QUEUED"), _artifact(world)
    _post(world, cancelled.job_id, "cancel", 202)
    url: str = _link(world, shown.artifact_id, 200).json()["url"]
    [signature] = parse_qs(urlsplit(url).query)["X-Amz-Signature"]
    with world.engine.connect() as connection:
        stored = "\n".join(
            connection.execute(text("SELECT a::text FROM audit_logs a")).scalars()
        )
    logged = lines.text
    assert logged.count("audit entry") == 2 and "artifact.link_issued" in stored
    for kept in (stored, logged):
        for hidden in (signature, "X-Amz", "storage.test", shown.key, MARK):
            assert hidden not in kept


# ----------------------------------------------------------------- with the change, or not


def test_a_refused_action_leaves_no_row(world: World, lines: Lines) -> None:
    ended, queued = _run(world, "SUCCEEDED"), _run(world, "QUEUED")
    unknown, off = _run(world, "FAILED", unknown=True), _run(world, "FAILED")
    shown, expired = _artifact(world), _artifact(world)
    expire(world.factory, expired)
    other_tenant, _, _ = _add_tenant(world.factory, "other")
    foreign = make_run(world.factory, other_tenant)
    foreign.record(world.factory, RecordingStore())
    with world.factory.begin() as session:
        workflow_id = session.get_one(Job, off.job_id).workflow_id
        session.get_one(Workflow, workflow_id).enabled = False
    before = _state(world)

    for job_id in (uuid4(), foreign.job_id):
        _post(world, job_id, "cancel", 404)
        _post(world, job_id, "retry", 404)
    for verb in ("cancel", "retry"):
        _post(world, queued.job_id, verb, 412, version=7)
        world.http("POST", f"/jobs/{queued.job_id}/{verb}", 428)
        _post(world, ended.job_id, verb, 409)
    _post(world, queued.job_id, "retry", 409)
    _post(world, unknown.job_id, "retry", 409)
    _post(world, off.job_id, "retry", 409)
    for artifact_id in (uuid4(), expired.artifact_id, foreign.artifact_id):
        _link(world, artifact_id, 404)
    app.state.artifact_store = None  # the fixture removes it
    _link(world, shown.artifact_id, 503)
    with world.factory.begin() as session:
        session.execute(
            update(ApiKey)
            .where(ApiKey.id == world.key_id)
            .values(scopes=["workflow:read"])
        )
    _post(world, queued.job_id, "cancel", 403)
    _link(world, shown.artifact_id, 403)

    assert _state(world) == before
    assert "audit entry" not in lines.text


def _refuse(engine: Engine, trigger: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION refuse() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN RAISE EXCEPTION 'refused'; END $$"
            )
        )
        connection.execute(text(f"{trigger} EXECUTE FUNCTION refuse()"))


@pytest.mark.parametrize("when", ["insert", "commit"])
def test_what_cannot_be_recorded_does_not_happen(
    fresh_migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    lines: Lines,
    when: str,
) -> None:
    world = _world(fresh_migrated_engine, monkeypatch)
    queued, running = _run(world, "QUEUED"), _run(world, "RUNNING")
    failed, shown = _run(world, "FAILED"), _artifact(world)
    _refuse(
        fresh_migrated_engine,
        "CREATE TRIGGER refuse BEFORE INSERT ON audit_logs FOR EACH ROW"
        if when == "insert"
        else "CREATE CONSTRAINT TRIGGER refuse AFTER INSERT ON audit_logs "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW",
    )
    before = _state(world)
    calls: list[Callable[[], Any]] = [
        lambda: _post(world, queued.job_id, "cancel", 500),
        lambda: _post(world, running.job_id, "cancel", 500),
        lambda: _post(world, failed.job_id, "retry", 500),
        lambda: _link(world, shown.artifact_id, 500),
    ]
    for call in calls:
        answer = call()
        assert answer.json()["error"]["code"] == "INTERNAL_ERROR"
        assert "storage.test" not in answer.text
        assert _state(world) == before
    assert "audit entry" not in lines.text


def test_a_link_that_cannot_be_signed_leaves_no_row(
    world: World, monkeypatch: pytest.MonkeyPatch, lines: Lines
) -> None:
    shown = _artifact(world)
    before = _state(world)

    def fail(self: RecordingStore, key: str, *, expires: timedelta) -> str:
        raise RuntimeError("signing failed")

    monkeypatch.setattr(RecordingStore, "download_url", fail)
    _link(world, shown.artifact_id, 500)
    assert _state(world) == before
    assert "audit entry" not in lines.text


def test_a_job_change_that_fails_at_its_commit_leaves_no_row(
    fresh_migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch, lines: Lines
) -> None:
    """The entry was already written then: it must be in the same transaction."""
    world = _world(fresh_migrated_engine, monkeypatch)
    queued, failed = _run(world, "QUEUED"), _run(world, "FAILED")
    _refuse(
        fresh_migrated_engine,
        "CREATE CONSTRAINT TRIGGER refuse AFTER INSERT ON job_events "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW",
    )
    before = _state(world)
    _post(world, queued.job_id, "cancel", 500)
    _post(world, failed.job_id, "retry", 500)
    assert _state(world) == before
    assert "audit entry" not in lines.text


# --------------------------------------------------------------------------------- locks


def _cancel_in_background(
    world: World, job_id: UUID, answers: list[int]
) -> threading.Thread:
    def cancel() -> None:
        answer = world.client.post(
            f"/api/v1/jobs/{job_id}/cancel",
            headers={**world.auth, "If-Match": '"1"'},
        )
        answers.append(answer.status_code)

    thread = threading.Thread(target=cancel)
    thread.start()
    return thread


def test_two_cancels_at_once_leave_one_row(world: World) -> None:
    run, answers = _run(world, "QUEUED"), list[int]()
    with world.factory() as holder:
        holder.execute(select(Job.id).where(Job.id == run.job_id).with_for_update())
        threads: list[threading.Thread] = []
        for count in (1, 2):
            threads.append(_cancel_in_background(world, run.job_id, answers))
            _wait_for_blocked(world.engine, count)
        holder.rollback()
    for thread in threads:
        thread.join(15)
    assert sorted(answers) == [202, 412]
    assert len(world.rows()) == 1


def test_a_placement_of_the_tenant_holds_up_no_cancel_and_no_link(world: World) -> None:
    """The scheduler's lock on the tenant, and what a request writes on its key."""
    run, shown = _run(world, "QUEUED"), _artifact(world)
    world.http("GET", "/jobs", 200)  # writes last_used_at, for the next minute
    with world.factory() as holder:
        for model, id_ in ((Tenant, world.tenant_id), (ApiKey, world.key_id)):
            holder.execute(
                select(model.id).where(model.id == id_).with_for_update(key_share=True)
            )
        done: list[int] = []
        thread = _cancel_in_background(world, run.job_id, done)
        thread.join(15)
        assert done == [202]
        assert _link(world, shown.artifact_id, 200)
        holder.rollback()


def test_the_row_is_written_while_the_job_is_locked(world: World) -> None:
    """Job before tenant and key, the order of ADR-0008; the other way could deadlock."""
    run, answers = _run(world, "QUEUED"), list[int]()
    with world.factory() as holder:
        holder.execute(
            select(Tenant.id).where(Tenant.id == world.tenant_id).with_for_update()
        )
        thread = _cancel_in_background(world, run.job_id, answers)
        _wait_for_blocked(world.engine, 1)
        with (
            pytest.raises(OperationalError, match="could not obtain lock"),
            world.factory() as other,
        ):
            other.execute(
                select(Job.id).where(Job.id == run.job_id).with_for_update(nowait=True)
            )
        holder.rollback()
    thread.join(15)
    assert answers == [202]
