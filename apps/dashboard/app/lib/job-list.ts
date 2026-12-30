// The jobs list: its address, its two groups, the job shown beside it and the bars of waiting and running. Only types
// are imported, so tests can load this file directly.
import type { JobSummary } from "./types";

export type JobsView = { status?: string; family?: string; offset?: number; job?: string };

/** The address of the list. Everything that is chosen stays in it, so that one choice does not undo another. */
export function jobsHref({ status, family, offset = 0, job }: JobsView): string {
  const query = new URLSearchParams();
  if (status) query.set("status", status);
  if (family) query.set("workflow_id", family);
  if (offset > 0) query.set("offset", String(offset));
  if (job) query.set("job", job);
  const text = query.toString();
  return text ? `/jobs?${text}` : "/jobs";
}

const ENDED = ["SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"];
export const hasEnded = (status: string | null): boolean => status !== null && ENDED.includes(status);

/** The jobs that go on first, then the ones that ended, each in the order they came. A state not known here goes on. */
export function groupJobs<T extends { status: string | null }>(jobs: ReadonlyArray<T>): Array<{ title: string; jobs: T[] }> {
  return [
    { title: "Not ended yet", jobs: jobs.filter(({ status }) => !hasEnded(status)) },
    { title: "Ended", jobs: jobs.filter(({ status }) => hasEnded(status)) },
  ].filter((group) => group.jobs.length > 0);
}

/** The job shown while nobody has chosen one: the newest that failed or timed out, else the first row. */
export function jobToShow<T extends { status: string | null }>(jobs: ReadonlyArray<T>, oldestFirst: boolean): T | undefined {
  const bad = ({ status }: T) => status === "FAILED" || status === "TIMED_OUT";
  return (oldestFirst ? jobs.findLast(bad) : jobs.find(bad)) ?? groupJobs(jobs)[0]?.jobs[0];
}

/**
 * What is known of a job's time, in seconds. `before` is everything up to its last run: waiting, and earlier attempts
 * if there were any (`waitedOnly` is false then). `run` is null when the last run is not known or there was none.
 */
export type JobTimes = { before: number; run: number | null; waitedOnly: boolean; ran: boolean };

function time(iso: string | null): number | null {
  if (iso === null || !/^\d{4}-\d{2}-\d{2}/.test(iso)) return null;
  const value = Date.parse(iso);
  return Number.isNaN(value) ? null : value;
}

/**
 * Null when nothing can be said. An ended job is last changed when it ends. How long it ran is the worker's clock and
 * the rest the database's, so what is left for waiting can be a little off, and is never less than nothing.
 */
export function jobTimes(
  job: Pick<JobSummary, "status" | "attempt_count" | "created_at" | "updated_at" | "run_started_at" | "last_run_duration_ms">,
  now: number,
): JobTimes | null {
  const created = time(job.created_at);
  if (created === null) return null;
  const seconds = (to: number) => Math.max(0, (to - created) / 1000);
  if (job.status === "QUEUED") return { before: seconds(now), run: null, waitedOnly: (job.attempt_count ?? 1) === 0, ran: false };
  if (job.status === "RUNNING") {
    const started = time(job.run_started_at);
    if (started === null) return null;
    return { before: seconds(started), run: Math.max(0, (now - started) / 1000), waitedOnly: job.attempt_count === 1, ran: true };
  }
  const ended = hasEnded(job.status) ? time(job.updated_at) : null;
  if (ended === null || ended < created) return null;
  const took = job.last_run_duration_ms;
  if (took !== null && took >= 0) {
    return { before: Math.max(0, seconds(ended) - took / 1000), run: took / 1000, waitedOnly: job.attempt_count === 1, ran: true };
  }
  return job.attempt_count === 0 ? { before: seconds(ended), run: null, waitedOnly: true, ran: false } : null;
}

const STEPS = [10, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 14400, 28800, 43200, 86400];

/**
 * How many seconds the full width of the bars stands for: enough for nine jobs in ten. One job that waited for days
 * would otherwise make every other bar a dot; a longer one is cut, and drawn so.
 */
export function barScale(all: ReadonlyArray<JobTimes | null>): number {
  const totals = all
    .filter((times) => times !== null)
    .map(({ before, run }) => before + (run ?? 0))
    .sort((a, b) => a - b);
  if (totals.length === 0) return STEPS[0];
  const most = totals[Math.ceil(totals.length * 0.9) - 1];
  return STEPS.find((step) => step >= most) ?? Math.ceil(most / 86400) * 86400;
}

/** The two parts of a bar in percent of the scale. Together they are never more than 100. */
export function barWidths({ before, run }: JobTimes, scale: number): { before: number; run: number; cut: boolean } {
  const share = (seconds: number) => (seconds / scale) * 100;
  const total = share(before) + share(run ?? 0);
  if (total <= 100) return { before: share(before), run: share(run ?? 0), cut: false };
  // The run is what the reader compares, so of a bar that is too long the waiting is cut first.
  const kept = Math.min(share(run ?? 0), 100);
  return { before: 100 - kept, run: kept, cut: true };
}

/** "Waited 38 s, ran for 1m 14s." `words` writes a length of time. */
export function timesWords(times: JobTimes | null, status: string | null, words: (seconds: number) => string): string | null {
  if (times === null) return null;
  const { before, run, waitedOnly, ran } = times;
  const waiting = status === "QUEUED";
  if (run === null) {
    if (!waitedOnly) return `Submitted ${words(before)} ago, and tried before.`;
    return waiting ? `It has been waiting for ${words(before)}.` : `It waited ${words(before)} and never ran.`;
  }
  const start = waitedOnly ? `It waited ${words(before)}` : `Its last run began after ${words(before)}, waiting and earlier attempts included,`;
  if (!ran) return `${start}.`;
  return status === "RUNNING" ? `${start} and has been running for ${words(run)}.` : `${start} and ran for ${words(run)}.`;
}
