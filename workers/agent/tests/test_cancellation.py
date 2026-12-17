# pyright: reportPrivateUsage=false
"""The server's ``job.cancel`` stops one job, at whatever point it has reached."""

from __future__ import annotations

import asyncio
import itertools
import logging
from typing import Any
from uuid import uuid4

import pytest
from browserfleet_worker import client as client_module
from browserfleet_worker.agent import execution_manager as manager_module
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import WorkerClient
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    ArtifactUploadSpec,
    JobCancelPayload,
    JobLeaseRenewPayload,
    MessageEnvelope,
    MessageType,
    decode_message,
    encode_message,
    make_envelope,
    parse_payload,
)
from browserfleet_worker.workflows.base import WorkflowExecutionError
from browserfleet_worker.workflows.registry import WorkflowRegistry
from server_replies import grant
from test_client import registered
from test_concurrent_jobs import (
    Connections,
    Gated,
    Immediate,
    Socket,
    client_for,
    config,
    control,
    dispatch,
    drive,
    stop,
    until,
)
from test_execution import FakeEnvironment, dispatch_payload_for

OUTCOMES = (
    MessageType.JOB_COMPLETED,
    MessageType.JOB_FAILED,
    MessageType.JOB_CANCELLED,
    MessageType.JOB_REJECTED,
)


def cancel(sent_dispatch: str, **changes: Any) -> str:
    """The ``job.cancel`` for a dispatch."""
    envelope = decode_message(sent_dispatch)
    ids = {key: envelope.payload[key] for key in ("job_id", "dispatch_id", "lease_id")}
    return encode_message(
        make_envelope(
            message_type=MessageType.JOB_CANCEL,
            worker_id=envelope.worker_id,
            payload={**ids, "reason": "cancel_requested", **changes},
        )
    )


async def reported(client: WorkerClient, socket: Socket) -> MessageEnvelope:
    """The job's one outcome, once the server has acknowledged it."""
    await until(
        lambda: (
            bool(socket.messages(*OUTCOMES))
            and client.active_jobs_count == 0
            and client.unconfirmed_reports_count == 0
        )
    )
    [outcome] = socket.messages(*OUTCOMES)
    return outcome


class Steps(FakeEnvironment):
    """Holds one step of the job until released, and records what was closed."""

    def __init__(self, held: str) -> None:
        super().__init__()
        self.held = held
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.starts = 0
        self.starting: asyncio.Future[None] | None = None
        self.ready = False
        self.closed: list[str] = []

    async def _step(self, name: str) -> None:
        if name == self.held:
            self.reached.set()
            await self.release.wait()

    async def start(self) -> None:
        if self.starting is None:
            self.starting = asyncio.ensure_future(self._start())
        await asyncio.shield(self.starting)

    async def _start(self) -> None:
        self.starts += 1
        await self._step("start")
        self.ready = True

    async def launch_browser(self, *args: Any, **kwargs: Any) -> Any:
        assert self.ready
        await self._step("launch")
        return await super().launch_browser()

    async def create_context(self, browser: Any, options: Any = None) -> Any:
        await self._step("context")
        return await super().create_context(browser, options)

    async def capture_screenshot(self, page: Any) -> bytes | None:
        await self._step("screenshot")
        return b"png"

    async def close_browser(self, browser: Any) -> None:
        await self._step("close")
        self.closed.append("browser")


def client_with(
    worker: WorkerConfig, socket: Socket, workflow: Any, environment: FakeEnvironment
) -> WorkerClient:
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", workflow)
    client = client_for(worker, Connections(socket), Gated())
    client._execution_manager = ExecutionManager(environment, registry)
    return client


def test_cancel_stops_its_own_job_only() -> None:
    worker = config()
    first, second = dispatch(worker), dispatch(worker)
    socket = Socket(registered(worker.worker_id), first, second)
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 2)
        socket.incoming.put_nowait(cancel(first))
        await until(lambda: MessageType.JOB_CANCELLED in socket.types())
        await until(lambda: client.active_jobs_count == 1)
        assert workflow.cancelled == 1
        workflow.release.set()
        await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    drive(client, steps)

    [stopped] = socket.messages(MessageType.JOB_CANCELLED)
    wanted = decode_message(first).payload
    [started] = [
        m
        for m in socket.messages(MessageType.JOB_STARTED)
        if m.payload["job_id"] == wanted["job_id"]
    ]
    assert set(stopped.payload) == {
        "job_id",
        "dispatch_id",
        "lease_id",
        "execution_id",
        "finished_at",
        "workflow_started",
    }
    for key in ("job_id", "dispatch_id", "lease_id"):
        assert stopped.payload[key] == wanted[key]
    assert stopped.payload["execution_id"] == started.payload["execution_id"]
    assert stopped.payload["workflow_started"] is True
    [completed] = socket.messages(MessageType.JOB_COMPLETED)
    assert completed.payload["job_id"] == decode_message(second).payload["job_id"]
    assert socket.messages(MessageType.JOB_FAILED, MessageType.JOB_REJECTED) == []


def test_cancel_while_waiting_for_the_grant_hands_the_job_back() -> None:
    worker = config()
    sent = dispatch(worker)
    socket = Socket(registered(worker.worker_id), sent)
    socket.unanswered = {MessageType.JOB_ACCEPTED}
    workflow = Immediate()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_ACCEPTED in socket.types())
        accepted = socket.sent[-1]
        socket.incoming.put_nowait(cancel(sent))  # long before the wait would end
        outcome = await reported(client, socket)
        assert outcome.message_type is MessageType.JOB_REJECTED
        # The server had granted it: the answer was on its way, and starts nothing.
        socket.incoming.put_nowait(grant(accepted))
        socket.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        await stop(client, running)

    drive(client, steps)

    assert workflow.started == 0
    assert socket.messages(MessageType.JOB_STARTED) == []


def test_cancel_that_arrives_with_the_grant_never_starts_the_job() -> None:
    worker = config()
    sent = dispatch(worker)
    socket = Socket(registered(worker.worker_id), sent)
    socket.unanswered = {MessageType.JOB_ACCEPTED}
    environment = Steps("launch")
    client = client_with(worker, socket, Immediate(), environment)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: MessageType.JOB_ACCEPTED in socket.types())
        answer = parse_payload(decode_message(grant(socket.sent[-1])))
        assert isinstance(answer, JobLeaseRenewPayload)
        [waiting], [event] = client._grants.values(), client._cancels.values()
        # Both before the job's task runs again.
        waiting.set_result(answer)
        event.set()
        outcome = await reported(client, socket)
        # Granted, so the server is told that the run it granted was stopped.
        assert outcome.message_type is MessageType.JOB_CANCELLED
        assert outcome.payload["workflow_started"] is False
        await stop(client, running)

    drive(client, steps)

    assert environment.starts == 0  # nothing was started for it


@pytest.mark.parametrize("step", ["launch", "context"])
def test_cancel_before_the_workflow_says_it_never_began(step: str) -> None:
    worker = config()
    sent = dispatch(worker)
    socket = Socket(registered(worker.worker_id), sent)
    environment = Steps(step)
    workflow = Immediate()
    client = client_with(worker, socket, workflow, environment)

    async def steps(running: asyncio.Task[None]) -> None:
        await environment.reached.wait()
        socket.incoming.put_nowait(cancel(sent))
        if step == "launch":  # the driver finishes it, so there is a browser to close
            await asyncio.sleep(0.05)
            environment.release.set()
        outcome = await reported(client, socket)
        assert outcome.message_type is MessageType.JOB_CANCELLED
        assert outcome.payload["workflow_started"] is False
        await stop(client, running)

    drive(client, steps)

    assert workflow.started == 0
    assert environment.closed == ["browser"]


def test_cancel_while_the_driver_starts_leaves_it_for_the_next_job() -> None:
    """Given up half way, the driver process would be left behind by this worker."""
    worker = config()
    sent = dispatch(worker)
    socket = Socket(registered(worker.worker_id), sent)
    environment = Steps("start")
    workflow = Immediate()
    client = client_with(worker, socket, workflow, environment)

    async def steps(running: asyncio.Task[None]) -> None:
        await environment.reached.wait()
        socket.incoming.put_nowait(cancel(sent))
        assert (
            await reported(client, socket)
        ).message_type is MessageType.JOB_CANCELLED
        environment.release.set()
        await until(lambda: environment.ready)
        socket.incoming.put_nowait(dispatch(worker))
        await until(lambda: MessageType.JOB_COMPLETED in socket.types())
        await stop(client, running)

    drive(client, steps)

    assert environment.starts == 1


class Fails:
    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        raise WorkflowExecutionError("no such button")


@pytest.mark.parametrize("step", ["screenshot", "close", "upload"])
@pytest.mark.parametrize("fails", [False, True], ids=["succeeded", "failed"])
def test_a_job_that_already_ended_keeps_its_outcome_and_screenshot(
    monkeypatch: pytest.MonkeyPatch, step: str, fails: bool
) -> None:
    worker = config()
    payload = dispatch_payload_for()
    payload.artifact_policy.screenshots = "always"
    upload = ArtifactUploadSpec(artifact_id=uuid4(), url="http://storage.test/x")
    payload.screenshot_upload = upload
    sent = encode_message(
        make_envelope(
            message_type=MessageType.JOB_DISPATCH,
            worker_id=worker.worker_id,
            payload=payload,
        )
    )
    socket = Socket(registered(worker.worker_id), sent)
    environment = Steps(step)

    def put(url: str, data: bytes) -> asyncio.Future[None]:
        return asyncio.ensure_future(environment._step("upload"))

    monkeypatch.setattr(client_module, "_put_in_background", put)
    client = client_with(worker, socket, Fails() if fails else Immediate(), environment)

    async def steps(running: asyncio.Task[None]) -> None:
        await environment.reached.wait()
        socket.incoming.put_nowait(cancel(sent))
        socket.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        assert socket.messages(*OUTCOMES) == []
        environment.release.set()
        outcome = await reported(client, socket)
        if fails:
            assert outcome.message_type is MessageType.JOB_FAILED
            assert outcome.payload["error_code"] == "WORKFLOW_ERROR"
        else:
            assert outcome.message_type is MessageType.JOB_COMPLETED
            assert outcome.payload["result"] == {"ok": True}
        assert outcome.payload["artifact_ids"] == [str(upload.artifact_id)]
        await stop(client, running)

    drive(client, steps)

    assert environment.closed == ["browser"]


def test_a_slow_browser_close_is_not_given_up_after_a_cancel() -> None:
    """The worker goes on running, so an abandoned browser would stay open."""
    worker = config()
    sent = dispatch(worker)
    socket = Socket(registered(worker.worker_id), sent)
    environment = Steps("close")
    client = client_with(worker, socket, Gated(), environment)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: len(socket.messages(MessageType.JOB_PROGRESS)) == 2)
        socket.incoming.put_nowait(cancel(sent))
        await environment.reached.wait()
        await asyncio.sleep(1.2)  # longer than a shutdown would wait
        assert environment.closed == []
        environment.release.set()
        assert (
            await reported(client, socket)
        ).message_type is MessageType.JOB_CANCELLED
        await stop(client, running)

    drive(client, steps)

    assert environment.closed == ["browser"]


def test_repeated_cancel_is_ignored() -> None:
    worker = config()
    sent = dispatch(worker)
    socket = Socket(registered(worker.worker_id), sent)
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        for _ in range(3):
            socket.incoming.put_nowait(cancel(sent))
        outcome = await reported(client, socket)
        assert outcome.message_type is MessageType.JOB_CANCELLED
        socket.incoming.put_nowait(cancel(sent))  # after it has ended
        socket.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        await stop(client, running)

    drive(client, steps)

    assert len(socket.messages(*OUTCOMES)) == 1


@pytest.mark.parametrize("change", ["job_id", "dispatch_id", "lease_id"])
def test_a_cancel_for_another_run_is_ignored(change: str) -> None:
    worker = config()
    sent = dispatch(worker)
    socket = Socket(registered(worker.worker_id), sent)
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        socket.incoming.put_nowait(cancel(sent, **{change: str(uuid4())}))
        socket.incoming.put_nowait(control(worker, MessageType.SERVER_PING))
        await until(lambda: MessageType.WORKER_HEARTBEAT in socket.types())
        workflow.release.set()
        assert (
            await reported(client, socket)
        ).message_type is MessageType.JOB_COMPLETED
        await stop(client, running)

    drive(client, steps)

    assert workflow.cancelled == 0


@pytest.mark.parametrize("order", ["cancel first", "together", "shutdown first"])
def test_shutdown_during_cancel(order: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    worker = config()
    sent = dispatch(worker)
    socket = Socket(registered(worker.worker_id), sent)
    workflow = Gated()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        [event] = client._cancels.values()
        if order == "shutdown first":
            client.request_shutdown()
            socket.incoming.put_nowait(cancel(sent))  # no longer read
        else:
            event.set()
            if order == "cancel first":
                await until(lambda: workflow.cancelled == 1)
            client.request_shutdown()
        await running

    drive(client, steps)

    [outcome] = socket.messages(*OUTCOMES)
    if order == "shutdown first":
        assert outcome.payload["error_code"] == "WORKER_SHUTDOWN"
    else:
        assert outcome.message_type is MessageType.JOB_CANCELLED
    assert client.unconfirmed_reports_count <= 1  # the answer may be unread
    assert caplog.records == []  # such as an error nobody retrieved


class Unwinds(Gated):
    """Takes its time to stop, as a workflow that cleans up after itself does."""

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return await super().run(page, input_payload)
        finally:
            await self.release.wait()


def test_shutdown_while_a_cancelled_workflow_unwinds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    worker = config()
    sent = dispatch(worker)
    socket = Socket(registered(worker.worker_id), sent)
    workflow = Unwinds()
    client = client_for(worker, Connections(socket), workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        socket.incoming.put_nowait(cancel(sent))
        await until(lambda: workflow.cancelled == 1)
        client.request_shutdown()
        await asyncio.sleep(0.05)
        workflow.release.set()
        await running

    drive(client, steps)

    [outcome] = socket.messages(*OUTCOMES)
    assert outcome.message_type is MessageType.JOB_CANCELLED
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


class LateLaunch(Steps):
    """As the Playwright driver: giving up the call does not undo the launch."""

    def __init__(self, fails: bool = False) -> None:
        super().__init__("launch")
        self.ready = True
        self.fails = fails
        self.launched = False

    async def launch_browser(self, *args: Any, **kwargs: Any) -> Any:
        return await asyncio.shield(asyncio.ensure_future(self._drive()))

    async def _drive(self) -> Any:
        await self._step("launch")
        if self.fails:
            raise RuntimeError("the browser did not start")
        self.launched = True
        return self.browser


INTERRUPTED = {
    "cancel": "JOB_CANCELLED",
    "shutdown": "WORKER_SHUTDOWN",
    "deadline": "JOB_TIMEOUT",
}


def manager_with(environment: FakeEnvironment, workflow: Any) -> ExecutionManager:
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", workflow)
    return ExecutionManager(environment, registry)


@pytest.mark.parametrize("late", ["soon", "after the job is reported", "fails"])
@pytest.mark.parametrize("interruption", INTERRUPTED)
def test_a_browser_that_comes_after_the_interruption_is_closed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    interruption: str,
    late: str,
) -> None:
    monkeypatch.setattr(manager_module, "_LATE_LAUNCH_SECONDS", 0.2, raising=False)
    monkeypatch.setattr(manager_module, "_CLOSE_GRACE_SECONDS", 0.2)
    environment = LateLaunch(fails=late == "fails")
    soon = late != "after the job is reported"

    async def main() -> None:
        events = {"cancel": asyncio.Event(), "shutdown": asyncio.Event()}
        dispatched = dispatch_payload_for(
            timeout_seconds=1 if interruption == "deadline" else 60
        )
        job = asyncio.create_task(
            manager_with(environment, Immediate()).execute_job(
                dispatched, shutdown=events["shutdown"], cancel=events["cancel"]
            )
        )
        await environment.reached.wait()
        if interruption == "deadline":
            await asyncio.sleep(1.05)
        else:
            events[interruption].set()
            await asyncio.sleep(0.05)
        if soon:
            environment.release.set()
        async with asyncio.timeout(1):
            result = await job
        assert result.error_code == INTERRUPTED[interruption]
        assert result.workflow_started is False
        if late == "soon":
            assert environment.closed == ["browser"]  # before the slot is free
        environment.release.set()
        await asyncio.sleep(0.05)

    asyncio.run(main())

    assert environment.launched is (late != "fails")
    assert environment.closed == (["browser"] if environment.launched else [])
    assert [r for r in caplog.records if r.name == "asyncio"] == []


class SlowToStop:
    """Goes on cleaning up until released, however often it is interrupted."""

    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        while not self.release.is_set():
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                continue
        raise asyncio.CancelledError


@pytest.mark.parametrize(
    "order", list(itertools.permutations(INTERRUPTED)), ids="-".join
)
def test_the_interruption_that_came_first_is_reported(order: tuple[str, ...]) -> None:
    async def main() -> None:
        workflow = SlowToStop()
        events = {"cancel": asyncio.Event(), "shutdown": asyncio.Event()}
        dispatched = dispatch_payload_for(timeout_seconds=1)
        job = asyncio.create_task(
            manager_with(FakeEnvironment(), workflow).execute_job(
                dispatched, shutdown=events["shutdown"], cancel=events["cancel"]
            )
        )
        await asyncio.sleep(0.1)
        for which in order:
            if which == "deadline":
                await asyncio.sleep(1.1)
            else:
                events[which].set()
                await asyncio.sleep(0.05)
        workflow.release.set()
        result = await job
        assert result.error_code == INTERRUPTED[order[0]]
        assert result.cancelled is (order[0] == "cancel")

    asyncio.run(main())


class NeverCloses(Steps):
    """The first browser hangs in one step of its closing; a kill may not help."""

    def __init__(self, step: str, kill: str = "works") -> None:
        super().__init__("")
        self.step = step
        self.kill = kill
        self.hung: Any = None
        self.killed: list[Any] = []

    async def launch_browser(self, *args: Any, **kwargs: Any) -> Any:
        browser = type(self.browser)(type(self.context)(self.page))
        self.hung = self.hung or browser
        return browser

    async def create_context(self, browser: Any, options: Any = None) -> Any:
        return browser.context

    async def close_context(self, context: Any) -> None:
        if self.step == "context" and context is self.hung.context:
            await asyncio.Event().wait()

    async def close_browser(self, browser: Any) -> None:
        if self.step == "browser" and browser is self.hung:
            await asyncio.Event().wait()
        self.closed.append("browser")

    async def kill_browser(self, browser: Any) -> None:
        self.killed.append(browser)
        if self.kill == "fails":
            raise ProcessLookupError("no such process")
        if self.kill == "hangs":
            await asyncio.Event().wait()


@pytest.mark.parametrize(
    ("step", "ended_by", "kill"),
    [
        ("context", "cancel", "works"),
        ("context", "deadline", "works"),
        ("context", "success", "works"),
        ("browser", "cancel", "works"),
        ("context", "cancel", "fails"),
        ("context", "cancel", "hangs"),
    ],
)
def test_a_browser_that_never_closes_is_killed_and_the_job_reported(
    monkeypatch: pytest.MonkeyPatch, step: str, ended_by: str, kill: str
) -> None:
    monkeypatch.setattr(manager_module, "_CLOSE_SECONDS", 0.3, raising=False)
    monkeypatch.setattr(manager_module, "_KILL_SECONDS", 0.3, raising=False)
    worker = config()
    payload = dispatch_payload_for(timeout_seconds=1 if ended_by == "deadline" else 60)
    payload.artifact_policy.screenshots = "never"
    first = encode_message(
        make_envelope(
            message_type=MessageType.JOB_DISPATCH,
            worker_id=worker.worker_id,
            payload=payload,
        )
    )
    socket = Socket(registered(worker.worker_id), first)
    environment = NeverCloses(step, kill)
    workflow = Immediate() if ended_by == "success" else Gated()
    client = client_with(worker, socket, workflow, environment)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        workflow.release.clear()
        socket.incoming.put_nowait(dispatch(worker))
        await until(lambda: workflow.started == 2)
        if ended_by == "cancel":
            socket.incoming.put_nowait(cancel(first))
        await until(lambda: client.active_jobs_count == 1)  # its slot is free again
        [outcome] = socket.messages(*OUTCOMES)
        assert outcome.payload["job_id"] == decode_message(first).payload["job_id"]
        assert (outcome.message_type, outcome.payload.get("error_code")) == {
            "cancel": (MessageType.JOB_CANCELLED, None),
            "deadline": (MessageType.JOB_FAILED, "JOB_TIMEOUT"),
            "success": (MessageType.JOB_COMPLETED, None),
        }[ended_by]
        assert environment.killed == [environment.hung]
        # The other job never noticed, and its browser closes as usual.
        workflow.release.set()
        await until(lambda: client.active_jobs_count == 0)
        assert MessageType.JOB_COMPLETED in socket.types()
        assert environment.closed == ["browser"]
        assert environment.killed == [environment.hung]
        await stop(client, running)

    drive(client, steps)


def test_a_stop_report_is_sent_again_until_it_is_acknowledged() -> None:
    worker = config()
    sent = dispatch(worker)
    first = Socket(registered(worker.worker_id), sent)
    first.unanswered = {MessageType.JOB_CANCELLED}
    second = Socket(registered(worker.worker_id))
    connections = Connections(first)
    workflow = Gated()
    client = client_for(worker, connections, workflow)

    async def steps(running: asyncio.Task[None]) -> None:
        await until(lambda: workflow.started == 1)
        first.incoming.put_nowait(cancel(sent))
        await until(lambda: MessageType.JOB_CANCELLED in first.types())
        first.drop()
        await until(lambda: connections.attempts == 2)
        connections.offer(second)
        await until(lambda: MessageType.JOB_CANCELLED in second.types())
        await until(lambda: client.unconfirmed_reports_count == 0)
        await stop(client, running)

    drive(client, steps)

    [sent_first] = first.messages(MessageType.JOB_CANCELLED)
    [again] = second.messages(MessageType.JOB_CANCELLED)
    assert (again.message_id, again.payload) == (
        sent_first.message_id,
        sent_first.payload,
    )


def test_cancel_is_a_server_message_with_exactly_these_fields() -> None:
    envelope = decode_message(cancel(dispatch(config())))
    payload = parse_payload(envelope)
    assert isinstance(payload, JobCancelPayload)
    assert set(JobCancelPayload.model_fields) == {
        "job_id",
        "dispatch_id",
        "lease_id",
        "reason",
    }


@pytest.mark.parametrize(
    ("launch_fails", "began"), [(True, False), (False, True)], ids=["before", "after"]
)
def test_failed_report_says_whether_the_workflow_began(
    launch_fails: bool, began: bool
) -> None:
    """What a failed run did is unknown only if its workflow had begun."""

    class Failing(Immediate):
        async def run(self, page: Any, input_payload: Any) -> Any:
            raise WorkflowExecutionError("the page changed")

    class NoBrowser(FakeEnvironment):
        async def launch_browser(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("no browser")

    worker = config()
    socket = Socket(registered(worker.worker_id), dispatch(worker))
    environment = NoBrowser() if launch_fails else FakeEnvironment()
    client = client_with(worker, socket, Failing(), environment)

    async def steps(running: asyncio.Task[None]) -> None:
        outcome = await reported(client, socket)
        assert outcome.message_type is MessageType.JOB_FAILED
        assert outcome.payload["workflow_started"] is began
        await stop(client, running)

    drive(client, steps)
