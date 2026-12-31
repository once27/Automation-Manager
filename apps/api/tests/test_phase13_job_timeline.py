# ruff: noqa: F811
# pyright: reportPrivateUsage=false, reportUnusedImport=false
"""Phase 13: which worker ran what, ``GET /api/v1/jobs/timeline``."""

import hashlib
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_api.db.models import ApiKey, Job, JobAttempt, Tenant, Workflow
from browserfleet_api.jobs.timeline import read_job_timeline
from fastapi.testclient import TestClient
from scheduling_support import make_job, make_tenant, make_worker, make_workflow
from sqlalchemy import Engine, func
from sqlalchemy.orm import Session, sessionmaker
from test_phase4_dispatch import AUTH as RUN_AUTH
from test_phase4_dispatch import (  # noqa: F401  (fixtures)
    Seed,
    _dispatch,
    _lease,
    _report,
    api_client,
    seed,
)
from test_phase5_leases import _answer, _send
from test_phase5_scheduler import (  # noqa: F401  (fixtures)
    AUTH,
    _api_key,
    client,
    factory,
    migrated_engine,
)
from test_phase6_cancellation import _connect, _run
from test_phase6_loss import _lose_a_run

Factory = sessionmaker[Session]

URL = "/api/v1/jobs/timeline"
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
OTHER_KEY = "bf_other_tenant_timeline_0001"
FIELDS = {
    "job_id",
    "attempt_number",
    "worker_id",
    "workflow_name",
    "job_status",
    "status",
    "error_code",
    "started_at",
    "finished_at",
    "delivered_at",
}


def _timeline(
    client: TestClient, headers: dict[str, str] = AUTH, **params: int
) -> dict[str, Any]:
    response = client.get(URL, headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _runs(body: dict[str, Any]) -> list[tuple[str, int]]:
    return [(item["job_id"], item["attempt_number"]) for item in body["items"]]


def _job(
    session: Session, tenant: Tenant, workflow: Workflow, status: str = "SUCCEEDED"
) -> Job:
    job = make_job(session, tenant, workflow)
    job.status = status
    session.flush()
    return job


def _attempt(
    session: Session,
    job: Job,
    status: str = "SUCCEEDED",
    *,
    number: int = 1,
    worker_id: UUID | None = None,
    started: timedelta | None = None,
    finished: timedelta | None = None,
    delivered: timedelta | None = None,
    **values: Any,
) -> tuple[str, int]:
    """An attempt whose times are given as their age on the database clock."""

    def ago(age: timedelta | None) -> Any:
        return None if age is None else func.now() - age

    session.add(
        JobAttempt(
            tenant_id=job.tenant_id,
            job_id=job.id,
            attempt_number=number,
            worker_id=worker_id,
            dispatch_id=uuid4(),
            lease_id=uuid4(),
            status=status,
            started_at=ago(started),
            finished_at=ago(finished),
            delivered_at=ago(delivered),
            **values,
        )
    )
    session.flush()
    return str(job.id), number


def _tenant(session: Session) -> tuple[Tenant, Workflow]:
    tenant = make_tenant(session)
    _api_key(session, tenant)
    return tenant, make_workflow(session, tenant)[1]


# ------------------------------------------------------------------------ the answer


def test_a_running_and_a_finished_run_and_nothing_else_about_them(
    factory: Factory, client: TestClient
) -> None:
    secret = "ZQ_SENTINEL_7731"
    with factory.begin() as session:
        tenant, workflow = _tenant(session)
        worker_id = make_worker(session, tenant).id
        ended = make_job(
            session,
            tenant,
            workflow,
            input_payload={"url": secret},
            execution_config={"note": secret},
            requirements={"note": secret},
        )
        ended.status = "FAILED"
        ended.result_payload = {"value": secret}
        _attempt(
            session,
            ended,
            "FAILED",
            worker_id=worker_id,
            started=20 * MINUTE,
            finished=10 * MINUTE,
            delivered=21 * MINUTE,
            error_code="WORKFLOW_ERROR",
            error_message=secret,
            result_payload={"value": secret},
            metrics={"note": secret},
        )
        running = _job(session, tenant, workflow, "RUNNING")
        _attempt(session, running, "RUNNING", worker_id=worker_id, started=5 * MINUTE)
        ended_id, running_id = str(ended.id), str(running.id)

    response = client.get(URL, headers=AUTH)

    assert response.status_code == 200, response.text
    body = response.json()
    assert secret not in response.text
    assert set(body) == {"as_of", "since", "truncated", "items"}
    as_of = datetime.fromisoformat(body["as_of"])
    assert body["as_of"].endswith("Z") and body["since"].endswith("Z")
    assert as_of - datetime.fromisoformat(body["since"]) == HOUR
    assert body["truncated"] is False
    first, second = body["items"]
    assert set(first) == set(second) == FIELDS
    assert first["started_at"].endswith("Z")
    times = {"started_at", "finished_at", "delivered_at"}
    assert {key: first[key] for key in FIELDS - times} == {
        "job_id": running_id,
        "attempt_number": 1,
        "worker_id": str(worker_id),
        "workflow_name": "demo_extraction",
        "job_status": "RUNNING",
        "status": "RUNNING",
        "error_code": None,
    }
    assert (first["finished_at"], first["delivered_at"]) == (None, None)
    assert {key: second[key] for key in FIELDS - times} == {
        "job_id": ended_id,
        "attempt_number": 1,
        "worker_id": str(worker_id),
        "workflow_name": "demo_extraction",
        "job_status": "FAILED",
        "status": "FAILED",
        "error_code": "WORKFLOW_ERROR",
    }
    started, finished, delivered = (
        datetime.fromisoformat(second[key])
        for key in ("started_at", "finished_at", "delivered_at")
    )
    assert (finished - started, started - delivered) == (10 * MINUTE, MINUTE)


def test_a_tenant_without_runs_gets_the_time_and_an_empty_list(
    factory: Factory, client: TestClient
) -> None:
    with factory.begin() as session:
        tenant, workflow = _tenant(session)
        _job(session, tenant, workflow, "QUEUED")  # never placed: no attempt

    body = _timeline(client)

    assert (body["items"], body["truncated"]) == ([], False)
    assert datetime.fromisoformat(body["as_of"]) > datetime.fromisoformat(body["since"])


def test_the_old_spelling_of_cancelled_is_the_same_state(
    factory: Factory, client: TestClient
) -> None:
    with factory.begin() as session:
        tenant, workflow = _tenant(session)
        job = _job(session, tenant, workflow, "CANCELED")
        _attempt(session, job, "CANCELLED", started=2 * MINUTE, finished=MINUTE)

    [item] = _timeline(client)["items"]

    assert item["job_status"] == "CANCELLED"


# ------------------------------------------------------------------------ who may read


def test_another_tenants_runs_are_never_shown(
    factory: Factory, client: TestClient
) -> None:
    with factory.begin() as session:
        tenant, workflow = _tenant(session)
        mine = _attempt(
            session, _job(session, tenant, workflow), started=MINUTE, finished=MINUTE
        )
        other = make_tenant(session)
        _api_key(session, other, OTHER_KEY)
        other_workflow = make_workflow(session, other)[1]
        theirs = [
            _attempt(
                session,
                _job(session, other, other_workflow, "RUNNING"),
                "RUNNING",
                started=age * MINUTE,
            )
            for age in (2, 3)
        ]

    assert _runs(_timeline(client)) == [mine]
    # Nor counted: the other tenant's runs do not fill this one's limit.
    assert _timeline(client, limit=1)["truncated"] is False
    other_auth = {"Authorization": f"Bearer {OTHER_KEY}"}
    assert _runs(_timeline(client, other_auth)) == theirs


def test_a_key_with_job_read_is_needed(factory: Factory, client: TestClient) -> None:
    scopes = ("job:read", "job:write", "worker:read")
    keys = {scope: f"bf_{uuid4().hex}" for scope in scopes}
    with factory.begin() as session:
        tenant = make_tenant(session)
        for scope, key in keys.items():
            session.add(
                ApiKey(
                    tenant_id=tenant.id,
                    name=scope,
                    key_prefix=key[:16],
                    secret_hash=hashlib.sha256(key.encode()).hexdigest(),
                    scopes=[scope],
                )
            )

    def answer(key: str) -> tuple[int, str | None]:
        response = client.get(URL, headers={"Authorization": f"Bearer {key}"})
        return response.status_code, response.json().get("error", {}).get("code")

    assert client.get(URL).status_code == 401
    assert answer("bf_not_a_key_at_all_0001") == (401, "INVALID_API_KEY")
    assert answer(keys["job:write"]) == (403, "INSUFFICIENT_SCOPE")
    assert answer(keys["worker:read"]) == (403, "INSUFFICIENT_SCOPE")
    assert answer(keys["job:read"]) == (200, None)


# ------------------------------------------------------------------------- the window


def test_the_window_is_the_hours_asked_for(
    factory: Factory, client: TestClient
) -> None:
    with factory.begin() as session:
        tenant, workflow = _tenant(session)

        def ended(finished: timedelta) -> tuple[str, int]:
            job = _job(session, tenant, workflow)
            return _attempt(
                session, job, started=finished + 3 * HOUR, finished=finished
            )

        # It began before the window and still runs.
        running = _attempt(
            session,
            _job(session, tenant, workflow, "RUNNING"),
            "RUNNING",
            started=48 * HOUR,
        )
        inside, outside = ended(HOUR - MINUTE), ended(HOUR + MINUTE)
        last, _ = ended(24 * HOUR - MINUTE), ended(24 * HOUR + MINUTE)

    assert _runs(_timeline(client)) == [inside, running]
    assert _runs(_timeline(client, hours=2)) == [inside, outside, running]
    assert _runs(_timeline(client, hours=24)) == [inside, outside, last, running]


def test_a_run_that_finished_exactly_at_the_start_of_the_window_is_in_it(
    factory: Factory,
) -> None:
    # One transaction, so that ``now()`` is one moment for the rows and the reading.
    with factory.begin() as session:
        tenant, workflow = _tenant(session)
        at_the_edge = _attempt(
            session, _job(session, tenant, workflow), started=2 * HOUR, finished=HOUR
        )
        _attempt(
            session,
            _job(session, tenant, workflow),
            started=2 * HOUR,
            finished=HOUR + timedelta(microseconds=1),
        )

        timeline = read_job_timeline(session, tenant_id=tenant.id, hours=1, limit=10)

    assert [(str(run.job_id), run.attempt_number) for run in timeline.runs] == [
        at_the_edge
    ]
    assert timeline.runs[0].finished_at == timeline.since


# ------------------------------------------------------------- retries, and never begun


def test_a_retried_job_is_one_item_for_each_worker_that_ran_it(
    factory: Factory, client: TestClient
) -> None:
    with factory.begin() as session:
        tenant, workflow = _tenant(session)
        first, second = (make_worker(session, tenant).id for _ in range(2))
        job = _job(session, tenant, workflow)
        _attempt(
            session,
            job,
            "LOST",
            worker_id=first,
            started=30 * MINUTE,
            finished=20 * MINUTE,
            error_code="WORKER_LOST",
        )
        _attempt(
            session,
            job,
            number=2,
            worker_id=second,
            started=10 * MINUTE,
            finished=5 * MINUTE,
        )

    items = _timeline(client)["items"]

    assert [
        (i["attempt_number"], i["worker_id"], i["status"], i["error_code"])
        for i in items
    ] == [
        (2, str(second), "SUCCEEDED", None),
        (1, str(first), "LOST", "WORKER_LOST"),
    ]
    assert {item["job_status"] for item in items} == {"SUCCEEDED"}


@pytest.mark.parametrize(
    ("status", "code", "shown"),
    [
        # Put back, or cancelled first: no worker began it.
        ("REJECTED", "DISPATCH_REJECTED", False),
        ("REJECTED", "SESSION_UNAVAILABLE", False),
        ("EXPIRED", "DISPATCH_EXPIRED", False),
        ("EXPIRED", "DISPATCH_EXHAUSTED", False),
        ("EXPIRED", "DEADLINE_PASSED", False),
        ("CANCELLED", "CANCELLED_BEFORE_START", False),
        # A worker had it, and its start never arrived.
        ("LOST", "WORKER_LOST", True),
        ("FAILED", "WORKFLOW_NOT_APPROVED", True),
        ("TIMED_OUT", "JOB_TIMEOUT", True),
        ("CANCELLED", "CANCELLED_DURING_RUN", True),
        ("FAILED", None, True),
    ],
)
def test_an_ended_attempt_without_a_start(
    factory: Factory, client: TestClient, status: str, code: str | None, shown: bool
) -> None:
    with factory.begin() as session:
        tenant, workflow = _tenant(session)
        attempt = _attempt(
            session,
            _job(session, tenant, workflow, "FAILED"),
            status,
            finished=MINUTE,
            delivered=2 * MINUTE,
            error_code=code,
        )

    body = _timeline(client)

    assert _runs(body) == ([attempt] if shown else [])
    assert all(item["started_at"] is None for item in body["items"])


def test_a_started_run_that_was_cancelled_before_its_workflow_is_shown(
    factory: Factory, client: TestClient
) -> None:
    with factory.begin() as session:
        tenant, workflow = _tenant(session)
        attempt = _attempt(
            session,
            _job(session, tenant, workflow, "CANCELLED"),
            "CANCELLED",
            started=2 * MINUTE,
            finished=MINUTE,
            error_code="CANCELLED_BEFORE_START",
        )

    assert _runs(_timeline(client)) == [attempt]


# ------------------------------------------------------------------- order and the limit


def test_the_newest_start_comes_first_and_ties_have_one_order(
    factory: Factory, client: TestClient
) -> None:
    with factory.begin() as session:
        tenant, workflow = _tenant(session)

        def run(
            started: timedelta | None = None, delivered: timedelta | None = None
        ) -> tuple[str, int]:
            job = _job(session, tenant, workflow, "RUNNING")
            return _attempt(
                session, job, "RUNNING", started=started, delivered=delivered
            )

        ties = sorted(run(started=10 * MINUTE) for _ in range(5))
        oldest = run(started=30 * MINUTE)
        # Not started yet: placed by when it was handed over, else by when it was made.
        handed_over = run(delivered=20 * MINUTE)
        just_made = run()
        # One job twice at one moment: the later attempt first.
        job = _job(session, tenant, workflow)
        twice = [
            _attempt(session, job, number=n, started=15 * MINUTE, finished=14 * MINUTE)
            for n in (1, 2)
        ]

    expected = [just_made, *ties, twice[1], twice[0], handed_over, oldest]
    assert _runs(_timeline(client)) == expected


def test_more_runs_than_the_limit_keeps_the_newest_and_says_so(
    factory: Factory, client: TestClient
) -> None:
    with factory.begin() as session:
        tenant, workflow = _tenant(session)
        runs = [
            _attempt(
                session,
                _job(session, tenant, workflow),
                started=age * MINUTE,
                finished=MINUTE,
            )
            for age in (4, 2, 3)
        ]
    newest_first = [runs[1], runs[2], runs[0]]

    for limit, truncated in ((1, True), (2, True), (3, False), (4, False)):
        body = _timeline(client, limit=limit)
        assert _runs(body) == newest_first[:limit]
        assert body["truncated"] is truncated


@pytest.mark.parametrize(
    ("params", "status"),
    [
        ({"hours": "1", "limit": "1"}, 200),
        ({"hours": "24", "limit": "5000"}, 200),
        ({"hours": "0"}, 422),
        ({"hours": "25"}, 422),
        ({"hours": "1.5"}, 422),
        ({"hours": "x"}, 422),
        ({"limit": "0"}, 422),
        ({"limit": "5001"}, 422),
    ],
)
def test_the_parameters_have_limits(
    factory: Factory, client: TestClient, params: dict[str, str], status: int
) -> None:
    with factory.begin() as session:
        _tenant(session)

    response = client.get(URL, headers=AUTH, params=params)

    assert response.status_code == status, response.text
    if status == 422:
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"


# ------------------------------------------------------------------- with a real worker


def test_a_run_from_its_grant_to_its_end(api_client: TestClient, seed: Seed) -> None:
    with _connect(api_client) as websocket:
        _, execution = _run(api_client, websocket, seed)
        [granted] = _timeline(api_client, RUN_AUTH)["items"]
        _send(websocket, seed, "job.completed", _report("job.completed", execution))
        _answer(websocket, "job.report.ack")
        [ended] = _timeline(api_client, RUN_AUTH)["items"]

    assert (granted["worker_id"], granted["status"]) == (str(seed.worker_id), "RUNNING")
    assert (granted["started_at"], granted["finished_at"]) == (None, None)
    assert (ended["worker_id"], ended["status"]) == (str(seed.worker_id), "SUCCEEDED")
    assert ended["started_at"] is not None and ended["finished_at"] is not None


def test_a_dispatch_the_worker_declined_leaves_nothing(
    api_client: TestClient, seed: Seed
) -> None:
    with _connect(api_client) as websocket:
        dispatch, _ = _run(api_client, websocket, seed)
        assert len(_timeline(api_client, RUN_AUTH)["items"]) == 1
        _send(websocket, seed, "job.rejected", {**_lease(dispatch), "reason": "full"})
        _answer(websocket, "job.report.ack")
        assert _timeline(api_client, RUN_AUTH)["items"] == []

        # The next try is a run again, with its own number.
        _dispatch(api_client, websocket, seed.job_id)
        [placed] = _timeline(api_client, RUN_AUTH)["items"]

    assert (placed["attempt_number"], placed["status"]) == (2, "DISPATCHED")


def test_a_lost_run_is_shown_on_the_worker_that_lost_it(
    api_client: TestClient, seed: Seed, migrated_engine: Engine
) -> None:
    _lose_a_run(api_client, migrated_engine, seed)

    [item] = _timeline(api_client, RUN_AUTH)["items"]

    assert (item["worker_id"], item["status"], item["error_code"]) == (
        str(seed.worker_id),
        "LOST",
        "WORKER_LOST",
    )
    assert item["started_at"] is None and item["finished_at"] is not None
