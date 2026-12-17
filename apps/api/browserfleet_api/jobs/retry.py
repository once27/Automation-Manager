"""The automatic retry policy (ADR-0010).

Pure: nothing here reads the database or a clock. The caller supplies the facts and
applies the answer in the transaction that records the failure.
"""

import random
from collections.abc import Callable, Mapping
from typing import Any

from browserfleet_api.jobs.categories import ErrorCategory, categorize

DEFAULT_INITIAL_BACKOFF_SECONDS = 5
DEFAULT_MAX_BACKOFF_SECONDS = 300
MAX_BACKOFF_SETTING_SECONDS = 86_400
BACKOFF_KEYS = ("initial_backoff_seconds", "max_backoff_seconds")

# Failures another run may not have (ADR-0010). A code that is not listed in
# ``categories`` is ``UNKNOWN`` and is not retried.
_RETRIED = frozenset(
    {
        ErrorCategory.WORKER_LOST,
        ErrorCategory.TIMEOUT,
        ErrorCategory.EXECUTION,
        ErrorCategory.WORKFLOW,
    }
)


def retry_delay(
    *,
    retry_safe: bool,
    error_code: str,
    running: bool,
    runs: int,
    max_attempts: int,
    retry_policy: Mapping[str, Any],
    seconds_left: float | None = None,
    uniform: Callable[[float, float], float] = random.uniform,
) -> float | None:
    """Seconds to wait before running a failed job again, or None to end it.

    ``retry_safe`` is the version's flag: it is asked rather than whether the outcome
    is known, because a workflow that reports its own failure may have submitted a
    form first. ``running`` is whether the job was ``RUNNING``: not one being
    cancelled, and not a dispatch that was never granted. ``runs`` counts the real
    runs, the failed one included. ``seconds_left`` is what remains before the job's
    deadline, None if it has none: a retry that could not start before it is not made.
    """
    if not (
        retry_safe
        and running
        and categorize(error_code) in _RETRIED
        and runs < max_attempts
    ):
        return None
    delay = backoff_seconds(retry_policy, runs, uniform=uniform)
    return None if seconds_left is not None and delay >= seconds_left else delay


def is_backoff_setting(value: object) -> bool:
    """A whole number of seconds a retry policy may name."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= MAX_BACKOFF_SETTING_SECONDS
    )


def backoff_seconds(
    retry_policy: Mapping[str, Any],
    runs: int,
    *,
    uniform: Callable[[float, float], float] = random.uniform,
) -> float:
    """How long to wait after the ``runs``-th real run failed.

    The delay doubles with each run up to the maximum, and the wait is drawn from the
    upper half of it, so that jobs that failed together do not come back together.
    Defaults are applied here, not stored (a replayed submission is compared with
    what was stored). A job stored before the values were checked may hold anything:
    what is not a valid setting is treated as absent.
    """
    initial = _setting(retry_policy, BACKOFF_KEYS[0], DEFAULT_INITIAL_BACKOFF_SECONDS)
    maximum = _setting(retry_policy, BACKOFF_KEYS[1], DEFAULT_MAX_BACKOFF_SECONDS)
    # 2**17 already exceeds the largest maximum; the cap keeps the power small.
    delay = min(maximum, initial * 2 ** min(max(runs, 1) - 1, 17))
    return uniform(delay / 2, delay)


def _setting(retry_policy: Mapping[str, Any], key: str, default: int) -> int:
    value = retry_policy.get(key)
    return value if isinstance(value, int) and is_backoff_setting(value) else default
