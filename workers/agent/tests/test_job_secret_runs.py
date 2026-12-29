# pyright: reportPrivateUsage=false
"""Jobs that name secrets, run by the worker: what is refused before a browser starts,
and where the value must not appear afterwards (ADR-0019)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from browserfleet_worker.agent.execution_manager import (
    ExecutionManager,
    ExecutionResult,
)
from browserfleet_worker.capture_folder import CaptureFolders
from browserfleet_worker.client import WorkerClient
from browserfleet_worker.environments.base import BrowserEnvironment
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.job_log import current_job_log, log_step, start_job_log
from browserfleet_worker.job_secrets import (
    REDACTED,
    SECRETS_DIR_ENV,
    JobSecrets,
    SecretFolderError,
    load_secret_folder,
    open_job_secrets,
)
from browserfleet_worker.protocol import FEATURE_JOB_SECRETS, JobDispatchPayload
from browserfleet_worker.structured_logs import _JsonFormatter
from browserfleet_worker.workflows.base import WorkflowExecutionError
from browserfleet_worker.workflows.registry import WorkflowRegistry, default_registry
from playwright.async_api import Page, Route
from playwright.sync_api import sync_playwright
from test_concurrent_jobs import config
from test_execution import FakeEnvironment, dispatch_payload_for

SITE = "https://portal.example.com"
FIRST = "made-up/First value 1"
SECOND = "made-up/Second value 2"
_PAGE = '<label>Password <input id="password" type="password"></label>'

logger = logging.getLogger("browserfleet_worker.test_job_secret_runs")


@pytest.fixture(scope="module")
def chromium() -> None:
    with sync_playwright() as playwright:
        installed = Path(playwright.chromium.executable_path).exists()
    if installed:
        return
    if os.environ.get("CI"):
        pytest.fail("Chromium must be installed in CI before the tests run")
    pytest.skip("run `pnpm run browsers:install` to run these tests")


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    rules: dict[str, Any] = {}
    for name, value in (("first", FIRST), ("second", SECOND)):
        (tmp_path / name).write_bytes(value.encode())
        rules[name] = {"file": name, "workflows": ["login"], "origins": [SITE]}
    (tmp_path / "secrets.json").write_text(
        json.dumps({"version": 1, "secrets": rules}), encoding="utf-8"
    )
    monkeypatch.setenv(SECRETS_DIR_ENV, str(tmp_path))
    return tmp_path


class _Lines(logging.Handler):
    """Each line as the worker would write it, formatted when it is logged."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.setFormatter(_JsonFormatter("worker"))
        self.text = ""

    def emit(self, record: logging.LogRecord) -> None:
        self.text += self.format(record) + "\n"


@pytest.fixture
def lines(caplog: pytest.LogCaptureFixture) -> Iterator[_Lines]:
    caplog.set_level(logging.INFO)
    handler = _Lines()
    logging.getLogger().addHandler(handler)
    yield handler
    logging.getLogger().removeHandler(handler)


async def _serve(route: Route) -> None:
    await route.fulfill(content_type="text/html", body=_PAGE)


class Login:
    """A workflow for tests only: it logs, returns and may raise what it typed, as no
    approved workflow may."""

    secret_names = frozenset({"password"})

    def __init__(
        self,
        *,
        site: str = SITE,
        fail: bool = False,
        together: asyncio.Barrier | None = None,
    ) -> None:
        self._site = site
        self._fail = fail
        self._together = together

    async def run_with_secrets(
        self, page: Page, input_payload: dict[str, Any], secrets: JobSecrets
    ) -> dict[str, Any]:
        await page.route("**/*", _serve)
        await page.goto(f"{self._site}/login")
        field = page.locator("#password")
        await secrets.fill(field, "password")
        typed = await field.input_value()
        if self._together is not None:
            await self._together.wait()
        logger.info("typed %s", typed)
        logger.info("typed", extra={"event": typed})
        log_step("login.typed", f"typed {typed}", value=typed)
        if self._fail:
            # Long enough that a cut would go through the value.
            raise WorkflowExecutionError("x" * 1990 + typed)
        return {"typed": typed, typed: [f"<{typed}>"], "length": len(typed)}


class NotJson:
    secret_names = frozenset({"password"})

    async def run_with_secrets(
        self, page: Page, input_payload: dict[str, Any], secrets: JobSecrets
    ) -> dict[str, Any]:
        return {"found": {FIRST}}


class _CountingLaunches(FakeEnvironment):
    launches = 0

    async def launch_browser(self, *arguments: Any, **options: Any) -> Any:
        self.launches += 1
        return await super().launch_browser(*arguments, **options)


class _Recording(DockerLinuxEnvironment):
    """The real adapter, noting what was covered and where a trace would go."""

    def __init__(self) -> None:
        super().__init__()
        self.covered: list[int] = []
        self.traces_dirs: list[Path | None] = []

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Any:
        self.traces_dirs.append(traces_dir)
        return await super().launch_browser(
            browser_name, headless, extra_args, traces_dir
        )

    async def capture_masked_screenshot(
        self, page: Any, mask: Sequence[Any]
    ) -> bytes | None:
        self.covered.append(len(mask))
        return await super().capture_masked_screenshot(page, mask)


def _manager(environment: BrowserEnvironment, workflow: Any) -> ExecutionManager:
    registry = WorkflowRegistry()
    registry.register("login", "1.0.0", workflow)
    return ExecutionManager(environment, registry)


def _dispatch(
    workflow: str = "login", reference: str | None = "first"
) -> JobDispatchPayload:
    dispatch = dispatch_payload_for(workflow, timeout_seconds=60)
    secrets = {} if reference is None else {"password": reference}
    return dispatch.model_copy(update={"secrets": secrets})


async def _run(
    manager: ExecutionManager, dispatch: JobDispatchPayload
) -> tuple[ExecutionResult, str]:
    """The result and the job log of one run."""
    start_job_log(job_id=dispatch.job_id)
    result = await manager.execute_job(dispatch)
    log = current_job_log()
    assert log is not None
    return result, log.content().decode()


def _assert_nowhere(value: str, *texts: str) -> None:
    for text in texts:
        assert value not in text
        assert value[:8] not in text  # nor the start of a cut copy


@pytest.mark.parametrize("fail", [False, True])
def test_the_value_is_in_no_log_line_error_or_result(
    chromium: None, folder: Path, lines: _Lines, fail: bool
) -> None:
    async def run() -> tuple[ExecutionResult, str]:
        environment = DockerLinuxEnvironment()
        try:
            return await _run(_manager(environment, Login(fail=fail)), _dispatch())
        finally:
            await environment.stop()

    result, job_log = asyncio.run(run())

    assert result.success is not fail, result.error_message
    _assert_nowhere(
        FIRST, lines.text, job_log, json.dumps(result.result), str(result.error_message)
    )
    assert REDACTED in lines.text and REDACTED in job_log
    if not fail:
        assert result.result == {
            "typed": REDACTED,
            REDACTED: [f"<{REDACTED}>"],
            "length": len(FIRST),
        }


def test_two_runs_do_not_share_secrets(
    chromium: None, folder: Path, lines: _Lines
) -> None:
    async def run() -> list[tuple[ExecutionResult, str]]:
        environment = DockerLinuxEnvironment()
        manager = _manager(environment, Login(together=asyncio.Barrier(2)))
        try:
            both = await asyncio.gather(
                _run(manager, _dispatch(reference="first")),
                _run(manager, _dispatch(reference="second")),
            )
            return list(both)
        finally:
            await environment.stop()

    runs = asyncio.run(run())

    for (result, job_log), value in zip(runs, (FIRST, SECOND), strict=True):
        assert result.success, result.error_message
        assert result.result["length"] == len(value)
        _assert_nowhere(value, job_log, json.dumps(result.result))
    _assert_nowhere(FIRST, lines.text)
    _assert_nowhere(SECOND, lines.text)


def test_a_filled_field_is_covered_and_no_trace_is_recorded(
    chromium: None, folder: Path
) -> None:
    environment = _Recording()
    dispatch = _dispatch().model_copy(update={"artifact_kinds": ["trace"]})
    dispatch.artifact_policy.screenshots = "always"
    dispatch.artifact_policy.trace = "always"
    captures = CaptureFolders(uuid4())

    async def run() -> ExecutionResult:
        try:
            manager = _manager(environment, Login())
            return await manager.execute_job(dispatch, captures=captures)
        finally:
            await environment.stop()

    try:
        result = asyncio.run(run())
    finally:
        captures.close()

    assert result.success, result.error_message
    assert result.screenshot is not None
    assert environment.covered == [1]
    assert environment.traces_dirs == [None]
    assert result.trace is None


def test_nothing_is_typed_for_a_website_that_is_not_listed(
    chromium: None, folder: Path
) -> None:
    async def run() -> ExecutionResult:
        environment = DockerLinuxEnvironment()
        try:
            manager = _manager(environment, Login(site="https://other.example.com"))
            return await manager.execute_job(_dispatch())
        finally:
            await environment.stop()

    result = asyncio.run(run())

    assert result.error_code == "SECRET_NOT_ALLOWED"
    assert result.workflow_started


def _refused(manager: ExecutionManager, dispatch: JobDispatchPayload) -> str | None:
    return asyncio.run(manager.execute_job(dispatch)).error_code


def test_a_missing_file_fails_before_the_browser(folder: Path) -> None:
    environment = _CountingLaunches()
    manager = _manager(environment, Login())
    (folder / "first").unlink()

    assert _refused(manager, _dispatch()) == "SECRET_UNAVAILABLE"
    assert _refused(manager, _dispatch(reference="unknown")) == "SECRET_UNAVAILABLE"
    assert environment.launches == 0


def test_a_secret_is_refused_to_another_workflow(folder: Path) -> None:
    environment = _CountingLaunches()
    registry = WorkflowRegistry()
    registry.register("other_login", "1.0.0", Login())
    manager = ExecutionManager(environment, registry)

    assert _refused(manager, _dispatch("other_login")) == "SECRET_NOT_ALLOWED"
    assert environment.launches == 0


@pytest.mark.parametrize(
    ("workflow", "reference"), [("demo_extraction", "first"), ("login", None)]
)
def test_the_names_must_be_those_the_workflow_declares(
    folder: Path, workflow: str, reference: str | None
) -> None:
    environment = _CountingLaunches()
    registry = default_registry()
    registry.register("login", "1.0.0", Login())
    manager = ExecutionManager(environment, registry)

    assert _refused(manager, _dispatch(workflow, reference)) == "SECRET_NOT_ALLOWED"
    assert environment.launches == 0


def test_a_worker_without_a_folder_has_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SECRETS_DIR_ENV, raising=False)
    environment = _CountingLaunches()

    assert _refused(_manager(environment, Login()), _dispatch()) == "SECRET_UNAVAILABLE"
    assert environment.launches == 0


def test_a_result_that_is_not_json_is_not_passed_on(folder: Path) -> None:
    manager = _manager(FakeEnvironment(), NotJson())

    result = asyncio.run(manager.execute_job(_dispatch()))

    assert result.error_code == "RESULT_NOT_SERIALIZABLE"
    assert result.result == {}
    assert FIRST not in str(result)


def _registered(manager: ExecutionManager) -> tuple[list[str], Any]:
    client = WorkerClient(config(), execution_manager=manager)
    payload = client._registration(["headless"], []).model_dump(mode="json")
    return payload["features"], payload["capabilities"].get("secret_names")


def test_a_worker_offers_secrets_only_when_it_can_use_them(folder: Path) -> None:
    features, names = _registered(_manager(FakeEnvironment(), Login()))
    assert FEATURE_JOB_SECRETS in features
    assert names == ["first", "second"]

    # A folder, but no approved workflow that uses a secret.
    features, names = _registered(ExecutionManager(FakeEnvironment()))
    assert FEATURE_JOB_SECRETS not in features
    assert names is None


def test_a_broken_folder_stops_the_worker(folder: Path) -> None:
    (folder / "secrets.json").write_text("{", encoding="utf-8")

    with pytest.raises(SecretFolderError, match="not valid JSON"):
        ExecutionManager(FakeEnvironment())


@pytest.mark.parametrize("names", ["password", {"Password"}, {"a b"}, {1}])
def test_a_workflow_with_names_no_job_could_give_is_not_approved(names: Any) -> None:
    workflow = Login()
    workflow.secret_names = names

    with pytest.raises((TypeError, ValueError), match="secret_names"):
        WorkflowRegistry().register("login", "1.0.0", workflow)


@pytest.mark.parametrize("value", ["made-up value ", " made-up value"])
def test_a_value_with_a_space_at_its_edge_is_in_no_log_line(
    folder: Path, lines: _Lines, value: str
) -> None:
    (folder / "first").write_bytes(value.encode())
    secrets = open_job_secrets(
        load_secret_folder(os.environ), "login", {"password"}, {"password": "first"}
    )
    secrets.hide_in_logs()
    try:
        # The value is at one end of the message, where a strip would cut into it.
        logger.info("%s", value)
        logger.info("typed %s", value)
    finally:
        secrets.stop_hiding()

    assert value.strip() not in lines.text
    assert REDACTED in lines.text


def test_an_empty_folder_is_not_warned_about(
    folder: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (folder / "secrets.json").write_text(
        '{"version": 1, "secrets": {}}', encoding="utf-8"
    )
    caplog.set_level(logging.INFO)

    ExecutionManager(FakeEnvironment())

    assert caplog.records == []
