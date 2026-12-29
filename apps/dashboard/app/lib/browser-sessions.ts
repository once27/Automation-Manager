// Persistent browser sessions (ADR-0020) in plain words: what state one is in, what became of each run, and what reset
// and revoke ask before they do it. "Session" alone would read as a login to the dashboard, so the file says which.
// No runtime imports, so tests can load this file directly.
import type { Answer, Offer } from "./actions";
import type { BrowserSessionRow, SessionRun } from "./types";

export const WHAT_IT_IS =
  "A browser session is a saved login to named websites: the cookies and website storage that a job leaves behind, " +
  "kept encrypted so that a later job can start already logged in. Only the workflows it lists may use it, one job " +
  "at a time. This page never shows what is saved.";

/** The dashboard cannot ask the API whether sessions are set up, so it says where that would show. */
export const NONE_YET =
  "There are no browser sessions yet. An administrator makes one through the API (POST /api/v1/sessions). If the API " +
  "answers SESSIONS_DISABLED, sessions are off on this server: it has no session key file or no artifact storage.";

export const API_TOO_OLD = "This BrowserFleet API has no browser sessions. Upgrade it to use them.";

export type Tone = "neutral" | "info" | "success" | "warn" | "unknown";

const STATES: Record<string, { word: string; tone: Tone }> = {
  available: { word: "Ready", tone: "success" },
  in_use: { word: "In use", tone: "info" },
  needs_reset: { word: "Needs reset", tone: "warn" },
  revoked: { word: "Revoked", tone: "neutral" },
  expired: { word: "Expired", tone: "neutral" },
};

/** The API's text only selects an entry. */
export function sessionState(status: string | null): { word: string; tone: Tone } {
  return status !== null && Object.hasOwn(STATES, status) ? STATES[status] : { word: "Unknown", tone: "unknown" };
}

/** A length of time the API gives in seconds, in the largest unit that says it exactly. */
export function timeSpan(seconds: number | null): string | null {
  if (seconds === null || !Number.isSafeInteger(seconds) || seconds <= 0) return null;
  const [size, unit] = seconds % 86_400 === 0 ? [86_400, "day"] : seconds % 3600 === 0 ? [3600, "hour"] : seconds % 60 === 0 ? [60, "minute"] : [1, "second"];
  const count = seconds / size;
  return `${count} ${unit}${count === 1 ? "" : "s"}`;
}

/** What the state means for jobs, and what can be done about it. */
export function hasEnded(status: string | null): boolean {
  return status === "revoked" || status === "expired";
}

/** The end that comes first: unused too long, or the end of its lifetime. */
export function nextEnd(row: BrowserSessionRow): { at: string | null; why: string } {
  const idle = row.idle_expires_at;
  return idle !== null && row.expires_at !== null && Date.parse(idle) < Date.parse(row.expires_at)
    ? { at: idle, why: "if not used before then" }
    : { at: row.expires_at, why: "at the latest" };
}

export function stateExplained(row: BrowserSessionRow): string {
  switch (row.status) {
    case "available":
      return row.state_version === null
        ? "A job can use it. Nothing is saved yet, so the next run starts logged out and saves its login if it succeeds."
        : "A job can use it, and starts with the saved login.";
    case "in_use":
      return "A job has it now. Other jobs that name it wait until that run has ended.";
    case "needs_reset":
      return (
        "A run could not open or read the saved state. So that no other job runs with a broken login, new jobs that " +
        "name this session are refused and waiting ones fail. Reset it to use it again: the next run then starts logged out."
      );
    case "revoked":
      return "It was revoked. No job can use it again, and its saved state can no longer be read.";
    case "expired": {
      const idle = timeSpan(row.idle_timeout_seconds);
      return `It has ended: its longest lifetime passed, or no job used it for ${idle ?? "too long"}. No job can use it again. Make a new session.`;
    }
    default:
      return "This dashboard does not know this state.";
  }
}

/** Why a run that succeeded sent no new state. */
const NOT_SENT: Record<string, string> = {
  shutdown: "the worker was shutting down",
  capture_failed: "the worker could not read the state from the browser",
  too_large: "the state was larger than the server accepts",
  upload_failed: "the upload failed",
  timeout: "saving took too long",
};

const OUTCOMES: Record<string, string> = {
  saved: "Saved a new state.",
  unchanged: "There was nothing new to save.",
  run_failed: "The run did not succeed, so nothing from it was saved.",
  not_sent: "The run succeeded, but its state was not saved.",
  refused: "What the run uploaded could not be accepted, so it was not saved.",
  superseded: "The session was reset or revoked during the run, or its lifetime ended, so what it saved was thrown away.",
  lost: "Its worker stopped answering, so nothing from it was saved.",
};

/** What became of one run's state, as a sentence. */
export function runOutcome({ status, outcome, not_saved_reason: reason, saved_version: version }: SessionRun): string {
  if (outcome === null) return status === "active" ? "Has the session now." : "Not known.";
  if (outcome === "saved" && version !== null) return `Saved a new state (version ${version}).`;
  if (outcome === "not_sent" && reason !== null && Object.hasOwn(NOT_SENT, reason)) {
    return `The run succeeded, but its state was not saved: ${NOT_SENT[reason]}.`;
  }
  return Object.hasOwn(OUTCOMES, outcome) ? OUTCOMES[outcome] : "It ended in a way this dashboard does not know.";
}

const NOT_LOGGED_OUT = "It does not log you out at the website. Do that there too.";

/** The buttons of one session, for somebody with `session:write`. The API checks that again. */
export function sessionOffers(row: BrowserSessionRow): Offer[] {
  const { id, status, current_job_id: job } = row;
  const name = row.name ?? id;
  const busy = job !== null;
  const common = {
    state: `${status ?? ""} ${job ?? ""}`,
    bad: true,
    instead: null,
    path: `/actions/sessions/${id}`,
  };
  if (status === "revoked") {
    // The API takes a repeated revoke, and that asks the run to stop if the first request did not get that far.
    return busy
      ? [
          {
            ...common,
            id: "revoke",
            label: "Ask the run to stop again",
            question: `Ask the run that has “${name}” to stop?`,
            told: ["The session is revoked already, but a job still has it. This asks its worker again to stop."],
            confirm: "Ask it to stop",
            body: { action: "revoke" },
          },
        ]
      : [];
  }
  if (status !== "available" && status !== "in_use" && status !== "needs_reset") return [];
  return [
    {
      ...common,
      id: "reset",
      label: "Reset",
      question: `Reset the session “${name}”?`,
      told: [
        row.state_version === null
          ? "Nothing is saved now."
          : "The saved cookies and website storage are thrown away for good.",
        "The next run starts logged out, so it has to be able to log in by itself. The session, its websites and its workflows stay.",
        ...(busy ? ["A job has it now. That run goes on, but what it saves is thrown away."] : []),
        ...(status === "needs_reset" ? ["Jobs that already failed because of this are not run again by themselves."] : []),
      ],
      confirm: "Reset the session",
      body: { action: "reset" },
    },
    {
      ...common,
      id: "revoke",
      label: "Revoke",
      question: `Revoke the session “${name}”?`,
      told: [
        "It ends for good: no job can use it again, its saved state can no longer be read, and this cannot be undone. Its name stays taken.",
        busy ? "The run that has it is asked to stop, and jobs waiting for it fail." : "Jobs waiting for it fail.",
        NOT_LOGGED_OUT,
      ],
      confirm: "Revoke the session",
      body: { action: "revoke" },
    },
  ];
}

export type SessionChange = "reset" | "revoke";

/** Exactly what a button can send, or undefined. */
export function parseSessionChange(value: unknown): SessionChange | undefined {
  if (typeof value !== "object" || value === null || Object.keys(value).join() !== "action") return undefined;
  const { action } = value as Record<string, unknown>;
  return action === "reset" || action === "revoke" ? action : undefined;
}

export const SESSION_DONE: Record<SessionChange, Answer> = {
  reset: { outcome: "done", message: "Done: the saved state was thrown away. The next run starts logged out." },
  revoke: { outcome: "done", message: `Done: the session is revoked. ${NOT_LOGGED_OUT}` },
};
export const SESSION_OVER: Answer = {
  outcome: "changed",
  message: "The session is revoked or has expired by now, so there is nothing to reset. Nothing was changed.",
};
export const SESSION_NOT_ACCEPTED: Answer = { outcome: "refused", message: "The API did not accept this. Nothing was changed." };
