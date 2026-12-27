// What the overview puts first: whether anything needs a look, and the newest failed jobs. Only types are imported,
// so tests can load this file directly; whether a heartbeat is stale is decided by the caller.
import type { EndedJobs } from "./types";

/** Failures need a look from this share of the jobs that ended in the last hour, and from this many. */
export const FAILURE_SHARE = 0.1;
export const FAILURE_MINIMUM = 3;
/** The most workers named under "Needs a look"; the rest are counted. */
export const NAMED_WORKERS = 5;
/** How many failed jobs the overview lists. */
export const NEWEST_FAILURES = 5;

export type Look = { kind: "worker" | "jobs"; what: string; detail: string | null; href: string; action: string };

type SeenWorker = {
  name: string;
  href: string;
  status: string | null;
  silent: boolean;
  /** "4 min ago", or null when the time of its last heartbeat cannot be read. */
  seen: string | null;
  active_jobs: number | null;
};

export type LookInput = {
  workers: SeenWorker[];
  /** Whether a worker is online, or null when not every worker is known. */
  online: boolean | null;
  /** How many jobs wait, or null when only that some do is known. */
  waiting: number | null;
  /** Null when the API cannot count jobs. */
  lastHour: EndedJobs | null;
};

const finished = (ended: EndedJobs) => ended.succeeded + ended.failed + ended.timed_out;

/** Everything that needs a look, workers first. */
export function needsALook({ workers, online, waiting, lastHour }: LookInput): Look[] {
  const looks: Look[] = [];
  for (const { name, href, status, silent, seen, active_jobs: active } of workers) {
    if (!silent && status !== "ERROR") continue;
    const heard = seen === null ? "the time of its last heartbeat cannot be read" : `last heard from ${seen}`;
    const holds = active !== null && active > 0 ? `; ${active} ${active === 1 ? "job is" : "jobs are"} still assigned to it` : "";
    looks.push({
      kind: "worker",
      what: silent
        ? `${name} ${status === "DRAINING" ? "is draining and " : ""}has gone quiet`
        : `${name} reports an error`,
      detail: `${heard}${holds}`,
      href,
      action: "Open the worker",
    });
  }
  if (online === false && waiting !== 0) {
    looks.push({
      kind: "jobs",
      what: `${waiting === null ? "Jobs wait" : waiting === 1 ? "1 job waits" : `${waiting.toLocaleString("en-US")} jobs wait`}, and no worker is online`,
      detail: null,
      href: "/jobs?status=QUEUED",
      action: "See waiting jobs",
    });
  }
  if (lastHour !== null) {
    const bad = lastHour.failed + lastHour.timed_out;
    const all = finished(lastHour);
    if (bad >= FAILURE_MINIMUM && bad / all >= FAILURE_SHARE) {
      looks.push({
        kind: "jobs",
        what: `${bad.toLocaleString("en-US")} jobs failed or timed out in the last hour`,
        detail: `of ${all.toLocaleString("en-US")} that ended, cancelled ones not counted`,
        ...(lastHour.failed > 0
          ? { href: "/jobs?status=FAILED", action: "See failed jobs" }
          : { href: "/jobs?status=TIMED_OUT", action: "See timed out jobs" }),
      });
    }
  }
  return looks;
}

/** The page's heading. `sure` is false when something could not be checked: then nothing is ruled out. */
export function headline(count: number, sure: boolean): string {
  if (count === 0) return sure ? "Nothing needs a look" : "Overview";
  return `${sure ? "" : "At least "}${count} ${count === 1 ? "thing needs" : "things need"} a look`;
}

/** The newest jobs of several lists by when they were submitted; one without a readable time comes last. */
export function newestOf<T extends { created_at: string | null }>(lists: ReadonlyArray<ReadonlyArray<T>>, size: number): T[] {
  const time = ({ created_at: at }: T) => (at === null ? Number.NaN : Date.parse(at));
  return lists
    .flat()
    .sort((a, b) => (time(b) || 0) - (time(a) || 0))
    .slice(0, size);
}

/** How long the overview lists a worker that is offline, from its last heartbeat. */
export const OFFLINE_SECONDS = 86_400;

type MaybeGone = {
  status: string | null;
  /** Seconds since its last heartbeat, or null when there is none. */
  age: number | null;
  stale: boolean;
  silent: boolean;
};

/**
 * The workers that went offline in the last 24 hours, the latest first. The API does not say when that was, so the last
 * heartbeat stands in for it; a worker that never sent one was never online. A worker that is drained and then stopped
 * keeps the status DRAINING, so it is known by its silence. One that is quiet but still has jobs needs a look instead.
 */
export function wentOffline<T extends MaybeGone>(workers: ReadonlyArray<T>): T[] {
  return workers
    .filter(
      ({ status, age, stale, silent }) =>
        age !== null && age <= OFFLINE_SECONDS && (status === "OFFLINE" || (status === "DRAINING" && stale && !silent)),
    )
    .sort((a, b) => (a.age ?? 0) - (b.age ?? 0));
}
