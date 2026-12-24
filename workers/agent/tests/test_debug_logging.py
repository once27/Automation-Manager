"""What ``--log-level`` writes to the log, through the real command line."""

import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from websockets.asyncio.server import ServerConnection, serve

CREDENTIAL = "bfw_test_debug_log_credential_0001"
FRAME_SECRET = "upload-signature-marker"
AGENT_DIR = Path(__file__).resolve().parents[1]

# The command line, in a process of its own, with nothing of pytest's logging. The
# configuration insists on wss; a copy skips that for a loopback server.
SCRIPT = """
import logging, sys
from browserfleet_worker import main
from browserfleet_worker.config import (
    WorkerCapabilities, WorkerConfig, WorkerResources,
)

config = WorkerConfig(
    endpoint="wss://fleet.local/api/v1/workers/connect",
    credential=sys.argv[1],
    worker_id=sys.argv[2],
    worker_name="test-worker",
    platform="linux",
    environment="docker",
    worker_version="0.1.0",
    capabilities=WorkerCapabilities(
        browsers=["chromium"], execution_modes=["headless"],
        session_modes=["ephemeral"], max_concurrency=1,
    ),
    resources=WorkerResources(cpu_cores=1, memory_mb=512),
).model_copy(update={"endpoint": sys.argv[3]})
main.load_config = lambda path: config
main.main(["--config", "unused", "--log-level", sys.argv[4]])
logging.getLogger("websockets.client").info("websockets-info-record")
"""


async def _worker_log(level: str) -> str:
    async def handler(connection: ServerConnection) -> None:
        await connection.recv()
        # Long enough to be cut in the middle: websockets logs both ends.
        await connection.send("x" * 200 + FRAME_SECRET)
        await connection.wait_closed()

    async with serve(handler, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            SCRIPT,
            CREDENTIAL,
            str(uuid4()),
            f"ws://127.0.0.1:{port}",
            level,
            cwd=AGENT_DIR,
            env={**os.environ, "NOTIFY_SOCKET": ""},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 60)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    text = output.decode(errors="replace")
    assert "worker stopped" in text, text  # it did connect and read the reply
    return text


def test_debug_logging_leaves_out_what_crosses_the_worker_socket() -> None:
    log = asyncio.run(_worker_log("DEBUG"))

    assert CREDENTIAL not in log
    assert FRAME_SECRET not in log
    lines = [json.loads(line) for line in log.splitlines()]
    # Other debug logging still works.
    assert ("DEBUG", "asyncio") in [(line["level"], line["logger"]) for line in lines]


@pytest.mark.parametrize(("level", "shown"), [("INFO", True), ("WARNING", False)])
def test_websockets_follows_the_log_level_above_debug(level: str, shown: bool) -> None:
    log = asyncio.run(_worker_log(level))

    assert ("websockets-info-record" in log) is shown
