"""What kind of failure each attempt error code is.

Internal: nothing here is in the API. The retry policy of Phase 6 slice 3 reads it.
The API writes some codes itself and stores the rest as a worker reports them, so
a code that is not listed is ``UNKNOWN``, never an error.
"""

from enum import StrEnum


class ErrorCategory(StrEnum):
    DISPATCH = "dispatch"  # the job never reached a run
    CANCELLED = "cancelled"
    WORKER_LOST = "worker_lost"  # the worker went away or was stopped
    TIMEOUT = "timeout"
    EXECUTION = "execution"  # the browser or the worker failed around the workflow
    WORKFLOW = "workflow"  # the workflow itself reported a failure
    UNSUPPORTED = "unsupported"  # the job asks for what cannot be done
    RESULT = "result"  # the workflow finished; its result could not be sent
    UNKNOWN = "unknown"


_CATEGORIES: dict[str, ErrorCategory] = {
    "DISPATCH_REJECTED": ErrorCategory.DISPATCH,
    "DISPATCH_EXPIRED": ErrorCategory.DISPATCH,
    "DISPATCH_EXHAUSTED": ErrorCategory.DISPATCH,
    "CANCELLED_BEFORE_START": ErrorCategory.CANCELLED,
    "CANCELLED_DURING_RUN": ErrorCategory.CANCELLED,
    "JOB_CANCELLED": ErrorCategory.CANCELLED,
    "WORKER_LOST": ErrorCategory.WORKER_LOST,
    "WORKER_SHUTDOWN": ErrorCategory.WORKER_LOST,
    "JOB_TIMEOUT": ErrorCategory.TIMEOUT,
    "DEADLINE_PASSED": ErrorCategory.TIMEOUT,  # never started in time
    "EXECUTION_ERROR": ErrorCategory.EXECUTION,
    "DISPLAY_UNAVAILABLE": ErrorCategory.EXECUTION,  # no browser was started
    # Another worker, or this one a moment later, may have it (ADR-0019).
    "SECRET_UNAVAILABLE": ErrorCategory.EXECUTION,
    "WORKFLOW_ERROR": ErrorCategory.WORKFLOW,
    "JOB_NOT_DISPATCHABLE": ErrorCategory.UNSUPPORTED,
    "WORKFLOW_NOT_APPROVED": ErrorCategory.UNSUPPORTED,
    "SESSION_MODE_UNSUPPORTED": ErrorCategory.UNSUPPORTED,
    "SECRET_NOT_ALLOWED": ErrorCategory.UNSUPPORTED,
    # Neither is retried by itself: the session needs a reset, or is gone (ADR-0020).
    "SESSION_RESTORE_FAILED": ErrorCategory.UNSUPPORTED,
    "SESSION_UNAVAILABLE": ErrorCategory.UNSUPPORTED,
    "RESULT_TOO_LARGE": ErrorCategory.RESULT,
    "RESULT_NOT_SERIALIZABLE": ErrorCategory.RESULT,
}


# Every code the platform itself gives a meaning. Workers may send others.
KNOWN_ERROR_CODES = tuple(_CATEGORIES)


def categorize(error_code: str | None) -> ErrorCategory:
    return _CATEGORIES.get(error_code or "", ErrorCategory.UNKNOWN)
