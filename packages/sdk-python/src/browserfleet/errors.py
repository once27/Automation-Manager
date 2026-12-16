"""Every error the SDK raises.

None of them holds the API key, a signed storage link, or an ``httpx2`` exception
(which would carry the request and its headers).
"""

from typing import Any

from browserfleet.models import Job


class BrowserFleetError(Exception):
    """Base class of the SDK's errors."""

    #: The ``Idempotency-Key`` of a failed ``jobs.create``. Submitting again with
    #: it and the same arguments cannot create a second job.
    idempotency_key: str | None = None
    #: True if a call that changes something may have taken effect although the
    #: client was not told. Read the resource before doing it again.
    outcome_unknown: bool = False


class TransportError(BrowserFleetError):
    """No usable response arrived: connection, TLS, proxy or timeout."""

    def __init__(self, message: str, *, outcome_unknown: bool = False) -> None:
        super().__init__(message)
        self.outcome_unknown = outcome_unknown


class ResponseError(BrowserFleetError):
    """A success status with a body that is not what the API returns."""

    def __init__(self, status_code: int, request_id: str | None) -> None:
        super().__init__(
            f"The server answered {status_code} with a body that is not a "
            f"BrowserFleet response (request_id={request_id}). Check base_url "
            "and any proxy in front of the API."
        )
        self.status_code = status_code
        self.request_id = request_id


class WaitTimeoutError(BrowserFleetError):
    """``jobs.wait`` reached its deadline. The job was not cancelled."""

    def __init__(
        self,
        job_id: str,
        timeout: float,
        job: Job | None,
        last_error: BrowserFleetError | None,
    ) -> None:
        if job is None:
            state = "could not be read"
        elif job.scheduling_reason:
            state = f"was still {job.status} ({job.scheduling_reason})"
        else:
            state = f"was still {job.status}"
        message = f"Job {job_id} {state} after {timeout:g} seconds."
        if last_error is not None:
            message += f" Last error: {last_error}"
        super().__init__(message)
        #: The job as last read, if it was read at all.
        self.job = job
        #: Why the last poll failed, if it did.
        self.last_error = last_error


class ArtifactIntegrityError(BrowserFleetError):
    """The stored object is not what was recorded for the artifact."""


class APIError(BrowserFleetError):
    """The server, or something in front of it, answered with an error status."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str | None,
        message: str,
        request_id: str | None = None,
        details: dict[str, Any] | None = None,
        retry_after: float | None = None,
    ) -> None:
        label = f"{status_code} {code}" if code else str(status_code)
        super().__init__(f"{label}: {message} (request_id={request_id})")
        self.status_code = status_code
        #: The stable error code, or ``None`` if the body was not the API's.
        self.code = code
        self.message = message
        self.request_id = request_id
        #: For validation errors: ``{"errors": [{"location": [...], "code": ...}]}``.
        self.details = details
        self.retry_after = retry_after


class AuthenticationError(APIError):
    """401: the API key is missing, wrong, expired or revoked."""


class PermissionDeniedError(APIError):
    """403: the API key lacks the scope."""


class NotFoundError(APIError):
    """404: no such resource for this tenant."""


class ConflictError(APIError):
    """409: the request conflicts with the current state."""


class PreconditionFailedError(APIError):
    """412: the job changed since its version was read."""


class UnprocessableError(APIError):
    """422: the request does not match the API contract."""


class ServerError(APIError):
    """5xx."""
