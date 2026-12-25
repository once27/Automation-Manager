# ruff: noqa: F811
# pyright: reportUnusedImport=false
"""One job followed from the control plane's log into the worker's.

The real API, RabbitMQ, scheduler and publisher, and the shipped worker command in a
process of its own, with Chromium.
"""

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from log_support import (
    SECRET,
    Lines,
    clean_logging,  # noqa: F401  (fixture)
    lines,  # noqa: F401  (fixture)
)
from test_end_to_end import (
    REPOSITORY_ROOT,
    api,  # noqa: F401  (fixture)
    chromium,  # noqa: F401  (fixture)
    database_url,  # noqa: F401  (fixture)
    demo_url,  # noqa: F401  (fixture)
)
from trace_support import (
    Spans,
    spans,  # noqa: F401  (fixture)
)

# Only TLS is left out: the configuration insists on wss, and a copy replaces it.
_COMMAND = """
import sys
import browserfleet_worker.__main__
from browserfleet_worker import main as main_module

real = main_module.load_config
main_module.load_config = lambda path: real(path).model_copy(
    update={"endpoint": sys.argv[1]}
)
sys.exit(main_module.main(["--config", sys.argv[2], "--log-level", "DEBUG"]))
"""


class _Worker:
    """The command, and what it has written so far."""

    def __init__(self, api: httpx2.Client, folder: Path) -> None:
        registered = api.post(
            "/api/v1/workers/register",
            json={
                "worker_name": "log-worker",
                "platform": "linux",
                "environment": "docker",
                "max_concurrency": 1,
            },
        ).json()
        self.id: str = registered["worker"]["id"]
        self.credential: str = registered["credential"]
        config = {
            "endpoint": "wss://fleet.local/api/v1/workers/connect",
            "credential": self.credential,
            "worker_id": self.id,
            "worker_name": "log-worker",
            "platform": "linux",
            "environment": "docker",
            "worker_version": "0.1.0",
            "capabilities": {
                "browsers": ["chromium"],
                "execution_modes": ["headless"],
                "session_modes": ["ephemeral"],
                "max_concurrency": 1,
            },
            "resources": {"cpu_cores": 2, "memory_mb": 2048},
        }
        path = folder / "worker.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        self._log = folder / "worker.log"
        endpoint = f"ws://127.0.0.1:{api.base_url.port}/api/v1/workers/connect"
        with self._log.open("wb") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-c", _COMMAND, endpoint, str(path)],
                env={
                    **os.environ,
                    "PYTHONPATH": str(REPOSITORY_ROOT / "workers/agent"),
                    "NO_PROXY": "127.0.0.1",
                },
                stdout=log,
                stderr=log,
            )

    @property
    def text(self) -> str:
        return self._log.read_text(encoding="utf-8")

    def lines(self, **fields: object) -> list[dict[str, Any]]:
        """Whole lines only: the last one may still be being written."""
        found = [json.loads(x) for x in self.text.splitlines(True) if x[-1] == "\n"]
        return [x for x in found if all(x.get(k) == v for k, v in fields.items())]

    def stop(self) -> None:
        self.process.kill()
        self.process.wait(20)


@pytest.fixture
def worker(
    lines: Lines, api: httpx2.Client, chromium: None, tmp_path: Path
) -> Iterator[_Worker]:
    running = _Worker(api, tmp_path)
    try:
        yield running
    finally:
        running.stop()


def _until(condition: Callable[[], object], worker: _Worker, what: str) -> None:
    ends = time.monotonic() + 60
    while not condition():
        assert worker.process.poll() is None, worker.text
        assert time.monotonic() < ends, f"no {what}\n{worker.text}"
        time.sleep(0.1)


def _submit(api: httpx2.Client, url: str) -> str:
    reply = api.post(
        "/api/v1/jobs",
        json={
            "workflow": {"name": "demo_extraction", "version": "1.0.0"},
            "execution": {"timeout_seconds": 60},
            "requirements": {},
            "input": {"url": url},
            "retry_policy": {"max_attempts": 1},
        },
    )
    assert reply.status_code == 202, reply.text
    return reply.json()["id"]


def test_a_run_can_be_followed_into_the_worker(
    api: httpx2.Client, worker: _Worker, lines: Lines, demo_url: str, spans: Spans
) -> None:
    api.post(
        "/api/v1/workflows",
        json={
            "name": "demo_extraction",
            "version": "1.0.0",
            "package_ref": "local/demo_extraction",
            "entrypoint": "run",
            "checksum": "sha256:demo",
        },
    )
    _until(lambda: worker.lines(event="worker.connected"), worker, "connection")

    def ended(job: str) -> bool:
        return bool(worker.lines(event="run.finished", job_id=job))

    works = _submit(api, f"{demo_url}?token={SECRET}")
    _until(lambda: ended(works), worker, "result")
    fails = _submit(api, f"http://user:{SECRET}@127.0.0.1:1/{SECRET}")
    _until(lambda: ended(fails), worker, "failure")
    # Loads for ten seconds, long enough to be cancelled.
    stopped = _submit(api, demo_url.replace("index.html", "never-loads"))
    path = f"/api/v1/jobs/{stopped}"

    def progress() -> int:
        events = api.get(f"{path}/events").json()["items"]
        return [event["event_type"] for event in events].count("job.progress")

    # The second report is sent just before the workflow begins. Cancelled any
    # earlier, the run has no workflow step.
    _until(lambda: progress() == 2, worker, "workflow")
    etag = api.get(path).headers["etag"]
    assert api.post(f"{path}/cancel", headers={"If-Match": etag}).status_code == 202
    _until(lambda: ended(stopped), worker, "cancellation")
    _until(lambda: api.get(path).json()["status"] == "CANCELLED", worker, "report")

    expected = [
        (works, "completed", None),
        (fails, "failed", "WORKFLOW_ERROR"),
        (stopped, "cancelled", "JOB_CANCELLED"),
    ]
    control_plane = lines.all()
    for job, outcome, error_code in expected:
        [started] = worker.lines(event="run.started", job_id=job)
        [finished] = worker.lines(event="run.finished", job_id=job)
        assert (finished["outcome"], finished.get("error_code")) == (
            outcome,
            error_code,
        )
        sent = [
            line
            for line in control_plane
            if line.get("job_id") == job and line.get("event") == "job.dispatched"
        ]
        [dispatched] = sent
        assert dispatched["tenant_id"] and dispatched["attempt_id"]
        for line in (started, finished):
            assert line["service"] == "worker"
            assert line["worker_id"] == worker.id == dispatched["worker_id"]
            assert line["dispatch_id"] == dispatched["dispatch_id"]
            assert line["execution_id"] == started["execution_id"]
            for name in ("tenant_id", "attempt_id", "trace_id"):
                assert line[name] == dispatched[name]
        # What the run spent its time on, inside the attempt.
        mine = [span for span in spans.all if span.attributes["job_id"] == job]
        [attempt] = [span for span in mine if span.name == "job.attempt"]
        steps = {span.name: span for span in mine if span.name.startswith("worker.")}
        assert {"worker.browser_launch", "worker.workflow", "worker.browser_close"} <= (
            set(steps)
        )
        assert steps["worker.workflow"].failed is (outcome != "completed")
        for span in steps.values():
            assert span.parent_id == attempt.span_id
            assert attempt.started <= span.started <= span.ended <= attempt.ended
            assert span.attributes["execution_id"] == started["execution_id"]
    [connected] = worker.lines(event="worker.connected")
    assert connected["connection_id"] in {x.get("connection_id") for x in control_plane}
    assert not [x for x in worker.lines() if x["service"] != "worker"]
    for log in (worker.text, lines.text):
        assert SECRET not in log
        assert worker.credential not in log
    assert SECRET not in str(spans.all)
