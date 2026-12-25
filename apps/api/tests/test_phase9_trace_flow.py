# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""The spans of real jobs: one trace each, with the right parents and IDs."""

import time
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import pytest
from broker_support import FakeBroker
from browserfleet_api import tracing
from browserfleet_api.broker.publisher import publish_pass
from browserfleet_api.db.models import ApiInstance, Job, JobAttempt, OutboxEvent
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs import router, service
from browserfleet_api.jobs.dispatch_message import build_payload, reserve_upload_room
from browserfleet_api.jobs.leases import MAX_DISPATCH_FAILURES
from browserfleet_api.scheduler.dispatch import Outcome
from browserfleet_api.tracing import span_id_for
from browserfleet_api.workers import protocol
from browserfleet_api.workers.provisioning import create_worker
from fastapi.testclient import TestClient
from log_support import (
    SECRET,
    Lines,
    clean_logging,  # noqa: F401  (fixture)
    lines,  # noqa: F401  (fixture)
)
from pydantic import model_validator
from scheduling_support import (
    assign,
    credential_of,
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    migrated_engine,  # noqa: F401  (fixture)
    run_dispatch_pass,
)
from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session, sessionmaker
from starlette.websockets import WebSocketDisconnect
from test_phase9_log_correlation import (
    Tenant,
    Worker,
    _api,  # pyright: ignore[reportPrivateUsage]
    _connect,  # pyright: ignore[reportPrivateUsage]
    _submit,  # pyright: ignore[reportPrivateUsage]
    _tenant,  # pyright: ignore[reportPrivateUsage]
    _wait,  # pyright: ignore[reportPrivateUsage]
)
from trace_support import (
    Span,
    Spans,
    spans,  # noqa: F401  (fixture)
)

JOBS = "/api/v1/jobs"
Factory = sessionmaker[Session]
# The database in a container can be a little ahead of or behind this machine.
SLACK = 5_000_000_000
MS = 1_000_000
CONTEXT = "job.context"


def _nanoseconds(moment: datetime) -> int:
    since = moment - datetime(1970, 1, 1, tzinfo=UTC)
    return since // timedelta(microseconds=1) * 1000


@pytest.fixture
def factory(migrated_engine: Engine) -> Factory:
    return create_session_factory(migrated_engine)


@pytest.fixture
def client(factory: Factory, lines: Lines, spans: Spans) -> Iterator[TestClient]:
    with _api(factory) as client:
        yield client


# --------------------------------------------------------------- the whole journey


def test_spans_name_request_job_attempt_and_worker(
    client: TestClient, factory: Factory, spans: Spans, lines: Lines
) -> None:
    before = time.time_ns()
    tenant = _tenant(factory)
    job_id, request_id = _submit(client, tenant)
    with _connect(client, tenant) as socket:
        worker = Worker(socket, tenant)
        worker.register(CONTEXT)
        assert run_dispatch_pass(factory) == 1
        run = worker.accept()
        time.sleep(0.05)  # the steps below are of a run that took this long
        worker.steps(run, ("browser_launch", 0, 10, True), ("workflow", 12, 20, True))
        worker.complete(run)
        _wait(lambda: len(spans.all) >= 7, "the spans")

    with factory() as session:
        attempt = session.scalars(select(JobAttempt)).one()
        granted = session.get_one(Job, job_id).started_at
    assert granted is not None
    sent = worker.dispatch
    assert sent["tenant_id"] == str(tenant.id)
    assert sent["attempt_id"] == str(attempt.id)
    assert sent["trace_id"] == job_id.hex
    root, of_run = span_id_for(job_id), span_id_for(attempt.dispatch_id)
    assert {span.trace_id for span in spans.all} == {job_id.int}
    parents = {span.name: (span.span_id, span.parent_id) for span in spans.all}
    assert parents == {
        "job.submit": (root, None),
        "job.place": (None, root),
        "job.publish": (None, of_run),
        "job.deliver": (None, of_run),
        "job.attempt": (of_run, root),
        "worker.browser_launch": (None, of_run),
        "worker.workflow": (None, of_run),
    }
    assert not any(span.failed for span in spans.all)
    for span in spans.all:
        assert before - SLACK <= span.started <= span.ended <= time.time_ns() + SLACK
        assert span.attributes["tenant_id"] == str(tenant.id)
        assert span.attributes["job_id"] == str(job_id)
    submit = spans.one("job.submit")
    assert submit.attributes["request_id"] == request_id
    assert submit.attributes["api_key_id"]
    for name in set(parents) - {"job.submit"}:
        attributes = spans.one(name).attributes
        assert attributes["worker_id"] == str(tenant.worker_id), name
        assert attributes["dispatch_id"] == str(attempt.dispatch_id), name
        if name != "job.publish":
            assert attributes["attempt_id"] == str(attempt.id), name
    # Counted from the grant, on the database's clock, as the attempt's own span is.
    grant = _nanoseconds(granted)
    for name, start, end in (
        ("worker.browser_launch", 0, 10),
        ("worker.workflow", 12, 32),
    ):
        span = spans.one(name)
        assert abs(span.started - grant - start * MS) < MS
        assert abs(span.ended - grant - end * MS) < MS
        assert span.attributes["ok"] is True
        assert span.attributes["execution_id"] == run["execution_id"]
        assert span.attributes["attempt_number"] == 1
    assert spans.one("job.attempt").started <= grant + MS
    done = spans.one("job.attempt").attributes
    assert done["execution_id"] == run["execution_id"]
    assert (done["attempt_number"], done["attempt_status"]) == (1, "SUCCEEDED")
    assert done["outcome_unknown"] is False and "error_code" not in done
    # A log line of the job leads to the trace.
    mine = [line for line in lines.all() if line.get("job_id") == str(job_id)]
    assert mine and {line["trace_id"] for line in mine} == {job_id.hex}
    assert SECRET not in str(spans.all) and SECRET not in lines.text


def test_a_replayed_submission_makes_no_span(
    client: TestClient, factory: Factory, spans: Spans
) -> None:
    tenant = _tenant(factory)
    first, _ = _submit(client, tenant, **{"Idempotency-Key": "once"})
    again, _ = _submit(client, tenant, **{"Idempotency-Key": "once"})
    assert first == again
    assert len(spans.named("job.submit")) == 1


def test_the_loser_of_a_submission_race_makes_no_span(
    client: TestClient,
    factory: Factory,
    spans: Spans,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same request is stored by another one between the look-up and the insert."""
    tenant = _tenant(factory)
    look_up = router._job_by_idempotency_key  # pyright: ignore[reportPrivateUsage]
    answers: list[Any] = []
    winner: list[tuple[UUID, str]] = []

    def beaten(session: Session, **asked: Any) -> Any:
        found = look_up(session, **asked)
        answers.append(found)
        if len(answers) == 1:
            winner.append(_submit(client, tenant, **{"Idempotency-Key": "once"}))
        return found

    monkeypatch.setattr(router, "_job_by_idempotency_key", beaten)
    job_id, request_id = _submit(client, tenant, **{"Idempotency-Key": "once"})
    # Neither found the job at first; the loser was refused by the index and looked again.
    assert [found is None for found in answers] == [True, True, False]
    [(first_id, first_request)] = winner
    assert job_id == first_id and request_id != first_request
    assert spans.one("job.submit").attributes["request_id"] == first_request


def test_a_cancel_and_a_retry_are_spans_of_the_job(
    client: TestClient, factory: Factory, spans: Spans
) -> None:
    tenant = _tenant(factory)
    job_id, _ = _submit(client, tenant)

    def ask(what: str, version: int) -> Any:
        return client.post(
            f"{JOBS}/{job_id}/{what}",
            headers={**tenant.auth, "If-Match": f'"{version}"'},
        )

    assert ask("cancel", 9).status_code == 412
    cancelled = ask("cancel", 1)
    assert cancelled.status_code == 202
    assert ask("cancel", 2).status_code in (202, 409)  # nothing is left to cancel
    with factory.begin() as session:
        session.execute(update(Job).values(status="FAILED"))
    retried = ask("retry", 2)
    assert retried.status_code == 202, retried.text
    assert ask("retry", 2).status_code == 412
    for name, reply in (("job.cancel", cancelled), ("job.retry", retried)):
        span = spans.one(name)
        assert span.parent_id == span_id_for(job_id)
        assert span.attributes["request_id"] == reply.headers["X-Request-ID"]


def test_a_cancel_of_a_run_is_followed_to_the_worker(
    client: TestClient, factory: Factory, spans: Spans
) -> None:
    tenant = _tenant(factory)
    job_id, _ = _submit(client, tenant)
    with _connect(client, tenant) as socket:
        worker = Worker(socket, tenant)
        worker.register()
        run_dispatch_pass(factory)
        run = worker.accept()
        with factory() as session:
            version = session.scalars(select(Job.version)).one()
        reply = client.post(
            f"{JOBS}/{job_id}/cancel",
            headers={**tenant.auth, "If-Match": f'"{version}"'},
        )
        assert reply.status_code == 202, reply.text
        _wait(lambda: len(spans.named("job.deliver")) == 2, "the cancel")
    events = [span.attributes["event"] for span in spans.named("job.publish")]
    assert events == ["dispatch.published", "cancel.published"]
    # This worker did not declare that it can be interrupted.
    events = [span.attributes["event"] for span in spans.named("job.deliver")]
    assert events == ["dispatch.sent", "cancel.dropped"]
    of_run = span_id_for(UUID(run["dispatch_id"]))
    for name in ("job.publish", "job.deliver"):
        assert {span.parent_id for span in spans.named(name)} == {of_run}


def test_a_repeat_is_shown_as_a_repeat(
    client: TestClient, factory: Factory, spans: Spans
) -> None:
    tenant = _tenant(factory)
    _submit(client, tenant)
    with _connect(client, tenant) as socket:
        worker = Worker(socket, tenant)
        worker.register()
        run_dispatch_pass(factory)
        run = worker.accept()
        with factory.begin() as session:  # a crash after the confirm, before the commit
            session.execute(
                update(OutboxEvent)
                .where(OutboxEvent.event_type == "job.dispatched")
                .values(status="pending")
            )
        _wait(lambda: len(spans.named("job.deliver")) == 2, "the second delivery")
    assert len(spans.named("job.publish")) == 2
    of_run = span_id_for(UUID(run["dispatch_id"]))
    for name in ("job.publish", "job.deliver"):
        assert {span.parent_id for span in spans.named(name)} == {of_run}
    events = [span.attributes["event"] for span in spans.named("job.deliver")]
    assert events == ["dispatch.sent", "dispatch.dropped"]


def test_tenants_do_not_mix(client: TestClient, factory: Factory, spans: Spans) -> None:
    tenants = [_tenant(factory) for _ in range(2)]
    with ThreadPoolExecutor(6) as pool:
        replies = list(pool.map(partial(_submit, client), tenants * 8))
    made = [job_id for job_id, _ in replies]
    owner = {job_id: tenants[number % 2] for number, job_id in enumerate(made)}
    with _connect(client, tenants[0]) as one, _connect(client, tenants[1]) as two:
        workers = [Worker(one, tenants[0]), Worker(two, tenants[1])]
        for worker in workers:
            worker.register()
        assert run_dispatch_pass(factory) == 16

        def work(worker: Worker) -> None:
            for _ in range(8):
                worker.complete(worker.accept())

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(work, workers))
        _wait(lambda: len(spans.all) >= 16 * 5, "the spans")
    assert len(spans.all) == 16 * 5
    for span in spans.all:
        tenant = owner[UUID(int=span.trace_id)]
        assert span.attributes["job_id"] == str(UUID(int=span.trace_id))
        assert span.attributes["tenant_id"] == str(tenant.id)
        if "worker_id" in span.attributes:
            assert span.attributes["worker_id"] == str(tenant.worker_id)


def test_an_unroutable_dispatch_is_an_error(
    factory: Factory, spans: Spans, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from browserfleet_api.broker import publisher

    run = _dispatched(factory)
    broker = FakeBroker()  # nobody is bound
    assert asyncio.run(publish_pass(factory, broker)) == 1  # the job.queued event
    assert spans.named("job.publish") == []  # left for another try
    monkeypatch.setattr(publisher, "UNROUTABLE_RETRY_SECONDS", 0.0)
    assert asyncio.run(publish_pass(factory, broker)) == 1
    span = spans.one("job.publish")
    assert span.failed and span.attributes["event"] == "dispatch.unroutable"
    assert span.parent_id == span_id_for(run.dispatch_id)


# ------------------------------------------------------------------ how a run ends


@dataclass(frozen=True, slots=True)
class Run:
    tenant_id: UUID
    job_id: UUID
    worker_id: UUID
    attempt_id: UUID
    dispatch_id: UUID
    lease_id: UUID
    execution_id: UUID

    @property
    def ids(self) -> dict[str, Any]:
        names = ("tenant_id", "job_id", "worker_id", "dispatch_id", "lease_id")
        return {name: getattr(self, name) for name in names}


def _run_of(factory: Factory, job_id: UUID) -> Run:
    with factory() as session:
        attempt = session.scalars(
            select(JobAttempt)
            .where(JobAttempt.job_id == job_id)
            .order_by(JobAttempt.attempt_number.desc())
            .limit(1)
        ).one()
        assert attempt.worker_id is not None
        return Run(
            attempt.tenant_id,
            job_id,
            attempt.worker_id,
            attempt.id,
            attempt.dispatch_id,
            attempt.lease_id,
            uuid4(),
        )


def _dispatched(factory: Factory, *, retry_safe: bool = False) -> Run:
    with factory.begin() as session:
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        workflow.retry_safe = retry_safe
        make_worker(session, tenant)
        job = make_job(session, tenant, workflow, input_payload={"note": SECRET})
        job.max_attempts = 3
        service.create_queued_job(session, job)
    assert assign(factory, job.id) is Outcome.PLACED
    return _run_of(factory, job.id)


def _granted(factory: Factory, *, retry_safe: bool = False) -> Run:
    run = _dispatched(factory, retry_safe=retry_safe)
    with factory.begin() as session:
        decision = service.record_job_accepted(
            session,
            **run.ids,
            credential_id=credential_of(session, run.worker_id),
            execution_id=run.execution_id,
        )
    assert decision.granted, decision.reason
    return run


def _change(factory: Factory, model: Any, **values: Any) -> None:
    with factory.begin() as session:
        session.execute(update(model).values(**values))


def _past() -> datetime:
    return datetime.now(UTC) - timedelta(minutes=1)


def _complete(factory: Factory, run: Run) -> None:
    with factory.begin() as session:
        service.record_job_completed(
            session,
            **run.ids,
            execution_id=run.execution_id,
            # A worker whose clock is an hour ahead.
            started_at=datetime.now(UTC) + timedelta(hours=1),
            finished_at=datetime.now(UTC) + timedelta(hours=1),
            result={"page": SECRET},
            duration_ms=1,
        )


def _fail(factory: Factory, run: Run, code: str) -> None:
    with factory.begin() as session:
        service.record_job_failed(
            session,
            **run.ids,
            execution_id=run.execution_id,
            started_at=None,
            finished_at=datetime.now(UTC),
            error_code=code,
            error_message=SECRET,
        )


def _reject(factory: Factory, run: Run) -> None:
    with factory.begin() as session:
        assert service.record_job_rejected(session, **run.ids, reason=SECRET)


def _lose(factory: Factory, run: Run) -> None:
    _change(factory, JobAttempt, lease_expires_at=_past())
    with factory.begin() as session:
        if session.scalar(select(ApiInstance.instance_id)) is None:
            session.add(
                ApiInstance(
                    instance_id=uuid4(),
                    alive_since=datetime.now(UTC) - timedelta(hours=1),
                    last_seen_at=datetime.now(UTC) + timedelta(minutes=1),
                )
            )
    with factory.begin() as session:
        assert service.record_run_lost(
            session,
            tenant_id=run.tenant_id,
            job_id=run.job_id,
            attempt_id=run.attempt_id,
        )


def _expire(factory: Factory, run: Run) -> None:
    _change(factory, JobAttempt, lease_expires_at=_past())
    with factory.begin() as session:
        assert service.expire_dispatch(
            session,
            tenant_id=run.tenant_id,
            job_id=run.job_id,
            attempt_id=run.attempt_id,
        )


def _succeeded(factory: Factory) -> Run:
    run = _granted(factory)
    _complete(factory, run)
    return run


def _failed(factory: Factory) -> Run:
    run = _granted(factory)
    _fail(factory, run, SECRET)
    return run


def _failed_to_be_retried(factory: Factory) -> Run:
    run = _granted(factory, retry_safe=True)
    _fail(factory, run, "EXECUTION_ERROR")
    with factory() as session:
        assert session.scalars(select(Job.status)).one() == "RETRY_PENDING"
    return run


def _timed_out(factory: Factory) -> Run:
    run = _granted(factory)
    _fail(factory, run, "JOB_TIMEOUT")
    return run


def _stopped(factory: Factory) -> Run:
    run = _granted(factory)
    _change(factory, Job, status="CANCEL_REQUESTED")
    with factory.begin() as session:
        service.record_job_cancelled(
            session,
            **run.ids,
            execution_id=run.execution_id,
            finished_at=datetime.now(UTC),
            workflow_started=True,
        )
    return run


def _rejected(factory: Factory) -> Run:
    run = _dispatched(factory)
    _reject(factory, run)
    return run


def _cancelled_unstarted(factory: Factory) -> Run:
    run = _dispatched(factory)
    _change(factory, Job, status="CANCEL_REQUESTED")
    _reject(factory, run)
    return run


def _expired(factory: Factory) -> Run:
    run = _dispatched(factory)
    _expire(factory, run)
    return run


def _exhausted(factory: Factory) -> Run:
    """Two job changes in one transaction."""
    run = _dispatched(factory)
    _change(factory, Job, dispatch_failures=MAX_DISPATCH_FAILURES - 1)
    _change(factory, JobAttempt, delivered_at=datetime.now(UTC))
    _expire(factory, run)
    with factory() as session:
        assert session.scalars(select(Job.status)).one() == "FAILED"
    return run


def _dispatch_not_current(factory: Factory) -> Run:
    run = _dispatched(factory)
    _change(factory, Job, current_lease_id=uuid4())
    _expire(factory, run)
    return run


def _overdue(factory: Factory) -> Run:
    run = _dispatched(factory)
    _change(factory, Job, deadline_at=_past())
    with factory.begin() as session:
        assert service.expire_deadline(
            session, tenant_id=run.tenant_id, job_id=run.job_id
        )
    return run


def _lost(factory: Factory) -> Run:
    run = _granted(factory)
    _lose(factory, run)
    return run


def _lost_not_current(factory: Factory) -> Run:
    """The job itself does not change."""
    run = _granted(factory)
    _change(factory, Job, current_lease_id=uuid4())
    _lose(factory, run)
    return run


ENDINGS: dict[Callable[[Factory], Run], tuple[str, str | None]] = {
    _succeeded: ("SUCCEEDED", None),
    _failed: ("FAILED", "unknown"),
    _failed_to_be_retried: ("FAILED", "EXECUTION_ERROR"),
    _timed_out: ("TIMED_OUT", "JOB_TIMEOUT"),
    _stopped: ("CANCELLED", "CANCELLED_DURING_RUN"),
    _rejected: ("REJECTED", "DISPATCH_REJECTED"),
    _cancelled_unstarted: ("CANCELLED", "CANCELLED_BEFORE_START"),
    _expired: ("EXPIRED", "DISPATCH_EXPIRED"),
    _exhausted: ("EXPIRED", "DISPATCH_EXHAUSTED"),
    _dispatch_not_current: ("EXPIRED", "DISPATCH_EXPIRED"),
    _overdue: ("EXPIRED", "DEADLINE_PASSED"),
    _lost: ("LOST", "WORKER_LOST"),
    _lost_not_current: ("LOST", "WORKER_LOST"),
}


@pytest.mark.parametrize("end", ENDINGS, ids=lambda end: end.__name__.strip("_"))
def test_every_ending_makes_one_attempt_span(
    factory: Factory, spans: Spans, end: Callable[[Factory], Run]
) -> None:
    before = time.time_ns()
    run = end(factory)
    status, code = ENDINGS[end]
    span = spans.one("job.attempt")
    assert span.trace_id == run.job_id.int
    assert span.span_id == span_id_for(run.dispatch_id)
    assert span.parent_id == span_id_for(run.job_id)
    assert span.attributes["attempt_status"] == status
    assert span.attributes.get("error_code") == code
    assert span.failed == (status not in ("SUCCEEDED", "CANCELLED"))
    assert span.attributes["attempt_id"] == str(run.attempt_id)
    assert span.attributes["worker_id"] == str(run.worker_id)
    # On the database clock, whatever the worker's says.
    assert before - SLACK <= span.started < span.ended <= time.time_ns() + SLACK
    with factory() as session:
        attempt = session.scalars(select(JobAttempt)).one()
    assert attempt.status == status and attempt.finished_at is not None
    assert SECRET not in str(spans.all)


def test_retries_are_attempts_of_one_trace(factory: Factory, spans: Spans) -> None:
    run = _failed_to_be_retried(factory)
    _change(factory, Job, status="QUEUED", available_at=None)
    assert assign(factory, run.job_id) is Outcome.PLACED
    second = _run_of(factory, run.job_id)
    with factory.begin() as session:
        assert service.record_job_accepted(
            session,
            **second.ids,
            credential_id=credential_of(session, second.worker_id),
            execution_id=second.execution_id,
        ).granted
    _complete(factory, second)
    found = spans.named("job.attempt")
    assert [span.attributes["attempt_number"] for span in found] == [1, 2]
    assert len({span.trace_id for span in found}) == 1
    assert len({span.span_id for span in found}) == 2


def test_a_late_result_makes_no_second_span(factory: Factory, spans: Spans) -> None:
    run = _lost(factory)
    _complete(factory, run)
    with factory() as session:
        assert session.scalars(select(JobAttempt.status)).one() == "SUCCEEDED"
    assert spans.one("job.attempt").attributes["attempt_status"] == "LOST"


def test_a_repeated_report_makes_no_second_span(factory: Factory, spans: Spans) -> None:
    run = _succeeded(factory)
    with pytest.raises(service.InvalidJobTransitionError):
        _complete(factory, run)
    assert len(spans.named("job.attempt")) == 1


def test_a_rolled_back_change_makes_no_span(factory: Factory, spans: Spans) -> None:
    run = _granted(factory)
    count = len(spans.all)
    with pytest.raises(ZeroDivisionError), factory.begin() as session:
        service.record_job_rejected(session, **run.ids, reason="busy")
        raise ZeroDivisionError
    assert len(spans.all) == count
    _reject(factory, run)
    assert len(spans.named("job.attempt")) == 1


def test_a_placement_that_fails_makes_no_span(
    factory: Factory, spans: Spans, monkeypatch: pytest.MonkeyPatch
) -> None:
    from browserfleet_api.scheduler import dispatch

    run = _dispatched(factory)
    spans.all.clear()
    _change(factory, Job, status="QUEUED", current_lease_id=None)
    real = dispatch.run_after_commit

    def fail(*args: Any) -> None:
        real(*args)
        raise ZeroDivisionError

    monkeypatch.setattr(dispatch, "run_after_commit", fail)
    with pytest.raises(ZeroDivisionError):
        assign(factory, run.job_id)
    assert spans.all == []


def test_a_job_from_before_has_no_root(factory: Factory) -> None:
    tracing.use_sender(None)
    run = _granted(factory)
    kept = Spans()
    tracing.use_sender(kept)
    try:
        _complete(factory, run)
    finally:
        tracing.use_sender(None)
    [span] = kept.all
    assert span.name == "job.attempt"
    assert span.parent_id == span_id_for(run.job_id)


def test_nothing_is_asked_of_the_database_when_off(
    factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _granted(factory)
    asked: list[object] = []
    monkeypatch.setattr(service, "database_clock", asked.append)
    _complete(factory, run)
    assert asked == []


# -------------------------------------------------------------- the worker's steps

STEP = ("workflow", 0, 1, True)


@contextmanager
def _held_run(
    client: TestClient, factory: Factory, tenant: Tenant, *features: str
) -> Generator[tuple[Worker, dict[str, Any]]]:
    """One granted run of a worker with these features."""
    _submit(client, tenant)
    with _connect(client, tenant) as socket:
        worker = Worker(socket, tenant)
        worker.register(*features)
        assert run_dispatch_pass(factory) == 1
        yield worker, worker.accept()


def _steps(spans: Spans) -> list[Span]:
    return [span for span in spans.all if span.name.startswith("worker.")]


@pytest.mark.parametrize("traced", [True, False])
@pytest.mark.parametrize("declares", [True, False])
def test_an_older_worker_is_sent_no_new_field(
    client: TestClient, factory: Factory, declares: bool, traced: bool
) -> None:
    """It would refuse the whole dispatch over a name it does not know, even ``null``."""
    if not traced:
        tracing.use_sender(None)
    tenant = _tenant(factory)
    with _held_run(client, factory, tenant, *([CONTEXT] if declares else [])) as (
        worker,
        run,
    ):
        worker.complete(run)
    expected = {"tenant_id", "attempt_id"} if declares else set[str]()
    if declares and traced:
        expected.add("trace_id")
    assert {"tenant_id", "attempt_id", "trace_id"} & set(worker.dispatch) == expected


def _other_tenants_worker(factory: Factory, tenant: Tenant) -> tuple[Tenant, str]:
    del tenant
    return _tenant(factory), "linux-01"


def _same_tenants_worker(factory: Factory, tenant: Tenant) -> tuple[Tenant, str]:
    with factory.begin() as session:
        worker, credential = create_worker(
            session,
            tenant_id=tenant.id,
            worker_name="linux-02",
            platform="linux",
            environment="docker",
            hostname=None,
            max_concurrency=1,
        )
        auth = {"Authorization": f"Worker {credential}"}
        return replace(tenant, worker_id=worker.id, worker_auth=auth), "linux-02"


@pytest.mark.parametrize("other_of", [_other_tenants_worker, _same_tenants_worker])
def test_steps_of_another_workers_run_are_dropped(
    client: TestClient,
    factory: Factory,
    spans: Spans,
    other_of: Callable[[Factory, Tenant], tuple[Tenant, str]],
) -> None:
    tenant = _tenant(factory)
    with _held_run(client, factory, tenant, CONTEXT) as (worker, run):
        other, name = other_of(factory, tenant)
        with _connect(client, other) as socket:
            stranger = Worker(socket, other, name)
            stranger.register(CONTEXT)
            stranger.steps(run, STEP)
            stranger.still_connected()
        assert not _steps(spans)
        worker.steps(run, STEP)
        worker.complete(run)
    assert len(_steps(spans)) == 1


@pytest.mark.parametrize("wrong", ["job_id", "dispatch_id", "lease_id", "execution_id"])
def test_steps_for_a_run_it_does_not_hold_are_dropped(
    client: TestClient, factory: Factory, spans: Spans, lines: Lines, wrong: str
) -> None:
    tenant = _tenant(factory)
    with _held_run(client, factory, tenant, CONTEXT) as (worker, run):
        worker.steps({**run, wrong: str(uuid4())}, STEP)
        worker.still_connected()
        assert not _steps(spans)
        worker.complete(run)
        worker.steps(run, STEP)  # and not once the run has ended
        worker.still_connected()
    assert not _steps(spans)
    ignored = [x for x in lines.all() if "ignored the steps" in x["message"]]
    assert len(ignored) == 2
    assert {line["worker_id"] for line in ignored} == {str(tenant.worker_id)}
    with factory() as session:
        assert session.scalars(select(Job)).one().status == "SUCCEEDED"


def test_steps_of_a_run_that_lost_its_lease_are_dropped(
    client: TestClient, factory: Factory, spans: Spans
) -> None:
    tenant = _tenant(factory)
    with _held_run(client, factory, tenant, CONTEXT) as (worker, run):
        with factory.begin() as session:
            session.execute(update(Job).values(current_lease_id=None))
        worker.steps(run, STEP)
        worker.still_connected()
    assert not _steps(spans)


def test_steps_nobody_asked_for_are_dropped(
    client: TestClient, factory: Factory, spans: Spans, lines: Lines
) -> None:
    """Before the run is even looked up: this one is not the worker's."""
    tracing.use_sender(None)
    tenant = _tenant(factory)
    with _held_run(client, factory, tenant, CONTEXT) as (worker, run):
        worker.steps({**run, "lease_id": str(uuid4())}, STEP)
        worker.steps(run, STEP)
        worker.complete(run)
    assert not spans.all and "ignored the steps" not in lines.text


def test_an_unknown_step_is_other(
    client: TestClient, factory: Factory, spans: Spans, lines: Lines
) -> None:
    """A newer worker's, or a hostile one's: its text goes nowhere."""
    tenant = _tenant(factory)
    with _held_run(client, factory, tenant, CONTEXT) as (worker, run):
        worker.steps(run, (SECRET, 0, 1, False), ("screenshot", 0, 1, False))
        worker.complete(run)
    assert [(span.name, span.failed) for span in _steps(spans)] == [
        ("worker.other", True),
        ("worker.screenshot", True),
    ]
    assert {span.attributes["ok"] for span in _steps(spans)} == {False}
    assert SECRET not in str(spans.all) and SECRET not in lines.text


def test_steps_are_bounded(client: TestClient, factory: Factory, spans: Spans) -> None:
    """However long they are said to be, none begins or ends after now."""
    tenant = _tenant(factory)
    huge = 10**300
    with _held_run(client, factory, tenant, CONTEXT) as (worker, run):
        worker.steps(
            run,
            *[("workflow", 0, huge, True)] * 18,
            ("upload", huge, huge, True),
            ("upload", huge, 0, True),
        )
        worker.complete(run)
        _wait(lambda: bool(spans.named("job.attempt")), "the end")
    attempt = spans.one("job.attempt")
    assert len(_steps(spans)) == 20
    for span in _steps(spans):
        assert attempt.started - MS <= span.started <= span.ended <= attempt.ended


REFUSED: dict[str, Any] = {
    "too many": {
        "steps": [{"name": "a", "start_ms": 0, "duration_ms": 0, "ok": True}] * 21
    },
    "none": {"steps": []},
    "negative": {
        "steps": [{"name": "a", "start_ms": -1, "duration_ms": 0, "ok": True}]
    },
    "text": {
        "steps": [
            {"name": "a", "start_ms": 0, "duration_ms": 0, "ok": True, "text": SECRET}
        ]
    },
}


@pytest.mark.parametrize("payload", REFUSED.values(), ids=REFUSED)
def test_an_invalid_steps_message_is_refused(
    client: TestClient,
    factory: Factory,
    spans: Spans,
    lines: Lines,
    payload: dict[str, Any],
) -> None:
    """As any other invalid message: the connection ends, the job goes on."""
    tenant = _tenant(factory)
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        _held_run(client, factory, tenant, CONTEXT) as (worker, run),
    ):
        worker.send("job.steps", {**run, **payload})
        worker.next("nothing")
    assert closed.value.code == 1008
    assert not _steps(spans) and SECRET not in lines.text
    with factory() as session:
        assert session.scalars(select(Job)).one().status == "RUNNING"


class OlderCompleted(protocol.JobCompletedPayload):
    """As before slice 8c: every name it does not know is an error."""

    @model_validator(mode="before")
    @classmethod
    def refuse_the_new_name(cls, data: dict[str, Any]) -> dict[str, Any]:
        if "browser_launch_ms" in data:
            raise ValueError("extra inputs are not permitted")
        return data


def test_an_older_api_refuses_an_outcome_with_the_launch_time(
    client: TestClient, factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rolled back before the workers, which is the wrong order (ADR-0015).

    Refused on every connection, until the worker reaches a newer API. That its later
    reports wait meanwhile is shown in ``test_job_steps.py``.
    """
    tenant = _tenant(factory)
    with monkeypatch.context() as rolled_back:
        with (
            pytest.raises(WebSocketDisconnect) as closed,
            _held_run(client, factory, tenant, CONTEXT) as (worker, run),
        ):
            rolled_back.setattr(protocol, "JobCompletedPayload", OlderCompleted)
            worker.complete(run, browser_launch_ms=812)
        assert closed.value.code == 1008
        with (
            pytest.raises(WebSocketDisconnect) as closed,
            _connect(client, tenant) as socket,
        ):
            worker = Worker(socket, tenant)
            worker.register(CONTEXT)
            worker.complete(run, browser_launch_ms=812)
        assert closed.value.code == 1008
        with factory() as session:
            assert session.scalars(select(Job)).one().status == "RUNNING"
    with _connect(client, tenant) as socket:
        worker = Worker(socket, tenant)
        worker.register(CONTEXT)
        worker.complete(run, browser_launch_ms=812)
    with factory() as session:
        assert session.scalars(select(Job)).one().status == "SUCCEEDED"


def test_refusing_the_steps_alone_costs_one_connection(
    client: TestClient, factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The outcome here has no launch time, as when it did not fit in the message."""
    known = protocol.SUPPORTED_WORKER_MESSAGE_TYPES
    monkeypatch.setattr(protocol, "JobCompletedPayload", OlderCompleted)
    tenant = _tenant(factory)
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        _held_run(client, factory, tenant, CONTEXT) as (worker, run),
    ):
        monkeypatch.setattr(
            protocol, "SUPPORTED_WORKER_MESSAGE_TYPES", known - {"job.steps"}
        )
        worker.steps(run, STEP)
        worker.next("nothing")
    assert closed.value.code == 1008
    with _connect(client, tenant) as socket:
        worker = Worker(socket, tenant)
        worker.register(CONTEXT)
        worker.complete(run)
    with factory() as session:
        assert session.scalars(select(Job)).one().status == "SUCCEEDED"


def test_the_size_check_leaves_room_for_the_ids() -> None:
    """Else a job accepted at the limit could not be sent to a newer worker."""
    payload = build_payload(
        job_id=uuid4(),
        attempt_number=1,
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        lease_expires_at=datetime.now(UTC),
        workflow_name="demo_extraction",
        workflow_version="1.0.0",
        execution_config={},
        timeout_seconds=30,
        input_payload={},
        artifact_policy={},
    )
    assert not {"tenant_id", "attempt_id", "trace_id"} & set(payload.model_dump())

    reserve_upload_room(payload)

    sent = payload.model_dump(mode="json")
    assert len(sent["tenant_id"]) == len(sent["attempt_id"]) == 36
    assert len(sent["trace_id"]) == 32
