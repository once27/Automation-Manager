"""A headed job runs on a display, or is refused with DISPLAY_UNAVAILABLE.

None of this needs Linux, a display or a browser: the environments are fakes, or the
real Docker one that must refuse before it starts a driver.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.environments.base import DisplayUnavailable
from browserfleet_worker.environments.display import DisplayError
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.protocol import JobDispatchPayload
from test_execution import FakeEnvironment, dispatch_payload_for


def headed_job(screenshots: str = "never") -> JobDispatchPayload:
    job = dispatch_payload_for()
    return job.model_copy(
        update={
            "execution": job.execution.model_copy(update={"mode": "headed"}),
            "artifact_policy": job.artifact_policy.model_copy(
                update={"screenshots": screenshots}
            ),
        }
    )


class _Displayed(FakeEnvironment):
    """A fake that has displays, whose launch fails as told."""

    supports_headed = True

    def __init__(self, launch_error: BaseException | None = None) -> None:
        super().__init__()
        self.launch_error = launch_error
        self.modes: list[bool] = []

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Any:
        self.modes.append(headless)
        if self.launch_error is not None:
            raise self.launch_error
        return await super().launch_browser(browser_name, headless, extra_args)


class _Forbidden(DockerLinuxEnvironment):
    """The real Docker environment, which must not get as far as these."""

    def __init__(self) -> None:
        super().__init__()
        self.touched: list[str] = []

    async def start(self) -> None:
        self.touched.append("start")

    async def _launch(self, *args: Any, **options: Any) -> Any:  # type: ignore[override]
        self.touched.append("launch")
        raise AssertionError("a browser was launched")


@pytest.mark.parametrize("display_is_set", [False, True])
def test_headless_worker_refuses_a_headed_job(
    monkeypatch: pytest.MonkeyPatch, display_is_set: bool
) -> None:
    """Not run headless, and not on a display this worker only happens to inherit."""
    if display_is_set:
        monkeypatch.setenv("DISPLAY", ":0")
    environment = _Forbidden()

    result = asyncio.run(ExecutionManager(environment).execute_job(headed_job()))

    assert not result.success
    assert result.error_code == "DISPLAY_UNAVAILABLE"
    assert result.error_message is not None
    assert "linux_headed" in result.error_message
    assert not result.workflow_started
    assert not result.cancelled
    assert environment.touched == []  # no driver and no browser, even to refuse


def test_the_docker_environment_refuses_headed_when_called_directly() -> None:
    """smoke.py and other callers skip the execution manager."""
    environment = _Forbidden()

    with pytest.raises(DisplayUnavailable):
        asyncio.run(environment.launch_browser(headless=False))

    assert environment.touched == []


def test_a_headless_job_is_still_run_by_a_worker_without_displays() -> None:
    environment = FakeEnvironment()

    result = asyncio.run(
        ExecutionManager(environment).execute_job(dispatch_payload_for())
    )

    assert result.success
    assert result.error_code is None


def test_a_display_that_cannot_start_is_display_unavailable() -> None:
    environment = _Displayed(DisplayError("Xvfb ended without starting a display: x"))

    result = asyncio.run(ExecutionManager(environment).execute_job(headed_job()))

    assert result.error_code == "DISPLAY_UNAVAILABLE"
    assert result.error_message == "Xvfb ended without starting a display: x"
    assert not result.workflow_started  # so it is safe to repeat
    assert environment.modes == [False]


def test_a_browser_that_fails_to_launch_on_its_display_is_an_execution_error() -> None:
    environment = _Displayed(RuntimeError("the browser crashed"))

    result = asyncio.run(ExecutionManager(environment).execute_job(headed_job()))

    assert result.error_code == "EXECUTION_ERROR"
    assert "the browser crashed" in (result.error_message or "")


def test_a_display_lost_during_the_job_stays_an_execution_error() -> None:
    """The workflow may have had effects, so it must not read as 'never started'."""
    environment = _Displayed()

    class Dies:
        async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("Target page, context or browser has been closed")

    from browserfleet_worker.workflows.registry import WorkflowRegistry

    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", Dies())
    result = asyncio.run(
        ExecutionManager(environment, registry).execute_job(headed_job())
    )

    assert result.error_code == "EXECUTION_ERROR"
    assert result.workflow_started


def test_a_shutdown_is_not_reported_as_a_display_failure() -> None:
    environment = _Displayed(DisplayError("the display was stopped while it was starting"))

    async def run() -> Any:
        shutdown = asyncio.Event()
        shutdown.set()
        return await ExecutionManager(environment).execute_job(
            headed_job(), shutdown=shutdown
        )

    assert asyncio.run(run()).error_code == "WORKER_SHUTDOWN"
