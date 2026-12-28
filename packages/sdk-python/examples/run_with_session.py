"""Run a job that keeps its website login for the next one.

The first run of a new session starts logged out; a successful run saves the
browser state, and the next one starts with it.

Set BROWSERFLEET_URL and BROWSERFLEET_API_KEY (scopes: session:read,
session:write, session:use, job:read, job:write), then:

    python run_with_session.py my_login 1.0.0 https://portal.example.com/account \
        --session portal --origin https://portal.example.com

The workflow must be registered, and a worker must have approved it as one that
keeps a session. The demo workflow ``demo_extraction`` does not. The control plane
needs a session key file and artifact storage.
"""

import argparse
import os
import sys
import time

from browserfleet import (
    BrowserFleet,
    BrowserFleetError,
    BrowserSession,
    ConflictError,
    JobStatus,
)

_PAGE = 100
_SAVE_WAIT = 60  # seconds for the new state to be stored


def open_session(
    client: BrowserFleet, name: str, workflow: str, origin: str
) -> BrowserSession:
    """The session of this name, made if there is none."""
    try:
        return client.sessions.create(name, workflows=[workflow], origins=[origin])
    except ConflictError as error:
        if error.code != "SESSION_NAME_TAKEN":
            raise
    offset = 0
    while True:
        items = client.sessions.list(limit=_PAGE, offset=offset).items
        for session in items:
            if session.name == name:
                return session
        if not items:
            raise ValueError(f"no session is named {name!r}")
        offset += len(items)


def run(client: BrowserFleet, arguments: argparse.Namespace) -> int:
    session = open_session(
        client, arguments.session, arguments.workflow, arguments.origin
    )
    if session.status not in ("available", "in_use"):
        # needs_reset: client.sessions.reset. revoked or expired: a new name.
        print(f"The session cannot be used: it is {session.status}.")
        return 1
    accepted = client.jobs.create(
        arguments.workflow,
        arguments.version,
        input={"url": arguments.url},
        execution={
            "session": {"mode": "persistent", "session_id": str(session.id)},
            "timeout_seconds": 120,
        },
    )
    print(f"Job {accepted.id} submitted with session {session.id}.")
    # One run at a time has a session, so the job may wait for another one.
    job = client.jobs.wait(accepted.id, timeout=arguments.timeout)
    print(f"Status: {job.status}")
    if job.status != JobStatus.SUCCEEDED:
        for attempt in client.jobs.attempts(job.id).items:
            print(f"  {attempt.error_code}: {attempt.error_message}")
        return 1
    # The new state is checked and stored shortly after the job has succeeded,
    # and the session names the job until then.
    deadline = time.monotonic() + _SAVE_WAIT
    saved = client.sessions.get(session.id)
    while saved.current_job_id == job.id:
        if time.monotonic() >= deadline:
            print("The new state is still being saved; look at the session later.")
            return 0
        time.sleep(1)
        saved = client.sessions.get(session.id)
    print(f"Saved state version: {saved.state_version}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a job with a saved login.")
    parser.add_argument("workflow", help="a registered workflow that keeps a session")
    parser.add_argument("version")
    parser.add_argument("url", help="a page the worker can reach")
    parser.add_argument("--session", required=True, help="the session's name")
    parser.add_argument(
        "--origin", required=True, help="the website whose login is kept"
    )
    parser.add_argument("--timeout", type=float, default=300, help="seconds to wait")
    arguments = parser.parse_args()
    base_url = os.environ.get("BROWSERFLEET_URL")
    api_key = os.environ.get("BROWSERFLEET_API_KEY")
    if not base_url or not api_key:
        parser.error("set BROWSERFLEET_URL and BROWSERFLEET_API_KEY")
    try:
        with BrowserFleet(base_url=base_url, api_key=api_key) as client:
            return run(client, arguments)
    except (BrowserFleetError, ValueError) as error:
        print(f"Failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
