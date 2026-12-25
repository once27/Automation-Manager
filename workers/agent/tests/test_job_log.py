"""The log of one run, which its tenant can read."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.job_log import (
    JobLog,
    current_job_log,
    log_step,
    start_job_log,
)
from browserfleet_worker.workflows.base import WorkflowExecutionError
from browserfleet_worker.workflows.registry import WorkflowRegistry
from test_execution import FakeEnvironment, dispatch_payload_for

SECRET = "4711-hunter2"


def _lines(content: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in content.decode("utf-8").splitlines()]


def test_the_job_log_carries_the_ids_of_its_run() -> None:
    ids: dict[str, UUID | int] = {
        "job_id": uuid4(),
        "attempt_number": 2,
        "dispatch_id": uuid4(),
        "execution_id": uuid4(),
        "worker_id": uuid4(),
    }
    log = JobLog(**ids)

    log.write("run.accepted", "accepted", mode="headless", error_code=None)
    log.write("run.finished", "ended", duration_ms=5, job_id="not this")

    first, last = _lines(log.content())
    for line in (first, last):
        assert line["timestamp"].endswith("Z")
        assert {name: line[name] for name in ids} == {
            name: value if isinstance(value, int) else str(value)
            for name, value in ids.items()
        }
    assert (first["event"], first["message"], first["mode"]) == (
        "run.accepted",
        "accepted",
        "headless",
    )
    assert "error_code" not in first
    assert last["duration_ms"] == 5


def test_a_long_log_keeps_its_start_and_its_end() -> None:
    log = JobLog(job_id=uuid4())
    for number in range(20_000):
        log.write("step", f"line {number}")

    content = log.content()

    lines = _lines(content)
    assert len(content) <= 256 * 1024
    assert len(content) > 250 * 1024
    [gap] = [i for i, line in enumerate(lines) if line["event"] == "log.shortened"]
    kept = [int(line["message"].split()[1]) for i, line in enumerate(lines) if i != gap]
    left_out = int(lines[gap]["message"].split()[0])
    assert len(kept) + left_out == 20_000
    assert kept[:gap] == list(range(gap))
    assert kept[gap:] == list(range(gap + left_out, 20_000))


def test_what_looks_like_a_secret_is_removed_and_text_is_cut() -> None:
    log = JobLog(job_id=uuid4())

    log.write("step", "password=abc123 " + "x" * 5000, where="https://a.test/?q=abc123")
    log.write("step", "half a pair \ud800")

    first, second = _lines(log.content())
    assert "abc123" not in str(first)
    assert len(first["message"]) < 1100
    assert second["message"] == "half a pair ?"


def test_a_step_outside_a_run_is_ignored() -> None:
    assert current_job_log() is None
    log_step("step", "nobody reads this")
    assert current_job_log() is None


def test_two_runs_at_once_keep_their_own_logs() -> None:
    async def run(number: int) -> list[str]:
        start_job_log(attempt_number=number)
        for _ in range(3):
            log_step("step", f"of {number}")
            await asyncio.sleep(0)
        # What a run starts belongs to it too.
        await asyncio.create_task(_step(f"of {number}"))
        log = current_job_log()
        assert log is not None
        return [line["message"] for line in _lines(log.content())]

    async def _step(message: str) -> None:
        log_step("step", message)

    async def main() -> list[list[str]]:
        return await asyncio.gather(*(asyncio.create_task(run(n)) for n in (1, 2)))

    assert asyncio.run(main()) == [["of 1"] * 4, ["of 2"] * 4]


@pytest.mark.parametrize(
    "first", ["job_log", "structured_logs", "workflows.registry", "client"]
)
def test_a_workflow_can_import_it(first: str) -> None:
    """The demo workflow does, and the worker's log module imports the workflows."""
    code = f"import browserfleet_worker.{first}, browserfleet_worker.workflows.demo"
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    subprocess.run(
        [sys.executable, "-c", code], env=environment, check=True, timeout=60
    )


# ------------------------------------------------------------- what a run writes


class _Workflow:
    def __init__(self, run: Callable[[Any], Awaitable[dict[str, Any]]]) -> None:
        self._run = run

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        return await self._run(page)


async def _works(page: Any) -> dict[str, Any]:
    log_step("invoices.listed", "the list was opened", count=3)
    return {"page": SECRET}


async def _own_error(page: Any) -> dict[str, Any]:
    raise WorkflowExecutionError(f"no invoice {SECRET}") from ValueError(SECRET)


async def _any_error(page: Any) -> dict[str, Any]:
    raise ValueError(SECRET)


class _NoLaunch(FakeEnvironment):
    async def launch_browser(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"no route to proxy {SECRET}")


class _NoPicture(FakeEnvironment):
    async def capture_screenshot(self, page: Any) -> bytes | None:
        raise RuntimeError(SECRET)


@pytest.mark.parametrize(
    ("workflow", "environment", "events"),
    [
        (
            _works,
            FakeEnvironment,
            [
                "browser.started",
                "workflow.started",
                "invoices.listed",
                "workflow.finished",
            ],
        ),
        (
            _own_error,
            FakeEnvironment,
            ["browser.started", "workflow.started", "workflow.failed"],
        ),
        (
            _any_error,
            _NoPicture,
            [
                "browser.started",
                "workflow.started",
                "workflow.failed",
                "screenshot.dropped",
            ],
        ),
        (_works, _NoLaunch, ["browser.failed"]),
    ],
    ids=["works", "own-error", "any-error", "no-launch"],
)
def test_input_and_page_text_are_not_in_the_job_log(
    workflow: Callable[[Any], Awaitable[dict[str, Any]]],
    environment: type[FakeEnvironment],
    events: list[str],
) -> None:
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", _Workflow(workflow))
    dispatch = dispatch_payload_for(url=f"https://example.test/{SECRET}")

    async def main() -> bytes:
        start_job_log(job_id=dispatch.job_id)
        await ExecutionManager(environment(), registry).execute_job(dispatch)
        log = current_job_log()
        assert log is not None
        return log.content()

    content = asyncio.run(main())

    assert [line["event"] for line in _lines(content)] == events
    assert SECRET.encode() not in content
