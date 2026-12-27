// A job's result as text to show, and the words for every reason why there is none. A result can hold text from any
// web page, so nothing in it is believed: it is text, and no part of it selects a link or a class. No runtime
// imports, so tests can load this file directly.

import type { JobDetail, JobResult } from "./types";

export const MAX_VALUES = 200;
export const MAX_CHARACTERS = 20_000;

/** The row "Result" on the job page. Null when there is nothing to say: the job did not succeed, or the API is too old. */
export function resultRow(
  job: Pick<JobDetail, "status" | "result_access" | "result_withheld">,
): { note: string; open: boolean } | null {
  if (job.status !== "SUCCEEDED" || job.result_access === null) return null;
  if (job.result_withheld) return { note: "Restricted: your access does not include it.", open: false };
  if (job.result_access === "not_said") {
    return { note: "Nobody has said yet who may see this workflow’s results.", open: false };
  }
  return { note: `What the workflow returned.${job.result_access === "restricted" ? " Its results are restricted." : ""}`, open: true };
}

export type Told = {
  told: string;
  lead?: string;
  /** A command that ends the last sentence of `lead`. */
  command?: string;
};

export const API_TOO_OLD: Told = {
  told: "This BrowserFleet API is too old to give out a result on its own.",
  lead: "Upgrade it first.",
};

const GOING_ON: Record<string, string> = {
  QUEUED: "waiting for a worker",
  DISPATCHED: "on its way to a worker",
  RUNNING: "running",
  CANCEL_REQUESTED: "being stopped",
  RETRY_PENDING: "waiting to be tried again",
};

const ENDED_WITHOUT: Record<string, string> = {
  FAILED: "it failed",
  TIMED_OUT: "it ran out of time",
  CANCELLED: "it was cancelled",
};

const listed = (words: Record<string, string>, status: string | null): string | null =>
  status !== null && Object.hasOwn(words, status) ? words[status] : null;

/** Why no values are shown, or null when there are some. `login` is whether people log in to this dashboard. */
export function withoutValues(found: JobResult, login: boolean): Told | null {
  if (found.withheld) {
    return login
      ? {
          told: "You cannot see this result.",
          lead: "The job has one, but the results of this workflow version are restricted, and your access does not include them. It needs the right “result:read”. Ask whoever runs BrowserFleet for you.",
        }
      : {
          told: "This result is restricted.",
          lead: "The dashboard uses one key for everybody who opens it, and that key does not have the right “result:read”. Read the result with your own key through the API.",
        };
  }
  if (!found.exists) {
    if (found.status === "SUCCEEDED") return { told: "The job succeeded, but no result is stored for it." };
    const ended = listed(ENDED_WITHOUT, found.status);
    if (ended !== null) {
      return {
        told: `This job has no result, because ${ended}.`,
        lead: `If its worker reported a result after that, it is not shown here; the API gives it with the attempt${
          found.result_access === "restricted" ? ", to those with the right “result:read”" : ""
        }.`,
      };
    }
    const now = listed(GOING_ON, found.status);
    return now === null
      ? { told: "There is no result.", lead: "This dashboard does not know the state that the job is in." }
      : { told: "There is no result yet.", lead: `The job is still ${now}.` };
  }
  if (found.values === null) {
    return {
      told: "This result is not shown.",
      lead: "Nobody has said yet who may see the results of this workflow version, so the dashboard does not show them. Whoever runs BrowserFleet can say it with the command",
      command: "set-workflow-result-access",
    };
  }
  return Object.keys(found.values).length === 0 ? { told: "The workflow returned an empty result." } : null;
}

export type ResultValue = {
  name: string;
  /** Null for a value that is null. */
  text: string | null;
  /** A list or an object, written as JSON. */
  json: boolean;
  /** Only the first `MAX_CHARACTERS` are in `text`. */
  cut: boolean;
  /** It holds a number that JavaScript rounds. */
  rounded: boolean;
};

/** The first `MAX_VALUES` named values, and how many there are. */
export function readResult(values: Record<string, unknown>): { shown: ResultValue[]; total: number } {
  const names = Object.keys(values);
  return { shown: names.slice(0, MAX_VALUES).map((name) => readValue(name, values[name])), total: names.length };
}

function readValue(name: string, value: unknown): ResultValue {
  const json = typeof value === "object" && value !== null;
  const whole = value === null || value === undefined ? null : json ? asJson(value) : String(value);
  const cut = whole !== null && whole.length > MAX_CHARACTERS;
  return { name, text: cut ? firstPart(whole) : whole, json, cut, rounded: holdsRounded(value) };
}

function asJson(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return "[This value cannot be shown here. Read it through the API.]"; // nested too deeply
  }
}

/** Never ends in the middle of a character that takes two places, such as an emoji. */
function firstPart(text: string): string {
  return text.slice(0, MAX_CHARACTERS).replace(/[\uD800-\uDBFF]$/, "");
}

function holdsRounded(value: unknown): boolean {
  const left: unknown[] = [value];
  while (left.length > 0) {
    const next = left.pop();
    if (typeof next === "number" && Math.abs(next) > Number.MAX_SAFE_INTEGER) return true;
    if (typeof next === "object" && next !== null) for (const part of Object.values(next)) left.push(part);
  }
  return false;
}
