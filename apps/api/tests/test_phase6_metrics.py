"""The metrics exporter (Phase 6 slice 5a, ADR-0011).

Platform totals read from PostgreSQL at scrape time, served by a process of its own.
"""

import asyncio
import logging
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2
import pytest
from browserfleet_api.db.models import (
    ApiInstance,
    JobAttempt,
    OutboxEvent,
    Tenant,
    WorkerPool,
)
from browserfleet_api.db.session import create_session_factory
from browserfleet_api.jobs.state_machine import JobState
from browserfleet_api.metrics.app import MetricsApp
from browserfleet_api.metrics.collect import (
    JOB_STATES,
    TERMINAL_STATES,
    WAITING_REASONS,
    WORKER_STATUSES,
    collect,
)
from browserfleet_api.metrics.config import (
    MetricsConfigError,
    MetricsSettings,
    load_metrics_settings,
)
from browserfleet_api.metrics.main import (
    create_exporter_engine,
    main,
    open_socket,
    serve,
)
from browserfleet_api.scheduler.dispatch import run_dispatch_pass
from database_support import fresh_migrated_engine
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.parser import text_string_to_metric_families
from scheduling_support import (
    make_job,
    make_tenant,
    make_worker,
    make_workflow,
    migrated_engine,
)
from sqlalchemy import Engine, make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

__all__ = ["fresh_migrated_engine", "migrated_engine"]

Samples = dict[tuple[str, tuple[tuple[str, str], ...]], float]

TOKEN = b"s3cret-token"
AUTHORIZED = {"Authorization": "Bearer s3cret-token"}


# ---------------------------------------------------------------- helpers


def _call(
    app: MetricsApp,
    *,
    path: str = "/metrics",
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> Any:
    async def one() -> tuple[int, dict[bytes, bytes], bytes]:
        sent = AUTHORIZED if headers is None else headers
        return await _request(app, path=path, method=method, headers=sent)

    return asyncio.run(one())


async def _request(
    app: MetricsApp,
    *,
    path: str = "/metrics",
    method: str = "GET",
    headers: dict[str, str] | None = AUTHORIZED,
) -> tuple[int, dict[bytes, bytes], bytes]:
    sent: list[Any] = []
    scope: dict[str, Any] = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": b"",
        "headers": [
            (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
        ],
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:
        sent.append(message)

    await app(scope, receive, send)
    body = b"".join(m.get("body", b"") for m in sent[1:])
    return sent[0]["status"], dict(sent[0]["headers"]), body


def _samples(body: bytes) -> Samples:
    return {
        (sample.name, tuple(sorted(sample.labels.items()))): sample.value
        for family in text_string_to_metric_families(body.decode())
        for sample in family.samples
    }


def _get(samples: Samples, name: str, **labels: str) -> float | None:
    return samples.get((f"browserfleet_{name}", tuple(sorted(labels.items()))))


def _exporter_url(engine: Engine) -> str:
    """The test database URL, pointed at the test's own schema."""
    with engine.connect() as connection:
        schema = connection.scalar(text("SELECT current_schema()"))
    url = make_url(os.environ["BROWSERFLEET_TEST_DATABASE_URL"])
    return url.update_query_dict(
        {"options": f"-csearch_path={schema},public"}
    ).render_as_string(hide_password=False)


@pytest.fixture
def exporter_engine(migrated_engine: Engine) -> Iterator[Engine]:
    engine = create_exporter_engine(_exporter_url(migrated_engine))
    try:
        yield engine
    finally:
        engine.dispose()


def _app(engine: Engine, **options: Any) -> MetricsApp:
    factory = create_session_factory(engine)
    return MetricsApp(lambda: collect(factory), token=TOKEN, **options)


def _scrape(engine: Engine) -> Samples:
    status, _, body = _call(_app(engine))
    assert status == 200
    return _samples(body)


def _attempt(
    job: Any, worker: Any, status: str = "RUNNING", *, held: bool = True
) -> JobAttempt:
    return JobAttempt(
        tenant_id=job.tenant_id,
        job_id=job.id,
        attempt_number=1,
        worker_id=worker.id,
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        lease_expires_at=datetime.now(UTC) + timedelta(hours=1 if held else -1),
        status=status,
    )


def _ago(seconds: float) -> datetime:
    return datetime.now(UTC) - timedelta(seconds=seconds)


# ---------------------------------------------------------------- what is reported


def test_metrics_report_queue_depth_and_oldest_wait(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    with Session(migrated_engine) as session, session.begin():
        tenants = [make_tenant(session), make_tenant(session)]
        workflows = [make_workflow(session, tenant)[1] for tenant in tenants]
        for tenant, workflow in zip(tenants, workflows, strict=True):  # totals
            waiting = make_job(session, tenant, workflow)
            waiting.scheduling_reason = "NO_WORKER_ONLINE"
            make_job(session, tenant, workflow)
            for status in ("RUNNING", "RETRY_PENDING", "SUCCEEDED", "FAILED"):
                make_job(session, tenant, workflow).status = status
        tenant, workflow = tenants[0], workflows[0]
        # Queued five minutes ago: the oldest wait.
        old = make_job(session, tenant, workflow)
        old.created_at = old.updated_at = _ago(300)
        old.scheduling_reason = "SOMETHING_A_NEWER_VERSION_WRITES"
        # An old job queued again just now (a manual retry) has not waited since
        # it was created.
        again = make_job(session, tenant, workflow)
        again.created_at, again.updated_at = _ago(9000), _ago(1)
        # One whose retry delay has not passed is not waiting yet.
        later = make_job(session, tenant, workflow, available_at=_ago(-3600))
        later.created_at = later.updated_at = _ago(8000)
        # A retry whose delay passed a moment ago has waited only since then.
        due = make_job(session, tenant, workflow, available_at=_ago(2))
        due.created_at = due.updated_at = _ago(7000)

    samples = _scrape(exporter_engine)

    assert _get(samples, "queue_depth", status="QUEUED") == 8
    assert _get(samples, "queue_depth", status="RUNNING") == 2
    assert _get(samples, "queue_depth", status="RETRY_PENDING") == 2
    assert _get(samples, "queue_depth", status="DISPATCHED") == 0
    assert _get(samples, "queue_depth", status="CANCEL_REQUESTED") == 0
    assert _get(samples, "queue_depth", status="SUCCEEDED") is None
    assert _get(samples, "queued_jobs", reason="NO_WORKER_ONLINE") == 2
    assert _get(samples, "queued_jobs", reason="none") == 5
    assert _get(samples, "queued_jobs", reason="other") == 1
    assert _get(samples, "queued_jobs", reason="NO_FREE_CAPACITY") == 0
    assert _get(samples, "queued_jobs", reason="WORKFLOW_CHECKSUM_MISMATCH") == 0
    wait = _get(samples, "queue_oldest_wait_seconds")
    assert wait is not None and 300 <= wait < 420
    assert _get(samples, "metrics_collect_success") == 1


def test_the_oldest_wait_without_a_reason_leaves_out_what_the_scheduler_explained(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    def queued(tenant: Any, workflow: Any, age: float, **options: Any) -> Any:
        job = make_job(session, tenant, workflow, **options)
        job.created_at = job.updated_at = _ago(age)
        return job

    with Session(migrated_engine) as session, session.begin():
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        suspended = make_tenant(session, status="suspended")
        _, theirs = make_workflow(session, suspended)
        queued(tenant, workflow, 5000).scheduling_reason = "NO_WORKER_ONLINE"
        queued(suspended, theirs, 6000)  # the scheduler never looks at it
        queued(tenant, workflow, 7000, available_at=_ago(-3600))  # not due
        queued(tenant, workflow, 300)

    samples = _scrape(exporter_engine)

    wait = _get(samples, "queue_oldest_unexplained_wait_seconds")
    assert wait is not None and 300 <= wait < 420
    everything = _get(samples, "queue_oldest_wait_seconds")
    assert everything is not None and 5000 <= everything < 5120


def test_jobs_of_a_suspended_tenant_are_not_in_the_queue_numbers(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    with Session(migrated_engine) as session, session.begin():
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        suspended = make_tenant(session, status="suspended")
        _, theirs = make_workflow(session, suspended)
        for owner, version, age, reason in (
            (tenant, workflow, 300, "NO_FREE_CAPACITY"),
            # Marked before the suspension; nothing takes the mark away.
            (suspended, theirs, 9000, "NO_WORKER_ONLINE"),
            (suspended, theirs, 8000, None),
        ):
            job = make_job(session, owner, version)
            job.created_at = job.updated_at = _ago(age)
            job.scheduling_reason = reason
        make_job(session, suspended, theirs).status = "RUNNING"
        suspended_id = suspended.id

    def check(no_worker: int, none: int, apart: int, wait: float) -> None:
        samples = _scrape(exporter_engine)
        assert _get(samples, "queued_jobs", reason="NO_FREE_CAPACITY") == 1
        assert _get(samples, "queued_jobs", reason="NO_WORKER_ONLINE") == no_worker
        assert _get(samples, "queued_jobs", reason="none") == none
        assert _get(samples, "queued_jobs_suspended") == apart
        oldest = _get(samples, "queue_oldest_wait_seconds")
        assert oldest is not None and wait <= oldest < wait + 120
        # Every unfinished job, whoever it belongs to.
        assert _get(samples, "queue_depth", status="QUEUED") == 3
        assert _get(samples, "queue_depth", status="RUNNING") == 1
        by_reason = sum(
            value
            for (name, _), value in samples.items()
            if name == "browserfleet_queued_jobs"
        )
        assert by_reason + apart == 3

    check(no_worker=0, none=0, apart=2, wait=300)
    with Session(migrated_engine) as session, session.begin():
        session.get_one(Tenant, suspended_id).status = "active"
    # They count again at once, with their true age.
    check(no_worker=1, none=1, apart=0, wait=9000)


def test_a_running_scheduler_leaves_no_unplaceable_job_unexplained(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    with Session(migrated_engine) as session, session.begin():
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        disabled_family, disabled = make_workflow(session, tenant, name="off")
        disabled_family.enabled = False
        suspended = make_tenant(session, status="suspended")
        _, theirs = make_workflow(session, suspended)
        for job in (
            make_job(session, tenant, workflow),  # no worker online
            make_job(session, tenant, disabled),
            make_job(session, suspended, theirs),
            make_job(session, tenant, workflow, requirements={"unknown": True}),
        ):
            job.created_at = job.updated_at = _ago(600)
    name = "queue_oldest_unexplained_wait_seconds"
    before = _get(_scrape(exporter_engine), name)
    assert before is not None and before >= 600  # no scheduler has looked yet

    run_dispatch_pass(create_session_factory(migrated_engine))

    samples = _scrape(exporter_engine)
    assert _get(samples, name) == 0
    assert _get(samples, "queued_jobs", reason="WORKFLOW_DISABLED") == 1
    assert _get(samples, "queued_jobs", reason="REQUIREMENTS_UNSUPPORTED") == 1
    everything = _get(samples, "queue_oldest_wait_seconds")
    assert everything is not None and everything >= 600


def test_an_empty_database_reports_zeros(exporter_engine: Engine) -> None:
    samples = _scrape(exporter_engine)

    assert _get(samples, "queue_oldest_wait_seconds") == 0
    assert _get(samples, "queue_oldest_unexplained_wait_seconds") == 0
    assert _get(samples, "queued_jobs_suspended") == 0
    assert _get(samples, "scheduler_instances_alive") == 0
    assert _get(samples, "outbox_oldest_pending_seconds") == 0
    assert _get(samples, "workers_online") == 0
    assert _get(samples, "worker_capacity") == 0
    # No readings is not a load of zero.
    assert _get(samples, "worker_cpu_usage", stat="avg") is None
    assert _get(samples, "worker_memory_usage", stat="max") is None
    assert _get(samples, "metrics_collect_success") == 1


def test_a_retry_that_is_not_due_has_not_waited(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    with Session(migrated_engine) as session, session.begin():
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        make_job(session, tenant, workflow, available_at=_ago(-3600))

    assert _get(_scrape(exporter_engine), "queue_oldest_wait_seconds") == 0


def test_metrics_report_online_workers_active_jobs_and_usage(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    with Session(migrated_engine) as session, session.begin():
        tenant = make_tenant(session)
        _, workflow = make_workflow(session, tenant)
        online = make_worker(session, tenant, max_concurrency=4)
        online.resource_usage = {"cpu": 0.2, "memory": 0.5}
        # It advertises less than it was provisioned for.
        busy = make_worker(
            session, make_tenant(session), status="BUSY", max_concurrency=8
        )
        busy.capabilities = {"max_concurrency": 2}
        busy.resource_usage = {"cpu": 0.6, "memory": 0.9}
        # From before usage was reported: online, but no reading.
        make_worker(session, tenant, status="DRAINING", max_concurrency=1)
        lapsed = make_worker(session, tenant, lease_valid=False, max_concurrency=16)
        lapsed.resource_usage = {"cpu": 1.0, "memory": 1.0}
        disabled = make_worker(session, tenant, status="DISABLED", max_concurrency=16)
        disabled.resource_usage = {"cpu": 1.0, "memory": 1.0}
        make_worker(session, tenant, status="OFFLINE", connected=False)
        for worker, held in ((online, True), (online, False), (lapsed, True)):
            job = make_job(session, worker_tenant(session, worker), workflow)
            session.add(_attempt(job, worker, held=held))

    samples = _scrape(exporter_engine)

    assert _get(samples, "workers", status="ONLINE") == 2  # the stored status
    assert _get(samples, "workers", status="BUSY") == 1
    assert _get(samples, "workers", status="DRAINING") == 1
    assert _get(samples, "workers", status="DISABLED") == 1
    assert _get(samples, "workers", status="OFFLINE") == 1
    assert _get(samples, "workers", status="ERROR") == 0
    assert _get(samples, "workers_online") == 3
    assert _get(samples, "worker_capacity") == 4 + 2 + 1
    assert _get(samples, "worker_active_jobs") == 1
    assert _get(samples, "worker_cpu_usage", stat="avg") == pytest.approx(0.4)
    assert _get(samples, "worker_cpu_usage", stat="max") == 0.6
    assert _get(samples, "worker_memory_usage", stat="avg") == pytest.approx(0.7)
    assert _get(samples, "worker_memory_usage", stat="max") == 0.9


def worker_tenant(session: Session, worker: Any) -> Any:
    return session.get_one(Tenant, worker.tenant_id)


def test_metrics_report_the_outbox_and_live_api_processes(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    with Session(migrated_engine) as session, session.begin():
        for status, age in (
            ("pending", 90),
            ("pending", 5),
            ("published", 900),
            ("failed", 900),
        ):
            session.add(
                OutboxEvent(
                    aggregate_type="job",
                    aggregate_id=uuid4(),
                    event_type="job.dispatch",
                    payload={},
                    status=status,
                    created_at=_ago(age),
                )
            )
        for seen in (1, 3, 600):
            session.add(
                ApiInstance(
                    instance_id=uuid4(), alive_since=_ago(900), last_seen_at=_ago(seen)
                )
            )

    samples = _scrape(exporter_engine)

    assert _get(samples, "outbox_pending") == 2
    age = _get(samples, "outbox_oldest_pending_seconds")
    assert age is not None and 90 <= age < 200
    assert _get(samples, "api_instances_alive") == 2


def test_metric_labels_come_only_from_fixed_sets(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    secrets = [
        "zq-tenant-name",
        "zq-slug",
        "zq-pool",
        "zq-worker",
        "zq_workflow",
        "zq-error",
        "zq-reason",
        "zq-status",
        "zq-region",
    ]
    ids: list[str] = []
    with Session(migrated_engine) as session, session.begin():
        tenant = make_tenant(session)
        tenant.name, tenant.slug = "zq-tenant-name", "zq-slug"
        _, workflow = make_workflow(session, tenant, name="zq_workflow")
        pool = WorkerPool(tenant_id=tenant.id, name="zq-pool", max_concurrency=1)
        session.add(pool)
        session.flush()
        worker = make_worker(session, tenant, name="zq-worker")
        worker.pool_id, worker.region = pool.id, "zq-region"
        worker.resource_usage = {"cpu": 0.1, "memory": 0.1}
        job = make_job(session, tenant, workflow)
        job.scheduling_reason = "zq-reason"
        make_job(session, tenant, workflow).status = "zq-status"
        attempt = _attempt(job, worker)
        attempt.error_code = "zq-error"
        session.add(attempt)
        ids = [str(x) for x in (tenant.id, pool.id, worker.id, job.id, workflow.id)]

    status, _, body = _call(_app(exporter_engine))

    assert status == 200
    for value in [*secrets, *ids]:
        assert value not in body.decode()
    allowed = {
        "status": {*JOB_STATES, *WORKER_STATUSES, "other"},
        "reason": {*WAITING_REASONS, "none", "other"},
        "stat": {"avg", "max"},
    }
    seen = _samples(body)
    assert seen[("browserfleet_queue_depth", (("status", "other"),))] == 1
    for _, labels in seen:
        for name, value in labels:
            assert value in allowed[name]


def test_every_job_state_is_either_terminal_or_counted() -> None:
    assert {*JOB_STATES, *TERMINAL_STATES} >= {state.value for state in JobState}
    assert not set(JOB_STATES) & set(TERMINAL_STATES)


def test_metrics_are_not_on_the_api_app() -> None:
    from browserfleet_api.main import app

    assert not [
        path
        for path in (getattr(r, "path", "") for r in app.routes)
        if "metric" in path
    ]


# ---------------------------------------------------------------- the database


def test_the_exporter_session_cannot_write_and_is_utc_with_a_timeout(
    exporter_engine: Engine,
) -> None:
    with exporter_engine.connect() as connection:
        assert connection.scalar(text("SHOW timezone")) == "UTC"
        assert connection.scalar(text("SHOW statement_timeout")) == "5s"
        assert connection.scalar(text("SHOW default_transaction_read_only")) == "on"
    with (
        pytest.raises(DBAPIError, match="read-only"),
        exporter_engine.begin() as connection,
    ):
        connection.execute(text("DELETE FROM api_instances"))


def test_scrape_survives_a_database_failure() -> None:
    engine = create_exporter_engine(
        "postgresql+psycopg://nobody:secret-password@127.0.0.1:1/none"
    )
    try:
        app = _app(engine)
        status, _, body = _call(app)
        assert status == 200
        samples = _samples(body)
        assert samples == {("browserfleet_metrics_collect_success", ()): 0.0}
        assert b"secret-password" not in body
    finally:
        engine.dispose()


def test_a_failure_drops_the_last_good_values() -> None:
    calls: list[int] = []

    def reading() -> list[Metric]:
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("database gone")
        return [GaugeMetricFamily("browserfleet_workers_online", "d", value=3)]

    app = MetricsApp(reading, token=TOKEN, max_age_seconds=0)
    assert _get(_samples(_call(app)[2]), "workers_online") == 3

    second = _samples(_call(app)[2])
    assert second == {("browserfleet_metrics_collect_success", ()): 0.0}


def test_a_slow_database_is_answered_in_time_and_read_once() -> None:
    release = threading.Event()
    calls: list[int] = []

    def reading() -> list[Metric]:
        calls.append(1)
        release.wait(30)
        return [GaugeMetricFamily("browserfleet_workers_online", "d", value=3)]

    app = MetricsApp(reading, token=TOKEN, max_age_seconds=0, wait_seconds=0.2)

    async def twice() -> None:
        started = time.monotonic()
        for _ in range(2):
            _, _, body = await _request(app)
            assert _samples(body) == {("browserfleet_metrics_collect_success", ()): 0.0}
        assert time.monotonic() - started < 5
        assert len(calls) == 1  # no second read piled on the stuck one
        release.set()

    asyncio.run(twice())


def test_concurrent_scrapes_collect_once() -> None:
    release = threading.Event()
    calls: list[int] = []

    def reading() -> list[Metric]:
        calls.append(1)
        release.wait(30)
        return [GaugeMetricFamily("browserfleet_workers_online", "d", value=3)]

    app = MetricsApp(reading, token=TOKEN)

    async def together() -> list[Any]:
        requests = [asyncio.create_task(_request(app)) for _ in range(5)]
        while not calls:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        assert not any(r.done() for r in requests)  # all held by the one read
        assert len(calls) == 1
        release.set()
        return list(await asyncio.gather(*requests))

    for _, _, body in asyncio.run(together()):
        assert _get(_samples(body), "workers_online") == 3
    _call(app)  # still fresh
    assert len(calls) == 1


@pytest.mark.parametrize("task_finished", [True, False])
def test_a_reading_that_ends_as_the_wait_runs_out_leaves_the_next_failure_logged(
    task_finished: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The wait can run out after the reading ended: its task done, or not yet."""
    calls: list[int] = []
    waits: list[int] = []
    returned = threading.Event()
    wait_for = asyncio.wait_for

    def reading() -> list[Metric]:
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("database gone")
        returned.set()
        return [GaugeMetricFamily("browserfleet_workers_online", "d", value=3)]

    async def runs_out_late(awaitable: Any, timeout: float) -> Any:
        waits.append(1)
        if len(waits) > 1:  # only the first wait runs out
            return await wait_for(awaitable, timeout)
        if task_finished:
            await awaitable
        else:
            await asyncio.sleep(0)  # the reading starts
            assert returned.wait(10)
            # Blocking on purpose: the thread ends, the loop cannot run the task.
            time.sleep(0.2)  # noqa: ASYNC251
        raise TimeoutError

    monkeypatch.setattr("asyncio.wait_for", runs_out_late)
    app = MetricsApp(reading, token=TOKEN, max_age_seconds=0)

    async def twice() -> tuple[Samples, Samples]:
        first = _samples((await _request(app))[2])
        await asyncio.sleep(0.2)  # the first task ends
        return first, _samples((await _request(app))[2])

    first, second = asyncio.run(twice())

    assert second == {("browserfleet_metrics_collect_success", ()): 0.0}
    messages = _complaints(caplog)
    assert messages[-1].startswith("could not read the metrics")
    if task_finished:  # it had answered: its values are served, nothing is said
        assert _get(first, "workers_online") == 3
        assert len(messages) == 1


# ---------------------------------------------------------------- who may scrape


def _reading() -> list[Metric]:
    return [GaugeMetricFamily("browserfleet_workers_online", "d", value=3)]


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "Bearer wrong",
        "Bearer ",
        "Basic s3cret-token",
        "s3cret-token",
        "Bearer s3cret-tokenx",
    ],
)
def test_scrape_without_the_token_is_401(authorization: str | None) -> None:
    calls: list[int] = []

    def reading() -> list[Metric]:
        calls.append(1)
        return _reading()

    app = MetricsApp(reading, token=b"s3cret-token")
    headers = {} if authorization is None else {"Authorization": authorization}

    for path in ("/metrics", "/anything"):
        status, sent, body = _call(app, path=path, headers=headers)
        assert (status, body) == (401, b"")
        assert sent[b"www-authenticate"] == b"Bearer"
    assert not calls  # nothing is read for someone unknown


def test_the_right_token_reads_only_the_metrics_path() -> None:
    app = MetricsApp(_reading, token=b"s3cret-token")
    headers = {"Authorization": "Bearer s3cret-token"}

    status, _, body = _call(app, headers=headers)
    assert status == 200 and _get(_samples(body), "workers_online") == 3
    assert _call(app, headers=headers, path="/")[0] == 404
    assert _call(app, headers=headers, method="POST")[0] == 405


def _files(tmp_path: Path) -> dict[str, str]:
    token = tmp_path / "token"
    token.write_text("  s3cret-token\n", encoding="utf-8")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    openssl = shutil.which("openssl") or r"C:\Program Files\Git\usr\bin\openssl.exe"
    # A throwaway key per test: none is stored in the repository.
    subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-keyout", str(key), "-out", str(cert), "-subj", "/CN=localhost"],
        check=True, capture_output=True,
    )  # fmt: skip
    return {
        "BROWSERFLEET_METRICS_TOKEN_FILE": str(token),
        "BROWSERFLEET_METRICS_TLS_CERT_FILE": str(cert),
        "BROWSERFLEET_METRICS_TLS_KEY_FILE": str(key),
    }


def test_the_default_is_plain_http_on_loopback_with_the_token(tmp_path: Path) -> None:
    files = _files(tmp_path)
    token_only = {
        "BROWSERFLEET_METRICS_TOKEN_FILE": files["BROWSERFLEET_METRICS_TOKEN_FILE"]
    }

    assert load_metrics_settings(token_only) == MetricsSettings(
        host="127.0.0.1", port=9464, token=TOKEN
    )


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_loopback_needs_the_token_too(host: str) -> None:
    with pytest.raises(MetricsConfigError, match="BROWSERFLEET_METRICS_TOKEN_FILE"):
        load_metrics_settings({"BROWSERFLEET_METRICS_HOST": host})


def test_without_a_token_the_exporter_exits_2(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("browserfleet_api.metrics.main.serve", _must_not_serve)
    monkeypatch.delenv("BROWSERFLEET_METRICS_TOKEN_FILE", raising=False)

    with caplog.at_level(logging.ERROR):
        assert main() == 2

    assert "BROWSERFLEET_METRICS_TOKEN_FILE" in caplog.text


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.1"])
def test_exporter_refuses_an_open_address_without_token_and_tls(
    host: str, tmp_path: Path
) -> None:
    files = _files(tmp_path)
    for missing in files:
        environ = {k: v for k, v in files.items() if k != missing}
        with pytest.raises(MetricsConfigError):
            load_metrics_settings({**environ, "BROWSERFLEET_METRICS_HOST": host})
    with pytest.raises(MetricsConfigError):
        load_metrics_settings({"BROWSERFLEET_METRICS_HOST": host})

    settings = load_metrics_settings({**files, "BROWSERFLEET_METRICS_HOST": host})
    assert settings.token == b"s3cret-token"
    assert "s3cret-token" not in repr(settings)


@pytest.mark.parametrize(
    "environ",
    [
        {"BROWSERFLEET_METRICS_PORT": "0"},
        {"BROWSERFLEET_METRICS_PORT": "70000"},
        {"BROWSERFLEET_METRICS_PORT": "http"},
        {"BROWSERFLEET_METRICS_HOST": "no-such-host.invalid"},
        {"BROWSERFLEET_METRICS_TOKEN_FILE": "/no/such/file"},
        {"BROWSERFLEET_METRICS_TLS_CERT_FILE": "/no/such/file"},
        {"BROWSERFLEET_METRICS_TLS_KEY_FILE": "/no/such/file"},
        {
            "BROWSERFLEET_METRICS_TLS_CERT_FILE": "/no/such/file",
            "BROWSERFLEET_METRICS_TLS_KEY_FILE": "/no/such/file",
        },
    ],
)
def test_a_bad_setting_stops_the_start(
    environ: dict[str, str], tmp_path: Path
) -> None:
    token = _files(tmp_path)["BROWSERFLEET_METRICS_TOKEN_FILE"]
    with pytest.raises(MetricsConfigError):
        load_metrics_settings({"BROWSERFLEET_METRICS_TOKEN_FILE": token, **environ})


def test_an_empty_token_file_stops_the_start(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text(" \n", encoding="utf-8")

    with pytest.raises(MetricsConfigError):
        load_metrics_settings({"BROWSERFLEET_METRICS_TOKEN_FILE": str(token)})


# ---------------------------------------------------------------- the process


def _give_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    token = tmp_path / "scrape-token"
    token.write_bytes(TOKEN)
    monkeypatch.setenv("BROWSERFLEET_METRICS_TOKEN_FILE", str(token))


def _must_not_serve(*_: object) -> None:
    raise AssertionError("the exporter started")


def test_exporter_reports_a_taken_port(
    migrated_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A start that wrongly goes through must fail the test, not serve forever.
    monkeypatch.setattr("browserfleet_api.metrics.main.serve", _must_not_serve)
    _give_token(monkeypatch, tmp_path)
    with socket.socket() as taken:
        # As another server holds it: uvicorn sets this, and on Windows a second
        # socket that sets it too takes the port over.
        taken.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", _exporter_url(migrated_engine))
        monkeypatch.setenv("BROWSERFLEET_METRICS_PORT", str(taken.getsockname()[1]))
        with caplog.at_level(logging.ERROR):
            assert main() == 2
    assert "cannot listen" in caplog.text


def test_exporter_refuses_a_schema_that_is_not_current(
    fresh_migrated_engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # It sets the version by hand, so it has a schema of its own.
    migrated_engine = fresh_migrated_engine
    with migrated_engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = 'older'"))
    monkeypatch.setattr("browserfleet_api.metrics.main.serve", _must_not_serve)
    _give_token(monkeypatch, tmp_path)
    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", _exporter_url(migrated_engine))
    with caplog.at_level(logging.ERROR):
        assert main() == 1
    assert "schema is at revision older" in caplog.text


@contextmanager
def _serving(
    app: MetricsApp, settings: MetricsSettings, *, stop_within: float = 20
) -> Generator[tuple[str, threading.Event, threading.Thread]]:
    """The real server on a free port. Yields its URL; checks that it stops."""
    listener = open_socket(settings.host, 0)
    scheme = "https" if settings.cert_file else "http"
    url = f"{scheme}://127.0.0.1:{listener.getsockname()[1]}/metrics"
    stop = threading.Event()
    thread = threading.Thread(
        target=serve, args=(app, settings, listener, stop), daemon=True
    )
    thread.start()
    try:
        yield url, stop, thread
    finally:
        stop.set()
        thread.join(stop_within)
        listener.close()
    assert not thread.is_alive()


def _fetch(url: str, **options: Any) -> httpx2.Response:
    """GET with the token, waiting for the server to come up."""
    options.setdefault("headers", AUTHORIZED)
    options.setdefault("timeout", 20)
    deadline = time.monotonic() + 20
    while True:
        try:
            return httpx2.get(url, **options)
        except httpx2.ConnectError:
            assert time.monotonic() < deadline
            time.sleep(0.05)


@pytest.mark.parametrize("tls", [False, True])
def test_the_exporter_serves_on_its_socket(tls: bool, tmp_path: Path) -> None:
    files = _files(tmp_path)
    if not tls:
        files = {
            "BROWSERFLEET_METRICS_TOKEN_FILE": files["BROWSERFLEET_METRICS_TOKEN_FILE"]
        }
    settings = load_metrics_settings(files)
    with _serving(MetricsApp(_reading, token=settings.token), settings) as (url, _, _):
        response = _fetch(url, verify=False)  # a throwaway certificate
        assert response.status_code == 200
        assert _get(_samples(response.content), "workers_online") == 3
        assert "server" not in response.headers


def test_tls_1_2_offers_only_authenticated_encryption(tmp_path: Path) -> None:
    settings = load_metrics_settings(_files(tmp_path))

    def handshake(port: int, ciphers: str | None) -> str:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # a throwaway certificate
        context.maximum_version = ssl.TLSVersion.TLSv1_2
        if ciphers is not None:
            context.set_ciphers(ciphers)
        with (
            socket.create_connection(("127.0.0.1", port), 10) as plain,
            context.wrap_socket(plain) as wrapped,
        ):
            chosen = wrapped.cipher()
            assert chosen is not None
            return chosen[0]

    with _serving(MetricsApp(_reading, token=TOKEN), settings) as (url, _, _):
        _fetch(url, verify=False)
        port = int(url.rsplit(":", 1)[1].split("/")[0])
        chosen = handshake(port, None)
        assert "GCM" in chosen or "CHACHA20" in chosen
        with pytest.raises(OSError):  # CBC with SHA-1
            handshake(port, "ECDHE-RSA-AES128-SHA:AES128-SHA:@SECLEVEL=0")


# ---------------------------------------------------------------- what main() wires


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_main_serves_with_the_token_and_tls_it_was_given(
    migrated_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    files = _files(tmp_path)
    for name, value in files.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("BROWSERFLEET_METRICS_PORT", str(_free_port()))
    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", _exporter_url(migrated_engine))
    served: list[tuple[MetricsApp, MetricsSettings]] = []

    def record(app: MetricsApp, settings: MetricsSettings, *_: object) -> None:
        served.append((app, settings))

    monkeypatch.setattr("browserfleet_api.metrics.main.serve", record)

    assert main() == 0

    [(app, settings)] = served
    assert settings.cert_file == files["BROWSERFLEET_METRICS_TLS_CERT_FILE"]
    assert settings.key_file == files["BROWSERFLEET_METRICS_TLS_KEY_FILE"]
    assert _call(app, headers={})[0] == 401
    status, _, body = _call(app, headers={"Authorization": "Bearer s3cret-token"})
    assert status == 200
    assert _get(_samples(body), "metrics_history_ready") == 1
    assert _get(_samples(body), "queue_oldest_wait_seconds") == 0


def test_a_host_name_is_judged_by_the_address_it_resolves_to(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    token = _files(tmp_path)["BROWSERFLEET_METRICS_TOKEN_FILE"]
    def resolve(host: str, *_: object, **__: object) -> list[Any]:
        assert host == "metrics.example"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.10", 0))]

    monkeypatch.setattr("socket.getaddrinfo", resolve)

    with pytest.raises(MetricsConfigError, match="other machines can reach"):
        load_metrics_settings(
            {
                "BROWSERFLEET_METRICS_HOST": "metrics.example",
                "BROWSERFLEET_METRICS_TOKEN_FILE": token,
            }
        )


@pytest.mark.parametrize(
    "url",
    [
        "notaurl-zqsecret",
        "postgresql+nodriver://u:zqsecret@h/d",
        "postgresql+psycopg://u:zqsecret@h:abc/d",
        "postgresql+psycopg://u:p@h:zqsecret/d",
    ],
)
def test_a_malformed_database_url_exits_2_without_echoing_it(
    url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("browserfleet_api.metrics.main.serve", _must_not_serve)
    _give_token(monkeypatch, tmp_path)
    monkeypatch.setenv("BROWSERFLEET_DATABASE_URL", url)

    with caplog.at_level(logging.DEBUG):
        assert main() == 2

    assert "BROWSERFLEET_DATABASE_URL" in caplog.text
    captured = capsys.readouterr()
    assert "zqsecret" not in caplog.text + captured.out + captured.err


# ---------------------------------------------------------------- a stalled database


class _Relay:
    """A TCP relay to the database that can stop forwarding without closing.

    A silenced connection gets no FIN and no reset: what a lost network path looks
    like to the client.
    """

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = int(self._listener.getsockname()[1])
        self.accepted = 0
        self.deaf = False  # new connections are silent too
        self.silence_on: bytes | None = None  # silence whoever sends this, once
        self._silent: set[int] = set()
        self._sockets: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def silence_open(self) -> None:
        self._silent.update(range(self.accepted))

    def _accept(self) -> None:
        with suppress(OSError):
            while True:
                client, _ = self._listener.accept()
                server = socket.create_connection(self._target)
                number = self.accepted
                if self.deaf:
                    self._silent.add(number)
                self._sockets += [client, server]
                self.accepted += 1
                for source, sink in ((client, server), (server, client)):
                    threading.Thread(
                        target=self._pump, args=(source, sink, number), daemon=True
                    ).start()

    def _pump(self, source: socket.socket, sink: socket.socket, number: int) -> None:
        with suppress(OSError):
            while data := source.recv(65536):
                if self.silence_on is not None and self.silence_on in data:
                    self.silence_on = None
                    self._silent.add(number)
                if number not in self._silent:
                    sink.sendall(data)

    def close(self) -> None:
        for connection in [self._listener, *self._sockets]:
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            connection.close()


@pytest.fixture
def relay() -> Iterator[_Relay]:
    url = make_url(os.environ["BROWSERFLEET_TEST_DATABASE_URL"])
    relay = _Relay(url.host or "127.0.0.1", url.port or 5432)
    try:
        yield relay
    finally:
        relay.close()  # also frees a reading that is still waiting


@pytest.fixture
def relayed_engine(migrated_engine: Engine, relay: _Relay) -> Iterator[Engine]:
    url = make_url(_exporter_url(migrated_engine)).set(
        host="127.0.0.1", port=relay.port
    )
    engine = create_exporter_engine(
        url.render_as_string(hide_password=False), answer_seconds=10
    )
    try:
        yield engine
    finally:
        relay.close()
        engine.dispose()


def _collected(url: str) -> float | None:
    response = _fetch(url, timeout=60)
    return _get(_samples(response.content), "metrics_collect_success")


def _complaints(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("browserfleet_api.metrics")
        and record.levelno >= logging.WARNING
    ]


def test_a_silent_connection_is_given_up_and_replaced(
    relayed_engine: Engine, relay: _Relay, caplog: pytest.LogCaptureFixture
) -> None:
    app = _app(relayed_engine, max_age_seconds=0, wait_seconds=3)
    with _serving(app, MetricsSettings("127.0.0.1", 0, TOKEN)) as (url, _, _):
        assert _collected(url) == 1
        relay.silence_open()
        assert _collected(url) == 0
        assert _collected(url) == 0
        deadline = time.monotonic() + 20
        while _collected(url) != 1:
            assert time.monotonic() < deadline, "the silent connection was kept"
        assert relay.accepted == 2
    assert len(_complaints(caplog)) == 1  # once for the outage


def test_a_query_that_is_never_answered_fails_that_reading_only(
    relayed_engine: Engine, relay: _Relay, caplog: pytest.LogCaptureFixture
) -> None:
    app = _app(relayed_engine, max_age_seconds=0, wait_seconds=30)
    with _serving(app, MetricsSettings("127.0.0.1", 0, TOKEN)) as (url, _, _):
        assert _collected(url) == 1
        relay.silence_on = b"FROM jobs"  # past the ping, in the middle of a reading
        assert _collected(url) == 0
        assert _collected(url) == 1
        assert relay.accepted == 2
    assert len(_complaints(caplog)) == 1


def test_the_exporter_stops_while_the_database_is_silent(
    relayed_engine: Engine, relay: _Relay
) -> None:
    app = _app(relayed_engine, max_age_seconds=0, wait_seconds=3)
    with _serving(app, MetricsSettings("127.0.0.1", 0, TOKEN), stop_within=40) as (url, _, _):
        assert _collected(url) == 1
        relay.deaf = True
        relay.silence_open()
        assert _collected(url) == 0  # a reading is now waiting


def test_connecting_to_a_server_that_never_answers_gives_up() -> None:
    errors: list[BaseException] = []
    with socket.create_server(("127.0.0.1", 0)) as mute:
        engine = create_exporter_engine(
            f"postgresql+psycopg://u:p@127.0.0.1:{mute.getsockname()[1]}/d"
        )

        def connect() -> None:
            try:
                engine.connect().close()
            except BaseException as error:  # noqa: BLE001
                errors.append(error)

        thread = threading.Thread(target=connect, daemon=True)
        thread.start()
        thread.join(20)
        waiting = thread.is_alive()
    engine.dispose()

    assert not waiting
    assert isinstance(errors[0], DBAPIError)


def test_a_dropped_connection_costs_no_failed_scrape(
    migrated_engine: Engine, exporter_engine: Engine
) -> None:
    app = _app(exporter_engine, max_age_seconds=0)
    assert _get(_samples(_call(app)[2]), "metrics_collect_success") == 1
    with exporter_engine.connect() as connection:  # the one pooled connection
        backend = connection.scalar(text("SELECT pg_backend_pid()"))
    with migrated_engine.begin() as connection:  # as a database restart does
        assert connection.scalar(
            text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": backend}
        )

    assert _get(_samples(_call(app)[2]), "metrics_collect_success") == 1
