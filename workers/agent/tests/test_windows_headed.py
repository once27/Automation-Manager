# pyright: reportPrivateUsage=false
"""A Windows worker that offers headed jobs while its desktop can show them.

Only the tests at the end need Windows, and those a desktop: they are skipped where
there is none, and fail in CI.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from collections.abc import Awaitable, Callable
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any, cast

import psutil
import pytest
from browserfleet_worker import main as main_module
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import WorkerClient, WorkerTransport
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.environments import windows_desktop, windows_native
from browserfleet_worker.environments.base import BrowserEnvironment
from browserfleet_worker.environments.headed_check import check_headed
from browserfleet_worker.environments.windows_desktop import (
    LOCKED,
    SERVICE_SESSION,
    USABLE,
    DesktopState,
    HeadedWatch,
    read_desktop,
)
from browserfleet_worker.environments.windows_native import WindowsNativeEnvironment
from browserfleet_worker.protocol import (
    JobDispatchPayload,
    MessageType,
    ServerControlPayload,
    make_envelope,
)
from browserfleet_worker.reconnect import ExponentialBackoff
from browserfleet_worker.workflows.registry import WorkflowRegistry
from pydantic import ValidationError
from server_replies import reply_to
from test_browser_launch_time import take
from test_client import registered, server_message
from test_config import config_payload
from test_execution import FakeEnvironment, dispatch_payload_for
from test_shutdown import _OpenTransport
from test_windows_native import (
    _left,
    _Page,
    windows_chromium,  # noqa: F401  # pyright: ignore[reportUnusedImport]
)

BOTH = ["headless", "headed"]


def _config(modes: list[str] | None = None, max_concurrency: int = 1) -> WorkerConfig:
    payload = config_payload()
    payload["platform"] = "windows"
    payload["environment"] = "windows_native"
    payload["capabilities"] = {
        "browsers": ["chromium"],
        "execution_modes": modes or BOTH,
        "session_modes": ["ephemeral"],
        "max_concurrency": max_concurrency,
    }
    return WorkerConfig.model_validate(payload)


def _headed_job(screenshots: str = "never", **changes: Any) -> JobDispatchPayload:
    job = dispatch_payload_for(**changes)
    job.execution.mode = "headed"
    job.artifact_policy.screenshots = cast(Any, screenshots)
    return job


# ------------------------------------------------------------------ configuration


@pytest.mark.parametrize("modes", [["headed"], BOTH])
def test_config_allows_headed_with_one_job_only(modes: list[str]) -> None:
    assert _config(modes).capabilities.execution_modes == modes

    with pytest.raises(ValidationError, match="set max_concurrency to 1"):
        _config(modes, max_concurrency=2)


def test_a_headless_worker_may_run_several_jobs() -> None:
    assert _config(["headless"], max_concurrency=3).capabilities.max_concurrency == 3


# ------------------------------------------------------------- the connected worker


class _Environment(FakeEnvironment):
    """Has the desktop that the test says it has."""

    supports_headed = True

    def __init__(self) -> None:
        super().__init__()
        self.problem: str | None = None
        self.modes: list[bool] = []
        self.cleared: list[bool] = []  # was the browser closed by then?
        self.clearing_takes = 0.0

    def headed_problem(self) -> str | None:
        return self.problem

    async def clear_shared_desktop(self, *, after_job: bool = False) -> None:
        await take(self.clearing_takes)
        self.cleared.append(self.browser.closed)

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Any:
        self.modes.append(headless)
        return self.browser

    async def close_browser(self, browser: Any) -> None:
        self.browser.closed = True


class _Held:
    def __init__(self) -> None:
        self.running = asyncio.Event()
        self.release = asyncio.Event()

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        self.running.set()
        await self.release.wait()
        return {"ok": True}


class _Socket(_OpenTransport):
    """One connection. It answers as the API does, a grant only while told to."""

    def __init__(self, server: _Server, *incoming: str) -> None:
        super().__init__(*incoming)
        self.server = server

    async def send(self, data: str) -> None:
        assert not self.closed
        self.sent.append(data)
        answer = reply_to(data)
        if answer is None:
            return
        if (
            self.messages()[-1].message_type is MessageType.JOB_ACCEPTED
            and not self.server.grants
        ):
            self.server.held_grants.append((self, answer))
            return
        self.incoming.put_nowait(answer)


class _Server:
    def __init__(self, config: WorkerConfig) -> None:
        self.config = config
        self.sockets: list[_Socket] = []
        self.grants = True
        self.held_grants: list[tuple[_Socket, str]] = []
        self.refuse = 0  # how many connections to refuse next
        self.refused = 0
        self.when_refused: Callable[[], None] = lambda: None
        self.greeting: list[str] = []  # after each registration

    async def connect(self, _: WorkerConfig) -> WorkerTransport:
        if self.refuse:
            self.refuse -= 1
            self.refused += 1
            self.when_refused()
            raise OSError("the API is away")
        socket = _Socket(self, registered(self.config.worker_id), *self.greeting)
        self.sockets.append(socket)
        return socket

    def dispatch(self, job: JobDispatchPayload) -> None:
        self.sockets[-1].incoming.put_nowait(
            make_envelope(
                message_type=MessageType.JOB_DISPATCH,
                worker_id=self.config.worker_id,
                payload=job,
            ).model_dump_json()
        )

    def control(self, message_type: MessageType) -> str:
        return server_message(
            self.config.worker_id, message_type, ServerControlPayload()
        )

    def modes(self) -> list[list[str]]:
        """What each registration offered."""
        return [
            message.payload["capabilities"]["execution_modes"]
            for socket in self.sockets
            for message in socket.messages()
            if message.message_type is MessageType.WORKER_REGISTER
        ]

    def got(self, message_type: MessageType) -> list[dict[str, Any]]:
        return [
            message.payload
            for socket in self.sockets
            for message in socket.messages()
            if message.message_type is message_type
        ]


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(20):
        while not condition():
            await asyncio.sleep(0.005)


def _connected(
    test: Callable[[WorkerClient, _Server, _Environment, _Held], Awaitable[None]],
    config: WorkerConfig | None = None,
) -> _Server:
    """Run ``test`` beside a registered worker, then stop the worker."""
    config = config or _config()
    server = _Server(config)

    async def run() -> None:
        environment, workflow = _Environment(), _Held()
        registry = WorkflowRegistry()
        registry.register("demo_extraction", "1.0.0", workflow)
        client = WorkerClient(
            config,
            connector=server.connect,
            execution_manager=ExecutionManager(environment, registry),
            backoff=ExponentialBackoff(initial_seconds=0.01, maximum_seconds=0.02),
        )
        running = asyncio.create_task(client.run())
        try:
            await _until(lambda: client._transport is not None)
            await test(client, server, environment, workflow)
        finally:
            client.request_shutdown()
            async with asyncio.timeout(20):
                await running

    asyncio.run(run())
    return server


def test_a_locked_desktop_withdraws_headed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The watch and the client together: at the first reading, and at once."""
    desktop = [USABLE]
    monkeypatch.setattr(windows_desktop, "read_desktop", lambda: desktop[0])
    monkeypatch.setattr(windows_desktop, "_POLL_SECONDS", 0.01)

    async def test(client: WorkerClient, server: _Server, *_: Any) -> None:
        def offer(headed: bool) -> None:
            client.renew_registration(
                ["headless", "headed"] if headed else ["headless"]
            )

        watch = asyncio.create_task(
            HeadedWatch(
                offered=True,
                browsers=["chromium"],
                make_environment=_Environment,
                busy=lambda: client.active_jobs_count > 0,
                offer=offer,
            ).run()
        )
        try:
            desktop[0] = LOCKED
            await _until(lambda: server.modes() == [BOTH, ["headless"]])
            assert server.sockets[0].closed
        finally:
            watch.cancel()

    with caplog.at_level(logging.INFO):
        _connected(test)

    assert "headed jobs are withdrawn: the Windows session is locked" in caplog.text


def test_headed_comes_back_only_after_another_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(windows_desktop, "read_desktop", lambda: USABLE)
    monkeypatch.setattr(windows_desktop, "_POLL_SECONDS", 0.01)
    may_open: list[asyncio.Event] = []
    launches: list[bool] = []

    class Waits(_Environment):
        async def launch_browser(self, *args: Any, **options: Any) -> Any:
            launches.append(options["headless"])
            await may_open[0].wait()
            return self.browser

    async def test(client: WorkerClient, server: _Server, *_: Any) -> None:
        may_open.append(asyncio.Event())
        client.renew_registration(["headless"])
        await _until(lambda: server.modes() == [BOTH, ["headless"]])
        watch = asyncio.create_task(
            HeadedWatch(
                offered=False,
                browsers=["chromium"],
                make_environment=Waits,
                busy=lambda: False,
                offer=lambda headed: client.renew_registration(
                    ["headless", "headed"] if headed else ["headless"]
                ),
            ).run()
        )
        try:
            await _until(lambda: launches == [False])
            await asyncio.sleep(0.1)
            assert server.modes() == [
                BOTH,
                ["headless"],
            ]  # a usable desktop is not enough
            may_open[0].set()
            await _until(lambda: server.modes() == [BOTH, ["headless"], BOTH])
        finally:
            watch.cancel()

    _connected(test)


def test_a_worker_with_only_headed_registers_with_no_mode() -> None:
    async def test(client: WorkerClient, server: _Server, *_: Any) -> None:
        client.renew_registration([])
        await _until(lambda: len(server.sockets) == 2)

    assert _connected(test, _config(["headed"])).modes() == [["headed"], []]


def test_the_same_modes_do_not_cost_a_connection() -> None:
    async def test(client: WorkerClient, server: _Server, *_: Any) -> None:
        client.renew_registration(["headless", "headed"])
        await asyncio.sleep(0.4)  # longer than leaving takes

    assert len(_connected(test).sockets) == 1


@pytest.mark.parametrize("withdrawn", [False, True])
def test_a_dispatch_that_raced_a_lock_is_handed_back(withdrawn: bool) -> None:
    """Before the watch has noticed, and after the modes have changed."""
    job = _headed_job()

    async def test(
        client: WorkerClient, server: _Server, environment: _Environment, *_: Any
    ) -> None:
        if withdrawn:
            client.renew_registration(["headless"])
            await _until(lambda: len(server.sockets) == 2)
        else:
            environment.problem = "the Windows session is locked"
        server.dispatch(job)
        await _until(lambda: bool(server.got(MessageType.JOB_REJECTED)))
        assert environment.modes == []

    server = _connected(test)
    [refusal] = server.got(MessageType.JOB_REJECTED)
    assert refusal["job_id"] == str(job.job_id)
    assert refusal["reason"] == (
        "worker does not offer headed jobs at the moment"
        if withdrawn
        else "the Windows session is locked"
    )
    assert server.got(MessageType.JOB_ACCEPTED) == []
    assert server.got(MessageType.JOB_FAILED) == []


def test_a_headless_job_still_runs_on_a_locked_desktop() -> None:
    async def test(
        client: WorkerClient, server: _Server, environment: _Environment, held: _Held
    ) -> None:
        environment.problem = "the Windows session is locked"
        held.release.set()
        server.dispatch(dispatch_payload_for())
        await _until(lambda: bool(server.got(MessageType.JOB_COMPLETED)))
        assert environment.cleared == []  # and leaves the clipboard alone

    _connected(test)


def test_a_desktop_lost_after_the_grant_hands_the_job_back() -> None:
    async def test(
        client: WorkerClient, server: _Server, environment: _Environment, *_: Any
    ) -> None:
        server.grants = False
        server.dispatch(_headed_job())
        await _until(lambda: bool(server.held_grants))
        environment.problem = "the Windows session is locked"
        [(socket, grant)] = server.held_grants
        socket.incoming.put_nowait(grant)
        await _until(lambda: client.active_jobs_count == 0)
        assert environment.modes == []

    server = _connected(test)
    [refusal] = server.got(MessageType.JOB_REJECTED)
    assert refusal["reason"] == "the Windows session is locked"
    # The API takes a job back only if it has not been told that it started.
    assert server.got(MessageType.JOB_STARTED) == []
    assert server.got(MessageType.JOB_FAILED) == []


def test_the_change_waits_for_a_job_between_accepted_and_granted() -> None:
    """Its grant is on its way on this connection, and comes on no other."""

    async def test(
        client: WorkerClient, server: _Server, environment: _Environment, held: _Held
    ) -> None:
        server.grants = False
        server.dispatch(_headed_job())
        await _until(lambda: bool(server.held_grants))
        client.renew_registration(["headless"])
        await asyncio.sleep(0.8)  # longer than leaving takes
        assert len(server.sockets) == 1 and not server.sockets[0].closed
        [(socket, grant)] = server.held_grants
        socket.incoming.put_nowait(grant)
        await _until(lambda: len(server.sockets) == 2)

    server = _connected(test)
    # Withdrawn while it waited, so it went back, on the connection it came on.
    first = [m.message_type for m in server.sockets[0].messages()]
    assert MessageType.JOB_REJECTED in first
    assert server.modes() == [BOTH, ["headless"]]


def test_what_is_on_the_old_socket_is_dealt_with() -> None:
    async def test(client: WorkerClient, server: _Server, *_: Any) -> None:
        client.renew_registration(["headless"])
        server.dispatch(dispatch_payload_for())
        await _until(lambda: len(server.sockets) == 2)

    server = _connected(test)
    [refusal] = server.got(MessageType.JOB_REJECTED)
    assert refusal["reason"] == "worker is changing what it offers"


def test_a_shutdown_command_on_the_old_socket_is_not_lost() -> None:
    """The API does not send it again."""

    async def test(client: WorkerClient, server: _Server, *_: Any) -> None:
        client.renew_registration(["headless"])
        server.sockets[0].incoming.put_nowait(
            server.control(MessageType.WORKER_SHUTDOWN)
        )
        await _until(lambda: client._stop_requested)

    assert len(_connected(test).sockets) == 1  # and it is obeyed: no new connection


def test_a_result_that_ends_during_the_change_is_delivered_once() -> None:
    async def test(
        client: WorkerClient, server: _Server, environment: _Environment, held: _Held
    ) -> None:
        server.dispatch(_headed_job())
        await _until(lambda: bool(server.got(MessageType.JOB_STARTED)))
        await held.running.wait()
        environment.problem = "the Windows session is locked"
        server.refuse = 3  # so that it ends while there is no connection
        client.renew_registration(["headless"])
        await _until(lambda: server.refused >= 1)
        held.release.set()
        await _until(
            lambda: (
                client.active_jobs_count == 0 and client.unconfirmed_reports_count == 0
            )
        )

    server = _connected(test)
    assert len(server.got(MessageType.JOB_COMPLETED)) == 1
    assert server.got(MessageType.JOB_FAILED) == []


def test_a_running_headed_job_goes_on_through_a_lock_and_keeps_its_lease() -> None:
    async def test(
        client: WorkerClient, server: _Server, environment: _Environment, held: _Held
    ) -> None:
        server.dispatch(_headed_job())
        await held.running.wait()
        environment.problem = "the Windows session is locked"
        client.renew_registration(["headless"])
        await _until(lambda: len(server.sockets) == 2)
        assert client.active_jobs_count == 1
        held.release.set()
        await _until(lambda: bool(server.got(MessageType.JOB_COMPLETED)))

    server = _connected(test)
    # The registration names the run, which is what keeps its lease.
    [started] = server.got(MessageType.JOB_STARTED)
    [_, second] = server.got(MessageType.WORKER_REGISTER)
    assert second["active_execution_ids"] == [started["execution_id"]]


def test_a_failed_reconnect_keeps_the_new_modes() -> None:
    async def test(client: WorkerClient, server: _Server, *_: Any) -> None:
        server.refuse = 2
        client.renew_registration(["headless"])
        await _until(lambda: len(server.sockets) == 2)

    server = _connected(test)
    assert server.refused == 2
    assert server.modes() == [BOTH, ["headless"]]


def test_a_change_back_before_the_new_connection_registers_what_holds_then() -> None:
    async def test(client: WorkerClient, server: _Server, *_: Any) -> None:
        server.refuse = 1
        # At that moment: the worker may try again at once.
        server.when_refused = lambda: client.renew_registration(["headless", "headed"])
        client.renew_registration(["headless"])
        await _until(lambda: len(server.sockets) == 2)

    assert _connected(test).modes() == [BOTH, BOTH]


def test_a_drained_worker_stays_drained_after_the_change() -> None:
    async def test(
        client: WorkerClient, server: _Server, environment: _Environment, *_: Any
    ) -> None:
        # As the API does after each registration while a drain is in force.
        drain = server.control(MessageType.WORKER_DRAIN)
        server.greeting = [drain]
        server.sockets[0].incoming.put_nowait(drain)
        await _until(lambda: client.draining)
        client.renew_registration(["headless"])
        await _until(lambda: len(server.sockets) == 2 and client.draining)
        server.dispatch(dispatch_payload_for())
        await _until(lambda: bool(server.got(MessageType.JOB_REJECTED)))
        assert environment.modes == []

    [refusal] = _connected(test).got(MessageType.JOB_REJECTED)
    assert refusal["reason"] == "worker is currently draining"


# ------------------------------------------------------------------- the clipboard


def test_the_shared_desktop_is_cleared_before_and_after_a_headed_job() -> None:
    environment = _Environment()

    result = asyncio.run(ExecutionManager(environment).execute_job(_headed_job()))

    assert result.success
    assert environment.modes == [False]
    # Before the browser, and once it has gone: closing, it may write once more.
    assert environment.cleared == [False, True]


def test_the_time_of_the_launch_leaves_out_the_clearing() -> None:
    """A program that holds the clipboard does not make browsers look slow."""
    environment = _Environment()
    environment.clearing_takes = 0.5

    result = asyncio.run(ExecutionManager(environment).execute_job(_headed_job()))

    assert result.success and len(environment.cleared) == 2
    assert result.browser_launch_ms is not None
    assert result.browser_launch_ms < 500


def test_a_failed_clearing_does_not_cost_the_result(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Fails(_Environment):
        async def clear_shared_desktop(self, *, after_job: bool = False) -> None:
            await super().clear_shared_desktop(after_job=after_job)
            if self.browser.closed:
                raise OSError("refused")

    result = asyncio.run(ExecutionManager(Fails()).execute_job(_headed_job()))

    assert result.success
    assert "could not clear the desktop after a job" in caplog.text


def test_a_clipboard_that_is_held_is_only_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def held() -> bool:
        return False

    monkeypatch.setattr(windows_desktop, "clear_clipboard", held)

    asyncio.run(WindowsNativeEnvironment().clear_shared_desktop())

    assert "could not empty the clipboard" in caplog.text


class _Clipboard:
    """Stands in for the session's clipboard and desktop."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.desktop = USABLE
        self.held = False  # by another program
        self.text: str | None = None
        self.number = 1
        self.tries = 0
        monkeypatch.setattr(windows_desktop, "read_desktop", lambda: self.desktop)
        monkeypatch.setattr(
            windows_desktop, "clipboard_number", lambda: self.number, raising=False
        )
        monkeypatch.setattr(windows_desktop, "_empty_clipboard", self._empty)
        monkeypatch.setattr(windows_native, "_CLEAR_RETRY_SECONDS", 0.01, raising=False)

    def copy(self, text: str) -> None:
        self.text = text
        self.number += 1

    def _empty(self, unless_changed_from: int | None = None) -> bool:
        self.tries += 1
        if self.held or not self.desktop.usable:
            return False
        if unless_changed_from in (None, self.number):
            self.text = None
            self.number += 1
        return True


class _HeadedJobs(WindowsNativeEnvironment):
    """The real one's clearing, around a browser that is not real."""

    def __init__(self) -> None:
        super().__init__()
        self.browser = FakeEnvironment().browser

    async def start(self) -> None:
        pass

    async def _launch(self, *args: Any, **options: Any) -> Any:
        return self.browser

    async def create_context(self, browser: Any, options: Any = None) -> Any:
        return await FakeEnvironment().create_context(browser, options)

    async def close_context(self, context: Any) -> None:
        pass

    async def close_browser(self, browser: Any) -> None:
        pass


class _Copies:
    """A workflow that copies a text, and then has something happen."""

    def __init__(self, copy: Callable[[], None]) -> None:
        self.copy = copy

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        self.copy()
        return {"ok": True}


async def _run_job(
    environment: BrowserEnvironment, workflow: Any, **options: Any
) -> None:
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", workflow)
    manager = ExecutionManager(environment, registry)
    result = await manager.execute_job(_headed_job(), **options)
    assert result.success, result.error_message


def test_a_job_that_ends_behind_a_lock_has_its_clipboard_emptied_after_it(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clipboard = _Clipboard(monkeypatch)

    def copy() -> None:
        clipboard.copy("the job's")
        clipboard.desktop = LOCKED

    async def run() -> None:
        environment = _HeadedJobs()
        await _run_job(environment, _Copies(copy))
        tries = clipboard.tries
        await asyncio.sleep(0.1)
        assert clipboard.text == "the job's"
        assert clipboard.tries == tries  # it waits for the desktop
        clipboard.desktop = USABLE
        await _until(lambda: clipboard.text is None)
        tries = clipboard.tries
        clipboard.copy("the person's")
        await asyncio.sleep(0.1)
        assert clipboard.tries == tries  # once is enough

    with caplog.at_level(logging.INFO):
        asyncio.run(run())

    assert clipboard.text == "the person's"
    assert "another program" not in caplog.text
    assert "could not empty the clipboard: the Windows session is locked" in caplog.text
    assert "what a headed job left on the clipboard is gone" in caplog.text


def test_what_a_person_copied_after_the_job_is_kept(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clipboard = _Clipboard(monkeypatch)
    clipboard.desktop = LOCKED

    async def run() -> None:
        environment = _HeadedJobs()
        clipboard.copy("the job's")
        await environment.clear_shared_desktop(after_job=True)
        clipboard.copy("the person's")
        clipboard.desktop = USABLE
        await _until(lambda: "copied since" in caplog.text)
        await environment.stop()

    with caplog.at_level(logging.INFO):
        asyncio.run(run())

    assert clipboard.text == "the person's"


@pytest.mark.parametrize("earlier_job", [False, True])
def test_a_job_that_is_refused_costs_no_one_a_copy(
    earlier_job: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Copied, then locked, and the job came before headed was withdrawn."""
    clipboard = _Clipboard(monkeypatch)

    async def run() -> None:
        environment = _HeadedJobs()
        clipboard.desktop = LOCKED
        if earlier_job:  # its text was still there when the person copied
            await environment.clear_shared_desktop(after_job=True)
        clipboard.copy("the person's")
        registry = WorkflowRegistry()
        registry.register("demo_extraction", "1.0.0", _Held())
        result = await ExecutionManager(environment, registry).execute_job(
            _headed_job()
        )
        assert result.error_code == "DISPLAY_UNAVAILABLE"
        clipboard.desktop = USABLE
        await asyncio.sleep(0.1)
        await environment.stop()

    asyncio.run(run())

    assert clipboard.text == "the person's"


def test_no_clearing_is_repeated_while_the_next_headed_job_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its first clearing failed too, so that only its launch ends the repeats."""
    clipboard = _Clipboard(monkeypatch)
    clipboard.held = True

    async def run() -> None:
        environment, held = _HeadedJobs(), _Held()
        await environment.clear_shared_desktop(after_job=True)  # the job before
        job = asyncio.create_task(_run_job(environment, held))
        await held.running.wait()
        clipboard.held = False
        tries = clipboard.tries
        await asyncio.sleep(0.1)
        assert clipboard.tries == tries
        clipboard.copy("this job's")
        clipboard.held = True
        held.release.set()
        await job
        assert clipboard.text == "this job's"
        clipboard.held = False
        await _until(lambda: clipboard.text is None)

    asyncio.run(run())


def test_a_program_that_keeps_the_clipboard_is_not_asked_for_ever(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clipboard = _Clipboard(monkeypatch)
    clipboard.held = True
    monkeypatch.setattr(windows_native, "_CLEAR_RETRIES", 5, raising=False)

    async def run() -> None:
        await _HeadedJobs().clear_shared_desktop(after_job=True)
        await _until(lambda: clipboard.tries == 6)
        await asyncio.sleep(0.1)

    asyncio.run(run())

    assert clipboard.tries == 6
    said = [record.getMessage() for record in caplog.records]
    assert len(said) == 2  # at first, and on giving up
    assert "another program may be holding it" in said[0]
    assert "still holds what a headed job left" in said[1]


@pytest.mark.parametrize("locked", [False, True])
def test_a_worker_that_stops_tries_once_more(
    locked: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clipboard = _Clipboard(monkeypatch)
    clipboard.desktop = LOCKED
    monkeypatch.setattr(windows_native, "_CLEAR_RETRY_SECONDS", 60, raising=False)

    async def run() -> None:
        environment = _HeadedJobs()
        clipboard.copy("the job's")
        await environment.clear_shared_desktop(after_job=True)
        if not locked:
            clipboard.desktop = USABLE
        tries = clipboard.tries
        await environment.stop()
        assert clipboard.tries == tries + 1
        assert len(asyncio.all_tasks()) == 1  # nothing goes on

    asyncio.run(run())

    assert clipboard.text == ("the job's" if locked else None)
    assert ("the worker stops, and the clipboard" in caplog.text) is locked


def test_a_clearing_that_a_stop_cut_short_is_tried_once_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The job gives it 0.1 s then; the browser runtime's stop has its own second."""
    clipboard = _Clipboard(monkeypatch)
    slow = [False]

    async def clear(unless_changed_from: int | None = None) -> bool:
        if slow[0]:
            slow[0] = False
            await asyncio.sleep(30)
        return clipboard._empty(unless_changed_from)

    monkeypatch.setattr(windows_desktop, "clear_clipboard", clear)

    async def run() -> None:
        environment, shutdown = _HeadedJobs(), asyncio.Event()

        def copy() -> None:
            clipboard.copy("the job's")
            slow[0] = True
            asyncio.get_running_loop().call_later(0.1, shutdown.set)

        await _run_job(environment, _Copies(copy), shutdown=shutdown)
        assert clipboard.text == "the job's"
        await environment.stop()

    asyncio.run(run())

    assert clipboard.text is None


# --------------------------------------------------------------------- the command


class _Client:
    """Stands in for WorkerClient."""

    def __init__(self) -> None:
        self.modes: list[list[str]] = []
        self.ran = False
        self.active_jobs_count = 0
        self.until: Callable[[], bool] = lambda: True

    def __call__(self, config: WorkerConfig, **options: Any) -> _Client:
        self.manager = options["execution_manager"]
        return self

    def renew_registration(self, modes: list[str]) -> None:
        self.modes.append(modes)

    def request_shutdown(self) -> None:
        pass

    async def run(self) -> None:
        self.ran = True
        await _until(self.until)


class _Probe(_Environment):
    def __init__(self, failure: BaseException | None = None) -> None:
        super().__init__()
        self.failure = failure
        self.on_headed: Callable[[], None] = lambda: None

    async def launch_browser(
        self,
        browser_name: str = "chromium",
        headless: bool = True,
        extra_args: list[str] | None = None,
        traces_dir: Path | None = None,
    ) -> Any:
        await super().launch_browser(browser_name, headless, extra_args)
        if not headless:
            self.on_headed()
            if self.failure is not None:
                raise self.failure
        return self.browser


def _command(
    monkeypatch: pytest.MonkeyPatch,
    environment: BrowserEnvironment,
    desktop: list[DesktopState],
    *,
    modes: list[str] | None = None,
    client: _Client | None = None,
) -> tuple[int, _Client]:
    config = _config(modes)
    client = client or _Client()

    def load_config(path: Path) -> WorkerConfig:
        return config

    def read() -> DesktopState:
        return desktop[0]

    monkeypatch.setattr(main_module, "load_config", load_config)
    monkeypatch.setattr(main_module, "WorkerClient", client)
    monkeypatch.setattr(main_module, "_on_windows", lambda: True)
    monkeypatch.setattr(main_module, "WindowsNativeEnvironment", lambda: environment)
    monkeypatch.setattr(main_module, "read_desktop", read)
    monkeypatch.setattr(windows_desktop, "read_desktop", read)
    if main_module.hold_headed_session is windows_desktop.hold_headed_session:
        # A real headed worker may be running in this session.
        monkeypatch.setattr(main_module, "hold_headed_session", lambda: lambda: None)
    numbers = [signal.SIGTERM, signal.SIGINT]
    previous = {number: signal.getsignal(number) for number in numbers}
    try:
        code = main_module.main(["--config", "worker.json"])
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    return code, client


@pytest.mark.parametrize(
    ("modes", "launches"), [(BOTH, [True, False]), (["headed"], [False])]
)
def test_headed_is_registered_only_after_a_headed_browser_opened(
    modes: list[str], launches: list[bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    environment = _Probe()
    client = _Client()
    environment.on_headed = lambda: client.modes.append(["opened"])

    code, _ = _command(monkeypatch, environment, [USABLE], modes=modes, client=client)

    assert code == 0 and client.ran
    assert environment.modes == launches
    assert client.modes == [["opened"], modes]
    assert environment.cleared == []  # a check is no job: the clipboard is left alone


def test_a_usable_desktop_with_a_failing_browser_stops_the_worker(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    environment = _Probe(RuntimeError("the browser crashed"))

    code, client = _command(monkeypatch, environment, [USABLE])

    assert code == 1
    assert not client.ran
    assert environment.stopped
    assert "cannot open a headed chromium browser" in caplog.text
    assert "the browser crashed" in caplog.text


@pytest.mark.parametrize("modes", [BOTH, ["headed"]])
def test_a_locked_desktop_does_not_stop_the_worker_from_starting(
    modes: list[str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    ready = tmp_path / "ready"
    monkeypatch.setenv("BROWSERFLEET_READY_FILE", str(ready))
    environment = _Probe()

    code, client = _command(monkeypatch, environment, [LOCKED], modes=modes)

    assert code == 0 and client.ran
    assert client.modes == [[mode for mode in modes if mode != "headed"]]
    assert False not in environment.modes
    assert "starting without headed jobs: the Windows session is locked" in caplog.text
    assert ready.read_text() == str(os.getpid())


def test_a_lock_during_the_startup_check_is_not_a_broken_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desktop = [USABLE]
    environment = _Probe(RuntimeError("the window could not be shown"))
    environment.on_headed = lambda: desktop.__setitem__(0, LOCKED)

    code, client = _command(monkeypatch, environment, desktop)

    assert code == 0 and client.ran
    assert client.modes == [["headless"]]


def test_the_running_command_follows_the_desktop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """That the watch is started beside the client, and ends with it."""
    monkeypatch.setattr(windows_desktop, "_POLL_SECONDS", 0.01)
    desktop = [LOCKED]
    client = _Client()

    def changed() -> bool:
        if len(client.modes) == 1:
            desktop[0] = USABLE
        elif len(client.modes) == 2:
            desktop[0] = LOCKED
        return len(client.modes) == 3

    client.until = changed

    code, _ = _command(monkeypatch, _Probe(), desktop, client=client)

    assert code == 0
    assert client.modes == [["headless"], BOTH, ["headless"]]


def test_a_service_cannot_offer_headed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    environment = _Probe()

    code, client = _command(monkeypatch, environment, [SERVICE_SESSION])

    assert code == 1
    assert not client.ran and environment.modes == []
    assert "a Windows service cannot run headed jobs" in caplog.text


def test_a_service_may_offer_headless(monkeypatch: pytest.MonkeyPatch) -> None:
    environment = _Probe()

    code, client = _command(
        monkeypatch, environment, [SERVICE_SESSION], modes=["headless"]
    )

    assert code == 0 and client.ran
    assert client.modes == []  # registers what its configuration says
    assert environment.supports_headed is False


def test_a_second_headed_worker_in_the_session_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    if sys.platform != "win32":
        pytest.skip("needs Windows")
    name = f"Local\\BrowserFleetTest-{os.getpid()}-second"
    monkeypatch.setattr(windows_desktop, "_SESSION_MUTEX", name)
    hold = windows_desktop.hold_headed_session
    monkeypatch.setattr(main_module, "hold_headed_session", lambda: hold())
    environment = _Probe()
    release = hold()
    try:
        code, client = _command(monkeypatch, environment, [USABLE])
        assert code == 1
        assert not client.ran and environment.modes == []
        assert "another headed worker already runs" in caplog.text
        # One that offers only headless may run beside it.
        code, client = _command(monkeypatch, environment, [USABLE], modes=["headless"])
        assert code == 0 and client.ran
    finally:
        release()
    code, client = _command(monkeypatch, environment, [USABLE])
    assert code == 0 and client.ran
    hold()()  # and the command lets go when it ends


# -------------------------------------------------- the real browser and its desktop


@pytest.fixture
def desktop(windows_chromium: None) -> None:  # noqa: F811
    """A real one. Tests that open a window on it are skipped where there is none."""
    state = read_desktop()
    if state.usable:
        return
    if os.environ.get("CI") == "true":
        pytest.fail(f"CI must run these tests, not skip them: {state.problem}")
    pytest.skip(f"needs a usable desktop: {state.problem}")


@pytest.fixture
def cleared(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Instead of the real clipboard, which belongs to whoever runs the tests."""
    calls: list[str] = []

    async def clear() -> bool:
        calls.append("cleared")
        return True

    monkeypatch.setattr(windows_desktop, "clear_clipboard", clear)
    return calls


def _browsers() -> list[psutil.Process]:
    """The browser processes that this process has started."""
    found: list[psutil.Process] = []
    for child in psutil.Process().children(recursive=True):
        try:
            if "chrome" in child.name().lower():
                found.append(child)
        except psutil.Error:
            pass
    return found


def test_a_headed_launch_never_uses_the_headless_shell(
    desktop: None, cleared: list[str]
) -> None:
    async def run() -> tuple[set[str], str]:
        environment = WindowsNativeEnvironment()
        try:
            await check_headed(environment, ["chromium"])
            assert cleared == []
            browser = await environment.launch_browser(headless=False)
            programs = {process.name().lower() for process in _browsers()}
            page = await (await environment.create_context(browser)).new_page()
            agent = await page.evaluate("navigator.userAgent")
            await environment.close_browser(browser)
            return programs, agent
        finally:
            await environment.stop()

    programs, agent = asyncio.run(run())

    assert programs == {"chrome.exe"}  # the other is chrome-headless-shell.exe
    assert "Headless" not in agent


def test_a_headed_job_runs_on_the_desktop(desktop: None, cleared: list[str]) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Page)
    Thread(target=server.serve_forever, daemon=True).start()
    job = _headed_job(
        "always", url=f"http://127.0.0.1:{server.server_port}/", timeout_seconds=60
    )

    async def run() -> Any:
        environment = WindowsNativeEnvironment()
        try:
            return await ExecutionManager(environment).execute_job(job)
        finally:
            await environment.stop()

    try:
        result = asyncio.run(run())
    finally:
        server.shutdown()
        server.server_close()

    assert result.success, result.error_message
    assert result.result["items"] == ["one"]
    assert (result.screenshot or b"").startswith(b"\x89PNG")
    assert cleared == ["cleared", "cleared"]


@pytest.mark.parametrize("ending", ["lock", "stop"])
def test_a_check_that_is_given_up_leaves_no_browser(
    ending: str, desktop: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The desktop goes, or the worker stops, just as the check's browser starts."""
    started: list[psutil.Process] = []
    offers: list[bool] = []
    monkeypatch.setattr(windows_desktop, "_POLL_SECONDS", 0.02)

    def read() -> DesktopState:
        if ending == "lock" and started:
            return LOCKED
        started.extend(_browsers())
        return LOCKED if ending == "lock" and started else USABLE

    monkeypatch.setattr(windows_desktop, "read_desktop", read)

    async def run() -> float:
        loop = asyncio.get_running_loop()
        watch = HeadedWatch(
            offered=False,
            browsers=["chromium"],
            make_environment=WindowsNativeEnvironment,
            busy=lambda: False,
            offer=offers.append,
        )
        task = asyncio.create_task(watch.run())
        await _until(lambda: bool(started))
        began = loop.time()
        if ending == "stop":
            task.cancel()
            await asyncio.wait({task})
            return loop.time() - began
        await _until(lambda: not _browsers())
        task.cancel()
        await asyncio.wait({task})
        return 0

    took = asyncio.run(run())

    assert offers == []
    assert _left(started) == []
    # Two limits of a second each, and a busy machine.
    assert took < 6


def test_a_headed_launch_without_a_usable_desktop_starts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last look, for a lock between ``job.started`` and the launch."""
    monkeypatch.setattr(windows_desktop, "read_desktop", lambda: LOCKED)

    async def nothing() -> bool:
        return True

    monkeypatch.setattr(windows_desktop, "clear_clipboard", nothing)
    environment = WindowsNativeEnvironment()
    launched: list[Any] = []

    async def start() -> None:
        pass

    async def launch(*args: Any, **options: Any) -> Any:
        launched.append(args)

    monkeypatch.setattr(environment, "start", start)
    monkeypatch.setattr(environment, "_launch", launch)

    result = asyncio.run(ExecutionManager(environment).execute_job(_headed_job()))

    assert result.error_code == "DISPLAY_UNAVAILABLE"
    assert "the Windows session is locked" in (result.error_message or "")
    assert not result.workflow_started
    assert launched == []
