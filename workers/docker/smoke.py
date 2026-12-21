"""Run one job with the real adapter inside the worker image.

docker run --rm -i --security-opt seccomp=workers/docker/seccomp_profile.json \\
  --entrypoint /app/.venv/bin/python browserfleet-worker - < workers/docker/smoke.py

With ``- headed`` in place of ``-``, the job runs headed. It is checked first that the
browser really draws on its virtual display, and that Playwright can record a trace.

Further arguments, for a worker installed directly on Linux:
``smoke.py <headless|headed> [<address> [<hold seconds>]]``. The test page is served
on ``address`` (default 127.0.0.1, which that service may not reach). With a hold,
"holding" is printed and the first page stays open that long, to be inspected.
"""

import asyncio
import sys
import tempfile
import threading
import zipfile
from contextlib import suppress
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from browserfleet_worker.agent.execution_manager import ExecutionManager
from browserfleet_worker.environments.docker_linux import DockerLinuxEnvironment
from browserfleet_worker.environments.linux_headed import LinuxHeadedEnvironment
from browserfleet_worker.protocol import JobDispatchPayload, WorkflowRef

COLOR = "12a4e8"
COLOR_IN_MEMORY = bytes.fromhex("e8a412")  # blue first


class _Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(
            b"<title>smoke</title><body style='background:#%s'><p data-item>one</p>"
            % COLOR.encode()
        )


def _command_lines() -> bytes:
    """Of every process."""
    found = b""
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        with suppress(OSError):  # it has just ended
            found += path.read_bytes()
    return found


async def _hold(seconds: float) -> None:
    if seconds:
        print("holding", flush=True)
        await asyncio.sleep(seconds)


async def _assert_sandboxed(
    environment: DockerLinuxEnvironment, url: str, hold: float
) -> None:
    browser = await environment.launch_browser()
    context = await environment.create_context(browser)
    await (await context.new_page()).goto(url)
    await _hold(hold)
    command_lines = _command_lines()
    await environment.close_browser(browser)
    assert b"--type=renderer" in command_lines or b"chrom" in command_lines
    assert b"--no-sandbox" not in command_lines, "Chromium is running unsandboxed"


async def _assert_headed(
    environment: LinuxHeadedEnvironment, url: str, hold: float
) -> None:
    """Look for the page in the display's own memory.

    A screenshot would not do: a headless browser takes the same one.
    """
    browser = await environment.launch_browser(headless=False)
    context = await environment.create_context(browser)
    await context.tracing.start(screenshots=True, snapshots=True)
    await (await context.new_page()).goto(url)
    await _hold(hold)
    command_lines = _command_lines()
    assert b"--type=renderer" in command_lines, "no Chromium process was found"
    assert b"--no-sandbox" not in command_lines, "Chromium is running unsandboxed"
    assert b"--headless" not in command_lines, "Chromium is running headless"
    [display] = environment._displays
    async with asyncio.timeout(10):
        while display.framebuffer.read_bytes().count(COLOR_IN_MEMORY) < 500_000:
            await asyncio.sleep(0.1)
    with tempfile.TemporaryDirectory() as folder:
        trace = Path(folder) / "trace.zip"
        await context.tracing.stop(path=trace)
        with zipfile.ZipFile(trace) as file:
            sizes = [
                i.file_size for i in file.infolist() if i.filename == "trace.trace"
            ]
    assert sizes and sizes[0] > 0, "the trace is empty"
    await environment.close_browser(browser)
    print(f"headed: drawn on display {display.name}; trace recorded")


async def main(url: str, mode: str, hold: float = 0) -> None:
    if mode == "headed":
        environment = LinuxHeadedEnvironment(framebuffer_in_file=True)
        await _assert_headed(environment, url, hold)
    else:
        environment = DockerLinuxEnvironment()
        await _assert_sandboxed(environment, url, hold)
    dispatch = JobDispatchPayload(
        job_id=uuid4(),
        attempt_number=1,
        dispatch_id=uuid4(),
        lease_id=uuid4(),
        lease_expires_at=datetime.now(UTC),
        workflow=WorkflowRef(name="demo_extraction", version="1.0.0"),
        input={"url": url},
        execution={"mode": mode},
        artifact_policy={"screenshots": "always"},
    )
    result = await ExecutionManager(environment).execute_job(dispatch)
    await environment.stop()
    print(result.success, result.result, result.error_message)
    if not result.success or result.result["items"] != ["one"]:
        raise SystemExit(1)
    if not (result.screenshot or b"").startswith(b"\x89PNG"):
        raise SystemExit("no screenshot")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "headless"
    address = sys.argv[2] if len(sys.argv) > 2 else "127.0.0.1"
    hold = float(sys.argv[3]) if len(sys.argv) > 3 else 0
    server = ThreadingHTTPServer((address, 0), _Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    asyncio.run(main(f"http://{address}:{server.server_address[1]}/", mode, hold))
