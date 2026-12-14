"""Run one job with the real adapter inside the worker image.

docker run --rm -i --security-opt seccomp=workers/docker/seccomp_profile.json \\
  --entrypoint /app/.venv/bin/python browserfleet-worker - < workers/docker/smoke.py
"""

import asyncio
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.protocol import JobDispatchPayload, WorkflowRef


class _Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"<title>smoke</title><p data-item>one</p>")


async def _assert_sandboxed(environment: DockerLinuxEnvironment) -> None:
    browser = await environment.launch_browser()
    command_lines = b"".join(
        path.read_bytes() for path in Path("/proc").glob("[0-9]*/cmdline")
    )
    await environment.close_browser(browser)
    assert b"--type=renderer" in command_lines or b"chrom" in command_lines
    assert b"--no-sandbox" not in command_lines, "Chromium is running unsandboxed"


async def main(url: str) -> None:
    environment = DockerLinuxEnvironment()
    await _assert_sandboxed(environment)
    dispatch = JobDispatchPayload(
        job_id=uuid4(),
        attempt_number=1,
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        lease_expires_at=datetime.now(UTC),
        workflow=WorkflowRef(name="demo_extraction", version="1.0.0"),
        input={"url": url},
    )
    result = await ExecutionManager(environment).execute_job(dispatch)
    await environment.stop()
    print(result.success, result.result, result.error_message)
    if not result.success or result.result["items"] != ["one"]:
        raise SystemExit(1)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    asyncio.run(main(f"http://127.0.0.1:{server.server_address[1]}/"))
