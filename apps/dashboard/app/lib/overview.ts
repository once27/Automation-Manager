// What the overview puts first: whether anything needs somebody, and the newest failed jobs. Only types are imported,
// so tests can load this file directly; whether a heartbeat is stale is decided by the caller.
import type { Trouble } from "./aside";
import type { BrowserSessionRow, EndedJobs } from "./types";

/** Failures need somebody from this share of the jobs that ended in the last hour, and from this many. */
export const FAILURE_SHARE = 0.1;
export const FAILURE_MINIMUM = 3;
/** The most workers named in a list of the overview; the rest are counted. */
export const NAMED_WORKERS = 5;
/** How many failed jobs the overview lists. */
export const NEWEST_FAILURES = 5;

/** The entries of "Needs you" that are drawn at once, and the most that are drawn when all are asked for. */
export const FIRST_LOOKS = 4;
export const MOST_LOOKS = 40;

export type Look = {
  kind: "worker" | "jobs" | "failures" | "session";
  /** `bad` (red): jobs fail or cannot run, or a worker reports an error. `warn` (amber): quiet, timed out, needs a reset. */
  tone: "bad" | "warn";
  what: string;
  detail: string | null;
  href: string;
  action: string;
  /** The worker it is about, to tie it to its row. */
  worker: string | null;
  trouble: Trouble;
  /** When it is shown again after somebody has set it aside. */
  back: string;
};

type SeenWorker = {
  id: string;
  name: string;
  href: string;
  status: string | null;
  silent: boolean;
  /** "4 min ago", or null when the time of its last heartbeat cannot be read. */
  seen: string | null;
  /** The same time in milliseconds. */
  beat: number | null;
  /** Whether its last heartbeat is too old to show that it runs. */
  stale?: boolean;
  active_jobs: number | null;
};

/**
 * How many queued jobs wait for each reason of the scheduler. `readOnly` is null when all queued jobs are counted, else
 * how many of the oldest were read.
 */
export type QueueReasons = { reasons: ReadonlyArray<{ reason: string | null; count: number }>; readOnly: number | null };

export type LookInput = {
  workers: SeenWorker[];
  /** Whether a worker is online, or null when not every worker is known. */
  online: boolean | null;
  /** How many jobs wait, or null when only that some do is known. */
  waiting: number | null;
  /** Why they wait, where that is known. */
  queue?: QueueReasons;
  /** Null when the API cannot count jobs. */
  lastHour: EndedJobs | null;
  /** The browser sessions, or none when they cannot be read. */
  sessions: ReadonlyArray<Pick<BrowserSessionRow, "id" | "name" | "status" | "restore_failed_at">>;
  /** What tells this tenant from another one (`tenantMark` in aside.ts), or null when nothing does. */
  tenant: string | null;
  now: number;
  /** "4 min ago" for a time that can be read. */
  ago: (iso: string | null) => string | null;
};

const HOUR = 3_600_000;
const finished = (ended: EndedJobs) => ended.succeeded + ended.failed + ended.timed_out;

const AT_THE_HOUR = "It comes back at the next full hour (UTC) if it is still so";
const HOURLY = `${AT_THE_HOUR}.`;
const HOURLY_OR_WORSE = `${AT_THE_HOUR}, or earlier when there are clearly more jobs: at least twice as many, and at least three more.`;

type Stuck = { kind: Trouble["kind"]; one: string; many: string; next: string; href: string; action: string };
const WORKERS = { href: "/workers", action: "See the workers" };

/**
 * The reasons of the scheduler that do not pass by themselves when a job ends. The others (no free capacity, a job
 * limit, a session in use) do, so they are no trouble.
 */
const STUCK: Record<string, Stuck> = {
  NO_WORKER_ONLINE: { ...WORKERS, kind: "n", one: "no worker is connected to take it", many: "no worker is connected to take them", next: "Check that a worker runs and can reach the API." },
  NO_COMPATIBLE_WORKER: { ...WORKERS, kind: "c", one: "none fits what it asks for", many: "none fits what they ask for", next: "A job can ask for a browser, pool or region. Add a worker that fits, or cancel and submit again with other requirements." },
  WORKFLOW_NOT_ADVERTISED: { ...WORKERS, kind: "a", one: "none has its workflow", many: "none has their workflow", next: "Update a worker so that it offers the workflow, or cancel." },
  WORKFLOW_CHECKSUM_MISMATCH: { ...WORKERS, kind: "m", one: "none has the registered code of its workflow", many: "none has the registered code of their workflow", next: "Update the workers so that their workflow code is the registered one." },
  SECRET_NOT_AVAILABLE: { ...WORKERS, kind: "k", one: "none has the secrets it names", many: "none has the secrets they name", next: "Give a worker with the workflow the secrets that are named, or cancel." },
  REQUIREMENTS_UNSUPPORTED: { kind: "r", one: "its requirements cannot be used", many: "their requirements cannot be used", next: "Cancel and submit again.", href: "/jobs?status=QUEUED", action: "See waiting jobs" },
  WORKFLOW_DISABLED: { kind: "d", one: "its workflow is turned off", many: "their workflow is turned off", next: "Have the workflow enabled again, or cancel.", href: "/workflows", action: "See workflows" },
};

/** Everything that needs somebody, the most serious first: red before amber. */
export function needsALook({ workers, online, waiting, queue, lastHour, sessions, tenant, now, ago }: LookInput): Look[] {
  const looks: Look[] = [];
  // A trouble without a time of its own is another one in the next full hour.
  const hour = Math.floor(now / HOUR);
  if (online === false && waiting !== 0) {
    looks.push({
      kind: "jobs",
      tone: "bad",
      what: `${waiting === null ? "Jobs wait" : waiting === 1 ? "1 job waits" : `${waiting.toLocaleString("en-US")} jobs wait`}, and no worker is online`,
      detail: null,
      href: "/jobs?status=QUEUED",
      action: "See waiting jobs",
      worker: null,
      trouble: { kind: "o", id: tenant ?? "", since: hour, size: waiting },
      back: waiting === null ? HOURLY : HOURLY_OR_WORSE,
    });
  }
  // A fleet that was stopped on purpose stays set aside until a worker has beaten once more: its trouble is named after
  // the last heartbeat. While one still beats that time moves, so then it is named after the hour.
  if (online === false && waiting === 0 && workers.length > 0) {
    const beating = workers.some(({ status, stale }) => status !== "OFFLINE" && stale === false);
    const last = Math.max(...workers.map(({ beat }) => beat ?? 0));
    const stopped = !beating && last > 0;
    looks.push({
      kind: "worker",
      tone: "warn",
      what: "No worker is online",
      detail: "Nothing waits now; a job submitted now would wait. If the workers were stopped on purpose, set this aside.",
      ...WORKERS,
      worker: null,
      trouble: { kind: "o", id: tenant ?? "", since: stopped ? last : hour, size: null },
      back: stopped ? "It comes back when a worker has been online again and none is once more." : HOURLY,
    });
  }
  let unchecked = queue?.reasons.find(({ reason }) => reason === null)?.count ?? 0;
  for (const { reason, count } of queue?.reasons ?? []) {
    if (reason === null || !Object.hasOwn(STUCK, reason)) continue;
    // The entry about the whole fleet has said it.
    if (reason === "NO_WORKER_ONLINE" && online === false) continue;
    const { kind, one, many, next, href, action } = STUCK[reason];
    const readOnly = queue?.readOnly ?? null;
    const jobs = `${readOnly === null ? "" : "at least "}${count.toLocaleString("en-US")} queued ${count === 1 ? "job" : "jobs"}`;
    const rest =
      readOnly !== null
        ? ` Only the ${readOnly} oldest queued jobs were read.`
        : unchecked > 0
          ? ` ${unchecked.toLocaleString("en-US")} more queued ${unchecked === 1 ? "job has" : "jobs have"} not been checked yet.`
          : "";
    unchecked = 0;
    looks.push({
      kind: "jobs",
      tone: "bad",
      what: `No worker can run ${jobs}: ${count === 1 ? one : many}`,
      detail: `${next}${rest}`,
      href,
      action,
      worker: null,
      trouble: { kind, id: tenant ?? "", since: hour, size: readOnly === null ? count : null },
      back: readOnly === null ? HOURLY_OR_WORSE : HOURLY,
    });
  }
  for (const { id, name, href, status, silent, seen, beat, active_jobs: active } of workers) {
    if (!silent && status !== "ERROR") continue;
    const heard = seen === null ? "the time of its last heartbeat cannot be read" : `last heard from ${seen}`;
    const holds = active !== null && active > 0 ? `; ${active} ${active === 1 ? "job is" : "jobs are"} still assigned to it` : "";
    looks.push({
      kind: "worker",
      tone: silent ? "warn" : "bad",
      what: silent
        ? `${name} ${status === "DRAINING" ? "is draining and " : ""}has gone quiet`
        : `${name} reports an error`,
      detail: `${heard}${holds}`,
      href,
      action: "Open the worker",
      worker: id,
      // A quiet worker keeps its last heartbeat until it is back; one with an error goes on sending them.
      trouble: silent ? { kind: "w", id, since: beat, size: null } : { kind: "e", id, since: hour, size: null },
      back: silent ? "It comes back when the worker goes quiet once more." : HOURLY,
    });
  }
  if (lastHour !== null) {
    const bad = lastHour.failed + lastHour.timed_out;
    const all = finished(lastHour);
    if (bad >= FAILURE_MINIMUM && bad / all >= FAILURE_SHARE) {
      looks.push({
        kind: "failures",
        tone: lastHour.failed > 0 ? "bad" : "warn",
        what: `${bad.toLocaleString("en-US")} jobs failed or timed out in the last hour`,
        detail: `of ${all.toLocaleString("en-US")} that ended, cancelled ones not counted`,
        ...(lastHour.failed > 0
          ? { href: "/jobs?status=FAILED", action: "See failed jobs" }
          : { href: "/jobs?status=TIMED_OUT", action: "See timed out jobs" }),
        worker: null,
        // Time-outs that were set aside must not hide jobs that failed since.
        trouble: { kind: lastHour.failed > 0 ? "f" : "t", id: tenant ?? "", since: hour, size: bad },
        back: HOURLY_OR_WORSE,
      });
    }
  }
  for (const { id, name, status, restore_failed_at: failed } of sessions) {
    if (status !== "needs_reset") continue;
    const when = ago(failed);
    const since = failed === null ? Number.NaN : Date.parse(failed);
    looks.push({
      kind: "session",
      tone: "warn",
      what: `The saved login ${name?.trim() || id} needs a reset`,
      detail: `a run could not open it${when === null ? "" : ` ${when}`}; until it is reset, jobs that name it are refused`,
      href: `/sessions/${encodeURIComponent(id)}`,
      action: "Open the session",
      worker: null,
      trouble: { kind: "s", id, since: Number.isNaN(since) ? hour : since, size: null },
      back: Number.isNaN(since) ? HOURLY : "It comes back when a run cannot open the login once more.",
    });
  }
  const rank = ({ tone }: Look) => (tone === "bad" ? 0 : 1);
  return looks.sort((a, b) => rank(a) - rank(b));
}

/**
 * The same entries, such that no kind of trouble is missing from the first ones because another kind fills them. Those
 * keep their order among themselves, and so do the rest.
 */
export function inFront(looks: ReadonlyArray<Look>, size = FIRST_LOOKS): Look[] {
  const kinds = new Set<string>();
  // The reasons why no worker can run a job are one kind of trouble here, however many there are.
  const family = (kind: string) => ("ncamkrd".includes(kind) ? "n" : kind);
  const firstOfKind = looks.filter(({ trouble: { kind } }) => !kinds.has(family(kind)) && kinds.add(family(kind)));
  const front = new Set([...new Set([...firstOfKind, ...looks])].slice(0, size));
  return [...looks.filter((look) => front.has(look)), ...looks.filter((look) => !front.has(look))];
}

const PLACES: Record<Look["kind"], { href: string; one: string; many: string }> = {
  worker: { href: "/workers", one: "worker", many: "workers" },
  session: { href: "/sessions", one: "saved login", many: "saved logins" },
  jobs: { href: "/jobs", one: "thing about jobs", many: "things about jobs" },
  failures: { href: "/jobs", one: "thing about jobs", many: "things about jobs" },
};

/** What is left out even when all are asked for: how many of what, and the page that has them. */
export function leftOut(looks: ReadonlyArray<Look>): Array<{ href: string; text: string }> {
  const counts = new Map<string, number>();
  for (const { kind } of looks) counts.set(PLACES[kind].href, (counts.get(PLACES[kind].href) ?? 0) + 1);
  return [...counts].map(([href, count]) => {
    const { one, many } = Object.values(PLACES).find((place) => place.href === href)!;
    return { href, text: `${count.toLocaleString("en-US")} more ${count === 1 ? one : many}` };
  });
}

/**
 * The page's heading. `sure` is false when something could not be checked: then nothing is ruled out. `aside` is how
 * many entries somebody has set aside: they still need somebody, so "nothing" is never said while there is one.
 */
export function headline(count: number, sure: boolean, aside = 0): string {
  if (count === 0 && aside > 0) return aside === 1 ? "1 thing is set aside" : `${aside} things are set aside`;
  if (count === 0) return sure ? "Nothing needs you" : "Overview";
  return `${sure ? "" : "At least "}${count} ${aside > 0 ? "other " : ""}${count === 1 ? "thing needs" : "things need"} you`;
}

/** What stands over the timeline when no run is in it, or null when there is one. `runs` is null when it is not known. */
export function nothingRan({ workers, rows, runs, hours }: { workers: number; rows: number; runs: number | null; hours: number }): string | null {
  if (runs === null) return null;
  if (runs === 0) {
    return workers === 0 ? "No worker, so no run. Runs are drawn here." : `No job ran in the last ${hours === 1 ? "hour" : `${hours} hours`}.`;
  }
  return rows === 0 ? "The runs of this time cannot be drawn here." : null;
}

/** Which counts of ended jobs are shown. */
export type Window = "1h" | "24h";
export function parseWindow(value: string | string[] | undefined): Window {
  return value === "24h" ? "24h" : "1h";
}

/** The overview with these choices; what is the default is left out. */
export function overviewPath({ ended = "1h", span = 1, all = false }: { ended?: Window; span?: number; all?: boolean }): string {
  const query = [...(ended === "1h" ? [] : [`ended=${ended}`]), ...(span === 1 ? [] : [`span=${span}`]), ...(all ? ["needs=all"] : [])];
  return query.length > 0 ? `/?${query.join("&")}` : "/";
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
 * keeps the status DRAINING, so it is known by its silence. One that is quiet but still has jobs needs somebody instead.
 */
export function wentOffline<T extends MaybeGone>(workers: ReadonlyArray<T>): T[] {
  return workers
    .filter(
      ({ status, age, stale, silent }) =>
        age !== null && age <= OFFLINE_SECONDS && (status === "OFFLINE" || (status === "DRAINING" && stale && !silent)),
    )
    .sort((a, b) => (a.age ?? 0) - (b.age ?? 0));
}
