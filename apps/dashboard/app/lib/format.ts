// Pure display helpers. No runtime imports, so tests can load this file directly.

export const HEARTBEAT_STALE_SECONDS = 60;
export const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
/** Shown for a field that is null, missing or not displayable. Never the word "null". */
export const PLACEHOLDER = "—";

export function isUuid(value: string): boolean {
  return UUID_PATTERN.test(value);
}

/** An integer >= 0 written only with digits; anything else falls back to 0. */
export function parseOffset(value: string | string[] | undefined): number {
  if (typeof value !== "string" || !/^[0-9]{1,9}$/.test(value)) return 0;
  return Number(value);
}

/** True for null, undefined and text that is empty or only whitespace: nothing a reader could use. */
export function isMissing(value: string | number | null | undefined): boolean {
  return value === null || value === undefined || (typeof value === "string" && value.trim() === "");
}

export function show(value: string | number | null | undefined): string {
  if (isMissing(value)) return PLACEHOLDER;
  return String(value);
}

/** A name to show for something with an id: the name when it has any text, otherwise the id. */
export function label(name: string | null | undefined, id: string): string {
  return typeof name === "string" && name.trim() !== "" ? name.trim() : id;
}

/** The text of an attempt's error cell: "CODE: message", just "CODE" when there is no message, else empty. */
export function attemptError(code: string | null, message: string | null): string {
  if (isMissing(code)) return "";
  return isMissing(message) ? String(code) : `${code}: ${message}`;
}

export function ratio(left: number | null, right: number | null): string {
  return `${show(left)} / ${show(right)}`;
}

/** Seconds between an ISO timestamp and `now`, or null when the value is not a parsable ISO timestamp. */
export function secondsSince(iso: unknown, now: number): number | null {
  if (typeof iso !== "string" || !/^\d{4}-\d{2}-\d{2}/.test(iso)) return null;
  const time = Date.parse(iso);
  return Number.isNaN(time) ? null : Math.max(0, Math.round((now - time) / 1000));
}

export function relative(seconds: number): string {
  if (seconds < 60) return `${seconds} s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} h ago`;
  return `${Math.floor(seconds / 86400)} d ago`;
}

export type Heartbeat = { text: string; stale: boolean; valid: boolean };

/**
 * How a heartbeat timestamp is described. Never heartbeated: "never", not stale (there is nothing that aged).
 * Present but unparsable: "invalid date", stale (its freshness cannot be established).
 */
export function heartbeat(iso: unknown, now: number): Heartbeat {
  if (iso === null || iso === undefined || iso === "") return { text: "never", stale: false, valid: false };
  const seconds = secondsSince(iso, now);
  if (seconds === null) return { text: "invalid date", stale: true, valid: false };
  return { text: relative(seconds), stale: seconds > HEARTBEAT_STALE_SECONDS, valid: true };
}

/**
 * Count text for a list fetched with `limit` (the API maximum is 1000, so one more row cannot be asked
 * for): a full page means "at least this many", shown as "1000+". Exactly 1000 rows also shows "1000+".
 */
export function countLabel(returned: number, limit: number): string {
  return returned >= limit ? `${limit}+` : String(returned);
}

/** Splits `size + 1` fetched rows into the rows to show and whether another page really exists. */
export function pageSlice<T>(items: T[], size: number): { shown: T[]; hasMore: boolean } {
  return { shown: items.slice(0, size), hasMore: items.length > size };
}

/** Counts per known status, plus everything else (unknown, null or non-text statuses) as `other`. */
export function countByStatus(
  items: ReadonlyArray<{ status: string | null }>,
  known: ReadonlyArray<string>,
): { counts: Record<string, number>; other: number } {
  const counts: Record<string, number> = Object.fromEntries(known.map((status) => [status, 0]));
  let other = 0;
  for (const item of items) {
    if (item.status !== null && Object.hasOwn(counts, item.status)) counts[item.status] += 1;
    else other += 1;
  }
  return { counts, other };
}

/** Pretty JSON that never throws (a value too deep or circular to serialise shows as unrenderable). */
export function json(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2) ?? PLACEHOLDER;
  } catch {
    return "[value cannot be displayed]";
  }
}

/** Wall-clock time, read per request in server components (kept out of render bodies for the purity lint rule). */
export function currentTimeMs(): number {
  return Date.now();
}

export type StatusKind = "job" | "worker";
export type Tone = "neutral" | "info" | "success" | "warn" | "danger" | "unknown";

const TONES: Record<StatusKind, Record<string, Tone>> = {
  job: {
    QUEUED: "neutral",
    DISPATCHED: "info",
    RUNNING: "info",
    CANCEL_REQUESTED: "warn",
    RETRY_PENDING: "warn",
    SUCCEEDED: "success",
    FAILED: "danger",
    CANCELLED: "neutral",
    TIMED_OUT: "danger",
  },
  worker: {
    REGISTERING: "neutral",
    ONLINE: "success",
    BUSY: "info",
    DRAINING: "warn",
    OFFLINE: "neutral",
    DISABLED: "neutral",
    ERROR: "danger",
  },
};

/**
 * The colour of a status, as a name from a closed set. The API's text only selects an entry and never reaches
 * a class or an attribute; anything not listed is "unknown".
 */
export function statusTone(status: string | null, kind: StatusKind): Tone {
  return status !== null && Object.hasOwn(TONES[kind], status) ? TONES[kind][status] : "unknown";
}

const JOB_WORDS: Record<string, string> = {
  QUEUED: "Waiting",
  DISPATCHED: "Sent to worker",
  RUNNING: "Running",
  CANCEL_REQUESTED: "Stopping",
  RETRY_PENDING: "Waiting to retry",
  SUCCEEDED: "Succeeded",
  FAILED: "Failed",
  CANCELLED: "Cancelled",
  TIMED_OUT: "Timed out",
  // Only an attempt can be in these.
  REJECTED: "Handed back",
  EXPIRED: "Not accepted",
  LOST: "Worker lost",
};

/** A job's or an attempt's state in words. An unknown one, and a worker's status, stay as the API sent them. */
export function statusWord(status: string | null, kind: StatusKind = "job"): string | null {
  return status !== null && kind === "job" && Object.hasOwn(JOB_WORDS, status) ? JOB_WORDS[status] : status;
}

/** "2026-12-15 10:00:00 UTC", or null when the value is not a parsable ISO timestamp. */
export function formatUtc(iso: unknown): string | null {
  if (typeof iso !== "string" || !/^\d{4}-\d{2}-\d{2}/.test(iso)) return null;
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return null;
  return `${new Date(time).toISOString().slice(0, 19).replace("T", " ")} UTC`;
}

/** A length of time in its two largest units, rounded to whole seconds. */
export function formatDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return PLACEHOLDER;
  const total = Math.round(seconds);
  if (total < 60) return `${total} s`;
  if (total < 3600) return `${Math.floor(total / 60)}m ${total % 60}s`;
  if (total < 86400) return `${Math.floor(total / 3600)} h ${Math.floor((total % 3600) / 60)} min`;
  return `${Math.floor(total / 86400)} d ${Math.floor((total % 86400) / 3600)} h`;
}

/** As `formatDuration`, but never "0 s": `inText` is for the middle of a sentence. */
export function shortDuration(seconds: number, inText = false): string {
  if (seconds >= 0 && seconds < 1) return inText ? "less than a second" : "< 1 s";
  return formatDuration(seconds);
}

/**
 * Seconds from one ISO timestamp to a later one, or null when either is missing or unparsable, or they are
 * out of order.
 */
export function secondsBetween(from: unknown, to: unknown): number | null {
  const [start, end] = [from, to].map((iso) =>
    typeof iso === "string" && /^\d{4}-\d{2}-\d{2}/.test(iso) ? Date.parse(iso) : Number.NaN,
  );
  return end >= start ? (end - start) / 1000 : null;
}

const ENDED = ["SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"];

/**
 * How long a job's last run took, in words, or null when that cannot be said: the job waits, or the API does not
 * give the time.
 */
export function ranFor(
  job: {
    status: string | null;
    attempt_count: number | null;
    last_run_duration_ms: number | null;
    run_started_at: string | null;
    last_error_code: string | null;
  },
  now: number,
): string | null {
  if (job.status === "RUNNING") {
    const seconds = secondsSince(job.run_started_at, now);
    return seconds === null ? null : `running for ${shortDuration(seconds, true)}`;
  }
  if (job.status === null || !ENDED.includes(job.status)) return null;
  const took = job.last_run_duration_ms;
  if (took !== null && took >= 0) return shortDuration(took / 1000);
  if (job.attempt_count === 0) return "never ran";
  return job.last_error_code === "WORKER_LOST" ? "not known" : null;
}

/** A whole number with a comma between thousands. */
export function whole(count: number): string {
  return count.toLocaleString("en-US");
}

/** A part of a whole in percent. Rounding never makes it read as all or nothing. */
export function percent(part: number, all: number): string {
  if (part === 0) return "0%";
  if (part === all) return "100%";
  const share = (part / all) * 100;
  if (share < 1) return "Less than 1%";
  return share > 99 ? "More than 99%" : `${Math.round(share)}%`;
}

const SIZE_UNITS = ["KiB", "MiB", "GiB", "TiB"];

/** A file size in the largest binary unit that keeps the number at 1 or more, to one decimal. */
export function formatBytes(bytes: number | null): string {
  if (bytes === null || !Number.isFinite(bytes) || bytes < 0) return PLACEHOLDER;
  if (bytes < 1024) return `${bytes} B`;
  let value = bytes / 1024;
  let unit = 0;
  // From 1023.95 the text would round to "1024.0", so it moves to the next unit.
  while (value >= 1023.95 && unit < SIZE_UNITS.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(1)} ${SIZE_UNITS[unit]}`;
}

/** The first 8 characters of an id, for places where the whole one does not fit. */
export function shortId(id: string): string {
  return id.slice(0, 8);
}
