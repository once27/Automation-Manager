# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 11 slices 12b and 12c: the registered checksum against what each worker
reports."""

import asyncio
import hashlib
import io
import json
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import redirect_stderr, redirect_stdout
from typing import Any
from uuid import UUID

import pytest
from browserfleet_api import cli, main
from browserfleet_api.api_keys import cli as api_keys_cli
from browserfleet_api.audit.log import SYSTEM
from browserfleet_api.broker.consumer import plan_dispatch
from browserfleet_api.broker.messages import DispatchMessage
from browserfleet_api.db.models import (
    ApiKey,
    AuditLog,
    Job,
    JobAttempt,
    Tenant,
    Worker,
    WorkerCredential,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.errors import (
    APIError,
    api_error_handler,
    unhandled_error_handler,
    validation_error_handler,
)
from browserfleet_api.scheduler import dispatch as scheduler_dispatch
from browserfleet_api.scheduler import main as scheduler_main
from browserfleet_api.scheduler.dispatch import DispatchState, Outcome
from browserfleet_api.scheduler.eligibility import (
    NO_FREE_CAPACITY,
    WORKFLOW_CHECKSUM_MISMATCH,
    WORKFLOW_NOT_ADVERTISED,
    JobNeeds,
)
from browserfleet_api.workflow_checksums import (
    CHECKSUMS_ENV,
    ChecksumMode,
    checksum_mode,
    is_checksum,
    reported_checksums,
)
from browserfleet_api.workflow_checksums_cli import correct_checksum
from browserfleet_api.workflow_locks import lock_family_shared
from browserfleet_api.workflows import router as workflows_router
from browserfleet_worker.workflows.checksum import registry_checksums
from browserfleet_worker.workflows.registry import default_registry
from database_support import migrated_engine  # noqa: F401  (fixture)
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from scheduling_support import (
    full_capabilities,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    run_dispatch_pass,
)
from sqlalchemy import Engine, select, text, update
from sqlalchemy.orm import Session, sessionmaker
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    WORKER_AUTH,
    Seed,
    _lock_waiters,
    _next_dispatch,
    _register,
    api_client,
    seed,
)

Factory = sessionmaker[Session]

GOOD = "sha256:" + "a1" * 32
OTHER = "sha256:" + "b2" * 32
PLACEHOLDER = "sha256:demo_extraction"
CLIENT_KEY = "bf_test_checksum_client_0001"
AUTH = {"Authorization": f"Bearer {CLIENT_KEY}"}
VERSION = {
    "version": "1.0.0",
    "package_ref": "registry.example/demo:1.0.0",
    "entrypoint": "run",
}


def _capabilities(checksum: Any = None, **extra: Any) -> dict[str, Any]:
    """Of a worker that reports this checksum for the demo workflow, or none."""
    if checksum is not None:
        extra["workflow_checksums"] = {"demo_extraction": {"1.0.0": checksum}}
    return full_capabilities(**extra)


@pytest.fixture
def factory(migrated_engine: Engine) -> Factory:
    return create_session_factory(migrated_engine)


@pytest.fixture(autouse=True)
def default_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CHECKSUMS_ENV, raising=False)


@pytest.fixture
def enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CHECKSUMS_ENV, "enforce")


@pytest.fixture
def client(factory: Factory) -> Iterator[TestClient]:
    application = FastAPI(
        exception_handlers={
            APIError: api_error_handler,
            RequestValidationError: validation_error_handler,
            Exception: unhandled_error_handler,
        }
    )
    application.state.session_factory = factory
    application.include_router(workflows_router)
    with factory.begin() as session:
        tenant = make_tenant(session)
        session.add(
            ApiKey(
                tenant_id=tenant.id,
                name="client",
                key_prefix=CLIENT_KEY[:16],
                secret_hash=hashlib.sha256(CLIENT_KEY.encode()).hexdigest(),
                scopes=["workflow:read", "workflow:write"],
            )
        )
    with TestClient(application, raise_server_exceptions=False) as test_client:
        yield test_client


def _queued(
    factory: Factory, *, registered: str = GOOD, workers: list[Any]
) -> tuple[UUID, list[UUID], UUID]:
    """A tenant with a job that waits, and one worker for each reported checksum.

    Returns the tenant, its workers in the given order, and the job.
    """
    with factory.begin() as session:
        tenant = make_tenant(session)
        ids = [
            make_worker(session, tenant, capabilities=_capabilities(reported)).id
            for reported in workers
        ]
        _, workflow = make_workflow(session, tenant)
        workflow.checksum = registered
        return tenant.id, ids, make_job(session, tenant, workflow).id


def _job(factory: Factory, job_id: UUID) -> Job:
    with factory() as session:
        return session.get_one(Job, job_id)


def _add_job(factory: Factory, tenant_id: UUID) -> UUID:
    with factory.begin() as session:
        workflow = session.scalars(
            select(Workflow).where(Workflow.tenant_id == tenant_id)
        ).one()
        return make_job(session, session.get_one(Tenant, tenant_id), workflow).id


# --------------------------------------------------------------------- the setting


def test_the_setting_is_report_unless_it_says_enforce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert checksum_mode() is ChecksumMode.REPORT
    for value, mode in (
        ("", ChecksumMode.REPORT),
        ("report", ChecksumMode.REPORT),
        (" enforce ", ChecksumMode.ENFORCE),
    ):
        monkeypatch.setenv(CHECKSUMS_ENV, value)
        assert checksum_mode() is mode
    for bad in ("Enforce", "true", "1", "off"):
        monkeypatch.setenv(CHECKSUMS_ENV, bad)
        # Not ValueError, which the scheduler reads as "this job can never be sent".
        with pytest.raises(RuntimeError, match=CHECKSUMS_ENV):
            checksum_mode()


def test_the_scheduler_does_not_start_with_a_bad_setting(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(CHECKSUMS_ENV, "enforced")

    assert scheduler_main.main() == 2
    assert CHECKSUMS_ENV in caplog.text


@pytest.mark.parametrize("mode", list(ChecksumMode))
def test_the_scheduler_says_at_its_start_which_setting_it_has(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mode: ChecksumMode,
) -> None:
    def nothing(*_: object, **__: object) -> None:
        pass

    monkeypatch.setenv(CHECKSUMS_ENV, mode.value)
    # Never connected to: what would use it is replaced.
    monkeypatch.setattr(
        scheduler_main, "get_database_url", lambda: "postgresql+psycopg://127.0.0.1:1/x"
    )
    monkeypatch.setattr(scheduler_main, "verify_schema_is_current", nothing)
    monkeypatch.setattr(scheduler_main, "run", nothing)

    assert scheduler_main.main() == 0

    [started] = [
        r.getMessage() for r in caplog.records if "scheduler started" in r.getMessage()
    ]
    assert started.endswith(f"workflow checksums: {mode.value}")


@pytest.mark.parametrize(
    ("value", "good"),
    [
        (GOOD, True),
        (PLACEHOLDER, False),
        (GOOD.upper(), False),
        (GOOD.replace("a1", "A1"), False),
        (GOOD + "\n", False),
        (GOOD[:-1], False),
        (GOOD + "0", False),
        (GOOD.removeprefix("sha256:"), False),
        ("", False),
        (None, False),
        (7, False),
    ],
)
def test_what_counts_as_a_checksum(value: Any, good: bool) -> None:
    assert is_checksum(value) is good


def test_malformed_reports_count_as_missing(factory: Factory, enforced: None) -> None:
    for broken in (
        None,
        "x",
        [GOOD],
        {"demo_extraction": GOOD},
        {"demo_extraction": [GOOD]},
    ):
        assert reported_checksums({"workflow_checksums": broken}) == {}
    # One bad entry does not hide a good one.
    assert reported_checksums(
        {"workflow_checksums": {"a": {"1": GOOD, "2": 5, "3": PLACEHOLDER}, "b": None}}
    ) == {("a", "1"): GOOD}

    for broken in (7, ["x"], {"x": GOOD}, PLACEHOLDER, GOOD.upper()):
        _, _, job_id = _queued(factory, workers=[broken])
        assert run_dispatch_pass(factory) == 0
        assert _job(factory, job_id).scheduling_reason == WORKFLOW_CHECKSUM_MISMATCH


# -------------------------------------------------------------------------- report


@pytest.mark.parametrize(
    ("reported", "said", "level"),
    [
        (None, "reports no checksum", logging.INFO),  # not known, so no warning
        (OTHER, "another checksum", logging.WARNING),
    ],
)
def test_report_mode_places_and_logs_once(
    factory: Factory,
    caplog: pytest.LogCaptureFixture,
    reported: str | None,
    said: str,
    level: int,
) -> None:
    caplog.set_level(logging.INFO, logger=scheduler_dispatch.__name__)
    tenant_id, [worker_id], first = _queued(factory, workers=[reported])
    state = DispatchState()

    assert run_dispatch_pass(factory, state) == 1
    second = _add_job(factory, tenant_id)
    assert run_dispatch_pass(factory, state) == 1

    assert {_job(factory, job).assigned_worker_id for job in (first, second)} == {
        worker_id
    }
    [record] = [r for r in caplog.records if "checksum" in r.getMessage()]
    assert record.levelno == level
    message = record.getMessage()
    assert said in message and str(worker_id) in message
    assert record.__dict__["worker_id"] == worker_id
    assert record.__dict__["tenant_id"] == tenant_id
    # Stored text stays out of the log.
    for stored in ("demo_extraction", GOOD, OTHER):
        assert stored not in message


def test_report_mode_is_silent_about_a_worker_with_the_registered_code(
    factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=scheduler_dispatch.__name__)
    _queued(factory, workers=[GOOD])

    assert run_dispatch_pass(factory) == 1
    assert "checksum" not in caplog.text


def test_report_mode_logs_again_when_the_worker_reports_something_else(
    factory: Factory, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=scheduler_dispatch.__name__)
    tenant_id, [worker_id], _ = _queued(factory, workers=[None])
    state = DispatchState()
    assert run_dispatch_pass(factory, state) == 1

    with factory.begin() as session:
        session.get_one(Worker, worker_id).capabilities = _capabilities(OTHER)
    _add_job(factory, tenant_id)
    assert run_dispatch_pass(factory, state) == 1

    levels = [r.levelno for r in caplog.records if "checksum" in r.getMessage()]
    assert levels == [logging.INFO, logging.WARNING]


def test_the_memory_of_what_was_logged_is_bounded(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(scheduler_dispatch, "_SEEN_LIMIT", 2)
    state = DispatchState()
    for _ in range(4):
        _queued(factory, workers=[None])
        assert run_dispatch_pass(factory, state) == 1
        assert 1 <= len(state.checksum_logged) <= 2


def test_an_older_worker_still_registers(
    api_client: TestClient, seed: Seed, factory: Factory
) -> None:
    """It says nothing of checksums, and gets jobs as before."""
    with api_client.websocket_connect(
        "/api/v1/workers/connect", headers=WORKER_AUTH
    ) as websocket:
        _register(websocket, seed.worker_id)
        with factory() as session:
            stored = session.get_one(Worker, seed.worker_id).capabilities
        assert "workflow_checksums" not in stored

        assert run_dispatch_pass(factory) == 1
        assert _next_dispatch(websocket)["job_id"] == str(seed.job_id)


# ------------------------------------------------------------------------- enforce


def test_enforced_a_job_goes_only_to_a_worker_with_the_registered_code(
    factory: Factory, enforced: None
) -> None:
    _, [_, _, right], job_id = _queued(factory, workers=[None, OTHER, GOOD])

    assert run_dispatch_pass(factory) == 1
    assert _job(factory, job_id).assigned_worker_id == right


@pytest.mark.parametrize("reported", [None, OTHER])
def test_enforced_a_job_waits_and_says_why(
    factory: Factory, enforced: None, reported: str | None
) -> None:
    _, _, job_id = _queued(factory, workers=[reported])

    assert run_dispatch_pass(factory) == 0
    job = _job(factory, job_id)
    assert (job.status, job.scheduling_reason) == ("QUEUED", WORKFLOW_CHECKSUM_MISMATCH)


def test_enforced_a_placeholder_never_matches(factory: Factory, enforced: None) -> None:
    """Also not a worker that reports the same text."""
    _, _, job_id = _queued(factory, registered=PLACEHOLDER, workers=[PLACEHOLDER, GOOD])

    assert run_dispatch_pass(factory) == 0
    assert _job(factory, job_id).scheduling_reason == WORKFLOW_CHECKSUM_MISMATCH


def test_the_checksum_is_the_reason_only_when_nothing_before_it_is(
    factory: Factory, enforced: None
) -> None:
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_worker(
            session, tenant, capabilities=full_capabilities(workflows=[("x", "1")])
        )
        _, workflow = make_workflow(session, tenant)
        workflow.checksum = GOOD
        absent = make_job(session, tenant, workflow).id
    # The one worker with the right code is full; the other has a free slot.
    tenant_id, [right, _], first = _queued(factory, workers=[GOOD, OTHER])
    with factory.begin() as session:
        session.get_one(Worker, right).max_concurrency = 1
    second = _add_job(factory, tenant_id)

    assert run_dispatch_pass(factory) == 1

    assert _job(factory, absent).scheduling_reason == WORKFLOW_NOT_ADVERTISED
    jobs = [_job(factory, first), _job(factory, second)]
    assert sorted(job.status for job in jobs) == ["DISPATCHED", "QUEUED"]
    [waiting] = [job for job in jobs if job.status == "QUEUED"]
    assert waiting.scheduling_reason == NO_FREE_CAPACITY


def _seen(factory: Factory) -> tuple[scheduler_dispatch.Candidate, JobNeeds]:
    with factory() as session:
        [candidate] = scheduler_dispatch._load_candidates(session)
    needs = scheduler_dispatch._needs_of(candidate)
    assert isinstance(needs, JobNeeds)
    return candidate, needs


def test_enforced_the_worker_is_compared_again_under_its_lock(
    factory: Factory, enforced: None
) -> None:
    """It registered anew, with other code, after the pass had read it."""
    _, [worker_id], job_id = _queued(factory, workers=[GOOD])
    candidate, needs = _seen(factory)
    with factory.begin() as session:
        session.get_one(Worker, worker_id).capabilities = _capabilities(OTHER)

    outcome = scheduler_dispatch.attempt_placement(factory, candidate, needs, worker_id)

    assert outcome is Outcome.WORKER_UNFIT
    assert _job(factory, job_id).status == "QUEUED"


def test_enforced_the_registered_checksum_is_read_again_under_the_lock(
    factory: Factory, enforced: None
) -> None:
    """It was corrected after the pass had read it."""
    _, [old, new], job_id = _queued(factory, workers=[GOOD, OTHER])
    candidate, needs = _seen(factory)
    with factory.begin() as session:
        session.execute(update(Workflow).values(checksum=OTHER))

    assert (
        scheduler_dispatch.attempt_placement(factory, candidate, needs, old)
        is Outcome.WORKER_UNFIT
    )
    assert (
        scheduler_dispatch.attempt_placement(factory, candidate, needs, new)
        is Outcome.PLACED
    )
    assert _job(factory, job_id).assigned_worker_id == new


def test_switching_back_to_report_frees_the_queue(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CHECKSUMS_ENV, "enforce")
    _, _, job_id = _queued(factory, workers=[None])
    assert run_dispatch_pass(factory) == 0

    monkeypatch.setenv(CHECKSUMS_ENV, "report")
    assert run_dispatch_pass(factory) == 1
    assert _job(factory, job_id).status == "DISPATCHED"


# ------------------------------------------------------- the consumer, once more


def test_what_a_worker_sends_is_what_is_read() -> None:
    sent = registry_checksums(default_registry())

    read = reported_checksums({"workflow_checksums": sent})

    assert sorted(read) == default_registry().approved()


def _placed(factory: Factory) -> tuple[DispatchMessage, UUID, UUID]:
    """A dispatch of a job that was placed on a worker with the registered code.

    Returns it with the worker's connection and credential.
    """
    tenant_id, [worker_id], job_id = _queued(factory, workers=[GOOD])
    assert run_dispatch_pass(factory) == 1
    with factory.begin() as session:
        credential = WorkerCredential(
            tenant_id=tenant_id,
            worker_id=worker_id,
            key_prefix="bfw_checksum_01",
            secret_hash=hashlib.sha256(b"unused").hexdigest(),
        )
        session.add(credential)
        session.flush()
        connection_id = session.get_one(Worker, worker_id).connection_id
        assert connection_id is not None
        attempt = session.scalars(
            select(JobAttempt).where(JobAttempt.job_id == job_id)
        ).one()
        assert attempt.dispatch_id is not None and attempt.lease_id is not None
        message = DispatchMessage(
            tenant_id, job_id, attempt.dispatch_id, attempt.lease_id, worker_id
        )
        return message, connection_id, credential.id


@pytest.mark.parametrize("reported", [None, OTHER])
@pytest.mark.parametrize("mode", list(ChecksumMode))
def test_a_dispatch_is_dropped_when_the_code_changed(
    factory: Factory,
    monkeypatch: pytest.MonkeyPatch,
    mode: ChecksumMode,
    reported: str | None,
) -> None:
    """The worker registered anew, with other code, after the job was placed."""
    monkeypatch.setenv(CHECKSUMS_ENV, mode.value)
    message, connection_id, credential_id = _placed(factory)

    def planned() -> object:
        return plan_dispatch(
            factory,
            message,
            connection_id=connection_id,
            credential_id=credential_id,
        )

    assert not isinstance(planned(), str), planned()
    with factory.begin() as session:
        session.get_one(Worker, message.worker_id).capabilities = _capabilities(
            reported
        )

    if mode is ChecksumMode.ENFORCE:
        assert planned() == "the worker does not report the registered checksum"
    else:
        assert not isinstance(planned(), str), planned()


# ------------------------------------------------------------- the API's start


def test_the_api_does_not_start_with_a_bad_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(CHECKSUMS_ENV, "enforced")
    monkeypatch.setattr(main, "configure_request_logging", lambda: None)

    async def start() -> None:
        async with main.lifespan(FastAPI()):
            pass

    with pytest.raises(RuntimeError, match=CHECKSUMS_ENV):
        asyncio.run(start())


# ------------------------------------------------------------- registering a version


@pytest.mark.parametrize("path", ["", "/{family}/versions"])
def test_enforced_a_version_needs_a_real_checksum(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    first = client.post(
        "/api/v1/workflows",
        headers=AUTH,
        json={"name": "first", "checksum": PLACEHOLDER, **VERSION},
    )
    assert first.status_code == 201, first.text  # accepted as before in report mode
    url = "/api/v1/workflows" + path.format(family=first.json()["id"])
    body = {**VERSION, "version": "2.0.0"} | ({} if path else {"name": "second"})
    monkeypatch.setenv(CHECKSUMS_ENV, "enforce")

    refused = client.post(url, headers=AUTH, json={**body, "checksum": PLACEHOLDER})

    assert refused.status_code == 422
    error = refused.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["details"]["errors"] == [
        {"location": ["body", "checksum"], "code": "checksum_not_sha256"}
    ]
    assert PLACEHOLDER not in refused.text
    accepted = client.post(url, headers=AUTH, json={**body, "checksum": f" {GOOD} "})
    assert accepted.status_code == 201, accepted.text


def test_a_bad_setting_in_the_api_is_not_the_clients_fault(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, factory: Factory
) -> None:
    monkeypatch.setenv(CHECKSUMS_ENV, "enforced")

    answer = client.post(
        "/api/v1/workflows",
        headers=AUTH,
        json={"name": "first", "checksum": GOOD, **VERSION},
    )

    assert answer.status_code == 500
    with factory() as session:
        assert session.scalars(select(Workflow)).all() == []


# -------------------------------------------------------------------- the commands


class Admin:
    """The admin CLI on the test database."""

    def __init__(self, engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
        def use_test_schema(_url: str) -> Engine:
            return engine

        monkeypatch.setattr(api_keys_cli, "create_engine", use_test_schema)
        monkeypatch.setattr(api_keys_cli, "get_database_url", lambda: "unused")

    def run(self, *arguments: str, code: int = 0) -> str:
        """What it printed, to either stream."""
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            assert cli.main(list(arguments)) == code
        return output.getvalue()

    def set(self, slug: str, checksum: str, *, code: int = 0) -> str:
        return self.run(
            "set-workflow-checksum", "--tenant-slug", slug, "--name", "demo_extraction",
            "--version", "1.0.0", "--checksum", checksum, code=code,
        )  # fmt: skip


@pytest.fixture
def admin(migrated_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Admin:
    return Admin(migrated_engine, monkeypatch)


def _slug(factory: Factory, tenant_id: UUID) -> str:
    with factory() as session:
        return session.get_one(Tenant, tenant_id).slug


def test_a_corrected_checksum_frees_the_queue(
    factory: Factory, admin: Admin, enforced: None
) -> None:
    tenant_id, _, job_id = _queued(factory, registered=PLACEHOLDER, workers=[GOOD])
    assert run_dispatch_pass(factory) == 0

    printed = admin.set(_slug(factory, tenant_id), GOOD)

    assert PLACEHOLDER in printed and GOOD in printed
    assert run_dispatch_pass(factory) == 1
    assert _job(factory, job_id).status == "DISPATCHED"


def test_a_correction_waits_for_a_placement_in_progress(
    factory: Factory, migrated_engine: Engine
) -> None:
    """After it has committed, no job is still being placed by the old value."""
    tenant_id, _, _ = _queued(factory, workers=[])
    done: list[str] = []

    def correct() -> None:
        with factory.begin() as session:
            done.append(
                correct_checksum(
                    session,
                    SYSTEM,
                    tenant_id=tenant_id,
                    name="demo_extraction",
                    version="1.0.0",
                    checksum=OTHER,
                )
            )

    thread = threading.Thread(target=correct, daemon=True)
    with factory.begin() as placing:  # holds what a placement holds
        family_id = placing.scalars(select(WorkflowFamily.id)).one()
        lock_family_shared(placing, family_id)
        pid = placing.scalar(text("SELECT pg_backend_pid()"))
        assert isinstance(pid, int)
        thread.start()
        deadline = time.monotonic() + 10
        while _lock_waiters(migrated_engine, pid) < 1:
            assert thread.is_alive() and not done, "the correction did not wait"
            assert time.monotonic() < deadline, (
                "the correction never asked for the lock"
            )
            time.sleep(0.02)
        assert placing.scalars(select(Workflow.checksum)).all() == [GOOD]
    thread.join(10)

    assert done == [GOOD]
    with factory() as session:
        assert session.scalars(select(Workflow.checksum)).all() == [OTHER]


def test_a_correction_is_in_the_audit_log_without_typed_text(
    factory: Factory, admin: Admin
) -> None:
    tenant_id, _, _ = _queued(factory, registered=PLACEHOLDER, workers=[])
    slug = _slug(factory, tenant_id)
    admin.set(slug, GOOD)
    admin.set(slug, OTHER)
    assert "already" in admin.set(slug, OTHER)  # changes and records nothing

    with factory() as session:
        family_id = session.scalars(select(WorkflowFamily.id)).one()
        workflow = session.scalars(select(Workflow)).one()
        rows = session.scalars(select(AuditLog).order_by(AuditLog.created_at)).all()
    assert workflow.checksum == OTHER
    version = str(workflow.id)
    assert [(row.tenant_id, row.action, row.target_id) for row in rows] == [
        (tenant_id, "workflow.checksum_changed", family_id)
    ] * 2
    # What was there before was no checksum but text that somebody typed.
    assert [row.metadata_json for row in rows] == [
        {"version_id": version, "old_checksum": None, "new_checksum": GOOD},
        {"version_id": version, "old_checksum": GOOD, "new_checksum": OTHER},
    ]
    assert PLACEHOLDER not in json.dumps([row.metadata_json for row in rows])


def test_the_command_refuses_what_is_not_a_checksum(
    factory: Factory, admin: Admin
) -> None:
    tenant_id, _, _ = _queued(factory, workers=[])
    slug = _slug(factory, tenant_id)
    for bad in (PLACEHOLDER, GOOD.upper(), GOOD[:-1], ""):
        with pytest.raises(SystemExit) as stopped:
            admin.set(slug, bad)
        assert stopped.value.code == 2
    with factory() as session:
        assert session.scalars(select(Workflow.checksum)).all() == [GOOD]
        assert session.scalars(select(AuditLog)).all() == []


def test_the_commands_are_limited_to_the_tenant(factory: Factory, admin: Admin) -> None:
    mine, _, _ = _queued(factory, registered=PLACEHOLDER, workers=[GOOD])
    with factory.begin() as session:
        stranger = make_tenant(session)
        # Its worker has the workflow of the first tenant, which it does not see.
        make_worker(session, stranger, capabilities=_capabilities(OTHER))
        slug = stranger.slug

    assert "does not exist" in admin.set(slug, GOOD, code=1)
    assert admin.run("list-workflow-checksums", "--tenant-slug", slug).strip() == (
        "no enabled workflow versions"
    )
    assert "does not exist" in admin.run(
        "list-workflow-checksums", "--tenant-slug", "nobody", code=1
    )

    with factory() as session:
        assert session.scalars(select(Workflow.checksum)).all() == [PLACEHOLDER]
    listed = admin.run("list-workflow-checksums", "--tenant-slug", _slug(factory, mine))
    assert "match 0  differ 1  none 0" in listed  # not the stranger's worker


def test_the_list_counts_the_workers_that_match_differ_or_say_nothing(
    factory: Factory, admin: Admin
) -> None:
    tenant_id, _, _ = _queued(factory, workers=[GOOD, GOOD, OTHER, None, PLACEHOLDER])
    with factory.begin() as session:
        tenant = session.get_one(Tenant, tenant_id)
        # Back tomorrow, so it counts; a disabled one gets no jobs.
        make_worker(
            session, tenant, status="OFFLINE", connected=False,
            capabilities=_capabilities(GOOD),
        )  # fmt: skip
        make_worker(
            session, tenant, status="DISABLED", capabilities=_capabilities(OTHER)
        )
        make_worker(  # does not have the workflow
            session, tenant, capabilities=full_capabilities(workflows=[("x", "1")])
        )
        _, draft = make_workflow(session, tenant, name="draft")
        _, off = make_workflow(session, tenant, name="version_off")
        off.enabled = False
        family, _ = make_workflow(session, tenant, name="family_off")
        family.enabled = False
        draft_id = draft.id

    printed = admin.run(
        "list-workflow-checksums", "--tenant-slug", _slug(factory, tenant_id)
    ).splitlines()

    assert len(printed) == 3
    assert printed[0].startswith(f"demo_extraction  1.0.0  {GOOD}  ")
    assert "match 3  differ 1  none 2" in printed[0]
    assert printed[1].startswith("draft  1.0.0  sha256:demo  ")
    assert "match 0  differ 0  none 0" in printed[1]
    assert str(draft_id) in printed[1] and "not a SHA-256" in printed[1]
    assert printed[2] == "2 of 2 versions are not ready for 'enforce'"


def test_the_list_says_when_everything_matches(factory: Factory, admin: Admin) -> None:
    tenant_id, _, _ = _queued(factory, workers=[GOOD])

    printed = admin.run(
        "list-workflow-checksums", "--tenant-slug", _slug(factory, tenant_id)
    )

    assert printed.splitlines()[-1] == "0 of 1 versions are not ready for 'enforce'"


def test_the_list_shows_control_characters_as_text(
    factory: Factory, admin: Admin
) -> None:
    """A name is a client's text, and the terminal is the administrator's."""
    with factory.begin() as session:
        tenant = make_tenant(session)
        make_workflow(session, tenant, name="a\x1b[2Jb\nc\u00e9")
        slug = tenant.slug

    printed = admin.run("list-workflow-checksums", "--tenant-slug", slug)

    assert "\x1b" not in printed and printed.isascii()
    assert printed.startswith("a\\x1b[2Jb\\nc\\xe9  1.0.0  ")
