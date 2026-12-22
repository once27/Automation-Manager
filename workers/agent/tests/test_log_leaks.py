"""Job input and the worker credential stay out of logs and error messages."""

from __future__ import annotations

import asyncio
import json
import logging
import traceback
from typing import Any
from uuid import uuid4

import pytest
from browserfleet_worker.agent.execution_manager import (
    ExecutionManager,
    ExecutionResult,
)
from browserfleet_worker.client import (
    ConnectionRejectedError,
    WorkerClient,
    connect_websocket,
)
from browserfleet_worker.config import WorkerConfig
from browserfleet_worker.protocol import (
    MessageType,
    ProtocolError,
    decode_message,
    make_envelope,
    parse_payload,
)
from browserfleet_worker.workflows.base import WorkflowExecutionError
from browserfleet_worker.workflows.demo import DemoExtractionWorkflow
from browserfleet_worker.workflows.registry import WorkflowRegistry
from browserfleet_worker.workflows.side_effect import SideEffectDemoWorkflow
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from test_config import config_payload
from test_execution import FakeEnvironment, FakePage, dispatch_payload_for
from websockets.asyncio.server import ServerConnection, serve

_SECRET = "SECRET-MARKER"
_WORKFLOWS = [DemoExtractionWorkflow, SideEffectDemoWorkflow]


def _run(workflow: Any, page: FakePage | None = None, **input_: Any) -> ExecutionResult:
    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", workflow)
    manager = ExecutionManager(FakeEnvironment(page=page), registry)
    dispatch = dispatch_payload_for()
    dispatch.input.update(input_)
    return asyncio.run(manager.execute_job(dispatch))


def test_a_direct_caller_at_debug_does_not_log_the_credential(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without ``main``, which caps the ``websockets`` loggers for the command line."""
    # The test's own server logs the headers it receives. Set first: each call
    # also sets the level of caplog's handler, and the last one counts.
    caplog.set_level(logging.INFO, logger="websockets.server")
    # ``main``, run in-process by other tests, leaves a level on this logger.
    caplog.set_level(logging.DEBUG, logger="websockets")
    caplog.set_level(logging.DEBUG)
    received: list[str] = []

    async def handler(connection: ServerConnection) -> None:
        assert connection.request is not None
        received.append(connection.request.headers["Authorization"])
        await connection.wait_closed()

    async def run(config: WorkerConfig) -> None:
        async with serve(handler, "127.0.0.1", 0) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            transport = await connect_websocket(
                config.model_copy(update={"endpoint": f"ws://127.0.0.1:{port}"})
            )
            await transport.close()

    config = WorkerConfig.model_validate(config_payload())
    asyncio.run(run(config))

    credential = config.credential.get_secret_value()
    assert received == [f"Worker {credential}"]
    assert credential not in caplog.text


@pytest.mark.parametrize("workflow", _WORKFLOWS)
@pytest.mark.parametrize(
    "url",
    [f"http://user:{_SECRET}@ho\u2100st/", f"http://[{_SECRET}]/"],
    ids=["nfkc", "brackets"],
)
def test_a_url_that_cannot_be_parsed_is_not_quoted(
    workflow: type, url: str, caplog: pytest.LogCaptureFixture
) -> None:
    result = _run(workflow(), url=url)

    assert result.error_code == "WORKFLOW_ERROR"
    assert _SECRET not in (result.error_message or "")
    assert _SECRET not in caplog.text


@pytest.mark.parametrize("workflow", _WORKFLOWS)
@pytest.mark.parametrize(
    ("error", "kept"),
    [
        (
            PlaywrightError(
                f"Page.goto: net::ERR_CONNECTION_REFUSED at http://u:{_SECRET}@h/\n"
                f'Call log:\n  - navigating to "http://u:{_SECRET}@h/"'
            ),
            "net::ERR_CONNECTION_REFUSED",
        ),
        (
            PlaywrightTimeoutError(
                "Page.goto: Timeout 30000ms exceeded.\nCall log:\n"
                f'  - navigating to "http://h/?net::ERR_{_SECRET}"'
            ),
            "TimeoutError",
        ),
    ],
    ids=["refused", "timeout"],
)
def test_a_browser_error_does_not_quote_the_url(
    workflow: type, error: Exception, kept: str, caplog: pytest.LogCaptureFixture
) -> None:
    page = FakePage()

    async def goto(url: str, **_: Any) -> None:
        raise error

    page.goto = goto

    result = _run(workflow(), page, url=f"http://u:{_SECRET}@h/")

    assert result.error_code == "WORKFLOW_ERROR"
    assert kept in (result.error_message or "")
    assert _SECRET not in (result.error_message or "")
    assert _SECRET not in caplog.text


def test_an_unexpected_error_in_a_workflow_is_named_but_not_quoted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Breaks:
        async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
            try:
                raise KeyError(f"cause {_SECRET}")
            except KeyError as cause:
                raise RuntimeError(f"holds {_SECRET}") from cause

    result = _run(Breaks())

    assert result.error_code == "EXECUTION_ERROR"
    assert result.error_message == "unexpected browser execution error: RuntimeError"
    assert _SECRET not in caplog.text
    # Still enough to find the fault.
    assert "RuntimeError" in caplog.text
    assert __file__ in caplog.text


def test_an_unreported_job_task_is_logged_without_its_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = WorkerClient(WorkerConfig.model_validate(config_payload()))

    async def run() -> None:
        async def fail() -> None:
            raise RuntimeError(_SECRET)

        task = asyncio.create_task(fail())
        await asyncio.wait({task})
        client._job_ended(task, dispatch_payload_for())  # pyright: ignore[reportPrivateUsage]

    asyncio.run(run())

    assert "was not reported: RuntimeError" in caplog.text
    assert _SECRET not in caplog.text


@pytest.mark.parametrize("part", ["envelope", "payload"])
def test_the_traceback_of_an_invalid_message_does_not_quote_it(part: str) -> None:
    """An embedding caller may log it, and a dispatch holds the job's input."""
    payload = dispatch_payload_for(url=f"http://u:{_SECRET}@h/").model_dump(mode="json")
    envelope = make_envelope(
        message_type=MessageType.JOB_DISPATCH, worker_id=uuid4(), payload=payload
    )
    with pytest.raises(ProtocolError) as raised:
        if part == "envelope":
            raw = envelope.model_dump(mode="json") | {"payload": _SECRET}
            decode_message(json.dumps(raw))
        else:
            envelope.payload["input"] = f"http://u:{_SECRET}@h/"
            parse_payload(envelope)

    assert _SECRET not in "".join(traceback.format_exception(raised.value))


@pytest.mark.parametrize("workflow", _WORKFLOWS)
@pytest.mark.parametrize(
    ("message", "reason"),
    [
        (
            "Page.goto: Protocol error (Page.navigate): Cannot navigate to invalid URL",
            "Page.goto: invalid URL",
        ),
        ("Page.goto: Download is starting", "Page.goto: the address started a download"),
        (
            f'Locator.count: Unexpected token "!" while parsing css selector "{_SECRET}".',
            "Locator.count: invalid selector",
        ),
        (
            f'Locator.count: Unknown engine "{_SECRET}" while parsing selector x',
            "Locator.count: unknown selector engine",
        ),
        (f"Page.title: something new about {_SECRET}", "Page.title: Error"),
        (f"Page.goto: net::ERR_ABORTED at http://{_SECRET}/", "Page.goto: net::ERR_ABORTED"),
    ],
    ids=["url", "download", "selector", "engine", "other", "net"],
)
def test_a_browser_error_is_told_apart_and_logged_without_its_text(
    workflow: type, message: str, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    page = FakePage()

    async def goto(url: str, **_: Any) -> None:
        raise PlaywrightError(f"{message}\nCall log:\n  - {_SECRET}")

    page.goto = goto

    result = _run(workflow(), page, url="http://h/")

    assert (result.error_message or "").endswith(f"failed: {reason}")
    [record] = [r for r in caplog.records if "workflow failed" in r.getMessage()]
    logged = record.getMessage()
    assert reason in logged
    assert __file__ in logged  # where the cause was raised
    assert _SECRET not in caplog.text


def test_a_workflow_error_is_logged_with_its_job_and_not_its_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Refuses:
        async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
            raise WorkflowExecutionError(f"refused {_SECRET}")

    registry = WorkflowRegistry()
    registry.register("demo_extraction", "1.0.0", Refuses())
    dispatch = dispatch_payload_for()

    asyncio.run(
        ExecutionManager(FakeEnvironment(), registry).execute_job(dispatch)
    )

    assert f"job {dispatch.job_id}: workflow failed: WorkflowExecutionError" in caplog.text
    assert _SECRET not in caplog.text


@pytest.mark.parametrize(
    "endpoint",
    [
        f"wss://u:{_SECRET}@ho\u2100st/",
        f"wss://u:{_SECRET}@h/#f",
        f"wss://u:p@h:{_SECRET}/",
    ],
    ids=["nfkc", "fragment", "port"],
)
def test_an_unparseable_endpoint_stops_the_worker_without_being_quoted(
    endpoint: str, caplog: pytest.LogCaptureFixture
) -> None:
    config = WorkerConfig.model_validate(config_payload() | {"endpoint": endpoint})

    with pytest.raises(ConnectionRejectedError, match="endpoint") as raised:
        asyncio.run(WorkerClient(config).run())

    assert _SECRET not in "".join(traceback.format_exception(raised.value))
    assert _SECRET not in caplog.text


def test_websockets_records_still_name_their_connection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # ``main``, run in-process by other tests, leaves a level on this logger.
    caplog.set_level(logging.INFO, logger="websockets")
    caplog.set_level(logging.INFO)

    async def handler(connection: ServerConnection) -> None:
        await connection.wait_closed()

    async def run() -> None:
        async with serve(handler, "127.0.0.1", 0) as server:
            port = next(iter(server.sockets)).getsockname()[1]
            config = WorkerConfig.model_validate(config_payload()).model_copy(
                update={"endpoint": f"ws://127.0.0.1:{port}"}
            )
            transport: Any = await connect_websocket(config)
            # What websockets itself logs through, on a failed or dropped frame.
            connection = transport._connection
            connection.logger.info("from-the-connection")
            connection.logger.error("from-the-connection")
            records = [r for r in caplog.records if r.msg == "from-the-connection"]
            assert [r.name for r in records] == ["websockets.client"] * 2
            for record in records:
                assert getattr(record, "websocket").id == connection.id  # noqa: B009
            await transport.close()

    asyncio.run(run())
