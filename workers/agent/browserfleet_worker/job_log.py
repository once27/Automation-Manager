"""The log of one run, for the tenant whose job it is.

Not the worker's own log, which is for its operator and may name the host, a proxy or a
display. **What is written here can be read by everyone who may read the job.** Write
fixed texts, numbers and names from a fixed set: never input, page text, an address, or
the text of an exception. A workflow writes a step with ``log_step``.
"""

from __future__ import annotations

import json
from collections import deque
from contextvars import ContextVar
from datetime import UTC, datetime
from uuid import UUID

# The start and the end are kept, and this much of each.
_HALF_BYTES = 127 * 1024
_MAX_MESSAGE = 1000
_MAX_DETAIL = 200

_current: ContextVar[JobLog | None] = ContextVar("browserfleet_job_log", default=None)


class JobLog:
    """JSON lines in memory, each with the IDs of the run; at most 256 KB of them."""

    def __init__(self, **ids: UUID | int) -> None:
        self._ids = {
            name: str(value) if isinstance(value, UUID) else value
            for name, value in ids.items()
        }
        self._start: list[bytes] = []
        self._start_bytes = 0
        self._end: deque[bytes] = deque()
        self._end_bytes = 0
        self._left_out = 0

    def write(self, event: str, message: str, **details: str | int | None) -> None:
        """Add a line. What looks like a secret is removed; see above for the rest."""
        line = self._line(event, message, details)
        if not self._end and self._start_bytes + len(line) <= _HALF_BYTES:
            self._start.append(line)
            self._start_bytes += len(line)
            return
        self._end.append(line)
        self._end_bytes += len(line)
        while self._end_bytes > _HALF_BYTES:
            self._end_bytes -= len(self._end.popleft())
            self._left_out += 1

    def content(self) -> bytes:
        gap: list[bytes] = []
        if self._left_out:
            text = f"{self._left_out} lines were left out here: the log is too long"
            gap.append(self._line("log.shortened", text, {}))
        return b"".join([*self._start, *gap, *self._end])

    def _line(
        self, event: str, message: str, details: dict[str, str | int | None]
    ) -> bytes:
        # Here, because that module imports the workflows, and they import this one.
        from browserfleet_worker.structured_logs import scrub

        now = datetime.now(UTC).isoformat(timespec="milliseconds")
        entry = {
            "timestamp": now.replace("+00:00", "Z"),
            "event": scrub(event, _MAX_DETAIL),
            "message": scrub(message, _MAX_MESSAGE),
            **self._ids,
        }
        for name, value in details.items():
            if value is not None and name not in entry:
                entry[name] = (
                    scrub(value, _MAX_DETAIL) if isinstance(value, str) else value
                )
        text = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        # A lone surrogate cannot be encoded, and the log must be valid UTF-8.
        return text.encode("utf-8", "replace") + b"\n"


def start_job_log(**ids: UUID | int) -> None:
    """Begin the log of the run whose task this is; its tasks share it."""
    _current.set(JobLog(**ids))


def current_job_log() -> JobLog | None:
    return _current.get()


def log_step(event: str, message: str, **details: str | int | None) -> None:
    """Write a line to the log of the current run. Outside one this does nothing."""
    log = _current.get()
    if log is not None:
        log.write(event, message, **details)
