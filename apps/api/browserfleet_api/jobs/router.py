"""Tenant-scoped job submission and lifecycle API."""

import time
from collections.abc import Generator
from functools import partial
from typing import Annotated, Any, Literal, NoReturn, Protocol
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from browserfleet_api.audit.actions import Action
from browserfleet_api.audit.log import record
from browserfleet_api.auth import Principal, insufficient_scope, require_access
from browserfleet_api.db.models import (
    BrowserSession,
    Job,
    JobAttempt,
    JobEvent,
    Workflow,
    WorkflowFamily,
)
from browserfleet_api.errors import APIError
from browserfleet_api.jobs.dispatch_message import NotDispatchable, check_sendable
from browserfleet_api.jobs.last_run import NO_LAST_RUN, LastRun, read_last_runs
from browserfleet_api.jobs.schemas import (
    JobAccepted,
    JobAttemptListResponse,
    JobAttemptResponse,
    JobDetailResponse,
    JobEndedCounts,
    JobEventListResponse,
    JobEventResponse,
    JobLinks,
    JobListResponse,
    JobReasonCount,
    JobResultResponse,
    JobStatsResponse,
    JobSubmission,
    JobSummary,
    JobTimelineResponse,
    JobTimelineRun,
    execution_spec,
    session_reference,
)
from browserfleet_api.jobs.service import (
    SessionUnavailableError,
    cancel_job,
    create_queued_job,
    database_clock,
    retry_failed_job,
    session_refusal,
)
from browserfleet_api.jobs.state_machine import (
    DeadlinePassedError,
    InvalidJobTransitionError,
    JobDomainError,
    JobNotFoundError,
    JobState,
    JobVersionConflictError,
    OutcomeUnknownError,
    RetryLimitExceededError,
    TerminalJobError,
    WorkflowDisabledError,
    parse_storage_state,
)
from browserfleet_api.jobs.stats import read_job_stats
from browserfleet_api.jobs.timeline import MAX_HOURS, MAX_RUNS, read_job_timeline
from browserfleet_api.request_body import is_storable
from browserfleet_api.result_access import effective_result_access, may_see_results
from browserfleet_api.scheduler.capacity import counts_as_active
from browserfleet_api.structured_logs import bind_log_context
from browserfleet_api.tracing import SpanName, record_span
from browserfleet_api.workers.pools import PoolNotFoundError, find_pool
from browserfleet_api.workflow_locks import lock_family_shared

router = APIRouter(prefix="/api/v1/jobs", tags=["jobs"])

JobReader = Annotated[Principal, Depends(require_access("job:read"))]
JobWriter = Annotated[Principal, Depends(require_access("job:write"))]

_SAFE_EVENT_FIELDS = frozenset(
    {"from_status", "to_status", "version", "percent", "message", "error_code"}
)
# ``error_code`` in an event is always one the server wrote itself; a worker's own
# codes are on the attempt, never in an event.
_PLAIN_FIELD_TYPES: dict[str, type] = {
    "version": int,
    "percent": int,
    "message": str,
    "error_code": str,
}


class JobMutation(Protocol):
    def __call__(
        self,
        session: Session,
        *,
        tenant_id: UUID,
        job_id: UUID,
        expected_version: int,
    ) -> Job: ...


def _session(request: Request) -> Generator[Session, None, None]:
    session_factory = request.app.state.session_factory
    with session_factory() as session:
        yield session


def _workflow_for_request(
    session: Session, *, tenant_id: UUID, request: JobSubmission
) -> tuple[Workflow, WorkflowFamily]:
    statement = (
        select(Workflow, WorkflowFamily)
        .join(
            WorkflowFamily,
            (WorkflowFamily.tenant_id == Workflow.tenant_id)
            & (WorkflowFamily.id == Workflow.workflow_family_id),
        )
        .where(
            Workflow.tenant_id == tenant_id,
            Workflow.name == request.workflow.name,
            Workflow.version == request.workflow.version,
        )
    )
    # Find the family without a lock, hold its lock shared (it waits out a pending
    # disable), then read the rows again. Shared row locks: two submissions to one
    # workflow no longer wait for each other.
    found = session.execute(statement).one_or_none()
    if found is None:
        raise APIError(
            status_code=404,
            code="WORKFLOW_VERSION_NOT_FOUND",
            message="The requested workflow version was not found.",
        )
    lock_family_shared(session, found[1].id)
    row = session.execute(
        statement.with_for_update(read=True).execution_options(populate_existing=True)
    ).one_or_none()
    if row is None:
        raise APIError(
            status_code=404,
            code="WORKFLOW_VERSION_NOT_FOUND",
            message="The requested workflow version was not found.",
        )
    return row[0], row[1]


def _workflow_for_job(session: Session, job: Job) -> tuple[Workflow, WorkflowFamily]:
    row = session.execute(
        select(Workflow, WorkflowFamily)
        .join(
            WorkflowFamily,
            (WorkflowFamily.tenant_id == Workflow.tenant_id)
            & (WorkflowFamily.id == Workflow.workflow_family_id),
        )
        .where(
            Workflow.tenant_id == job.tenant_id,
            Workflow.id == job.workflow_id,
        )
    ).one_or_none()
    if row is None:
        raise JobNotFoundError("The job was not found.")
    return row[0], row[1]


def _normalize_submission(
    request: JobSubmission,
) -> tuple[dict[str, Any], int, dict[str, Any], int]:
    execution = dict(request.execution)
    timeout_seconds = execution.get("timeout_seconds", 300)
    execution["timeout_seconds"] = timeout_seconds

    retry_policy = dict(request.retry_policy)
    max_attempts = retry_policy.get("max_attempts", 1)
    retry_policy["max_attempts"] = max_attempts
    return execution, timeout_seconds, retry_policy, max_attempts


def _matches_idempotent_request(
    job: Job,
    workflow: Workflow,
    family: WorkflowFamily,
    request: JobSubmission,
    *,
    execution: dict[str, Any],
    timeout_seconds: int,
    retry_policy: dict[str, Any],
) -> bool:
    return (
        family.name == request.workflow.name
        and workflow.version == request.workflow.version
        and job.workflow_id == workflow.id
        and job.execution_config == execution
        and job.timeout_seconds == timeout_seconds
        and job.requirements == request.requirements
        and job.input_payload == request.input
        and job.secret_refs == request.secrets
        and job.retry_policy == retry_policy
        and job.artifact_policy == request.artifacts
        and job.deadline_at == request.deadline_at
        and job.priority == request.priority
    )


def _job_by_idempotency_key(
    session: Session, *, tenant_id: UUID, idempotency_key: str
) -> tuple[Job, Workflow, WorkflowFamily] | None:
    job = session.scalar(
        select(Job).where(
            Job.tenant_id == tenant_id,
            Job.idempotency_key == idempotency_key,
        )
    )
    if job is None:
        return None
    workflow, family = _workflow_for_job(session, job)
    return job, workflow, family


def _accepted(job: Job) -> JobAccepted:
    return JobAccepted(
        id=job.id,
        status=parse_storage_state(job.status),
        created_at=job.created_at,
        version=job.version,
        links=_links(job.id),
    )


def _links(job_id: UUID) -> JobLinks:
    path = f"/api/v1/jobs/{job_id}"
    return JobLinks(self=path, events=f"{path}/events")


def _summary(
    job: Job, workflow: Workflow, family: WorkflowFamily, last_run: LastRun
) -> JobSummary:
    return JobSummary(
        id=job.id,
        workflow_family_id=family.id,
        workflow_name=workflow.name,
        workflow_version_id=workflow.id,
        workflow_version=workflow.version,
        status=parse_storage_state(job.status),
        attempt_count=job.attempt_count,
        max_attempts=job.max_attempts,
        created_at=job.created_at,
        updated_at=job.updated_at,
        version=job.version,
        scheduling_reason=(
            job.scheduling_reason if job.status == JobState.QUEUED.value else None
        ),
        last_run_duration_ms=last_run.duration_ms,
        # In any other state it can be the start of an older run.
        run_started_at=(
            job.started_at if job.status == JobState.RUNNING.value else None
        ),
        last_error_code=last_run.error_code,
        session_id=job.session_id,
        links=_links(job.id),
    )


def _shown_result(
    principal: Principal,
    job: Job,
    workflow: Workflow,
    result: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, bool]:
    """The result as this caller may see it, and whether one is kept from them.

    Every result that leaves through a route goes through here.
    """
    access = effective_result_access(
        workflow.result_access, job.session_id, job.secret_refs
    )
    if result is None or may_see_results(principal.scopes, access):
        return result, False
    return None, True


def _detail(
    session: Session,
    principal: Principal,
    job: Job,
    workflow: Workflow,
    family: WorkflowFamily,
) -> JobDetailResponse:
    result, withheld = _shown_result(principal, job, workflow, job.result_payload)
    access = effective_result_access(
        workflow.result_access, job.session_id, job.secret_refs
    )
    # The input can hold what the result is restricted for, a password included.
    input_shown = may_see_results(principal.scopes, access)
    last_runs = read_last_runs(session, tenant_id=job.tenant_id, jobs=[job])
    last_run = last_runs.get(job.id, NO_LAST_RUN)
    return JobDetailResponse(
        **_summary(job, workflow, family, last_run).model_dump(),
        execution=job.execution_config,
        requirements=job.requirements,
        input_payload=job.input_payload if input_shown else None,
        input_withheld=not input_shown,
        retry_policy=job.retry_policy,
        artifacts=job.artifact_policy,
        secrets=job.secret_refs,
        deadline_at=job.deadline_at,
        priority=job.priority,
        result_payload=result,
        result_withheld=withheld,
        result_access=access,
    )


def _redacted_event_payload(payload: dict[str, Any]) -> dict[str, Any]:
    redacted: dict[str, Any] = {}
    for key in _SAFE_EVENT_FIELDS:
        if key not in payload:
            continue
        value = payload[key]
        if key in {"from_status", "to_status"}:
            if value is None:
                redacted[key] = None
            elif isinstance(value, str):
                try:
                    redacted[key] = parse_storage_state(value).value
                except InvalidJobTransitionError:
                    continue
        elif type(value) is _PLAIN_FIELD_TYPES.get(key):
            redacted[key] = value
    return redacted


def _job_context(
    session: Session, *, tenant_id: UUID, job_id: UUID
) -> tuple[Job, Workflow, WorkflowFamily]:
    row = session.execute(
        select(Job, Workflow, WorkflowFamily)
        .join(
            Workflow,
            (Workflow.tenant_id == Job.tenant_id)
            & (Workflow.id == Job.workflow_id),
        )
        .join(
            WorkflowFamily,
            (WorkflowFamily.tenant_id == Workflow.tenant_id)
            & (WorkflowFamily.id == Workflow.workflow_family_id),
        )
        .where(Job.tenant_id == tenant_id, Job.id == job_id)
    ).one_or_none()
    if row is None:
        raise JobNotFoundError("The job was not found.")
    return row[0], row[1], row[2]


def _constraint_name(error: IntegrityError) -> str | None:
    diagnostic = getattr(error.orig, "diag", None)
    return getattr(diagnostic, "constraint_name", None)


def _raise_idempotency_conflict() -> NoReturn:
    raise APIError(
        status_code=409,
        code="IDEMPOTENCY_KEY_REUSED",
        message="The idempotency key was already used for a different request.",
    )


def _resolve_idempotency_header(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized or len(normalized) > 200 or not is_storable(normalized):
        raise APIError(
            status_code=422,
            code="INVALID_IDEMPOTENCY_KEY",
            message="The idempotency key must contain 1 to 200 characters, without NUL.",
        )
    return normalized


def _raise_job_error(error: JobDomainError) -> NoReturn:
    if isinstance(error, JobNotFoundError):
        raise APIError(
            status_code=404,
            code="JOB_NOT_FOUND",
            message="The job was not found.",
        ) from error
    if isinstance(error, JobVersionConflictError):
        raise APIError(
            status_code=412,
            code="JOB_VERSION_MISMATCH",
            message="The job has changed since it was read.",
        ) from error
    if isinstance(error, WorkflowDisabledError):
        raise APIError(
            status_code=409,
            code="WORKFLOW_DISABLED",
            message="The job workflow is disabled.",
        ) from error
    if isinstance(error, SessionUnavailableError):
        raise APIError(
            status_code=409,
            code="SESSION_UNAVAILABLE",
            message="The job's session is revoked, expired or waits for a reset.",
        ) from error
    if isinstance(error, OutcomeUnknownError):
        raise APIError(
            status_code=409,
            code="OUTCOME_UNKNOWN",
            message=(
                "What the job's last run did is not known. To retry anyway, add "
                "confirm_unknown_outcome=true."
            ),
        ) from error
    if isinstance(error, DeadlinePassedError):
        raise APIError(
            status_code=409,
            code="DEADLINE_PASSED",
            message="The job's deadline has passed. Submit a new job.",
        ) from error
    if isinstance(error, RetryLimitExceededError):
        raise APIError(
            status_code=409,
            code="RETRY_LIMIT_REACHED",
            message="The job has reached the maximum retry limit.",
        ) from error
    if isinstance(error, TerminalJobError):
        raise APIError(
            status_code=409,
            code="JOB_TERMINAL",
            message="The job is in a terminal state.",
        ) from error
    if isinstance(error, InvalidJobTransitionError):
        raise APIError(
            status_code=409,
            code="INVALID_JOB_TRANSITION",
            message="The requested transition is not valid for this job.",
        ) from error
    raise APIError(
        status_code=409,
        code=error.code,
        message="The job operation could not be completed.",
    ) from error


def _parse_if_match(value: str | None) -> int:
    if value is None:
        raise APIError(
            status_code=428,
            code="PRECONDITION_REQUIRED",
            message="If-Match must contain the current job version.",
        )
    normalized = value.strip()
    if len(normalized) < 3 or normalized[0] != '"' or normalized[-1] != '"':
        raise APIError(
            status_code=400,
            code="INVALID_IF_MATCH",
            message="If-Match must be one strong job version ETag.",
        )
    version_text = normalized[1:-1]
    if (
        not version_text.isascii()
        or not version_text.isdecimal()
        or len(version_text) > 19
        or version_text.startswith("0")
    ):
        raise APIError(
            status_code=400,
            code="INVALID_IF_MATCH",
            message="If-Match must be one strong job version ETag.",
        )
    version = int(version_text)
    if version < 1:
        raise APIError(
            status_code=400,
            code="INVALID_IF_MATCH",
            message="If-Match must be one strong job version ETag.",
        )
    return version


def _trace_request(
    request: Request, name: SpanName, principal: Principal, job_id: UUID
) -> None:
    """The span of a request that changed a job, from its arrival to its commit."""
    record_span(
        name,
        job_id,
        started=getattr(request.state, "started_ns", None) or time.time_ns(),
        tenant_id=principal.tenant_id,
    )


def _set_etag(response: Response, version: int) -> None:
    response.headers["ETag"] = f'"{version}"'


@router.post("", response_model=JobAccepted, status_code=status.HTTP_202_ACCEPTED)
def submit_job(
    request: Request,
    body: JobSubmission,
    principal: JobWriter,
    session: Annotated[Session, Depends(_session)],
    response: Response,
    idempotency_header: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JobAccepted:
    """Create a queued job or replay an identical tenant-scoped request."""
    idempotency_key = _resolve_idempotency_header(idempotency_header)
    execution, timeout_seconds, retry_policy, max_attempts = _normalize_submission(body)
    request_id: str | None = getattr(request.state, "request_id", None)
    sessions_on = _sessions_on(request)
    result: JobAccepted
    created = False

    try:
        with session.begin():
            if idempotency_key is not None:
                existing = _job_by_idempotency_key(
                    session,
                    tenant_id=principal.tenant_id,
                    idempotency_key=idempotency_key,
                )
                if existing is not None:
                    job, workflow, family = existing
                    if not _matches_idempotent_request(
                        job,
                        workflow,
                        family,
                        body,
                        execution=execution,
                        timeout_seconds=timeout_seconds,
                        retry_policy=retry_policy,
                    ):
                        _raise_idempotency_conflict()
                    result = _accepted(job)
                else:
                    result = _create_job(
                        session,
                        body,
                        principal=principal,
                        sessions_on=sessions_on,
                        idempotency_key=idempotency_key,
                        execution=execution,
                        timeout_seconds=timeout_seconds,
                        retry_policy=retry_policy,
                        max_attempts=max_attempts,
                        request_id=request_id,
                    )
                    created = True
            else:
                result = _create_job(
                    session,
                    body,
                    principal=principal,
                    sessions_on=sessions_on,
                    idempotency_key=None,
                    execution=execution,
                    timeout_seconds=timeout_seconds,
                    retry_policy=retry_policy,
                    max_attempts=max_attempts,
                    request_id=request_id,
                )
                created = True
    except IntegrityError as error:
        if (
            idempotency_key is None
            or _constraint_name(error) != "uq_jobs_tenant_idempotency_key"
        ):
            raise
        with session.begin():
            existing = _job_by_idempotency_key(
                session,
                tenant_id=principal.tenant_id,
                idempotency_key=idempotency_key,
            )
            if existing is None:
                raise
            job, workflow, family = existing
            if not _matches_idempotent_request(
                job,
                workflow,
                family,
                body,
                execution=execution,
                timeout_seconds=timeout_seconds,
                retry_policy=retry_policy,
            ):
                _raise_idempotency_conflict()
            result = _accepted(job)
            created = False

    bind_log_context(job_id=result.id)
    if created:  # not for a replay
        _trace_request(request, "job.submit", principal, result.id)
    _set_etag(response, result.version)
    return result


def _sessions_on(request: Request) -> bool:
    """Persistent sessions need a key file and artifact storage (ADR-0020)."""
    state = request.app.state
    return (
        getattr(state, "session_keys", None) is not None
        and getattr(state, "artifact_store", None) is not None
    )


def _session_of_submission(
    session: Session,
    principal: Principal,
    *,
    execution: dict[str, Any],
    family_name: str,
    browser: str,
    sessions_on: bool,
) -> UUID:
    """The session a new persistent job may run with.

    Read without a lock: a revocation meanwhile is found by the scheduler, which fails
    the job. No message repeats what was submitted.
    """
    if "session:use" not in principal.scopes:
        raise insufficient_scope(principal)
    if not sessions_on:
        raise APIError(
            status_code=503,
            code="SESSIONS_DISABLED",
            message="Persistent sessions are not configured.",
        )
    session_id = session_reference(execution)
    if session_id is None:
        raise APIError(
            status_code=422,
            code="SESSION_ID_REQUIRED",
            message="execution.session.session_id is required for a persistent session.",
        )
    found = session.scalar(
        select(BrowserSession).where(
            BrowserSession.tenant_id == principal.tenant_id,
            BrowserSession.id == session_id,
        )
    )
    if found is None:
        raise APIError(
            status_code=422,
            code="UNKNOWN_SESSION",
            message="execution.session.session_id names no session of this tenant.",
        )
    if session_refusal(session, found, database_clock(session)) is not None:
        raise APIError(
            status_code=409,
            code="SESSION_UNAVAILABLE",
            message="The session is revoked, expired or waits for a reset.",
        )
    if family_name not in found.allowed_workflows:
        raise APIError(
            status_code=422,
            code="SESSION_WORKFLOW_NOT_ALLOWED",
            message="The session does not allow this workflow.",
        )
    if found.browser != browser:
        raise APIError(
            status_code=422,
            code="SESSION_BROWSER_MISMATCH",
            message="The session is for another browser.",
        )
    return found.id


def _create_job(
    session: Session,
    request: JobSubmission,
    *,
    principal: Principal,
    sessions_on: bool,
    idempotency_key: str | None,
    execution: dict[str, Any],
    timeout_seconds: int,
    retry_policy: dict[str, Any],
    max_attempts: int,
    request_id: str | None,
) -> JobAccepted:
    tenant_id = principal.tenant_id
    workflow, family = _workflow_for_request(
        session, tenant_id=tenant_id, request=request
    )
    if not family.enabled or not workflow.enabled:
        raise APIError(
            status_code=409,
            code="WORKFLOW_DISABLED",
            message="A disabled workflow cannot receive new jobs.",
        )
    # Only a new job is asked: a replay after the deadline returns the stored one.
    if request.deadline_at is not None and request.deadline_at <= database_clock(
        session
    ):
        raise APIError(
            status_code=422,
            code="DEADLINE_PASSED",
            message="deadline_at must be in the future.",
        )
    # Only a new job is asked, so a replay never starts to fail. The message does
    # not repeat the name.
    pool_name = request.requirements.get("worker_pool")
    if pool_name is not None:
        try:
            find_pool(session, tenant_id=tenant_id, name=pool_name)
        except PoolNotFoundError:
            raise APIError(
                status_code=422,
                code="UNKNOWN_WORKER_POOL",
                message="requirements.worker_pool names no worker pool of this tenant.",
            ) from None
    spec = execution_spec(execution, timeout_seconds)
    session_id = None
    if spec.session_mode == "persistent":
        session_id = _session_of_submission(
            session,
            principal,
            execution=execution,
            family_name=family.name,
            browser=spec.browser,
            sessions_on=sessions_on,
        )
    # Refuse a job no worker could ever be sent, before it is stored. The message
    # says nothing about the submitted values. The attempt number is in the message,
    # so the longest one is used: a job accepted here still fits after any retry.
    try:
        check_sendable(
            job_id=uuid4(),
            attempt_number=2_147_483_647,
            workflow_name=workflow.name,
            workflow_version=workflow.version,
            execution_config=execution,
            timeout_seconds=timeout_seconds,
            input_payload=request.input,
            artifact_policy=request.artifacts,
            secret_refs=request.secrets,
        )
    except NotDispatchable:
        raise APIError(
            status_code=422,
            code="JOB_NOT_SENDABLE",
            message=(
                "The job cannot be sent to a worker: its input is too large "
                "or its execution settings are not supported."
            ),
        ) from None

    job = Job(
        tenant_id=tenant_id,
        created_by=principal.actor.user_id,
        session_id=session_id,
        workflow_id=workflow.id,
        workflow_version=workflow.version,
        idempotency_key=idempotency_key,
        requirements=request.requirements,
        execution_config=execution,
        artifact_policy=request.artifacts,
        input_payload=request.input,
        secret_refs=request.secrets,
        retry_policy=retry_policy,
        max_attempts=max_attempts,
        timeout_seconds=timeout_seconds,
        deadline_at=request.deadline_at,
        priority=request.priority,
    )
    create_queued_job(session, job, request_id=request_id)
    session.refresh(job)
    return _accepted(job)


@router.get("", response_model=JobListResponse)
def list_jobs(
    principal: JobReader,
    session: Annotated[Session, Depends(_session)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    job_status: Annotated[JobState | None, Query(alias="status")] = None,
    workflow_id: Annotated[
        UUID | None,
        Query(description="Filter by the stable tenant-scoped workflow family ID."),
    ] = None,
    active_worker_id: Annotated[
        UUID | None,
        Query(
            description=(
                "Only jobs this worker holds now, by the rule of the worker's "
                "active_jobs. An unknown worker gives an empty list."
            )
        ),
    ] = None,
    order: Annotated[
        Literal["oldest", "newest"],
        Query(
            description=(
                "By creation time, then job ID. newest is the exact reverse of oldest."
            )
        ),
    ] = "oldest",
) -> JobListResponse:
    """List jobs for the authenticated tenant with bounded pagination."""
    statement = (
        select(Job, Workflow, WorkflowFamily)
        .join(
            Workflow,
            (Workflow.tenant_id == Job.tenant_id)
            & (Workflow.id == Job.workflow_id),
        )
        .join(
            WorkflowFamily,
            (WorkflowFamily.tenant_id == Workflow.tenant_id)
            & (WorkflowFamily.id == Workflow.workflow_family_id),
        )
        .where(Job.tenant_id == principal.tenant_id)
    )
    if job_status is not None:
        if job_status is JobState.CANCELLED:
            statement = statement.where(Job.status.in_(("CANCELLED", "CANCELED")))
        else:
            statement = statement.where(Job.status == job_status.value)
    if workflow_id is not None:
        statement = statement.where(Workflow.workflow_family_id == workflow_id)
    if active_worker_id is not None:
        # Not jobs.assigned_worker_id: a finished job and one queued again keep it.
        statement = statement.where(
            exists().where(
                JobAttempt.tenant_id == principal.tenant_id,
                JobAttempt.job_id == Job.id,
                JobAttempt.worker_id == active_worker_id,
                counts_as_active(),
            )
        )
    if order == "newest":
        statement = statement.order_by(Job.created_at.desc(), Job.id.desc())
    else:
        statement = statement.order_by(Job.created_at, Job.id)
    statement = statement.limit(limit).offset(offset)
    rows = session.execute(statement).all()
    last_runs = read_last_runs(
        session, tenant_id=principal.tenant_id, jobs=[row[0] for row in rows]
    )
    return JobListResponse(
        items=[
            _summary(row[0], row[1], row[2], last_runs.get(row[0].id, NO_LAST_RUN))
            for row in rows
        ],
        limit=limit,
        offset=offset,
    )


# Before "/{job_id}", which would take "stats" for a job ID and answer 422.
@router.get("/stats", response_model=JobStatsResponse)
def get_job_stats(
    principal: JobReader,
    session: Annotated[Session, Depends(_session)],
) -> JobStatsResponse:
    """Count the tenant's jobs: by state, by waiting reason, and recently ended."""
    stats = read_job_stats(session, tenant_id=principal.tenant_id)
    return JobStatsResponse(
        as_of=stats.as_of,
        total=stats.total,
        by_status=stats.by_status,
        other=stats.other,
        queued_by_reason=[
            JobReasonCount(reason=reason, count=count)
            for reason, count in stats.queued_by_reason
        ],
        ended=[
            JobEndedCounts(
                window_seconds=window.window_seconds,
                succeeded=window.succeeded,
                failed=window.failed,
                timed_out=window.timed_out,
                cancelled=window.cancelled,
            )
            for window in stats.ended
        ],
    )


# Before "/{job_id}", like "/stats".
@router.get("/timeline", response_model=JobTimelineResponse)
def get_job_timeline(
    principal: JobReader,
    session: Annotated[Session, Depends(_session)],
    hours: Annotated[int, Query(ge=1, le=MAX_HOURS)] = 1,
    limit: Annotated[int, Query(ge=1, le=MAX_RUNS)] = 2000,
) -> JobTimelineResponse:
    """The tenant's runs that go on, or finished in the last hours, newest first."""
    timeline = read_job_timeline(
        session, tenant_id=principal.tenant_id, hours=hours, limit=limit
    )
    return JobTimelineResponse(
        as_of=timeline.as_of,
        since=timeline.since,
        truncated=timeline.truncated,
        items=[
            JobTimelineRun(
                job_id=run.job_id,
                attempt_number=run.attempt_number,
                worker_id=run.worker_id,
                workflow_name=run.workflow_name,
                job_status=run.job_status,
                status=run.status,
                error_code=run.error_code,
                started_at=run.started_at,
                finished_at=run.finished_at,
                delivered_at=run.delivered_at,
            )
            for run in timeline.runs
        ],
    )


@router.get("/{job_id}", response_model=JobDetailResponse)
def get_job(
    job_id: UUID,
    principal: JobReader,
    session: Annotated[Session, Depends(_session)],
    response: Response,
) -> JobDetailResponse:
    """Return one tenant-owned job and its submitted request fields."""
    try:
        job, workflow, family = _job_context(
            session, tenant_id=principal.tenant_id, job_id=job_id
        )
    except JobDomainError as error:
        _raise_job_error(error)
    result = _detail(session, principal, job, workflow, family)
    _set_etag(response, job.version)
    return result


@router.get("/{job_id}/result", response_model=JobResultResponse)
def get_job_result(
    job_id: UUID,
    principal: JobReader,
    session: Annotated[Session, Depends(_session)],
) -> JobResultResponse:
    """Return only what the job's workflow handed back.

    Without the right to see it, the answer says so; it is not an error.
    """
    try:
        job, workflow, _ = _job_context(
            session, tenant_id=principal.tenant_id, job_id=job_id
        )
    except JobDomainError as error:
        _raise_job_error(error)
    result, withheld = _shown_result(principal, job, workflow, job.result_payload)
    return JobResultResponse(
        job_id=job.id,
        status=parse_storage_state(job.status),
        result=result,
        result_withheld=withheld,
        result_access=effective_result_access(
            workflow.result_access, job.session_id, job.secret_refs
        ),
    )


@router.get("/{job_id}/events", response_model=JobEventListResponse)
def list_job_events(
    job_id: UUID,
    principal: JobReader,
    session: Annotated[Session, Depends(_session)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> JobEventListResponse:
    """List redacted events for a tenant-owned job."""
    try:
        _job_context(session, tenant_id=principal.tenant_id, job_id=job_id)
    except JobDomainError as error:
        _raise_job_error(error)
    rows = session.scalars(
        select(JobEvent)
        .where(
            JobEvent.tenant_id == principal.tenant_id,
            JobEvent.job_id == job_id,
        )
        .order_by(JobEvent.created_at, JobEvent.id)
        .limit(limit)
        .offset(offset)
    )
    return JobEventListResponse(
        items=[
            JobEventResponse(
                id=event.id,
                event_type=event.event_type,
                source=event.source,
                attempt_id=event.attempt_id,
                payload=_redacted_event_payload(event.payload),
                created_at=event.created_at,
            )
            for event in rows
        ],
        limit=limit,
        offset=offset,
    )


@router.get("/{job_id}/attempts", response_model=JobAttemptListResponse)
def list_job_attempts(
    job_id: UUID,
    principal: JobReader,
    session: Annotated[Session, Depends(_session)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> JobAttemptListResponse:
    """List safe attempt metadata; queued Phase 2 jobs have no attempts yet."""
    try:
        job, workflow, _ = _job_context(
            session, tenant_id=principal.tenant_id, job_id=job_id
        )
    except JobDomainError as error:
        _raise_job_error(error)
    rows = session.scalars(
        select(JobAttempt)
        .where(
            JobAttempt.tenant_id == principal.tenant_id,
            JobAttempt.job_id == job_id,
        )
        .order_by(JobAttempt.attempt_number)
        .limit(limit)
        .offset(offset)
    )
    items: list[JobAttemptResponse] = []
    for attempt in rows:
        result, withheld = _shown_result(
            principal, job, workflow, attempt.result_payload
        )
        items.append(
            JobAttemptResponse(
                id=attempt.id,
                attempt_number=attempt.attempt_number,
                worker_id=attempt.worker_id,
                status=attempt.status,
                started_at=attempt.started_at,
                finished_at=attempt.finished_at,
                error_code=attempt.error_code,
                error_message=attempt.error_message,
                outcome_unknown=attempt.outcome_unknown,
                result_payload=result,
                result_withheld=withheld,
            )
        )
    return JobAttemptListResponse(items=items, limit=limit, offset=offset)


def _mutate_job(
    operation: JobMutation,
    *,
    session: Session,
    principal: Principal,
    job_id: UUID,
    expected_version: int,
    action: Action,
    **details: bool,
) -> JobDetailResponse:
    """Change one job and record who asked, or neither (ADR-0013)."""
    try:
        with session.begin():
            # A retry runs the job with its stored login again. The column never
            # changes, so it is read before the job is locked.
            if (
                action is Action.JOB_RETRY_REQUESTED
                and "session:use" not in principal.scopes
                and session.scalar(
                    select(Job.session_id).where(
                        Job.tenant_id == principal.tenant_id, Job.id == job_id
                    )
                )
                is not None
            ):
                raise insufficient_scope(principal)
            job = operation(
                session,
                tenant_id=principal.tenant_id,
                job_id=job_id,
                expected_version=expected_version,
            )
            workflow, family = _workflow_for_job(session, job)
            result = _detail(session, principal, job, workflow, family)
            # A repeated cancel succeeds and changes nothing.
            if job.version != expected_version:
                record(
                    session,
                    principal.actor,
                    tenant_id=principal.tenant_id,
                    action=action,
                    target_id=job.id,
                    **details,
                )
    except JobDomainError as error:
        _raise_job_error(error)
    return result


@router.post(
    "/{job_id}/cancel",
    response_model=JobDetailResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def cancel_job_route(
    request: Request,
    job_id: UUID,
    principal: JobWriter,
    session: Annotated[Session, Depends(_session)],
    response: Response,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> JobDetailResponse:
    """Cancel a queued job or durably request worker cancellation."""
    result = _mutate_job(
        cancel_job,
        session=session,
        principal=principal,
        job_id=job_id,
        expected_version=_parse_if_match(if_match),
        action=Action.JOB_CANCEL_REQUESTED,
    )
    if result.version != _parse_if_match(if_match):  # not for a repeat
        _trace_request(request, "job.cancel", principal, job_id)
    _set_etag(response, result.version)
    return result


@router.post(
    "/{job_id}/retry",
    response_model=JobDetailResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def retry_job_route(
    request: Request,
    job_id: UUID,
    principal: JobWriter,
    session: Annotated[Session, Depends(_session)],
    response: Response,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
    confirm_unknown_outcome: Annotated[
        bool,
        Query(description="Retry although what the last run did is not known."),
    ] = False,
) -> JobDetailResponse:
    """Requeue one failed or timed-out job after a current-version precondition."""
    result = _mutate_job(
        partial(retry_failed_job, confirm_unknown_outcome=confirm_unknown_outcome),
        session=session,
        principal=principal,
        job_id=job_id,
        expected_version=_parse_if_match(if_match),
        action=Action.JOB_RETRY_REQUESTED,
        confirmed_unknown_outcome=confirm_unknown_outcome,
    )
    _trace_request(request, "job.retry", principal, job_id)
    _set_etag(response, result.version)
    return result
