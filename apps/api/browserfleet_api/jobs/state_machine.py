"""FastAPI-independent job states and API transition rules."""

from dataclasses import dataclass
from enum import StrEnum


class JobState(StrEnum):
    QUEUED = "QUEUED"
    DISPATCHED = "DISPATCHED"
    RUNNING = "RUNNING"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    RETRY_PENDING = "RETRY_PENDING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    TIMED_OUT = "TIMED_OUT"


# A worker's failure report ends a job in any of these. A cancel request does not
# change what happened, so it does not change how the job ends (ADR-0009).
_ENDED_BY_A_REPORT = (
    JobState.DISPATCHED,
    JobState.RUNNING,
    JobState.CANCEL_REQUESTED,
)


class JobDomainError(Exception):
    """Base class for safe domain failures that an API layer can map to HTTP."""

    code = "JOB_DOMAIN_ERROR"


class JobNotFoundError(JobDomainError):
    """A job does not exist in the requested tenant scope."""

    code = "JOB_NOT_FOUND"


class JobVersionConflictError(JobDomainError):
    """The job changed since the caller read its version."""

    code = "JOB_VERSION_MISMATCH"


class InvalidJobTransitionError(JobDomainError):
    """The requested operation is invalid for the current state."""

    code = "INVALID_JOB_TRANSITION"


class TerminalJobError(JobDomainError):
    """The job is terminal and cannot accept the requested operation."""

    code = "JOB_TERMINAL"


class WorkflowDisabledError(JobDomainError):
    """A disabled workflow cannot be manually retried."""

    code = "WORKFLOW_DISABLED"


class OutcomeUnknownError(JobDomainError):
    """A manual retry might repeat what the last run did, and nobody said to."""

    code = "OUTCOME_UNKNOWN"


class DeadlinePassedError(JobDomainError):
    """The job's deadline has passed, so no run of it can start."""

    code = "DEADLINE_PASSED"


class RetryLimitExceededError(JobDomainError):
    """The retry counter cannot be incremented within its database range."""

    code = "RETRY_LIMIT_REACHED"


@dataclass(frozen=True, slots=True)
class StateTransition:
    from_state: JobState
    to_state: JobState
    event_type: str
    finish_job: bool = False


def dispatch_transition(state: str) -> StateTransition:
    """Transition a queued job to dispatched when assigned to a worker."""
    current = parse_storage_state(state)
    if current is JobState.QUEUED:
        return StateTransition(
            from_state=current,
            to_state=JobState.DISPATCHED,
            event_type="job.dispatched",
        )
    raise InvalidJobTransitionError(
        f"Cannot dispatch a job currently in state '{current.value}'."
    )


def start_transition(state: str) -> StateTransition:
    """Run a dispatched job: the server's grant after the worker accepted it."""
    current = parse_storage_state(state)
    if current is JobState.DISPATCHED:
        return StateTransition(
            from_state=current,
            to_state=JobState.RUNNING,
            event_type="job.started",
        )
    raise InvalidJobTransitionError(
        f"Cannot mark job running from state '{current.value}'."
    )


def reject_transition(state: str) -> StateTransition:
    """Requeue a job the worker declined to run.

    From ``RUNNING`` when the grant reached the worker too late, or not at all:
    the worker never started it.
    """
    current = parse_storage_state(state)
    if current in (JobState.DISPATCHED, JobState.RUNNING):
        return StateTransition(
            from_state=current,
            to_state=JobState.QUEUED,
            event_type="job.rejected",
        )
    raise InvalidJobTransitionError(
        f"Cannot requeue a job from state '{current.value}'."
    )


def expire_transition(state: str) -> StateTransition:
    """Requeue a dispatched job whose lease ran out before the worker accepted."""
    current = parse_storage_state(state)
    if current is JobState.DISPATCHED:
        return StateTransition(
            from_state=current,
            to_state=JobState.QUEUED,
            event_type="job.dispatch_expired",
        )
    raise InvalidJobTransitionError(
        f"Cannot expire a dispatch of a job in state '{current.value}'."
    )


def schedule_retry_transition(state: str) -> StateTransition:
    """Hold a job whose run failed, to run it again after a delay (ADR-0010).

    Straight from ``RUNNING``, so no event says the job ended when it did not.
    """
    current = parse_storage_state(state)
    if current is JobState.RUNNING:
        return StateTransition(
            from_state=current,
            to_state=JobState.RETRY_PENDING,
            event_type="job.retry_scheduled",
        )
    raise InvalidJobTransitionError(
        f"Cannot schedule a retry of a job in state '{current.value}'."
    )


def promote_retry_transition(state: str) -> StateTransition:
    """Queue a job whose retry delay has passed."""
    current = parse_storage_state(state)
    if current is JobState.RETRY_PENDING:
        return StateTransition(
            from_state=current,
            to_state=JobState.QUEUED,
            event_type="job.retry_ready",
        )
    raise InvalidJobTransitionError(
        f"Cannot queue a retry of a job in state '{current.value}'."
    )


def deadline_transition(state: str) -> StateTransition:
    """End a job whose deadline passed while no run of it had started."""
    current = parse_storage_state(state)
    if current in (JobState.QUEUED, JobState.RETRY_PENDING, JobState.DISPATCHED):
        return StateTransition(
            from_state=current,
            to_state=JobState.TIMED_OUT,
            event_type="job.timed_out",
            finish_job=True,
        )
    raise InvalidJobTransitionError(
        f"Cannot end a job in state '{current.value}' at its deadline."
    )


def cancel_unstarted_transition(state: str) -> StateTransition:
    """Finish a cancel request for a job that provably never ran."""
    current = parse_storage_state(state)
    if current is JobState.CANCEL_REQUESTED:
        return StateTransition(
            from_state=current,
            to_state=JobState.CANCELLED,
            event_type="job.cancelled",
            finish_job=True,
        )
    raise InvalidJobTransitionError(
        f"Cannot cancel an unstarted job in state '{current.value}'."
    )


def cancel_stopped_transition(state: str) -> StateTransition:
    """Finish a cancel request for a granted run that the worker stopped."""
    current = parse_storage_state(state)
    if current is JobState.CANCEL_REQUESTED:
        return StateTransition(
            from_state=current,
            to_state=JobState.CANCELLED,
            event_type="job.cancelled",
            finish_job=True,
        )
    raise InvalidJobTransitionError(
        f"Cannot mark job stopped from state '{current.value}'."
    )


def exhaust_transition(state: str) -> StateTransition:
    """Fail a queued job that has been dispatched and lost too many times."""
    current = parse_storage_state(state)
    if current is JobState.QUEUED:
        return StateTransition(
            from_state=current,
            to_state=JobState.FAILED,
            event_type="job.failed",
            finish_job=True,
        )
    raise InvalidJobTransitionError(
        f"Cannot fail a job in state '{current.value}' as undeliverable."
    )


def complete_transition(state: str) -> StateTransition:
    """Transition a running job to succeeded upon successful completion.

    Also after a cancel request: a job that finished first did finish (ADR-0009).
    """
    current = parse_storage_state(state)
    if current in (JobState.RUNNING, JobState.CANCEL_REQUESTED):
        return StateTransition(
            from_state=current,
            to_state=JobState.SUCCEEDED,
            event_type="job.completed",
            finish_job=True,
        )
    raise InvalidJobTransitionError(
        f"Cannot mark job succeeded from state '{current.value}'."
    )


def fail_transition(state: str) -> StateTransition:
    """Transition an active job to failed upon execution error."""
    current = parse_storage_state(state)
    if current in _ENDED_BY_A_REPORT:
        return StateTransition(
            from_state=current,
            to_state=JobState.FAILED,
            event_type="job.failed",
            finish_job=True,
        )
    raise InvalidJobTransitionError(
        f"Cannot fail job in state '{current.value}'."
    )


def timeout_transition(state: str) -> StateTransition:
    """End an active job whose worker reports that its deadline passed."""
    current = parse_storage_state(state)
    if current in _ENDED_BY_A_REPORT:
        return StateTransition(
            from_state=current,
            to_state=JobState.TIMED_OUT,
            event_type="job.timed_out",
            finish_job=True,
        )
    raise InvalidJobTransitionError(
        f"Cannot time out a job from state '{current.value}'."
    )


def cancellation_transition(state: str) -> StateTransition | None:
    """Return the API cancellation transition, or None for an idempotent repeat."""
    current = parse_storage_state(state)
    # Nothing is running for a job that waits, so it is cancelled at once.
    if current in (JobState.QUEUED, JobState.RETRY_PENDING):
        return StateTransition(
            from_state=current,
            to_state=JobState.CANCELLED,
            event_type="job.cancelled",
            finish_job=True,
        )
    if current in (JobState.DISPATCHED, JobState.RUNNING):
        return StateTransition(
            from_state=current,
            to_state=JobState.CANCEL_REQUESTED,
            event_type="job.cancel_requested",
        )
    if current in (JobState.CANCEL_REQUESTED, JobState.CANCELLED):
        return None
    if current in (JobState.SUCCEEDED, JobState.FAILED, JobState.TIMED_OUT):
        raise TerminalJobError("Terminal jobs cannot be cancelled.")
    raise InvalidJobTransitionError("The job cannot be cancelled in its current state.")


def manual_retry_transition(state: str) -> StateTransition:
    """Return the sole API transition that manually retries an ended job."""
    current = parse_storage_state(state)
    if current in (JobState.FAILED, JobState.TIMED_OUT):
        return StateTransition(
            from_state=current,
            to_state=JobState.QUEUED,
            event_type="job.retry_requested",
        )
    if current in (JobState.SUCCEEDED, JobState.CANCELLED):
        raise TerminalJobError("Only failed or timed-out jobs can be manually retried.")
    raise InvalidJobTransitionError(
        "Only failed or timed-out jobs can be manually retried."
    )


def parse_storage_state(value: str) -> JobState:
    """Map persisted job states to canonical API/domain identifiers."""
    if value == "CANCELED":
        return JobState.CANCELLED
    try:
        return JobState(value)
    except ValueError as error:
        raise InvalidJobTransitionError("The job has an unsupported state.") from error
