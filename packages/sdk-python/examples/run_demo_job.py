"""Run the approved demo workflow once and print what it extracted.

Set BROWSERFLEET_URL and BROWSERFLEET_API_KEY (scopes: workflow:write, job:write,
job:read), then pass the address of a page the *worker* can reach:

    python run_demo_job.py https://example.com/

The control plane, its publisher and scheduler, and a worker must be running.
"""

import argparse
import os
import sys
import time

from browserfleet import (
    BrowserFleet,
    BrowserFleetError,
    ConflictError,
    Job,
    JobStatus,
)

# The one pair the shipped worker approves. A job naming another is never run.
WORKFLOW = "demo_extraction"
VERSION = "1.0.0"
# The checksum of that code, as this prints it:
#   uv run --directory workers/agent python -m browserfleet_worker.workflows.checksum
# An API with BROWSERFLEET_WORKFLOW_CHECKSUMS=enforce accepts nothing else. A workflow
# registered earlier keeps its old value: see the CLI's set-workflow-checksum.
CHECKSUM = "sha256:98b823a35df9ca62f07accbdf457e9354e8ae2c5034bb738d6a76b9f493701d8"


def register_workflow(client: BrowserFleet) -> None:
    """Tell the control plane about the workflow, unless it already knows it."""
    try:
        client.workflows.create(
            WORKFLOW,
            VERSION,
            package_ref=f"builtin/{WORKFLOW}",
            entrypoint="run",
            checksum=CHECKSUM,
        )
    except ConflictError as error:
        if error.code != "WORKFLOW_NAME_CONFLICT":
            raise


def save_screenshot(client: BrowserFleet, job: Job, path: str) -> None:
    # It is recorded shortly after the job finishes, and not at all if the
    # deployment has no artifact storage, so look for a while and then give up.
    # The job's log is listed beside it.
    deadline = time.monotonic() + 30
    while not (
        found := [
            artifact
            for artifact in client.artifacts.list(job.id)
            if artifact.artifact_type == "screenshot"
        ]
    ):
        if time.monotonic() > deadline:
            print("No screenshot: is artifact storage configured?")
            return
        time.sleep(0.5)
    print(f"Screenshot saved to {client.artifacts.download(found[-1], path)}")


def run(client: BrowserFleet, arguments: argparse.Namespace) -> int:
    register_workflow(client)
    accepted = client.jobs.create(
        WORKFLOW,
        VERSION,
        input={"url": arguments.url},
        execution={"timeout_seconds": 120},
        artifacts={"screenshots": "always"} if arguments.screenshot else None,
        # Derive this from your own record: submitting it again returns the same
        # job instead of a second one, even after your program restarts.
        idempotency_key=arguments.idempotency_key,
    )
    print(f"Job {accepted.id} submitted.")
    job = client.jobs.wait(accepted.id, timeout=arguments.timeout)
    print(f"Status: {job.status}")
    if job.status != JobStatus.SUCCEEDED:
        for attempt in client.jobs.attempts(job.id).items:
            print(f"  {attempt.error_code}: {attempt.error_message}")
        return 1
    if job.result_withheld:
        print("Result: not shown, because this API key lacks the scope result:read")
    else:
        print(f"Result: {job.result}")
    if arguments.screenshot:
        save_screenshot(client, job, arguments.screenshot)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the BrowserFleet demo job.")
    parser.add_argument("url", help="a page the worker can reach")
    parser.add_argument("--screenshot", metavar="FILE", help="save a screenshot here")
    parser.add_argument(
        "--idempotency-key", help="resubmitting it returns the same job"
    )
    parser.add_argument("--timeout", type=float, default=300, help="seconds to wait")
    arguments = parser.parse_args()
    # The key comes from the environment only: arguments are visible to other
    # users of the machine in the process list.
    base_url = os.environ.get("BROWSERFLEET_URL")
    api_key = os.environ.get("BROWSERFLEET_API_KEY")
    if not base_url or not api_key:
        parser.error("set BROWSERFLEET_URL and BROWSERFLEET_API_KEY")
    try:
        with BrowserFleet(base_url=base_url, api_key=api_key) as client:
            return run(client, arguments)
    except (BrowserFleetError, ValueError, OSError) as error:
        print(f"Failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
