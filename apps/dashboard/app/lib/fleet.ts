// Ordering, caps and counts for the overview's fleet and waiting reasons. No runtime imports, so tests can
// load this file directly; whether a heartbeat is stale is decided by the caller and passed in.

/** The most workers drawn on the overview, and the most slot boxes on one. */
export const FLEET_CARD_CAP = 48;
export const SLOT_CAP = 8;
/** With more workers than this the overview draws them small. */
export const DENSE_FROM = 13;

/**
 * The slot boxes to draw. None when the maximum is unknown, not positive or above the cap: eight boxes out of
 * a hundred would read as a full worker, so the "a of m slots" text stands alone instead.
 */
export function slotView(active: number | null, max: number | null): { boxes: number; busy: number } {
  const boxes = max === null ? 0 : Math.floor(max);
  if (boxes < 1 || boxes > SLOT_CAP) return { boxes: 0, busy: 0 };
  return { boxes, busy: Math.min(boxes, Math.max(0, Math.floor(active ?? 0))) };
}

export function isOnline(status: string | null): boolean {
  return status === "ONLINE" || status === "BUSY";
}

/** A worker that is off is expected to stop sending heartbeats. */
export function isOff(status: string | null): boolean {
  return status === "OFFLINE" || status === "DISABLED";
}

/**
 * A worker that should be sending heartbeats and has not for too long. A draining worker keeps that status after it
 * was stopped, so without jobs it is expected to be quiet. A caller that leaves `active` out does not make that
 * difference.
 */
export function isSilent(status: string | null, stale: boolean, active?: number | null): boolean {
  if (!stale) return false;
  if (status === "DRAINING") return active === undefined || (active ?? 0) > 0;
  return status === "ONLINE" || status === "BUSY";
}

const WORKER_WORDS: Record<string, string> = {
  REGISTERING: "Starting",
  ONLINE: "Online",
  BUSY: "Working",
  DRAINING: "Draining",
  OFFLINE: "Offline",
  DISABLED: "Disabled",
  ERROR: "Error",
};

/** A worker's status on the overview. "Online" does not say that it can take a job: its own page does. */
export function workerWord(status: string | null, silent: boolean): string {
  // Draining is somebody's decision, so the word stays; the heartbeat beside it says how old it is.
  if (silent && status !== "DRAINING") return "Quiet";
  return status !== null && Object.hasOwn(WORKER_WORDS, status) ? WORKER_WORDS[status] : "Other / unknown";
}

const ORDER = ["ERROR", "BUSY", "DRAINING", "ONLINE", "REGISTERING", "OFFLINE", "DISABLED"];

/** Silent workers first, then by status; unknown statuses last. The sort is stable. */
export function fleetOrder<T extends { status: string | null; silent: boolean }>(entries: ReadonlyArray<T>): T[] {
  const rank = (entry: T) => {
    if (entry.silent) return -1;
    const index = entry.status === null ? -1 : ORDER.indexOf(entry.status);
    return index === -1 ? ORDER.length : index;
  };
  return [...entries].sort((a, b) => rank(a) - rank(b));
}

/** The most jobs the scheduler gives one worker: `MAX_WORKER_CONCURRENCY` in the API's `scheduler/capacity.py`. */
export const WORKER_JOBS_CAP = 100;

const ACTIVE_STATES = ["DISPATCHED", "RUNNING", "CANCEL_REQUESTED"];

/**
 * Whether a list can be one worker's active jobs. An API older than the `active_worker_id` filter ignores it and
 * returns every job, and a row does not name its worker, so a list no worker could hold is the only sign.
 * It is not proof: 100 jobs or fewer, all active, pass even when they are on other workers.
 */
export function couldBeActiveJobs(jobs: ReadonlyArray<{ status: string | null }>): boolean {
  return jobs.length <= WORKER_JOBS_CAP && jobs.every((job) => job.status !== null && ACTIVE_STATES.includes(job.status));
}

const REASONS: Record<string, string> = {
  NO_WORKER_ONLINE: "No worker online",
  NO_COMPATIBLE_WORKER: "No compatible worker",
  WORKFLOW_NOT_ADVERTISED: "Workflow not advertised",
  WORKFLOW_CHECKSUM_MISMATCH: "Workflow code not confirmed",
  NO_FREE_CAPACITY: "No free capacity",
  POOL_LIMIT_REACHED: "Pool job limit reached",
  TENANT_LIMIT_REACHED: "Tenant job limit reached",
  REQUIREMENTS_UNSUPPORTED: "Requirements unsupported",
  WORKFLOW_DISABLED: "Workflow disabled",
  SESSION_IN_USE: "Waiting for its browser session to be free",
  SECRET_NOT_AVAILABLE: "No worker has its secrets",
};

/** The label of a waiting reason. The API's text is never shown: an unlisted value is "Other reason". */
export function reasonLabel(reason: string | null): string {
  if (reason === null) return "Not checked yet";
  return Object.hasOwn(REASONS, reason) ? REASONS[reason] : "Other reason";
}

/** How many queued jobs wait under each label, most common first. Reasons that share a label are added up. */
export function reasonCounts(
  reasons: ReadonlyArray<{ reason: string | null; count: number }>,
): Array<{ label: string; count: number }> {
  const counts = new Map<string, number>();
  for (const { reason, count } of reasons) {
    const label = reasonLabel(reason);
    counts.set(label, (counts.get(label) ?? 0) + count);
  }
  return [...counts].map(([label, count]) => ({ label, count })).sort((a, b) => b.count - a.count);
}
