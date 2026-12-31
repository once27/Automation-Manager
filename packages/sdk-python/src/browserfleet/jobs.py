"""Jobs: submit, read, cancel and retry."""

import math
from collections.abc import Mapping
from datetime import datetime
from typing import Any, TypedDict
from uuid import UUID, uuid4

from browserfleet import _clock
from browserfleet.errors import (
    APIError,
    BrowserFleetError,
    PreconditionFailedError,
    WaitTimeoutError,
)
from browserfleet.models import (
    Job,
    JobAccepted,
    JobAttempt,
    JobEvent,
    JobStatus,
    JobSummary,
    Page,
)
from browserfleet.transport import (
    Retry,
    Transport,
    encode_body,
    is_transient,
    parse_body,
)

_CANCEL_TRIES = 3
_CANCELLING = (JobStatus.CANCEL_REQUESTED, JobStatus.CANCELLED)
# A state this version does not know counts as unfinished.
_FINISHED = (
    JobStatus.SUCCEEDED,
    JobStatus.FAILED,
    JobStatus.CANCELLED,
    JobStatus.TIMED_OUT,
)
_SLOWEST_POLL_SECONDS = 5.0
_POLL_GROWTH = 1.5
_SHORTEST_REQUEST_SECONDS = 1.0
_RETRY_AFTER_MAX_SECONDS = 30.0


class SessionSettings(TypedDict, total=False):
    #: ``ephemeral`` (the default) or ``persistent``.
    mode: str
    #: The session of a ``persistent`` job, as text: ``str(session.id)``.
    session_id: str


class Execution(TypedDict, total=False):
    browser: str
    mode: str
    session: SessionSettings
    timeout_seconds: int


class Requirements(TypedDict, total=False):
    platforms: list[str]
    environments: list[str]
    min_memory_mb: int
    workflow_tags: list[str]
    worker_pool: str
    pool_labels: dict[str, str]
    regions: list[str]


class RetryPolicy(TypedDict, total=False):
    max_attempts: int
    initial_backoff_seconds: int
    max_backoff_seconds: int


class ArtifactPolicy(TypedDict, total=False):
    screenshots: str
    trace: str
    video: bool


def resource_id(value: UUID | str) -> str:
    """A UUID in canonical form, so that nothing else can reach a URL path."""
    return str(UUID(str(value)))


def _idempotency_key(value: str | None) -> str:
    if value is None:
        return str(uuid4())
    key = value.strip()
    if not key or len(key) > 200 or not all(" " <= c <= "~" for c in key):
        raise ValueError("idempotency_key must be 1 to 200 printable ASCII characters")
    return key


def _date_time(value: datetime | str) -> str:
    if isinstance(value, str):
        return value
    if value.utcoffset() is None:
        raise ValueError("deadline_at must carry a time zone")
    return value.isoformat()


def _if_match(version: int) -> dict[str, str]:
    if isinstance(version, bool) or version < 1:
        raise ValueError("version must be the job's version, a positive integer")
    return {"If-Match": f'"{version}"'}


def page_params(limit: int | None, offset: int | None) -> dict[str, str | int]:
    params: dict[str, str | int] = {}
    if limit is not None:
        params["limit"] = limit
    if offset is not None:
        params["offset"] = offset
    return params


class Jobs:
    """``client.jobs``."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def create(
        self,
        workflow: str,
        version: str,
        *,
        input: Mapping[str, Any],
        execution: Execution | Mapping[str, Any] | None = None,
        requirements: Requirements | Mapping[str, Any] | None = None,
        retry_policy: RetryPolicy | Mapping[str, Any] | None = None,
        artifacts: ArtifactPolicy | Mapping[str, Any] | None = None,
        deadline_at: datetime | str | None = None,
        priority: int | None = None,
        secrets: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
    ) -> JobAccepted:
        """Submit a job for one registered workflow version.

        Without ``idempotency_key`` a random one is used, which makes the SDK's own
        retries safe but not a second call of yours, for example after your process
        restarts. For that, derive the key from your business record. The same key
        with the same arguments returns the same job; with other arguments it
        raises ``ConflictError``. An error carries the key that was used.

        ``deadline_at`` is the latest moment a run may still be going on: a job
        that is still waiting then ends ``TIMED_OUT``. A ``datetime`` must carry
        a time zone, and one in the past is refused. A replay names the same
        moment, so compute it from your record, not from the current time.

        ``priority`` orders your tenant's own waiting jobs, highest first: -100 to
        100, 0 if not given. It never puts a job ahead of another tenant's.

        ``secrets`` maps the name the workflow uses to the name in the secrets
        folder of a worker, such as ``{"password": "invoice-portal"}``. Give names
        only, never values. The job waits for a worker that has them all, no trace
        of it is recorded, and its input, result and screenshots need ``result:read``.

        To run with a saved login, give ``execution`` the key ``session`` with
        ``{"mode": "persistent", "session_id": str(session.id)}``. The key then
        also needs ``session:use``, to submit and to ``retry``. See
        ``client.sessions``.
        """
        key = _idempotency_key(idempotency_key)
        body: dict[str, Any] = {
            "workflow": {"name": workflow, "version": version},
            "execution": dict(execution or {}),
            "requirements": dict(requirements or {}),
            "input": dict(input),
            "retry_policy": dict(retry_policy or {}),
        }
        if artifacts is not None:
            body["artifacts"] = dict(artifacts)
        if deadline_at is not None:
            body["deadline_at"] = _date_time(deadline_at)
        if priority is not None:
            body["priority"] = priority
        if secrets:  # an older API refuses the field, even empty
            body["secrets"] = dict(secrets)
        content = encode_body(body)
        try:
            response = self._transport.request(
                "POST",
                "api/v1/jobs",
                content=content,
                headers={"Idempotency-Key": key},
            )
            return parse_body(response, JobAccepted)
        except BrowserFleetError as error:
            error.idempotency_key = key
            raise

    def get(self, job_id: UUID | str) -> Job:
        path = f"api/v1/jobs/{resource_id(job_id)}"
        return parse_body(self._transport.request("GET", path), Job)

    def list(
        self,
        *,
        status: str | None = None,
        workflow_id: UUID | str | None = None,
        limit: int | None = None,
        offset: int | None = None,
    ) -> Page[JobSummary]:
        """Jobs oldest first. ``workflow_id`` is the workflow's, not a version's."""
        params = page_params(limit, offset)
        if status is not None:
            params["status"] = str(status)
        if workflow_id is not None:
            params["workflow_id"] = resource_id(workflow_id)
        response = self._transport.request("GET", "api/v1/jobs", params=params)
        return parse_body(response, Page[JobSummary])

    def events(
        self, job_id: UUID | str, *, limit: int | None = None, offset: int | None = None
    ) -> Page[JobEvent]:
        response = self._transport.request(
            "GET",
            f"api/v1/jobs/{resource_id(job_id)}/events",
            params=page_params(limit, offset),
        )
        return parse_body(response, Page[JobEvent])

    def attempts(
        self, job_id: UUID | str, *, limit: int | None = None, offset: int | None = None
    ) -> Page[JobAttempt]:
        response = self._transport.request(
            "GET",
            f"api/v1/jobs/{resource_id(job_id)}/attempts",
            params=page_params(limit, offset),
        )
        return parse_body(response, Page[JobAttempt])

    def wait(
        self, job_id: UUID | str, *, timeout: float = 600.0, poll_interval: float = 1.0
    ) -> Job:
        """Poll until the job has finished, then return it.

        A job that failed, timed out or was cancelled is returned too: read
        ``status``. After ``timeout`` seconds ``WaitTimeoutError`` is raised and
        the job is left as it is. The interval grows to 5 seconds. Failures that
        may pass, such as the API being down, are polled through.
        """
        if not (math.isfinite(timeout) and timeout > 0):
            raise ValueError("timeout must be a positive number of seconds")
        if not (math.isfinite(poll_interval) and poll_interval > 0):
            raise ValueError("poll_interval must be a positive number of seconds")
        identifier = resource_id(job_id)
        path = f"api/v1/jobs/{identifier}"
        deadline = _clock.monotonic() + timeout
        interval = poll_interval
        slowest = max(poll_interval, _SLOWEST_POLL_SECONDS)
        job: Job | None = None
        while True:
            last_error: BrowserFleetError | None = None
            pause = interval
            remaining = deadline - _clock.monotonic()
            try:
                # One attempt per poll: this loop is the retry.
                response = self._transport.request(
                    "GET",
                    path,
                    timeout=min(
                        self._transport.timeout,
                        max(remaining, _SHORTEST_REQUEST_SECONDS),
                    ),
                    max_retries=0,
                )
                job = parse_body(response, Job)
                if job.status in _FINISHED:
                    return job
            except BrowserFleetError as error:
                if not is_transient(error):
                    raise
                last_error = error
                if isinstance(error, APIError) and error.retry_after is not None:
                    asked = min(error.retry_after, _RETRY_AFTER_MAX_SECONDS)
                    pause = max(pause, asked)
            remaining = deadline - _clock.monotonic()
            if remaining <= 0:
                raise WaitTimeoutError(identifier, timeout, job, last_error)
            _clock.sleep(min(pause, remaining))
            interval = min(interval * _POLL_GROWTH, slowest)

    def cancel(self, job_id: UUID | str, *, version: int | None = None) -> Job:
        """Cancel a job, or ask for a running one to be cancelled.

        With ``version``, only that version of the job is cancelled and a change
        raises ``PreconditionFailedError``. Without it, the job is cancelled
        whatever it is doing: it is read first, at most three times.
        """
        if version is not None:
            return self._cancel(job_id, version)
        for _ in range(_CANCEL_TRIES - 1):
            try:
                return self._cancel(job_id, self.get(job_id).version)
            except PreconditionFailedError:
                continue
        return self._cancel(job_id, self.get(job_id).version)

    def _cancel(self, job_id: UUID | str, version: int) -> Job:
        path = f"api/v1/jobs/{resource_id(job_id)}/cancel"
        try:
            response = self._transport.request("POST", path, headers=_if_match(version))
        except PreconditionFailedError as error:
            # Our own attempt, whose answer was lost, may have moved the version.
            if error.outcome_unknown:
                try:
                    job = self.get(job_id)
                except BrowserFleetError as unread:
                    unread.outcome_unknown = True
                    raise
                if job.status in _CANCELLING:
                    return job
            raise
        return parse_body(response, Job)

    def retry(
        self,
        job_id: UUID | str,
        *,
        version: int,
        confirm_unknown_outcome: bool = False,
    ) -> Job:
        """Queue a failed or timed-out job again. Its side effects run again.

        If what the last run did is not known, the API refuses with a
        ``ConflictError`` whose code is ``OUTCOME_UNKNOWN``. Check what the run did,
        then pass ``confirm_unknown_outcome=True`` to run it again anyway.

        It is not repeated after an unclear outcome: if the error says
        ``outcome_unknown``, read the job before calling this again.
        """
        response = self._transport.request(
            "POST",
            f"api/v1/jobs/{resource_id(job_id)}/retry",
            params={"confirm_unknown_outcome": "true"}
            if confirm_unknown_outcome
            else None,
            headers=_if_match(version),
            retry=Retry.NOT_APPLIED,
        )
        return parse_body(response, Job)
