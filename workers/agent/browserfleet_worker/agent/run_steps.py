"""What one run spends its time on, for the job's OpenTelemetry trace (ADR-0015).

The worker does not talk to the trace collector. It sends these times to the API over
its socket (``job.steps``), and only if the dispatch asked for them. Only a name from
``StepName``, two lengths of time and whether it worked leave the worker: no text.
"""

from __future__ import annotations

import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from browserfleet_worker.protocol import JobStep

# What the API knows; it shows any other as ``other``.
StepName = Literal[
    "browser_launch", "workflow", "screenshot", "upload", "browser_close"
]
_MAX_STEPS = 20  # of one message


@dataclass(slots=True)
class Step:
    """One step. It has worked only if ``done`` says so."""

    name: StepName
    started: float
    ended: float | None = None
    ok: bool = False

    def done(self, *, ok: bool = True) -> int:
        """End the step now; returns how many milliseconds it took."""
        self.ended = time.perf_counter()
        self.ok = ok
        return _milliseconds(self.started, self.ended)


@dataclass(frozen=True, slots=True)
class _Run:
    granted: float
    steps: list[Step]


_current: ContextVar[_Run | None] = ContextVar("browserfleet_run_steps", default=None)


def _milliseconds(start: float, end: float) -> int:
    return max(0, int((end - start) * 1000))


def start_steps() -> None:
    """Keep the steps of the run whose task this is, counted from now, its grant."""
    _current.set(_Run(time.perf_counter(), []))


def begin_step(name: StepName) -> Step:
    """Begin a step. Outside a run that is traced, it only measures."""
    step = Step(name, time.perf_counter())
    run = _current.get()
    if run is not None:
        run.steps.append(step)
    return step


def fail_open_steps() -> None:
    """End what was going on when the run failed or was interrupted: this moment."""
    run = _current.get()
    for step in [] if run is None else run.steps:
        if step.ended is None:
            step.done(ok=False)


def finished_steps() -> list[JobStep]:
    """The steps for ``job.steps``; empty if the run is not traced."""
    run = _current.get()
    if run is None:
        return []
    return [
        JobStep(
            name=step.name,
            start_ms=_milliseconds(run.granted, step.started),
            duration_ms=_milliseconds(step.started, step.ended),
            ok=step.ok,
        )
        for step in run.steps
        if step.ended is not None
    ][:_MAX_STEPS]
