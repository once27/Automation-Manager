"""check_viewer.py's worker: the real command, startup check, execution manager and
shutdown, with a stand-in for the connection to the control plane.

Runs in the worker image. A job starts when /tmp/start-<name> appears and ends when
/tmp/end-<name> does; its page reports, once a second, what has reached it.
"""

import asyncio
import json
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

from browserfleet_worker import main as main_module
from browserfleet_worker.protocol import (
    ArtifactPolicySpec,
    ExecutionSpec,
    JobDispatchPayload,
    WorkflowRef,
)

# Colours no page of noVNC's has, one for each job.
COLORS = {"one": "12a4e8", "two": "e8127a", "three": "7ae812"}
SENTINEL = "written-by-the-job"
_PAGE = b"""<title>watched</title><body style='background:#COLOR;margin:0;height:100vh'>
<script>
window.seen = {click: 0, keydown: 0, mousedown: 0, mousemove: 0};
for (const kind in window.seen) addEventListener(kind, () => window.seen[kind]++, true);
</script>"""


class _Page(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        color = self.path.partition("=")[2].encode()
        self.wfile.write(_PAGE.replace(b"COLOR", color))

    def log_message(self, format: str, *args: Any) -> None:
        pass


def say(**what: Any) -> None:
    print("STATE " + json.dumps(what), flush=True)


class Watched:
    async def run(self, page: Any, input_payload: dict[str, Any]) -> dict[str, Any]:
        name = input_payload["name"]
        await page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        await page.goto(input_payload["url"])
        await page.bring_to_front()
        await page.evaluate(f"navigator.clipboard.writeText('{SENTINEL}')")
        while not Path(f"/tmp/end-{name}").exists():
            started = time.monotonic()
            await page.screenshot()
            say(
                job=name,
                screenshot_seconds=time.monotonic() - started,
                seen=await page.evaluate("window.seen"),
                clipboard=await page.evaluate("navigator.clipboard.readText()"),
            )
            await asyncio.sleep(0.5)
        return {}


class Client:
    """In place of the connection: jobs from files, and the same way to stop."""

    url = ""

    def __init__(self, config: Any, *, execution_manager: Any) -> None:
        self._manager = execution_manager
        self._manager._registry.register("watched", "1.0.0", Watched())
        self._stop = asyncio.Event()

    def request_shutdown(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        waiting = dict(COLORS)
        jobs: list[asyncio.Task[None]] = []
        while not self._stop.is_set():
            for name in [n for n in waiting if Path(f"/tmp/start-{n}").exists()]:
                jobs.append(asyncio.create_task(self._job(name, waiting.pop(name))))
            await asyncio.sleep(0.2)
        await asyncio.gather(*jobs)
        await self._manager.close()

    async def _job(self, name: str, color: str) -> None:
        dispatch = JobDispatchPayload(
            job_id=uuid4(),
            attempt_number=1,
            dispatch_id=uuid4(),
            lease_id=uuid4(),
            lease_expires_at=datetime.now(UTC),
            workflow=WorkflowRef(name="watched", version="1.0.0"),
            input={"name": name, "url": f"{self.url}?color={color}"},
            execution=ExecutionSpec(mode="headed", timeout_seconds=600),
            artifact_policy=ArtifactPolicySpec(screenshots="never"),
        )
        say(job=name, id=str(dispatch.job_id))
        result = await self._manager.execute_job(dispatch, shutdown=self._stop)
        say(
            job=name,
            done=True,
            success=result.success,
            error=result.error_code,
            message=result.error_message,
        )


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Client.url = f"http://127.0.0.1:{server.server_address[1]}/"
    main_module.WorkerClient = Client  # type: ignore[assignment,misc]
    sys.exit(main_module.main(["--config", "/run/browserfleet/worker.json"]))
