// What the pools page counts from the workers list, and how it writes a label. No runtime imports, so tests can
// load this file directly.

import type { Worker } from "./types";

export type PoolUse = { workers: number; running: number | null };

/**
 * Workers and running jobs per pool, keyed by lower-case pool id, over every worker whatever its status: the
 * count the scheduler holds against a pool's limit. `running` is null as soon as one worker's count is unknown,
 * because a sum without it would be too low. `outside` counts the workers in no pool.
 */
export function poolUse(workers: ReadonlyArray<Pick<Worker, "pool_id" | "active_jobs">>): {
  pools: Map<string, PoolUse>;
  outside: number;
} {
  const pools = new Map<string, PoolUse>();
  let outside = 0;
  for (const worker of workers) {
    const key = worker.pool_id?.trim().toLowerCase();
    if (!key) {
      outside += 1;
      continue;
    }
    const use = pools.get(key) ?? { workers: 0, running: 0 };
    pools.set(key, {
      workers: use.workers + 1,
      running: use.running === null || worker.active_jobs === null ? null : use.running + worker.active_jobs,
    });
  }
  return { pools, outside };
}

/** Those that are in this pool. The API writes ids in lower case, but nothing here depends on it. */
export function inPool<T>(all: readonly T[], pool: string, poolOf: (one: T) => string | null): T[] {
  return all.filter((one) => poolOf(one)?.trim().toLowerCase() === pool.toLowerCase());
}

/** A count from a list that may be cut short: a trailing "+" says "at least this many". Unknown stays null. */
export function atLeast(count: number | null, capped: boolean): string | null {
  if (count === null) return null;
  return capped ? `${count}+` : String(count);
}

/** The text of a label's value, or null (shown as a placeholder) for anything that is not plain text. */
export function labelValue(value: unknown): string | null {
  if (typeof value === "string") return value;
  if (typeof value === "boolean" || (typeof value === "number" && Number.isFinite(value))) return String(value);
  return null;
}
