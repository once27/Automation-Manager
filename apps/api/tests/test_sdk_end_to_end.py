"""The SDK's example, unchanged, against the whole system (T26).

PostgreSQL, RabbitMQ, the scheduler, the publisher, a real worker and Chromium,
as in ``test_end_to_end``, whose fixtures these are.
"""

# The fixtures are used by name, which pyright does not see.
# pyright: reportUnusedImport=false

import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import httpx2
from test_end_to_end import (
    API_KEY,
    REPOSITORY_ROOT,
    api,  # noqa: F401  (fixtures)
    chromium,  # noqa: F401
    database_url,  # noqa: F401
    demo_url,  # noqa: F401
    environment,  # noqa: F401
    max_concurrency,  # noqa: F401
    worker,  # noqa: F401
    worker_process,  # noqa: F401
)

EXAMPLE = REPOSITORY_ROOT / "packages/sdk-python/examples/run_demo_job.py"


def _run_example(api_url: str, *arguments: str) -> str:
    finished = subprocess.run(
        [sys.executable, str(EXAMPLE), *arguments],
        check=False,  # the exit code is asserted below, with the output
        env={
            **os.environ,
            "BROWSERFLEET_URL": api_url,
            "BROWSERFLEET_API_KEY": API_KEY,
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = finished.stdout + finished.stderr
    assert finished.returncode == 0, output
    assert API_KEY not in output
    return output


def test_the_example_runs_a_job_and_can_be_run_again(
    api: httpx2.Client,  # noqa: F811
    worker: UUID,  # noqa: F811
    demo_url: str,  # noqa: F811
    tmp_path: Path,
) -> None:
    del worker
    api_url = str(api.base_url)

    first = _run_example(api_url, demo_url, "--idempotency-key", "record-1")

    assert "Status: SUCCEEDED" in first
    assert "BrowserFleet demo invoices" in first

    # The workflow is registered by now, and the same key is the same job.
    again = _run_example(api_url, demo_url, "--idempotency-key", "record-1")
    assert first.splitlines()[0] == again.splitlines()[0]
    assert len(api.get("/api/v1/jobs").json()["items"]) == 1

    arguments = [demo_url]
    target = tmp_path / "page.png"
    if os.environ.get("BROWSERFLEET_TEST_ARTIFACT_ENDPOINT"):
        arguments += ["--screenshot", str(target)]
    assert "Status: SUCCEEDED" in _run_example(api_url, *arguments)
    if len(arguments) > 1:
        assert target.read_bytes().startswith(b"\x89PNG")
