"""The platform totals, read from PostgreSQL (ADR-0002, ADR-0011).

Gauges of what is true now, so they are right with any number of API and scheduler
processes and after a restart. The queries read across all tenants on purpose and
return counts, ages and averages only: no identifiers, no names, nothing a tenant or
a worker wrote. Every label value comes from a list in this code; anything else
found in the database counts as ``other``.
"""

from collections import Counter

from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from sqlalchemy import String, bindparam, func, select
from sqlalchemy.orm import Session, sessionmaker

from browserfleet_api.db.models import (
    ApiInstance,
    BrowserSession,
    Job,
    OutboxEvent,
    SchedulerInstance,
    Tenant,
    Worker,
)
from browserfleet_api.liveness import GAP_SECONDS
from browserfleet_api.scheduler import eligibility
from browserfleet_api.scheduler.capacity import active_counts, capacity_limit
from browserfleet_api.scheduler.sign_of_life import ALIVE_SECONDS
from browserfleet_api.workers.usage import read_usage

PREFIX = "browserfleet_"

JOB_STATES = ("QUEUED", "DISPATCHED", "RUNNING", "CANCEL_REQUESTED", "RETRY_PENDING")
# The list in the partial index ``ix_jobs_nonterminal_created``.
TERMINAL_STATES = ("SUCCEEDED", "FAILED", "CANCELED", "CANCELLED", "TIMED_OUT")
WAITING_REASONS = (
    eligibility.NO_WORKER_ONLINE,
    eligibility.NO_COMPATIBLE_WORKER,
    eligibility.WORKFLOW_NOT_ADVERTISED,
    eligibility.WORKFLOW_CHECKSUM_MISMATCH,
    eligibility.NO_FREE_CAPACITY,
    eligibility.REQUIREMENTS_UNSUPPORTED,
    eligibility.WORKFLOW_DISABLED,
    eligibility.POOL_LIMIT_REACHED,
    eligibility.TENANT_LIMIT_REACHED,
    eligibility.SESSION_IN_USE,
    eligibility.SECRET_NOT_AVAILABLE,
)
WORKER_STATUSES = (
    "REGISTERING",
    "ONLINE",
    "BUSY",
    "DRAINING",
    "OFFLINE",
    "DISABLED",
    "ERROR",
)
# Connected and renewing its lease. A draining worker still runs jobs.
_ONLINE_STATUSES = ("ONLINE", "BUSY", "DRAINING")


def _gauge(name: str, documentation: str, value: float) -> Metric:
    return GaugeMetricFamily(PREFIX + name, documentation, value=value)


def _labelled(
    name: str, documentation: str, label: str, values: dict[str, float]
) -> Metric:
    family = GaugeMetricFamily(PREFIX + name, documentation, labels=[label])
    for key, value in values.items():
        family.add_metric([key], value)
    return family


def _known(counts: Counter[str], names: tuple[str, ...]) -> dict[str, float]:
    """Every known name, zero included, so that no series comes and goes."""
    values: dict[str, float] = {name: counts.get(name, 0) for name in names}
    for name, count in counts.items():
        if name not in values:
            values["other"] = values.get("other", 0) + count
    return values


def _jobs(session: Session) -> list[Metric]:
    states: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    suspended = 0
    # Written into the statement, so that the planner can match the partial index.
    terminal = bindparam(
        "terminal",
        TERMINAL_STATES,
        type_=String(),
        expanding=True,
        literal_execute=True,
    )
    for status, reason, tenant_status, count in session.execute(
        select(Job.status, Job.scheduling_reason, Tenant.status, func.count())
        .join(Tenant, Tenant.id == Job.tenant_id)
        .where(Job.status.not_in(terminal))
        .group_by(Job.status, Job.scheduling_reason, Tenant.status)
    ):
        states[status] += count
        if status != "QUEUED":
            continue
        # The scheduler never places a suspended tenant's jobs nor updates their
        # reason, so counting them would keep alerts on that nobody can clear.
        if tenant_status == "active":
            reasons["none" if reason is None else reason] += count
        else:
            suspended += count
    # A queued job's row changes only when it changes state (the scheduler's note
    # keeps ``updated_at``), so this is when it became queued, or due if later.
    waiting_since = func.greatest(
        Job.updated_at, func.coalesce(Job.available_at, Job.updated_at)
    )
    # A delay that has not passed puts the start in the future: not the oldest, and
    # with nothing else queued the negative age is shown as 0.
    oldest = (
        select(func.extract("epoch", func.now() - func.min(waiting_since)))
        .join(Tenant, Tenant.id == Job.tenant_id)
        .where(Job.status == "QUEUED", Tenant.status == "active")
    )
    wait = session.scalar(oldest)
    # One job that can never be placed makes the wait above grow for good, which
    # would hide a scheduler that places nothing. This one leaves out what a working
    # scheduler has given a reason for.
    unexplained = session.scalar(oldest.where(Job.scheduling_reason.is_(None)))
    return [
        _labelled(
            "queue_depth",
            "Jobs that have not ended, by state, those of suspended tenants included.",
            "status",
            _known(states, JOB_STATES),
        ),
        _labelled(
            "queued_jobs",
            "Queued jobs by why the scheduler has not placed them. Jobs of a suspended "
            "tenant are left out: the scheduler never places them while the tenant is "
            "suspended, so counting them would keep alerts on that nobody can clear.",
            "reason",
            _known(reasons, (*WAITING_REASONS, "none")),
        ),
        _gauge(
            "queued_jobs_suspended",
            "Queued jobs of suspended tenants, which are kept and not placed.",
            suspended,
        ),
        _gauge(
            "queue_oldest_wait_seconds",
            "How long the job queued the longest has waited, over active tenants; 0 "
            "with none.",
            max(0.0, float(wait or 0)),
        ),
        _gauge(
            "queue_oldest_unexplained_wait_seconds",
            "The same, over jobs with no waiting reason; it grows if the scheduler "
            "stops.",
            max(0.0, float(unexplained or 0)),
        ),
    ]


def _workers(session: Session) -> list[Metric]:
    statuses: Counter[str] = Counter()
    for status, count in session.execute(
        select(Worker.status, func.count()).group_by(Worker.status)
    ):
        statuses[status] += count
    online = session.execute(
        select(
            Worker.id,
            Worker.max_concurrency,
            # Only this key: capabilities can be large.
            Worker.capabilities["max_concurrency"],
            Worker.resource_usage,
        ).where(
            Worker.status.in_(_ONLINE_STATUSES),
            Worker.lease_expires_at > func.now(),
        )
    ).all()
    active = active_counts(session)
    capacity = 0
    running = 0
    readings: dict[str, list[float]] = {"cpu": [], "memory": []}
    for worker_id, provisioned, advertised, resource_usage in online:
        capacity += capacity_limit(provisioned, {"max_concurrency": advertised})
        running += active.get(worker_id, 0)
        for name, value in read_usage(resource_usage)[0].items():
            readings[name].append(value)
    metrics = [
        _labelled(
            "workers",
            "Workers by their stored status.",
            "status",
            _known(statuses, WORKER_STATUSES),
        ),
        _gauge(
            "workers_online",
            "Workers that are online, busy or draining and hold a lease.",
            len(online),
        ),
        _gauge("worker_capacity", "Jobs the online workers can hold.", capacity),
        _gauge("worker_active_jobs", "Jobs the online workers hold.", running),
    ]
    for name, values in readings.items():
        if values:  # no reading is not a load of zero
            metrics.append(
                _labelled(
                    f"worker_{name}_usage",
                    f"Share of host {name} in use, over the online workers (0 to 1).",
                    "stat",
                    {"avg": sum(values) / len(values), "max": max(values)},
                )
            )
    return metrics


def _processes(session: Session) -> list[Metric]:
    pending, age = session.execute(
        select(
            func.count(),
            func.extract("epoch", func.now() - func.min(OutboxEvent.created_at)),
        ).where(OutboxEvent.status == "pending")
    ).one()
    alive = session.scalar(
        select(func.count())
        .select_from(ApiInstance)
        .where(
            ApiInstance.last_seen_at
            >= func.now() - func.make_interval(0, 0, 0, 0, 0, 0, GAP_SECONDS)
        )
    )
    schedulers = session.scalar(
        select(func.count())
        .select_from(SchedulerInstance)
        .where(
            SchedulerInstance.last_pass_at
            >= func.now() - func.make_interval(0, 0, 0, 0, 0, 0, ALIVE_SECONDS)
        )
    )
    return [
        _gauge("outbox_pending", "Messages not yet published.", pending),
        _gauge(
            "outbox_oldest_pending_seconds",
            "Age of the oldest unpublished message; 0 with none.",
            max(0.0, float(age or 0)),
        ),
        _gauge(
            "api_instances_alive",
            "API processes seen recently.",
            alive or 0,
        ),
        _gauge(
            "scheduler_instances_alive",
            "Scheduler processes that recently finished a round in which every step "
            "worked.",
            schedulers or 0,
        ),
    ]


def _sessions(session: Session) -> list[Metric]:
    # Session rows are never deleted, so the sum never falls.
    total = session.scalar(
        select(func.coalesce(func.sum(BrowserSession.lease_conflicts), 0))
    )
    return [
        CounterMetricFamily(
            PREFIX + "session_lease_conflicts",
            "Jobs that had to wait because another run had their browser session.",
            value=float(total or 0),
        )
    ]


def collect(session_factory: sessionmaker[Session]) -> list[Metric]:
    """One reading of every metric of this module. Raises if the database cannot be read."""
    with session_factory() as session:
        return [
            *_jobs(session),
            *_workers(session),
            *_processes(session),
            *_sessions(session),
        ]
