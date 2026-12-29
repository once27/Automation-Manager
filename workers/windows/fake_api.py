"""A stand-in control plane, for check_native.ps1 to run an installed worker against.

It speaks the worker protocol to one worker and keeps nothing. For CI and local
checks only: it is no part of a release.

    fake_api.py --credential <text> --commands <file> --port <n>
                [--host 127.0.0.1] [--cert <pem> --key <pem>]

Run it with the workspace's Python. The worker's endpoint is wss://<host>:<port>/...
(any path) and its credential the one given; any other is refused with 401, which
ends the worker with exit 1.

Append one command a line, ending in a newline, to the --commands file (lines it
has read are not read again, so never rewrite the file):
    job       dispatch a job that opens a page this server never answers
    page <url>  dispatch a job that opens that page and ends with it
    headed [url]  the same two as headed jobs: "job" without a url, "page" with one.
              Sent whatever modes the worker offers, which the real server would not
    shutdown  tell the worker to shut down; it then exits 0

It prints one line for each event, on stdout:
    listening port=<n>
    rejected                  a connection with another credential
    registered worker=<id> modes=<offered modes, or none>
    dispatched                the job was sent
    accepted, started         what the worker reports
    holding                   the job's browser has asked for the page: mid-job
    failed error_code=<code>  also: completed, cancelled, refused (job.rejected)
    draining
    disconnected
"""

from __future__ import annotations

import argparse
import asyncio
import ssl
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from uuid import UUID, uuid4

_AGENT = Path(__file__).resolve().parents[1] / "agent"
# The workspace's packages are not installed; the replies are the tests' own.
sys.path[:0] = [str(_AGENT), str(_AGENT / "tests")]

import server_replies  # pyright: ignore[reportMissingImports]
from browserfleet_worker.protocol import (
    ArtifactPolicySpec,
    ExecutionSpec,
    JobDispatchPayload,
    MessageType,
    RegisteredPayload,
    WorkflowRef,
    decode_message,
    encode_message,
    make_envelope,
)
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response

_EVENTS = {
    MessageType.JOB_ACCEPTED: "accepted",
    MessageType.JOB_STARTED: "started",
    MessageType.JOB_COMPLETED: "completed",
    MessageType.JOB_FAILED: "failed",
    MessageType.JOB_CANCELLED: "cancelled",
    MessageType.JOB_REJECTED: "refused",
    MessageType.WORKER_DRAINING: "draining",
}
# What a healthy server answers. The type is given here: pyright does not look in the
# tests' folder from this one.
_reply_to: Callable[[str], str | None] = server_replies.reply_to  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
_POLL_SECONDS = 0.2
_HEARTBEAT_SECONDS = 5
_LEASE_SECONDS = 60


def complete_lines(path: Path) -> list[str]:
    """The commands written so far; a line still being written is not one yet."""
    try:
        text = path.read_bytes().decode("utf-8-sig", "replace")
    except FileNotFoundError:
        return []
    return [line.strip() for line in text.split("\n")[:-1]]


class FakeApi:
    def __init__(
        self, credential: str, commands: Path, emit: Callable[[str], None]
    ) -> None:
        self._authorization = f"Worker {credential}"
        self._commands = commands
        self._emit = emit
        self._worker: tuple[ServerConnection, str] | None = None
        self._page_url = ""
        self._pages: set[asyncio.StreamWriter] = set()

    @asynccontextmanager
    async def serving(
        self, host: str, port: int, tls: ssl.SSLContext | None
    ) -> AsyncGenerator[int]:
        """Serve until the block ends. Yields the port."""
        pages = await asyncio.start_server(self._hold_page, host, 0)
        self._page_url = f"http://{host}:{pages.sockets[0].getsockname()[1]}/hold"
        try:
            async with serve(
                self._serve_worker,
                host,
                port,
                ssl=tls,
                process_request=self._authorize,
                max_size=65_536,
            ) as server:
                commands = asyncio.create_task(self._follow_commands())
                try:
                    yield next(iter(server.sockets)).getsockname()[1]
                finally:
                    commands.cancel()
                    with suppress(asyncio.CancelledError):
                        await commands
        finally:
            pages.close()
            for writer in self._pages:
                writer.close()

    def _authorize(
        self, connection: ServerConnection, request: Request
    ) -> Response | None:
        if request.headers.get("Authorization") == self._authorization:
            return None
        self._emit("rejected")
        return connection.respond(HTTPStatus.UNAUTHORIZED, "no\n")

    async def _serve_worker(self, connection: ServerConnection) -> None:
        worker: tuple[ServerConnection, str] | None = None
        try:
            async for raw in connection:
                assert isinstance(raw, str)
                message = decode_message(raw)
                if message.message_type is MessageType.WORKER_REGISTER:
                    await connection.send(
                        encode_message(
                            make_envelope(
                                message_type=MessageType.WORKER_REGISTERED,
                                worker_id=message.worker_id,
                                payload=RegisteredPayload(
                                    worker_id=message.worker_id,
                                    connection_id=uuid4(),
                                    heartbeat_interval_seconds=_HEARTBEAT_SECONDS,
                                    lease_duration_seconds=_LEASE_SECONDS,
                                ),
                            )
                        )
                    )
                    worker = self._worker = (connection, str(message.worker_id))
                    offered = message.payload.get("capabilities", {})
                    modes = ",".join(offered.get("execution_modes", [])) or "none"
                    self._emit(f"registered worker={message.worker_id} modes={modes}")
                    continue
                event = _EVENTS.get(message.message_type)
                if message.message_type is MessageType.JOB_FAILED:
                    event = f"failed error_code={message.payload.get('error_code')}"
                if event is not None:
                    self._emit(event)
                reply = _reply_to(raw)
                if reply is not None:
                    await connection.send(reply)
        except ConnectionClosed:
            pass
        finally:
            if worker is not None:
                if self._worker == worker:
                    self._worker = None
                self._emit("disconnected")

    async def _follow_commands(self) -> None:
        done = 0
        while True:
            lines = complete_lines(self._commands)
            # One waits for a worker, and those after it wait their turn.
            while done < len(lines) and self._worker is not None:
                try:
                    await self._obey(lines[done], *self._worker)
                except ConnectionClosed:
                    break
                done += 1
            await asyncio.sleep(_POLL_SECONDS)

    async def _obey(
        self, command: str, connection: ServerConnection, worker_id: str
    ) -> None:
        # The approved workflow that waits longest for its page: 120 s.
        workflow, url = "side_effect_demo", self._page_url
        name, _, argument = command.partition(" ")
        if name in ("page", "headed") and argument:
            workflow, url = "demo_extraction", argument
        elif command not in ("job", "headed", "shutdown"):
            if command:
                self._emit(f"unknown command {command}")
            return
        if command == "shutdown":
            message_type, payload = MessageType.WORKER_SHUTDOWN, {}
        else:
            message_type = MessageType.JOB_DISPATCH
            payload = JobDispatchPayload(
                job_id=uuid4(),
                attempt_number=1,
                dispatch_id=uuid4(),
                lease_id=uuid4(),
                lease_expires_at=datetime.now(UTC) + timedelta(seconds=_LEASE_SECONDS),
                workflow=WorkflowRef(name=workflow, version="1.0.0"),
                input={"url": url},
                execution=ExecutionSpec(
                    mode="headed" if name == "headed" else "headless",
                    # Under the check's own 90 s, so that a page that stalls still
                    # ends and says how.
                    timeout_seconds=45,
                ),
                artifact_policy=ArtifactPolicySpec(screenshots="never"),
            ).model_dump(mode="json")
        envelope = make_envelope(
            message_type=message_type, worker_id=UUID(worker_id), payload=payload
        )
        await connection.send(encode_message(envelope))
        if command != "shutdown":
            self._emit("dispatched")

    async def _hold_page(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._pages.add(writer)
        try:
            with suppress(ConnectionError):
                if await reader.readline():
                    self._emit("holding")
                    await reader.read()  # until the browser goes away
        finally:
            self._pages.discard(writer)
            writer.close()


def _print(event: str) -> None:
    print(event, flush=True)


async def _run(arguments: argparse.Namespace) -> None:
    tls = None
    if arguments.cert is not None:
        tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        tls.load_cert_chain(arguments.cert, arguments.key)
    api = FakeApi(arguments.credential, arguments.commands, _print)
    async with api.serving(arguments.host, arguments.port, tls) as port:
        _print(f"listening port={port}")
        await asyncio.Event().wait()  # until killed


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="fake_api.py")
    parser.add_argument("--credential", required=True)
    parser.add_argument("--commands", required=True, type=Path)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--cert", type=Path)
    parser.add_argument("--key", type=Path)
    with suppress(KeyboardInterrupt):
        asyncio.run(_run(parser.parse_args(argv)))


if __name__ == "__main__":
    main()
