// The sentences about a whole fleet and about one pool, and how many jobs a worker may hold. No runtime imports, so
// tests can load this file directly: what a status or a heartbeat means is decided by the caller (`worker-view.ts`).

import type { Worker } from "./types";

/** The scheduler's own ceiling: `MAX_WORKER_CONCURRENCY` in the API's `scheduler/capacity.py`. */
const MOST = 100;

/**
 * How many jobs the scheduler gives this worker at once: what it was registered for, or less if it offers less
 * (`capacity_limit` in the API). Null when the API did not say.
 */
export function slotsOf({ max_concurrency: registered, capabilities }: Pick<Worker, "max_concurrency" | "capabilities">): number | null {
  if (registered === null) return null;
  const offered = capabilities.max_concurrency;
  const less = typeof offered === "number" && Number.isInteger(offered) && offered >= 1 ? offered : registered;
  return Math.max(0, Math.min(registered, less, MOST));
}

const jobs = (count: number) => (count === 1 ? "1 job" : `${count} jobs`);

type Answering = { answers: boolean; active: number | null };

/** The sentence beside "Workers". The jobs are those of the workers that answer; unknown as soon as one count is. */
export function fleetSay(workers: readonly Answering[], capped: boolean): string {
  const all = workers.length;
  if (all === 0) return "";
  const answering = workers.filter(({ answers }) => answers);
  const count = answering.length;
  const said = capped
    ? `Only the first ${all} are shown. ${count} of them ${count === 1 ? "answers" : "answer"}.`
    : all === 1
      ? `The only worker ${count === 1 ? "answers" : "does not answer"}.`
      : count === all
        ? `All ${all} answer.`
        : count === 0
          ? `None of the ${all} answers.`
          : `${count} of ${all} ${count === 1 ? "answers" : "answer"}.`;
  if (count === 0 || answering.some(({ active }) => active === null)) return said;
  const held = answering.reduce((sum, { active }) => sum + (active ?? 0), 0);
  return `${said} ${count === 1 ? "It has" : "They have"} ${held === 0 ? "no job" : jobs(held)} now.`;
}

/** `open`: it is connected and may be given jobs, if it has a free browser. */
export type Member = { open: boolean; slots: number | null; active: number | null };

/**
 * How full a pool is, or null when that cannot be said: a count is missing, or the list of workers was cut short.
 * `trouble` is for a pool that has workers and none that takes a job.
 */
export function poolSay(limit: number | null, workers: readonly Member[], capped: boolean): { text: string; trouble: boolean } | null {
  if (capped) return null;
  const say = (text: string, trouble = false) => ({ text, trouble });
  if (workers.length === 0) return say("Empty. Jobs that ask for it wait.");
  const open = workers.filter((worker) => worker.open);
  if (open.length === 0) {
    return say(workers.length === 1 ? "Its only worker takes no jobs now." : `None of its ${workers.length} workers takes jobs now.`, true);
  }
  // Every worker counts towards the limit, as it does for the scheduler, also one that does not answer.
  if (limit === null || workers.some(({ active }) => active === null)) return null;
  const room = limit - workers.reduce((sum, { active }) => sum + (active ?? 0), 0);
  if (room <= 0) return say("Full. It has as many jobs as it may.");
  if (open.some(({ slots }) => slots === null)) return null;
  const free = open.reduce((sum, { slots, active }) => sum + Math.max(0, (slots ?? 0) - (active ?? 0)), 0);
  if (free === 0) return say("Full. All its browsers are busy.");
  if (room < free) return say(`Its limit leaves room for ${room} more ${room === 1 ? "job" : "jobs"}.`);
  return say(`${free === 1 ? "1 browser" : `${free} browsers`} free.`);
}
