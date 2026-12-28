"""Persistent runs: the state is restored, saved after success only, and stays private."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from browserfleet_worker import session_snapshot as snapshots
from browserfleet_worker.agent import execution_manager as execution
from browserfleet_worker.agent.execution_manager import (
    ExecutionManager,
    ExecutionResult,
)
from browserfleet_worker.capture_folder import CaptureFolders
from browserfleet_worker.config import WorkerCapabilities, WorkerConfig
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.job_log import current_job_log, start_job_log
from browserfleet_worker.protocol import (
    ArtifactPolicySpec,
    ExecutionSpec,
    JobDispatchPayload,
    SessionBinding,
    SessionGrant,
    SessionRestore,
    SessionSave,
)
from browserfleet_worker.workflows.base import WorkflowExecutionError
from browserfleet_worker.workflows.registry import WorkflowRegistry
from playwright.async_api import Page, Route
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from pydantic import SecretStr, ValidationError
from test_execution import (
    FakeBrowser,
    FakeBrowserContext,
    FakeEnvironment,
    FakePage,
    dispatch_payload_for,
)

CANARY = "canary-5d20c8"
ORIGIN = "https://app.example.test"
KEY_TEXT = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="
OTHER_KEY_TEXT = "Hx4dHBsaGRgXFhUUExIREA8ODQwLCgkIBwYFBAMCAQA="
TENANT = UUID("11111111-1111-1111-1111-111111111111")
SESSION = UUID("22222222-2222-2222-2222-222222222222")

STATE: dict[str, Any] = {
    "cookies": [
        {
            "name": "sid",
            "value": CANARY,
            "domain": "app.example.test",
            "path": "/",
            "expires": -1,
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        }
    ],
    "origins": [],
}


def grant(*, restored: bool = False, browser: str = "chromium") -> SessionGrant:
    """The grant of version 1, or of version 2 if version 1 is to be restored."""
    return SessionGrant(
        session_id=SESSION,
        associated=SessionBinding(tenant_id=TENANT, generation=1),
        browser=browser,
        origins=[ORIGIN],
        restore=SessionRestore(
            url="https://store.test/get", key=SecretStr(KEY_TEXT), version=1
        )
        if restored
        else None,
        save=SessionSave(
            url="https://store.test/put",
            key=SecretStr(KEY_TEXT),
            version=2 if restored else 1,
        ),
    )


def sealed_state(*, browser: str = "chromium", key: str = KEY_TEXT) -> bytes:
    return snapshots.seal_state(
        STATE,
        browser=browser,
        origins=[ORIGIN],
        key=snapshots.decode_key(key),
        associated=snapshots.associated_data(
            tenant_id=TENANT, session_id=SESSION, generation=1, version=1
        ),
    )


def loads(sealed: bytes) -> Callable[[], Awaitable[bytes]]:
    async def load() -> bytes:
        return sealed

    return load


def dispatch(
    workflow: str = "keeping",
    *,
    session_mode: str = "persistent",
    timeout_seconds: int = 10,
) -> JobDispatchPayload:
    payload = dispatch_payload_for(workflow, timeout_seconds=timeout_seconds)
    payload.execution = ExecutionSpec.model_validate(
        {"session_mode": session_mode, "timeout_seconds": timeout_seconds}
    )
    return payload


class Keeping:
    """A workflow that keeps a session, and does what the test says."""

    keeps_session = True

    def __init__(self, act: Callable[[Page], Awaitable[None]] | None = None) -> None:
        self.act = act
        self.runs = 0

    async def run(self, page: Page, input_payload: dict[str, Any]) -> dict[str, Any]:
        self.runs += 1
        if self.act is not None:
            await self.act(page)
        return {"done": True}


class Plain:
    async def run(self, page: Page, input_payload: dict[str, Any]) -> dict[str, Any]:
        return {}


class StateContext(FakeBrowserContext):
    def __init__(self, page: FakePage) -> None:
        super().__init__(page)
        self.reads = 0
        self.read: Callable[[], Awaitable[Any]] | None = None

    async def storage_state(self, *, indexed_db: bool) -> Any:
        assert indexed_db and not self.closed
        self.reads += 1
        return STATE if self.read is None else await self.read()


class StateBrowser(FakeBrowser):
    connected = True

    def is_connected(self) -> bool:
        return self.connected


class StateEnvironment(FakeEnvironment):
    def __init__(self, *, refuses_state: bool = False) -> None:
        super().__init__()
        self.state_context = StateContext(self.page)
        self.context = self.state_context
        self.browser = StateBrowser(self.context)
        self.refuses_state: bool = refuses_state
        self.state_error: type[Exception] = RuntimeError
        self.refuses_all = False
        # What a context without the state is: never the one a workflow is given.
        self.probe = FakeBrowserContext(FakePage())
        self.options: list[dict[str, Any] | None] = []

    async def create_context(
        self, browser: Any, options: dict[str, Any] | None = None
    ) -> Any:
        self.options.append(options)
        if self.refuses_state and options:
            raise self.state_error(f"Error setting storage state: {CANARY}")
        if self.refuses_all:
            raise RuntimeError("no context")
        if self.refuses_state:
            return self.probe
        return self.context


def run(
    environment: FakeEnvironment,
    workflow: object,
    *,
    session: SessionGrant | None,
    load_state: Callable[[], Awaitable[bytes]] | None = None,
    payload: JobDispatchPayload | None = None,
    shutdown: asyncio.Event | None = None,
    cancel: asyncio.Event | None = None,
    captures: CaptureFolders | None = None,
) -> tuple[ExecutionResult, str]:
    """The outcome, and the job log that the tenant would read."""
    registry = WorkflowRegistry()
    registry.register("keeping", "1.0.0", cast(Any, workflow))
    manager = ExecutionManager(environment, registry)

    async def go() -> tuple[ExecutionResult, str]:
        start_job_log(attempt_number=1)
        result = await manager.execute_job(
            payload or dispatch(),
            shutdown=shutdown,
            cancel=cancel,
            captures=captures,
            session=session,
            load_state=load_state,
        )
        log = current_job_log()
        assert log is not None
        return result, log.content().decode()

    return asyncio.run(go())


def assert_private(
    result: ExecutionResult, job_log: str, caplog: pytest.LogCaptureFixture
) -> None:
    for text in (repr(result), job_log, caplog.text):
        assert CANARY not in text
        assert KEY_TEXT not in text


def test_a_successful_run_gives_the_sealed_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    environment = StateEnvironment()

    result, job_log = run(environment, Keeping(), session=grant())

    assert result.success and result.session_not_saved is None
    assert result.session_sealed is not None
    assert environment.options == [None]
    assert_private(result, job_log, caplog)


@pytest.mark.parametrize("how", ["fails", "times_out", "cancelled", "shut_down"])
def test_a_failed_cancelled_timed_out_or_stopped_run_saves_nothing(how: str) -> None:
    shutdown, cancel = asyncio.Event(), asyncio.Event()

    async def act(page: Page) -> None:
        if how == "fails":
            raise WorkflowExecutionError("logged out")
        if how == "cancelled":
            cancel.set()
        if how == "shut_down":
            shutdown.set()
        await asyncio.sleep(30)

    environment = StateEnvironment()
    result, _ = run(
        environment,
        Keeping(act),
        session=grant(),
        payload=dispatch(timeout_seconds=1 if how == "times_out" else 10),
        shutdown=shutdown,
        cancel=cancel,
    )

    assert not result.success
    assert (result.session_sealed, result.session_not_saved) == (None, None)
    assert environment.state_context.reads == 0


def test_a_shutdown_after_the_result_skips_the_save() -> None:
    shutdown = asyncio.Event()

    async def act(page: Page) -> None:
        shutdown.set()  # and returns at once: the result stands

    environment = StateEnvironment()
    result, _ = run(environment, Keeping(act), session=grant(), shutdown=shutdown)

    assert result.success
    assert (result.session_sealed, result.session_not_saved) == (None, "shutdown")
    assert environment.state_context.reads == 0


def test_a_late_cancel_does_not_lose_the_state() -> None:
    cancel = asyncio.Event()

    async def read() -> Any:
        cancel.set()
        await asyncio.sleep(0.05)
        return STATE

    environment = StateEnvironment()
    environment.state_context.read = read
    result, _ = run(environment, Keeping(), session=grant(), cancel=cancel)

    assert result.success and not result.cancelled
    assert result.session_sealed is not None


@pytest.mark.parametrize(
    ("how", "reason"),
    [("hangs", "timeout"), ("raises", "capture_failed"), ("too_large", "too_large")],
)
def test_a_state_that_cannot_be_saved_keeps_the_result(
    how: str,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(execution, "_CAPTURE_SECONDS", 0.1)
    if how == "too_large":
        monkeypatch.setattr(snapshots, "MAX_STATE_BYTES", 10)

    async def read() -> Any:
        if how == "hangs":
            await asyncio.sleep(30)
        if how == "raises":
            raise RuntimeError(CANARY)
        return STATE

    environment = StateEnvironment()
    environment.state_context.read = read
    result, job_log = run(environment, Keeping(), session=grant())

    assert result.success and result.result == {"done": True}
    assert (result.session_sealed, result.session_not_saved) == (None, reason)
    assert environment.context.closed
    assert_private(result, job_log, caplog)


def test_a_saved_state_is_given_to_the_new_context() -> None:
    environment = StateEnvironment()

    result, _ = run(
        environment,
        Keeping(),
        session=grant(restored=True),
        load_state=loads(sealed_state()),
    )

    assert result.success
    assert environment.options == [{"storage_state": STATE}]


@pytest.mark.parametrize(
    ("how", "code"),
    [
        ("download", "SESSION_UNAVAILABLE"),
        ("no_loader", "SESSION_UNAVAILABLE"),
        ("over_the_cap", "SESSION_RESTORE_FAILED"),
        ("damaged", "SESSION_RESTORE_FAILED"),
        ("wrong_key", "SESSION_RESTORE_FAILED"),
        ("wrong_browser", "SESSION_RESTORE_FAILED"),
        ("context", "SESSION_RESTORE_FAILED"),
    ],
)
def test_a_snapshot_that_cannot_be_restored_fails_before_the_workflow(
    how: str, code: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    async def broken() -> bytes:
        raise OSError(f"GET https://store.test/get?signature={CANARY}")

    async def too_large() -> bytes:
        raise snapshots.SessionSnapshotError("too_large")

    sealed = sealed_state()
    loaders: dict[str, Callable[[], Awaitable[bytes]] | None] = {
        "download": broken,
        "over_the_cap": too_large,
        "damaged": loads(sealed[:-1] + bytes([sealed[-1] ^ 1])),
        "wrong_key": loads(sealed_state(key=OTHER_KEY_TEXT)),
        "wrong_browser": loads(sealed_state(browser="firefox")),
        "no_loader": None,
        "context": loads(sealed),
    }
    environment = StateEnvironment(refuses_state=how == "context")
    workflow = Keeping()

    result, job_log = run(
        environment,
        workflow,
        session=grant(restored=True),
        load_state=loaders[how],
    )

    assert result.error_code == code
    assert not result.workflow_started and workflow.runs == 0
    assert (result.session_sealed, result.session_not_saved) == (None, None)
    assert environment.state_context.reads == 0
    # A context without the state only shows that the browser works, and is closed.
    probed = how == "context"
    assert (None in environment.options) == probed
    assert environment.probe.closed == probed
    assert environment.browser.closed
    assert_private(result, job_log, caplog)


@pytest.mark.parametrize(
    "how", ["no_context_at_all", "browser_gone", "memory", "timeout", "memory_opening", "key"]
)
def test_a_restore_that_fails_for_another_reason_does_not_block_the_session(
    how: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    environment = StateEnvironment(refuses_state=how != "key")
    workflow = Keeping()
    session = grant(restored=True)
    if how == "no_context_at_all":
        environment.refuses_all = True
    elif how == "browser_gone":
        environment.browser.connected = False
    elif how == "memory":
        environment.state_error = MemoryError
    elif how == "timeout":
        environment.state_error = PlaywrightTimeoutError
    elif how == "memory_opening":
        environment.refuses_state = False

        def no_memory(*args: Any, **kwargs: Any) -> Any:
            raise MemoryError(CANARY)

        monkeypatch.setattr(snapshots, "open_state", no_memory)
    else:
        assert session.restore is not None
        restore = session.restore.model_copy(update={"key": SecretStr("c2hvcnQ=")})
        session = session.model_copy(update={"restore": restore})

    result, job_log = run(
        environment, workflow, session=session, load_state=loads(sealed_state())
    )

    assert result.error_code == "SESSION_UNAVAILABLE"
    assert not result.workflow_started and workflow.runs == 0
    assert environment.browser.closed
    assert_private(result, job_log, caplog)


def test_a_workflow_that_did_not_opt_in_is_refused() -> None:
    environment = StateEnvironment()

    result, _ = run(environment, Plain(), session=grant())

    assert result.error_code == "SESSION_MODE_UNSUPPORTED"
    assert not environment.started and not result.workflow_started


@pytest.mark.parametrize("session", [None, grant(browser="firefox")])
def test_a_session_that_cannot_be_used_never_runs_without_it(
    session: SessionGrant | None,
) -> None:
    environment = StateEnvironment()
    workflow = Keeping()

    result, _ = run(environment, workflow, session=session)

    assert result.error_code == "SESSION_UNAVAILABLE"
    assert not environment.started and workflow.runs == 0


def test_an_ephemeral_run_is_given_no_state() -> None:
    async def never() -> bytes:
        raise AssertionError("loaded")

    environment = StateEnvironment()
    result, _ = run(
        environment,
        Keeping(),
        session=grant(restored=True),
        load_state=never,
        payload=dispatch(session_mode="ephemeral"),
    )

    assert result.success and environment.options == [None]
    assert (result.session_sealed, result.session_not_saved) == (None, None)


def test_no_trace_is_recorded_for_a_session_run() -> None:
    class NoFolders:
        def reserve(self) -> None:
            raise AssertionError("a trace was prepared")

    payload = dispatch()
    payload.artifact_kinds = ["trace"]
    payload.artifact_policy = ArtifactPolicySpec(trace="always")

    result, job_log = run(
        StateEnvironment(),
        Keeping(),
        session=grant(),
        payload=payload,
        captures=cast(CaptureFolders, NoFolders()),
    )

    assert result.success and result.trace is None
    assert "no trace is recorded with a session" in job_log


@pytest.mark.parametrize(
    ("browsers", "sandbox", "kind"),
    [
        (["chromium"], None, "persistent_needs_chromium_sandbox"),
        (["chromium", "firefox"], "1", "persistent_is_chromium_only"),
    ],
)
def test_a_worker_refuses_to_offer_sessions_it_cannot_protect(
    browsers: list[str], sandbox: str | None, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sandbox is None:
        monkeypatch.delenv("BROWSERFLEET_CHROMIUM_SANDBOX", raising=False)
    else:
        monkeypatch.setenv("BROWSERFLEET_CHROMIUM_SANDBOX", sandbox)

    with pytest.raises(ValidationError, match=kind):
        WorkerConfig.model_validate(
            {
                "endpoint": "wss://api.example.test/api/v1/workers/connect",
                "credential": "c" * 32,
                "worker_id": str(uuid4()),
                "worker_name": "w",
                "platform": "linux",
                "environment": "docker",
                "worker_version": "1",
                "capabilities": WorkerCapabilities(
                    browsers=browsers,
                    execution_modes=["headless"],
                    session_modes=["persistent"],
                    max_concurrency=1,
                ).model_dump(),
                "resources": {"cpu_cores": 1, "memory_mb": 512},
            }
        )


# --------------------------------------------------------------------- real Chromium

_READ = """async () => {
  const db = await new Promise(done => {
    const open = indexedDB.open('login');
    open.onupgradeneeded = () => open.result.createObjectStore('s');
    open.onsuccess = () => done(open.result);
  });
  const stored = await new Promise(done => {
    const request = db.transaction('s').objectStore('s').get('text');
    request.onsuccess = () => done(request.result ?? null);
  });
  db.close();
  return [document.cookie, localStorage.getItem('token'), stored];
}"""

_WRITE = """async value => {
  document.cookie = 'sid=' + value + '; Secure; Max-Age=3600';
  localStorage.setItem('token', value);
  const db = await new Promise(done => {
    const open = indexedDB.open('login');
    open.onsuccess = () => done(open.result);
  });
  await new Promise(done => {
    const write = db.transaction('s', 'readwrite');
    write.objectStore('s').put(value, 'text');
    write.oncomplete = done;
  });
  db.close();
}"""


async def _site(route: Route) -> None:
    await route.fulfill(status=200, content_type="text/html", body="<!doctype html>")


def _files_holding(folder: Path, text: str) -> list[Path]:
    forms = (text.encode(), text.encode("utf-16-le"))
    found: list[Path] = []
    for path in folder.rglob("*"):
        try:
            content = path.read_bytes()
        except OSError:  # a folder, or a file that the browser holds
            continue
        if any(form in content for form in forms):
            found.append(path)
    return found


class Visit:
    """Reports what the site finds in the browser, then leaves the canary there."""

    keeps_session = True

    def __init__(self, temp: Path) -> None:
        self.temp = temp
        self.found: list[list[str | None]] = []
        self.on_disk: list[Path] = []

    async def run(self, page: Page, input_payload: dict[str, Any]) -> dict[str, Any]:
        await page.context.route("**/*", _site)
        await page.goto(ORIGIN)
        self.found.append(await page.evaluate(_READ))
        await page.evaluate(_WRITE, CANARY)
        # While the browser is open: it must hold the state in memory only.
        assert any(self.temp.iterdir()), "the browser's folders are elsewhere"
        self.on_disk += await asyncio.to_thread(_files_holding, self.temp, CANARY)
        return {"visited": True}


def test_the_second_run_has_the_cookies_storage_and_indexeddb_of_the_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    # Before the driver starts: it puts the browser's folders there.
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(name, str(tmp_path))
    environment = DockerLinuxEnvironment()
    visit = Visit(tmp_path)
    registry = WorkflowRegistry()
    registry.register("keeping", "1.0.0", visit)
    manager = ExecutionManager(environment, registry)

    async def go() -> list[ExecutionResult]:
        start_job_log(attempt_number=1)
        try:
            first = await manager.execute_job(dispatch(), session=grant())
            assert first.session_sealed is not None, first.error_message
            second = await manager.execute_job(
                dispatch(),
                session=grant(restored=True),
                load_state=loads(first.session_sealed),
            )
            without = await manager.execute_job(dispatch(session_mode="ephemeral"))
            log = current_job_log()
            assert log is not None
            assert CANARY not in log.content().decode()
            return [first, second, without]
        finally:
            await manager.close()

    results = asyncio.run(go())

    assert [result.error_message for result in results] == [None, None, None]
    empty = ["", None, None]
    assert visit.found == [empty, [f"sid={CANARY}", CANARY, CANARY], empty]
    assert visit.on_disk == []
    assert _files_holding(tmp_path, CANARY) == []
    assert CANARY not in caplog.text
    assert CANARY not in json.dumps([result.result for result in results])
    assert CANARY not in repr(results)
