# pyright: reportUnusedImport=false
"""The IDs a run writes in its log lines, and the times of its steps.

Both come from what the dispatch says. An older API says nothing, and ends the
connection over a message it does not know.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from browserfleet_worker.agent import run_steps
from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.client import WorkerClient
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    ArtifactPolicySpec,
    ArtifactUploadSpec,
    JobDispatchPayload,
    MessageEnvelope,
    MessageType,
    decode_message,
    encode_message,
    make_envelope,
)
from browserfleet_worker.workflows.base import WorkflowExecutionError
from browserfleet_worker.workflows.registry import WorkflowRegistry
from pydantic import ValidationError
from test_browser_launch_time import take
from test_cancellation import OUTCOMES, cancel
from test_client import registered
from test_concurrent_jobs import (
    Connections,
    Gated,
    Socket,
    client_for,
    config,
    drive,
    stop,
    until,
)
from test_execution import FakeEnvironment, dispatch_payload_for
from test_worker_logs import (
    Lines,
    lines,  # noqa: F401  (fixture)
)

TRACE = "0123456789abcdef0123456789abcdef"
SECRET = "zqsecret"
SLOW = 0.05


class Slow(FakeEnvironment):
    """Each part of a run takes a while."""

    async def launch_browser(self, *arguments: Any, **options: Any) -> Any:
        await take(SLOW)
        return await super().launch_browser(*arguments, **options)

    async def capture_screenshot(self, page: Any) -> bytes | None:
        await take(SLOW)
        return await super().capture_screenshot(page)

    async def close_browser(self, browser: Any) -> None:
        await take(SLOW)
        await super().close_browser(browser)


class NoBrowser(FakeEnvironment):
    async def launch_browser(self, *arguments: Any, **options: Any) -> Any:
        raise RuntimeError(SECRET)


class NoPicture(FakeEnvironment):
    async def capture_screenshot(self, page: Any) -> bytes | None:
        raise RuntimeError(SECRET)


class Works:
    def __init__(self) -> None:
        self.running = asyncio.Event()

    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        self.running.set()
        await take(SLOW)
        return {"ok": True}


class Fails(Works):
    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        raise WorkflowExecutionError(SECRET)


class Hangs(Works):
    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        self.running.set()
        await asyncio.Event().wait()
        raise AssertionError


def _payload(
    *, traced: bool = True, screenshots: str = "never", upload: bool = False
) -> JobDispatchPayload:
    payload = dispatch_payload_for()
    payload.tenant_id = uuid4()
    payload.attempt_id = uuid4()
    payload.trace_id = TRACE if traced else None
    payload.artifact_policy = ArtifactPolicySpec.model_validate(
        {"screenshots": screenshots}
    )
    if upload:
        payload.screenshot_upload = ArtifactUploadSpec(
            artifact_id=uuid4(), url="http://127.0.0.1:1/upload"
        )
    return payload


def _offer(worker: WorkerConfig, payload: JobDispatchPayload) -> str:
    return encode_message(
        make_envelope(
            message_type=MessageType.JOB_DISPATCH,
            worker_id=worker.worker_id,
            payload=payload,
        )
    )


def _client(
    worker: WorkerConfig,
    connections: Connections,
    workflow: Works,
    environment: FakeEnvironment | None = None,
) -> WorkerClient:
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", workflow)
    client = client_for(worker, connections, Gated())
    client._execution_manager = ExecutionManager(environment or Slow(), registry)  # pyright: ignore[reportPrivateUsage]
    return client


def _messages(
    payload: JobDispatchPayload,
    workflow: Works,
    environment: FakeEnvironment | None = None,
) -> list[MessageEnvelope]:
    """What the worker sends about one run, which is cancelled if it hangs."""
    worker = config()
    offer = _offer(worker, payload)
    socket = Socket(registered(worker.worker_id), offer)
    client = _client(worker, Connections(socket), workflow, environment)

    async def play(running: asyncio.Task[None]) -> None:
        if isinstance(workflow, Hangs):
            await workflow.running.wait()
            socket.incoming.put_nowait(cancel(offer))
        await until(lambda: bool(socket.messages(*OUTCOMES)))
        await stop(client, running)

    drive(client, play)
    return socket.messages()


def _steps(messages: list[MessageEnvelope]) -> list[dict[str, Any]]:
    [message] = [m for m in messages if m.message_type is MessageType.JOB_STEPS]
    return message.payload["steps"]


def _names(steps: list[dict[str, Any]]) -> list[tuple[str, bool]]:
    return [(step["name"], step["ok"]) for step in steps]


def test_the_steps_go_out_just_before_the_outcome() -> None:
    payload = _payload(screenshots="always")

    messages = _messages(payload, Works())

    types = [message.message_type for message in messages]
    at = types.index(MessageType.JOB_STEPS)
    assert types[at + 1] is MessageType.JOB_COMPLETED
    assert types.count(MessageType.JOB_STEPS) == 1
    sent, outcome = messages[at].payload, messages[at + 1].payload
    for name in ("job_id", "dispatch_id", "lease_id", "execution_id"):
        assert sent[name] == outcome[name]
    steps = sent["steps"]
    assert _names(steps) == [
        ("browser_launch", True),
        ("workflow", True),
        ("screenshot", True),
        ("browser_close", True),
    ]
    ended = 0
    for step in steps:
        # One after the other, each as long as the fake makes it.
        assert ended <= step["start_ms"] + 1
        assert SLOW * 1000 <= step["duration_ms"] < 3000
        ended = step["start_ms"] + step["duration_ms"]


@pytest.mark.parametrize(
    ("workflow", "environment", "expected"),
    [
        (Fails, None, [("browser_launch", True), ("workflow", False)]),
        (Hangs, None, [("browser_launch", True), ("workflow", False)]),
        (Works, NoBrowser, [("browser_launch", False)]),
    ],
    ids=["workflow-fails", "cancelled", "no-browser"],
)
def test_a_run_that_did_not_work_says_where(
    workflow: Callable[[], Works],
    environment: Callable[[], FakeEnvironment] | None,
    expected: list[tuple[str, bool]],
) -> None:
    messages = _messages(_payload(), workflow(), environment and environment())

    steps = _names(_steps(messages))
    assert [step for step in steps if step[0] != "browser_close"] == expected
    assert ("browser_close", True) in steps or environment is NoBrowser
    told = [m for m in messages if m.message_type is MessageType.JOB_STEPS]
    assert SECRET not in str(told)


def test_a_screenshot_that_failed_and_its_upload_are_steps() -> None:
    steps = _steps(_messages(_payload(screenshots="always"), Works(), NoPicture()))
    assert ("screenshot", False) in _names(steps)

    # Nothing listens at the address.
    steps = _steps(_messages(_payload(screenshots="always", upload=True), Works()))
    assert _names(steps)[-2:] == [("browser_close", True), ("upload", False)]


@pytest.mark.parametrize("workflow", [Works, Fails, Hangs])
def test_nothing_is_sent_unless_asked(workflow: Callable[[], Works]) -> None:
    """An older API, or a job that is not traced."""
    messages = _messages(_payload(traced=False), workflow())

    types = [message.message_type for message in messages]
    assert MessageType.JOB_STEPS not in types
    assert len([one for one in types if one in OUTCOMES]) == 1


def test_steps_do_not_cross_runs() -> None:
    worker = config(max_concurrency=2)
    offers = [_payload(), _payload(traced=False), _payload()]
    socket = Socket(
        registered(worker.worker_id), *(_offer(worker, one) for one in offers[:2])
    )
    client = _client(worker, Connections(socket), Works())

    async def play(running: asyncio.Task[None]) -> None:
        await until(lambda: len(socket.messages(*OUTCOMES)) == 2)
        socket.incoming.put_nowait(_offer(worker, offers[2]))
        await until(lambda: len(socket.messages(*OUTCOMES)) == 3)
        await stop(client, running)

    drive(client, play)
    sent = {m.payload["job_id"]: m for m in socket.messages(MessageType.JOB_STEPS)}
    assert set(sent) == {str(offers[0].job_id), str(offers[2].job_id)}
    for message in sent.values():
        assert len(message.payload["steps"]) == 3


class OldApi(Socket):
    """It ends the connection over ``job.steps`` or an outcome with the launch time.

    It has not read what follows. The API's half is in
    ``apps/api/tests/test_phase9_trace_flow.py``.
    """

    async def send(self, data: str) -> None:
        await super().send(data)
        message = decode_message(data)
        if (
            message.message_type is MessageType.JOB_STEPS
            or "browser_launch_ms" in message.payload
        ):
            self.drop()


def test_an_older_api_holds_up_all_later_reports() -> None:
    """Rolled back before the workers, which is the wrong order (ADR-0015)."""
    worker = config()
    refused, later = _payload(traced=False), _payload(traced=False)
    later.attempt_id = None  # so its outcome has nothing an older API refuses
    first = Socket(registered(worker.worker_id), _offer(worker, refused))
    first.unanswered = {MessageType.JOB_COMPLETED}
    old = [OldApi(registered(worker.worker_id)) for _ in range(2)]
    new = Socket(registered(worker.worker_id))
    client = _client(worker, Connections(first, *old, new), Works())

    async def play(running: asyncio.Task[None]) -> None:
        await until(lambda: len(first.messages(*OUTCOMES)) == 1)
        first.incoming.put_nowait(_offer(worker, later))
        await until(lambda: len(first.messages(*OUTCOMES)) == 2)
        first.drop()
        await until(lambda: len(new.messages(*OUTCOMES)) == 2)
        await stop(client, running)

    drive(client, play)
    held = first.messages(*OUTCOMES)
    assert "browser_launch_ms" in held[0].payload
    assert "browser_launch_ms" not in held[1].payload
    for api in old:
        assert api.messages(*OUTCOMES) == held[:1]  # the same message each time
    assert new.messages(*OUTCOMES) == held


def test_lost_steps_do_not_affect_the_outcome() -> None:
    """If the next API knows the launch time: ``OldApi`` would refuse this outcome."""
    worker = config()
    payload = _payload()
    first = OldApi(registered(worker.worker_id), _offer(worker, payload))
    second = Socket(registered(worker.worker_id))
    client = _client(worker, Connections(first, second), Works())

    async def play(running: asyncio.Task[None]) -> None:
        await until(lambda: bool(second.messages(*OUTCOMES)))
        await stop(client, running)

    drive(client, play)
    assert len(first.messages(MessageType.JOB_STEPS)) == 1
    assert not first.messages(*OUTCOMES)
    outcome = second.messages(*OUTCOMES)[0]
    assert outcome.message_type is MessageType.JOB_COMPLETED
    assert outcome.payload["job_id"] == str(payload.job_id)
    assert "browser_launch_ms" in outcome.payload
    assert not second.messages(MessageType.JOB_STEPS)  # sent once


def test_the_report_is_kept_before_the_steps_are_sent() -> None:
    """Else a stop or a crash of the connection at that moment could lose it."""
    worker = config()
    kept: list[int] = []

    class Watched(Socket):
        async def send(self, data: str) -> None:
            if decode_message(data).message_type is MessageType.JOB_STEPS:
                kept.append(len(client._unsent))  # pyright: ignore[reportPrivateUsage]
            await super().send(data)

    socket = Watched(registered(worker.worker_id), _offer(worker, _payload()))
    client = _client(worker, Connections(socket), Works())

    async def play(running: asyncio.Task[None]) -> None:
        await until(lambda: bool(socket.messages(*OUTCOMES)))
        await stop(client, running)

    drive(client, play)
    assert kept == [1]


def test_a_message_never_has_more_steps_than_the_api_takes() -> None:
    async def many() -> int:
        run_steps.start_steps()
        for _ in range(30):
            run_steps.begin_step("workflow").done()
        return len(run_steps.finished_steps())

    assert asyncio.run(many()) == 20


# ------------------------------------------------------------------- the log lines


def _of_the_run(log: Lines, payload: JobDispatchPayload) -> list[dict[str, Any]]:
    found = log.matching(job_id=str(payload.job_id))
    assert {"run.started", "run.finished"} <= {line.get("event") for line in found}
    return found


def test_worker_log_lines_have_the_trace_id(lines: Lines) -> None:  # noqa: F811
    traced, not_traced = _payload(), _payload(traced=False)
    _messages(traced, Works())
    _messages(not_traced, Works())

    assert {line["trace_id"] for line in _of_the_run(lines, traced)} == {TRACE}
    assert not [x for x in _of_the_run(lines, not_traced) if "trace_id" in x]


def test_worker_log_lines_have_tenant_and_attempt(lines: Lines) -> None:  # noqa: F811
    first, second = _payload(), _payload(traced=False)
    old = dispatch_payload_for()
    for payload in (first, second, old):
        _messages(payload, Works())

    for payload in (first, second):
        ids = {(x["tenant_id"], x["attempt_id"]) for x in _of_the_run(lines, payload)}
        assert ids == {(str(payload.tenant_id), str(payload.attempt_id))}
    for line in _of_the_run(lines, old):
        assert not {"tenant_id", "attempt_id", "trace_id"} & set(line)


def test_a_repeated_dispatch_is_logged_with_its_ids(lines: Lines) -> None:  # noqa: F811
    payload = _payload()
    worker = config()
    offer = _offer(worker, payload)
    socket = Socket(registered(worker.worker_id), offer, offer)
    client = _client(worker, Connections(socket), Works())

    async def play(running: asyncio.Task[None]) -> None:
        await until(lambda: bool(socket.messages(*OUTCOMES)))
        await stop(client, running)

    drive(client, play)
    [line] = [x for x in lines.all() if "a repeated dispatch" in x["message"]]
    assert UUID(line["tenant_id"]) == payload.tenant_id
    assert line["trace_id"] == TRACE


@pytest.mark.parametrize("trace_id", ["", "x" * 65, 5])
def test_a_trace_id_has_a_limit(trace_id: object) -> None:
    with pytest.raises(ValidationError):
        JobDispatchPayload.model_validate(
            {**dispatch_payload_for().model_dump(), "trace_id": trace_id}
        )
