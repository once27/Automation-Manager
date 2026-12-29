# BrowserFleet Python SDK

A typed client for the BrowserFleet control-plane API: submit jobs, wait for
them, read their history, download their artifacts and manage persistent sessions.

Python 3.12 or newer. The package is not published to a package index, so
install it from a checkout of the repository:

```sh
pip install ./packages/sdk-python
```

## Before you start

You need a running BrowserFleet: the control plane (API), its outbox publisher
and scheduler processes, and at least one worker. This package does not set
those up.

You also need an API key. With `BROWSERFLEET_DATABASE_URL` set to the control
plane's database, run from the repository root:

```sh
uv run --directory apps/api python -m browserfleet_api.cli bootstrap-tenant --tenant-name "Example" --tenant-slug example --key-name sdk --scope workflow:write --scope job:read --scope job:write
```

The key is printed once. Listing or reading workflows also needs
`workflow:read`.

**Jobs run only on workers of the API key's tenant.** A worker of another tenant
is never chosen: with no worker of its own tenant, a job stays `QUEUED` with
`scheduling_reason` `NO_WORKER_ONLINE`. Create the worker's identity with the
same `--tenant-slug` as the key, here `example`:

```sh
uv run --directory apps/api python -m browserfleet_api.cli provision-worker --tenant-slug example --worker-name linux-worker-01 --platform linux --environment docker --max-concurrency 2
```

This prints the worker ID and a credential, shown once, which the worker's
configuration needs. It does not start a worker.

## Quickstart

[`examples/run_demo_job.py`](examples/run_demo_job.py) registers the demo
workflow, submits a job, waits for it and prints what it extracted:

```sh
export BROWSERFLEET_URL=https://browserfleet.example.com
export BROWSERFLEET_API_KEY=...
python packages/sdk-python/examples/run_demo_job.py https://example.com/
```

In PowerShell set the variables with `$env:BROWSERFLEET_URL = "..."`. The page
to visit must be reachable **from the worker**: inside a worker container,
`127.0.0.1` is the container itself.

In your own code:

```python
from browserfleet import BrowserFleet, JobStatus

with BrowserFleet(base_url="https://browserfleet.example.com", api_key=key) as client:
    accepted = client.jobs.create(
        "demo_extraction",
        "1.0.0",
        input={"url": "https://example.com/"},
        execution={"mode": "headless", "timeout_seconds": 120},
        idempotency_key=f"invoice-{invoice_id}",
    )
    job = client.jobs.wait(accepted.id, timeout=600)
    if job.status == JobStatus.SUCCEEDED:
        print(job.result)
```

`job.result` is also `None` if your API key may not see it: then
`job.result_withheld` is true. This happens when the workflow version is marked as
restricted (`job.result_access == "restricted"`, always so for a job with a session
or with secrets) and the key lacks the scope
`result:read`. It is no error, so check it before you read `None` as "no result".
A download link for a screenshot or trace of such a job raises an error with status
403; `download_withheld` in the list of artifacts says so beforehand. An SDK from
before these fields shows only `None`: upgrade your programs before a version is
marked.

A workflow is named with its version; there is no "latest". The shipped worker
runs only `demo_extraction` 1.0.0, whose input needs an http(s) `url`.
Registering another workflow with `client.workflows.create` does not give any
worker its code.

## Connecting

```python
BrowserFleet(
    base_url=...,  # required; a path prefix is kept
    api_key=...,  # required
    timeout=30.0,  # seconds, for each network operation
    max_retries=2,  # 0 turns retries off
    ssl_context=None,  # for a private certificate authority
    allow_insecure_http=False,
)
```

- `https` is required, except to `localhost` and loopback addresses.
  `allow_insecure_http=True` allows plain `http` elsewhere. It sends the key
  unencrypted, so use it only on a network you trust. The same rule applies to
  artifact download links.
- Certificate checking cannot be turned off. For a private authority pass
  `ssl_context=ssl.create_default_context(cafile="ca.pem")`, or set
  `SSL_CERT_FILE`. An `ssl_context` is used for artifact storage too.
- Proxy variables such as `HTTPS_PROXY` are honoured, except for `http` to this
  machine.
- Redirects are not followed.

## Idempotency

A submission carries an `Idempotency-Key` of 1 to 200 characters, unique per
tenant. Sending the same key with the same arguments returns the same job. With
different arguments it raises `ConflictError` (`IDEMPOTENCY_KEY_REUSED`).

- **Pass your own key, derived from the business record** (`invoice-42`), if the
  same work must not be submitted twice. It protects you when your process
  restarts, or a queue redelivers, and `create` is called again.
- Without one, `create` uses a random key. That makes the SDK's own retries safe,
  and nothing else.
- An error raised by `create` has `error.idempotency_key`. Submitting again with
  it and the same arguments cannot create a second job.

A replay can return a job that has already finished. Idempotency covers
submission only: a job runs *at least* once, so make a workflow's side effects
safe to repeat.

Known server limitation: replaying a submission whose `input` holds a very large
floating-point number (such as `1e300`) answers `IDEMPOTENCY_KEY_REUSED`.

## Waiting

`jobs.wait(job_id, timeout=600, poll_interval=1.0)` polls until the job is
`SUCCEEDED`, `FAILED`, `CANCELLED` or `TIMED_OUT`, and returns it. It does not
raise for a failed job: read `job.status`. The interval grows to 5 seconds.

At the deadline it raises `WaitTimeoutError`, which has the job as last read
(`error.job`) and, during an outage, `error.last_error`. It never cancels the
job. A job can stay unfinished for a long time, for example `QUEUED` with no
suitable worker (`job.scheduling_reason` says why). A state added by a newer
server counts as unfinished.

## Cancel and retry

```python
client.jobs.cancel(job_id)  # whatever it is doing
client.jobs.cancel(job_id, version=job.version)  # only if unchanged
client.jobs.retry(job_id, version=job.version)  # a FAILED or TIMED_OUT job
```

A queued job is cancelled at once. For a job already given to a worker the server
records `CANCEL_REQUESTED` and the worker is told to stop it. The job then ends as
what really happened: `CANCELLED` if it was stopped or never ran, but
`SUCCEEDED`, `FAILED` or `TIMED_OUT` if it ended first, so read the status `wait`
returns. A worker too old to be interrupted runs the job to its end. A job whose
worker has died ends `CANCELLED` once its lease runs out. A retry runs the
workflow again, including its side effects.

If what the last run did is not known (its worker was lost, or a timeout, a
shutdown or an error cut it short), the server refuses the retry with a
`ConflictError` whose `code` is `OUTCOME_UNKNOWN`. Check what the run did, then
confirm:

```python
client.jobs.retry(job_id, version=job.version, confirm_unknown_outcome=True)
```

The server retries a failed job by itself only if its workflow version was
registered with `retry_safe=True`, up to `retry_policy["max_attempts"]` runs
(only runs the server granted count),
waiting from `initial_backoff_seconds` (default 5) doubling to
`max_backoff_seconds` (default 300). Such a job is `RETRY_PENDING` between runs,
which `wait` treats as unfinished. Set the flag only for a workflow that is safe
to repeat even when an earlier run did all or part of its work, or is still
running.

```python
client.workflows.create("lookup", "1.0.0", retry_safe=True, **registration)
client.jobs.create(
    "lookup",
    "1.0.0",
    input={"record_id": "A-17"},
    retry_policy={"max_attempts": 3},
    deadline_at=datetime.now(UTC) + timedelta(hours=1),
)
```

A job that is still waiting at `deadline_at` ends `TIMED_OUT`, and a run that
starts near it is given only the time left. A job past its deadline cannot be
retried (`ConflictError`, code `DEADLINE_PASSED`): submit a new one.

`priority` (-100 to 100, default 0) orders your tenant's own waiting jobs, highest
first. It never puts a job ahead of another tenant's.

A lost worker can come back and report. Its job stays as it ended, but the attempt
(`client.jobs.attempts(job_id)`) then shows what happened, with the workflow's
`result` if it succeeded.

## Persistent sessions

A session is a saved login: the cookies, `localStorage` and IndexedDB of named
websites, kept encrypted between jobs. No answer of the API holds them. The
server needs a session key file and artifact storage; without them creating a
session or a job with one raises `ServerError` with the code `SESSIONS_DISABLED`.

```python
session = client.sessions.create(
    "portal",
    workflows=["portal_export"],  # registered workflows that may use the login
    origins=["https://portal.example.com"],  # whose cookies and storage are kept
)
accepted = client.jobs.create(
    "portal_export",
    "1.0.0",
    input={"url": "https://portal.example.com/reports"},
    execution={"session": {"mode": "persistent", "session_id": str(session.id)}},
)
```

The first run starts without a saved state; only a successful run replaces it.
Which workflow can keep a session is approved in the worker's code, and
`demo_extraction` cannot.
[`examples/run_with_session.py`](examples/run_with_session.py) is a whole program.

| Call | Scope |
|---|---|
| `sessions.list()`, `sessions.get(id)`, `sessions.history(id)` | `session:read` |
| `sessions.create(...)`, `sessions.reset(id)`, `sessions.revoke(id)` | `session:write` |
| `jobs.create` or `jobs.retry` of a job with a session | `session:use` and `job:write` |

API keys made before these scopes existed have none of them. Make a new key with
`create-api-key` in the admin CLI.

- **A session cannot be changed.** For other workflows or websites, make a new
  one. A name stays taken after its session has ended.
- **One run at a time has a session.** Other jobs wait, with
  `job.scheduling_reason` `SESSION_IN_USE`.
- `session.status` is `available`, `in_use`, `needs_reset`, `revoked` or
  `expired` (`SessionStatus`). `needs_reset` means that a run could not open the
  saved state: call `sessions.reset(id)`, and the next run starts without one.
- `reset` throws the saved state away. `revoke` ends the session for good and
  asks a running job to stop. **Neither logs out at the website.**
- A job with a session records no trace, and its result and screenshots need
  `result:read` whatever its workflow version says.

A job with a session is refused with these codes:

| Code | Error | Why |
|---|---|---|
| `SESSIONS_DISABLED` | `ServerError` | sessions are not set up on the server |
| `SESSION_ID_REQUIRED` | `UnprocessableError` | `persistent` without a `session_id` |
| `UNKNOWN_SESSION` | `UnprocessableError` | your tenant has no such session |
| `SESSION_UNAVAILABLE` | `ConflictError` | revoked, expired or waiting for a reset |
| `SESSION_WORKFLOW_NOT_ALLOWED` | `UnprocessableError` | the session does not list the workflow |
| `SESSION_BROWSER_MISMATCH` | `UnprocessableError` | the session is for another browser |

`sessions.create` is repeated only if the request never left, and `sessions.reset`
only then or after a 429: if its error says `outcome_unknown`, read the session
first. `sessions.revoke` is repeated like a read.

## Secrets

A job names a secret; its value is a file on the worker and never passes through the API:

```python
client.jobs.create(
    "invoice_extraction",
    "1.2.0",
    input={"record_id": "invoice-123"},
    secrets={"password": "invoice-portal"},
)
```

The name on the left is the workflow's, the one on the right is the secret's name on the worker. **No worker can run such a job yet** (Phase 11 slice 11c): it waits with `scheduling_reason` `SECRET_NOT_AVAILABLE`. No trace of it is recorded, and its result and screenshots need `result:read`. `job.secrets` returns the names. A job may also use a saved session; the saved state may then hold what the website stores after the login.

## Errors

All errors the SDK raises for a call derive from `BrowserFleetError`.

| Error | When |
|---|---|
| `AuthenticationError`, `PermissionDeniedError`, `NotFoundError`, `ConflictError`, `PreconditionFailedError`, `UnprocessableError`, `ServerError` | 401, 403, 404, 409, 412, 422, 5xx |
| `APIError` | the base of those, and any other error status, such as 413 (the request is over the API's size limit). If sending such a request takes longer than about 5 seconds, the connection can close first: then it is a `TransportError` with `outcome_unknown`, and nothing was stored |
| `TransportError` | no response |
| `ResponseError` | a success status with a body that is not the API's |
| `WaitTimeoutError` | `wait` reached its deadline |
| `ArtifactIntegrityError` | the stored object does not match its record |

`APIError` has `status_code`, `code`, `message`, `request_id` and `details`.
Quote `request_id` when asking the operator. For a validation error,
`details["errors"]` lists where the request was wrong.

A `ValueError` or `TypeError` means an argument was refused before anything was
sent, for example `NaN` in the input. Writing a downloaded file can raise
`OSError`.

`error.outcome_unknown` is true when a call that changes something may have taken
effect although no answer said so. Read the job before doing it again.

## Retries

Up to `max_retries` times, with exponential backoff, honouring `Retry-After` up
to 30 seconds:

| Call | Repeated after |
|---|---|
| reads, `jobs.create`, `jobs.cancel`, `sessions.revoke` | a connection failure or timeout, 429, 500, 502, 503, 504 |
| `jobs.retry`, `sessions.reset` | only when nothing can have happened: not connected, or 429 |
| `workflows.create`, `workflows.add_version`, `sessions.create` | only a failure to connect |
| the download from storage | never; call `download` again for a new link |

## Artifacts

```python
suffixes = {"screenshot": "png", "log": "log"}
for artifact in client.artifacts.list(job.id):
    if suffix := suffixes.get(artifact.artifact_type):
        client.artifacts.download(artifact, f"{artifact.id}.{suffix}")
```

There are three kinds today: `screenshot`; `log`, the steps of a run as one JSON
object per line; and `trace`, a zip file for `playwright show-trace`. More may come, so
choose by `artifact_type`, not by position. They are recorded shortly *after* the job
finishes, and each can be missing, so poll for a little while (the example does).

A trace exists only if the platform's operator allows it, and holds everything the
browser saw and typed, passwords and cookies included. Downloading one needs an API key
with `trace:read` as well as `job:read`; without it, `download` and `download_url` raise
`PermissionDeniedError`. Keep the file as you would a password.
`download` writes the file only once its size and SHA-256 match, and sends no API
key to storage. On Linux and macOS the file is readable only by your user. A link from `download_url` grants access by itself for five
minutes: treat it as a secret.

Links point at the storage address the control plane itself uses. A client that
cannot reach that address cannot download.

## Not covered

Registering, draining or disabling workers, disabling workflows, video, uploads
and an async client.
