---
name: wrap-up
description: End-of-session review for the BrowserFleet project. Lists what was learned and done in the session, and says whether CLAUDE.md, the docs/ files, LOCAL_DEVELOPMENT.md, the work-log handoff, or the agent and skill files are now stale or missing something. Use this whenever the user says they are wrapping up, closing or ending the session, done for the day, "let's continue next session", or asks "what did we learn" or "do we need to update the docs / claude.md / agent files", even if they don't say "wrap-up".
---

# Wrap up a session

The next session starts from what's written down: `CLAUDE.md`, the docs and `work-log/`. Anything learned today that isn't written down gets rediscovered at a cost. Anything written down that's no longer true gets believed, which is worse. This review catches both before the chat is gone.

## 1. Collect the learnings

Go back through the whole conversation and note:

- **Changes to the system:** new or changed routes, protocol messages, migrations, models, CLI commands, env vars, CI steps, startup behavior, tests, agents or skills.
- **Facts discovered:** how something actually behaves, especially where it differed from expectations. Examples: Alembic, SQLAlchemy sessions, Docker Compose ports, pytest skipping, GitHub Actions, and Next.js rewriting tracked files.
- **Audit and phase state:** gaps found, fixed, withdrawn or still open, and acceptance criteria that changed status.
- **Corrections and preferences from the owner:** how they want work done. Example: "no Generated with Claude Code line in PRs".
- **Open items:** unfinished steps, uncommitted work, unverified claims (for example, a hosted CI run not yet seen), and decisions waiting on the owner.

Keep only what would change what someone does next time. Leave out one-off details and anything obvious from reading the code.

Mark each item **verified** (seen in code, command output or real behavior) or **not checked**. A guess must not become a documented fact. That is the same rule the `gap-finder` agent follows.

## 2. Compare with what's already written

Read or grep the current files before calling anything missing or stale. Another session, or the owner, may have edited them.

| File | What belongs there |
|---|---|
| `CLAUDE.md` (tracked) | Working rules, commands, architecture overview, **phase status**, commit/security rules |
| `docs/architecture/BROWSERFLEET_PHASES.md` | Per-phase tasks, acceptance criteria, exit gates, "Status and evidence" with real check results |
| `docs/architecture/BROWSERFLEET_ARCHITECTURE.md` | Intended design. Record a deliberate deviation as an ADR, not an edit here |
| `docs/decisions/*.md` | ADRs for architecture decisions and accepted deviations |
| `docs/api/API_ENDPOINTS.md` | The implemented HTTP and WebSocket contract |
| `docs/architecture/PHASE1_DATABASE_ERD.md` | Tables and relationships (currently Phase 1 only) |
| `LOCAL_DEVELOPMENT.md` | The owner's copy-and-run guide: exact commands, env vars, expected results |
| `README.md` | Project summary and layout |
| `work-log/<date>-<task>.md` | One record per task: plan, actions, files, checks, open items |
| `work-log/<date>-*-handoff.md` | What the next session should start from (fixed, remaining, open questions, first steps) |
| `.claude/agents/gap-finder.md` | How the audit agent behaves |
| `.claude/skills/*/SKILL.md` | Repeatable procedures (`git-pr`, `wrap-up`) |
| Claude's memory | Owner preferences and feedback that apply beyond this repo's docs |

Also look for lines that today's work made **wrong**. Examples: a phase still marked "pending" after it merged; "the API starts without a database" after a startup check was added; a test count that changed. These matter more than missing notes.

Apart from `CLAUDE.md` and `.claude/`, these files are git-ignored by owner preference (`*.md`, `docs/`, `work-log/`), so these files exist only in this checkout. That's expected; don't propose committing them.

## 3. Report, then wait

Use this shape, short enough to read in a minute:

```markdown
## What we did
- ...

## Learnings
- ... (verified / not checked)

## Docs to update
| File | Change | Why |
|---|---|---|

## Still open
- ... (include uncommitted work and anything waiting on the owner)
```

If nothing needs updating, say so and drop the table. Don't invent updates to fill it.

End by asking whether to make the updates. Edit only after the owner agrees. If they pick some, make only those. If the session will continue later and no handoff record exists, offer to write one in `work-log/`.

## While editing

- Change the stale line itself; don't add a second, contradicting one.
- Date facts that go out of date, such as test counts, migration heads and phase state.
- Keep the phase-status wording precise: planned, implemented, tested and released are different milestones.
- Leave out credentials, API keys, worker secrets and `.env` values.
- Don't run git. `CLAUDE.md` reserves commits and pushes for the owner's request.
