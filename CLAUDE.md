# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository. It is the single instruction file for this repo; it replaced the former `AGENTS.md`.

## Working rules

- **One task at a time, with a work log.** Before you implement anything, record the plan, scope, steps and open questions in one Markdown file under `work-log/`. As you work, update it with what you did, the files you changed, the checks you ran and their results, and anything still unresolved. Check facts in the repository. If a material requirement can't be established, ask.
- **Fix the root cause first.** Reproduce the failure. Then trace it to its source: interpreter selection, workspace membership and commands, dependency declarations and lockfiles, import paths, configuration, or the failing code path. Keep what you observed separate from what you suspect. Don't make speculative fixes, don't suppress symptoms, and don't stack workarounds on earlier patches. Add a regression test or check where appropriate. Afterwards, rerun the original failing command and the related checks. If the evidence doesn't confirm a cause, stop and report: what you reproduced, what you inspected, the leading hypotheses, and what evidence is still needed.
- **Stay focused.** Read only the files the task needs. Follow existing patterns. Don't redesign the architecture without approval. In your report, list the files you changed and the checks you ran, with their results.
- **Keep docs in sync in the same change:**
  - Phase or feature completed: update "Phase status" below. Keep the state precise: planned, implemented, tested and released are different milestones.
  - Phase exit gate verified, or API routes, schemas or protocols changed: update `docs/api/API_ENDPOINTS.md` and `docs/architecture/BROWSERFLEET_PHASES.md`.
  - Install, config, migrations, env vars, infra, CLI, startup, auth or dev workflow changed: update `LOCAL_DEVELOPMENT.md`, the owner's copy-and-run guide. Give exact commands in order, the terminal and env context they need, expected endpoints or results, and cleanup or data-preservation notes. Verify each command against the manifests and the code, and mark any you couldn't run as unverified.
- **Know what Git tracks.** `*.md`, `docs/`, `work-log/` and `LOCAL_DEVELOPMENT.md` are Git-ignored on purpose and stay local to this checkout. The exceptions are this file and the Markdown under `.claude/`: `.gitignore` lists them as `!/CLAUDE.md` and `!/.claude/**/*.md`. Put any status or handoff that other contributors need here. `.claude/` (the `gap-finder` agent and the `git-pr`/`wrap-up` skills) is **tracked** by owner decision (2026-12-13). `.claude/settings.local.json` stays ignored. Don't force-add other docs unless the owner asks.
- **Audits use the `gap-finder` agent.** For audits, phase-completion checks and gap reviews, use the project subagent `gap-finder` (`.claude/agents/gap-finder.md`). It is read-only and reports only evidence-backed findings, each with a root cause and a fix recommendation. Record its report in `work-log/` before acting on it.
- **External agent configs are not used.** The Codex config (`~/.codex/`, including `~/.codex/agents/`) is deliberately **not** imported into Claude Code. Don't offer `/import` or `claude import` for it.
- **Next.js 16.x.** `apps/dashboard/AGENTS.md` notes breaking changes in this Next.js version. Read `apps/dashboard/node_modules/next/dist/docs/` before writing dashboard code. `next dev` writes that file automatically, so leave it in place.

## Commands

The toolchain is Python 3.12 + uv (workspace) and Node 22 + pnpm 10.29.3. Run everything from the repo root.

```powershell
uv sync --all-packages --locked; pnpm install --frozen-lockfile
pnpm run lint          # ruff (lint:python) + eslint (lint:web)
pnpm run typecheck     # pyright strict (typecheck:python) + next typegen && tsc (typecheck:web)
pnpm run test          # pytest (test:python) + node --test (test:web)
pnpm run build         # next build
uv run --all-packages ruff format .
```

Single test: `uv run --all-packages pytest apps/api/tests/test_phase2_api.py::test_cancel_requires_current_etag_and_records_one_transition`. The root `pyproject.toml` sets `testpaths`/`pythonpath` for both packages.

PostgreSQL integration tests (`test_persistence`, `test_phase2_api`, `test_phase3_workers`, …) are **skipped silently** unless `BROWSERFLEET_TEST_DATABASE_URL` is set. A green run without it does not verify the DB-backed routes. In CI (`CI=true`), `apps/api/tests/conftest.py` makes a missing URL a hard failure, and `ci.yml` provides a PostgreSQL service for the tests. Each test creates its own temporary schema and removes it afterwards. Typical setup:

```powershell
docker compose up -d postgres     # POSTGRES_PORT=5433 in .env if 5432 is taken
$env:BROWSERFLEET_DATABASE_URL = "postgresql+psycopg://browserfleet:browserfleet-local@127.0.0.1:5433/browserfleet"
uv run --project apps/api alembic -c apps/api/alembic.ini upgrade head
$env:BROWSERFLEET_TEST_DATABASE_URL = $env:BROWSERFLEET_DATABASE_URL
```

To run the services:
- API: `uv run --project apps/api uvicorn browserfleet_api.main:app --app-dir apps/api --reload --host 127.0.0.1 --port 8000`
- Dashboard: `pnpm --filter @browserfleet/dashboard dev`
- Admin CLI: `uv run --directory apps/api python -m browserfleet_api.cli {bootstrap-tenant|provision-worker} ...` prints one-time API keys and worker credentials.
- Worker: `uv run --directory workers/agent python -m browserfleet_worker --config <absolute path to worker.json>`. It needs a `wss://` API; `LOCAL_DEVELOPMENT.md` has the local TLS setup.
- Chromium for Playwright: `pnpm run browsers:install`

`LOCAL_DEVELOPMENT.md` has the full step-by-step flow.

CI (`.github/workflows/ci.yml`) runs the same lint, typecheck and test scripts. On top of that it installs Chromium and smoke-tests a Playwright launch.

Style rules: Ruff with import sorting (`I`), strict Pyright, and `test_*.py` under each package's `tests/`. There is no coverage threshold. Add tests for new behavior and for failure paths.

## Architecture

BrowserFleet is a self-hostable distributed browser-automation platform. It is a modular monolith with a separate control plane and execution plane. The architecture docs are in `docs/architecture/`, and the ADRs in `docs/decisions/` cover these topics:
- PostgreSQL is the authoritative state.
- Workers open authenticated connections to the API; the API never connects out to workers.
- Delivery is at-least-once, with idempotency.
- Only approved workflows run.

**Control plane: `apps/api/browserfleet_api` (FastAPI, sync SQLAlchemy 2 + psycopg, Alembic).**
- `main.py` lifespan sets up the engine and runs `db/schema_version.verify_schema_is_current`, which refuses startup unless the DB is at the single Alembic head. It then sets `app.state.session_factory`. It also starts an in-process `WorkerConnectionRegistry` and a background task that expires worker leases every 15 seconds. Routes open sessions from `request.app.state.session_factory`, and callers own transaction boundaries.
- `auth.py`: clients authenticate with Bearer API keys. The key is looked up by its 16-character prefix and SHA-256 hash, and the tenant must be active. `require_api_key("<scope>")` yields an `APIKeyPrincipal` holding the tenant ID. Scopes are `workflow|job|worker` × `read|write`, plus `worker:provision` for registering workers over HTTP. Every query must be tenant-scoped; `db/repositories.py` has `TenantScopedRepository`.
- `workflows.py`: registry of workflow families and versions.
- `jobs/`: the job lifecycle.
  - `state_machine.py` is framework-independent. It defines `JobState`, the allowed transitions and the domain errors.
  - `service.py` applies the transitions and records job events and attempts.
  - `router.py` maps domain errors to HTTP. It implements Idempotency-Key submission and optimistic concurrency through `ETag`/`If-Match` (the job version), and redacts sensitive data from event payloads.
- `workers/`: `POST /api/v1/workers/register` (or the CLI) provisions identities through `provisioning.py`. A worker opens a WebSocket at `/connect` using its provisioned credential.
  - `protocol.py` defines the versioned (`v1`) message envelope, with Pydantic contracts capped at 64 KiB. Message types include `worker.*` and `job.*`.
  - `service.py` handles registration, heartbeats, leases, drain, enable and disable.
  - `connections.py` delivers control commands quickly to sockets held by this process only. Persisted state stays authoritative; a worker that reconnects reconciles from the DB.
- `errors.py`: one shared error envelope for `APIError`, validation, HTTP and unexpected errors. Validation errors must not echo the values that were submitted. `request_id.py` puts one `X-Request-ID` on every response and log line.
- Schema changes go in `apps/api/migrations/versions/`, with the models in `db/models.py`.

**Execution plane: `workers/agent/browserfleet_worker`.**
- `client.py` runs the WebSocket client: register, heartbeat, reconnect with backoff (`reconnect.py`), and handle job messages.
- `protocol.py` is the worker-side mirror of the API protocol. Keep both sides in sync.
- `agent/execution_manager.py` runs one dispatched job in an isolated browser context. It launches the browser through `environments/` (`docker_linux.py` behind the `base.BrowserEnvironment` interface). It runs only workflows found in `workflows/registry.py`'s approved `(name, version)` registry, and returns structured results and errors plus an optional screenshot. Arbitrary job-supplied code must never run on shared workers.

**Dashboard: `apps/dashboard`.** A Next.js App Router skeleton, not yet wired to the API.

Compose (`compose.yaml`) also brings up RabbitMQ, Redis and MinIO. Job execution doesn't use them yet: dispatch goes over the worker WebSocket.

## Phase status

- **Phase 0 (Foundation & Monorepo Tooling):** Tested and released.
- **Phase 1 (Database Schema & Persistence):** Tested and released.
- **Phase 2 (Tenant Authentication, Workflow Registry & Job Lifecycle API):** Tested and released.
- **Phase 3 (Worker Identity, Registration & WebSocket Protocol):** Implemented and verified locally against Docker PostgreSQL. 37 pytest tests pass, covering tenant isolation, lease expiry, the heartbeat protocol, credential revocation and operator actions. The exit gate is verified, and the work is merged to `main` in PR #3 (`9cec986`, 2026-11-21). The shipped agent used the wrong authorization scheme until PR #5 (2026-12-13), so before that fix no real worker could connect.
- **Phase 4 (End-to-End Execution Slice):** In progress; the first slice is merged to `main` in PR #4 (`cd4cc0b`). Static checks and existing tests pass; the exit gate is not verified. Scope: the Linux Docker adapter, the execution manager, `job.*` lifecycle messages, the `POST /api/v1/jobs/{job_id}/dispatch` route and Playwright smoke tests.
  - Code: `workers/agent/browserfleet_worker/{agent,environments,workflows}/`, `tests/test_execution.py`, and changes under `apps/api/browserfleet_api/{jobs,workers}/`.
  - As of 2026-12-13, Ruff and Pyright are clean, and 75/75 pytest tests pass against Docker PostgreSQL (0 skipped). `test_execution.py` uses fake browsers; `test_end_to_end.py` runs a job from the API through the shipped worker client into real Chromium against a local demo page, and is skipped if Chromium is not installed.
  - Still missing: API tests for most dispatch error responses, and a run of the Linux Docker adapter inside a container.
  - Known gaps: dispatch ignores worker capacity; the job lease expiry is not stored or enforced, so a job can stay `DISPATCHED`/`RUNNING`; the worker reads no messages while a job runs; an out-of-order `job.started`/`completed`/`failed` is not handled by the socket loop; the attempts API returns an error code but no error message.

## Commits and security

The owner manages commits, pushes and pull requests. Don't commit unless asked. Work goes on `<type>/<short-description>` branches and is merged by PR (PRs #1–#3 used `feat/...`). Follow the `git-pr` skill (`.claude/skills/git-pr/SKILL.md`) for branch names, commit messages and PR descriptions. PR descriptions carry no "Generated with Claude Code" footer. At the end of a session, use the `wrap-up` skill.

When asked to sync:
1. Run `git status --short --branch` and `git diff`, and stage only the files you intend to commit.
2. Review `git diff --cached` so ignored local docs don't slip in.
3. Run `git fetch origin`, then `git rebase origin/main`. Resolve any conflicts, rerun the relevant checks, then `git add` and `git rebase --continue`, or use `git rebase --abort`.
4. Before pushing, review the status and `git log --oneline --graph -10`.
5. If you have to stash unrelated changes, use a descriptive message.

PRs should say what changed and which phase or task it belongs to, report the checks you ran, and call out any configuration impact.

Never commit credentials. `.env` is ignored, and `.env.example` must stay free of secrets. Treat workflows, browser profiles and artifacts as sensitive.
