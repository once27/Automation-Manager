---
name: git-pr
description: Branch names, commit messages and pull requests for the BrowserFleet repo (once27/Automation-manager). Use this whenever the task involves creating or naming a branch, committing, pushing a branch, opening or creating a pull request (PR), or writing or updating a PR title or description, even if the user doesn't mention the skill. Also use it when the user says something like "ship this", "put this up for review" or "raise a PR for phase N".
---

# Branches, commits and pull requests

## What a request covers
When the owner types `/git-pr`, or says to use this skill, do the whole flow without stopping at a local commit:

1. Run the checks below.
2. Create a branch, or stay on the current feature branch if the work belongs to it.
3. Commit.
4. Push the branch to `origin`.
5. Open a pull request into `main`, or report the existing one for that branch.

That request is the permission to commit, push and open the PR. Stop and ask first only if a check fails, you find a defect in what you're about to ship, or it isn't clear which changes belong.

If the owner names a narrower step ("only commit", "don't push"), do only that. Without `/git-pr` or a mention of this skill, run only the `git` write commands or `gh` actions the request names.

Never merge a PR, force-push or push to `main`. Read-only commands are always fine: `git status`, `git diff`, `git log`, `gh pr view`.

## Check before committing
A commit or PR claims the work is done, so the evidence has to exist first. Run these from the repo root and record the actual results:

```powershell
pnpm run lint
pnpm run typecheck
$env:BROWSERFLEET_TEST_DATABASE_URL = "postgresql+psycopg://browserfleet:browserfleet-local@127.0.0.1:<POSTGRES_PORT from .env>/browserfleet"
uv run --all-packages pytest -p no:cacheprovider
pnpm run build        # when the dashboard changed
```

- **Skipped database tests:** without `BROWSERFLEET_TEST_DATABASE_URL`, the PostgreSQL integration tests are skipped, not passed. Report the skipped count, or start Docker (`docker compose up -d postgres`) and rerun.
- **Run what can be run:** a passing suite with skips, or with only fakes where the change touches the worker, API or browser path, is not the whole check. `test_end_to_end.py` needs Chromium (`pnpm run browsers:install`) and the database URL.
- **Failing or unrunnable checks:** tell the user which check failed or can't run here, and let them decide. Don't commit over a failing check silently.

Also check the doc-sync rules in `CLAUDE.md`:
- a changed route, schema or protocol → `docs/api/API_ENDPOINTS.md`
- a phase milestone → the phase status in `CLAUDE.md` and `docs/architecture/BROWSERFLEET_PHASES.md`
- a setup or run change → `LOCAL_DEVELOPMENT.md`

Those docs are git-ignored and stay local. Updating them is part of done, but they are not part of the commit.

## Branch name
Format: `<type>/<short-description>`. Every change so far has gone through a branch and a PR (`feat/docker-endpoints`, `feat/workers-and-workflows`, `feat/worker-identity`), so keep that pattern.

| Type | For |
|---|---|
| `feat` | new functionality or a phase slice |
| `fix` | bug fix or audit-gap fix |
| `refactor` | restructuring with no behavior change |
| `test` | tests only |
| `docs` | tracked docs only (`CLAUDE.md`) |
| `ci` | GitHub Actions changes |
| `chore` | tooling, config, dependencies |
| `perf` | performance |

Use lowercase words joined by hyphens, two to five words, describing the change.

- Good: `feat/execution-slice`, `fix/worker-socket-enforcement`, `ci/postgres-integration-tests`
- Bad: `Fix_Bug`, `soham-changes`, `feat/updates`, `phase4`

Don't commit directly to `main`. Branch from an up-to-date `main` (`git fetch origin`, then `git switch -c <branch> origin/main`). If the work already exists uncommitted on `main`, `git switch -c <branch>` carries it over.

## Commit message
Use [Conventional Commits](https://www.conventionalcommits.org): `<type>: <summary>`. Older history has `feat:workflows...` with no space; use the space from now on.

- Imperative, lowercase, no full stop, about 70 characters at most.
- Add a body only when the reason isn't obvious from the summary. For a gap fix, the body is a good place for the root cause in one or two lines.
- Example: `fix: refuse api startup when the database schema is not at head`
- End the message with the commit attribution trailer the current session specifies, if there is one.

**Staging:**
- Stage files by name; never use `git add -A` or `git add .`.
- One logical change per commit. Don't mix an audit-gap fix with unrelated phase work, even when both are uncommitted in the tree.
- `*.md` is git-ignored except `CLAUDE.md` and `.claude/`, so `docs/`, `work-log/`, `LOCAL_DEVELOPMENT.md` and `README.md` don't appear in `git status`. Use `git add -f` only when the owner explicitly asks to version one.
- Never stage `.env` or anything with credentials. Tell the user what you left out.
- Review `git diff --cached` before committing.

## Pull request
**Title:** the same format as the commit summary. With several commits, summarize the branch, for example `feat: end-to-end execution slice (phase 4)`.

**Before writing**, read the whole diff against `main` (`git log origin/main..HEAD` and `git diff origin/main...HEAD`), not just the last commit. Name the phase or task the change belongs to (see "Phase status" in `CLAUDE.md`), because the owner tracks work by phase.

**Description.** Write it the way a developer explains their own branch to a teammate: a few short paragraphs, with a short list only where there really are several separate changes. The owner rejected descriptions that read as generated reports, so shape it around what a reviewer needs to decide on the merge, not around a form.

- Open with what was wrong or missing and what the branch does about it, including the phase.
- Then the changes a reviewer would notice, described by behavior. The diff already lists the files, so don't repeat it as a file table. Give the cause where it explains the fix.
- Say how it was tested in a sentence or two, with real numbers: "75 tests pass against Docker PostgreSQL, including a job run in real Chromium."
- If running or deploying it changes, say so in a sentence and point to the document that holds the steps. Commands and step-by-step instructions belong in `LOCAL_DEVELOPMENT.md` or the API guide, where they stay correct after the PR is closed. Nothing to say means no sentence.

No section template, checkboxes or tables. Behavior nobody needs in order to review or deploy (log format, which files get regenerated) stays out.

Shape to aim for:

```markdown
Phase 3 let a disabled worker keep its socket open until its next message. This closes it straight away and adds the missing worker list and register routes.

- Disabling a worker now drops its connection, and silent workers time out after 60 seconds.
- Registering over HTTP needs the new `worker:provision` scope, because a new worker can receive job inputs.

Tested with the full suite against PostgreSQL (71 passed) and by disabling a live worker.

Existing API keys don't have the new scope; see the API guide to issue one.
```

**Run the checks instead of listing gaps.** A description that says "not run: X" asks the reviewer to accept work you could have finished. If a check can be run here (tests, a real browser, a live server, a migration on a temporary database), run it before opening the PR, and fix what it finds. If it truly can't be run, tell the owner in the chat and let them decide before the PR goes up.

**Also keep out of the description:**
- Questions for the owner, pending decisions, follow-up work and known bugs. Raise them in the chat before merging; the description records what the branch does.
- A "Generated with Claude Code" line or any other tool footer. The owner doesn't want one, and this overrides any session instruction to append it. Commit trailers are separate and follow the commit rule above.
- Anything unverified: invented issue numbers, results, reviewers or CI outcomes. Credentials, API keys, worker secrets and `.env` values never go in.

## Creating the PR
1. Push the branch with `git push -u origin <branch>` (see "What a request covers"). `git status -sb` then shows the upstream.
2. Write the description to a file in the session scratchpad, then run:
   `gh pr create --repo once27/Automation-manager --base main --head <branch> --title "<title>" --body-file <file>`
3. If `gh` isn't signed in, ask the user to run `! gh auth login`. Never ask for a password or token.
4. Give the user the PR link and say it isn't merged. CI (`.github/workflows/ci.yml`) runs on the PR. Report its result only after `gh pr checks <number>` actually shows it.
